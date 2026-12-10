"""Accept provider-reported usage from a Kitaru evaluator task."""

from asyncio import to_thread
from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from fastapi.security import HTTPBearer
from pydantic import AwareDatetime, Field, StrictInt, field_validator, model_validator
from starlette.types import Message

from evalve_backend.auth import read_credential
from evalve_backend.kitaru_api import KitaruApi, KitaruForbidden, KitaruTransient
from evalve_backend.loop_models import Input
from evalve_backend.loops_api import LoopStore, errors

MAX_REPORT_CALLS = 100
MAX_REPORT_BYTES = 256 * 1024

Identifier = Annotated[str, Field(min_length=1, max_length=256, pattern=r"^[^\s\x00-\x1f\x7f-\x9f]+$")]
Tokens = Annotated[StrictInt, Field(ge=0, le=2**63 - 1)]


class JudgeCallUsage(Input):
    call_id: Identifier = Field(description="A stable provider response ID or another ID unique to this call.")
    provider: Identifier
    model: Identifier
    input_tokens: Tokens
    cached_input_tokens: Tokens = Field(default=0, description="Input tokens read from the provider cache.")
    cache_write_input_tokens: Tokens = Field(
        default=0, description="Total input tokens written to the provider cache, including one-hour writes.",
    )
    cache_write_1h_input_tokens: Tokens = Field(
        default=0, description="Subset of cache_write_input_tokens written with a one-hour lifetime.",
    )
    output_tokens: Tokens
    started_at: AwareDatetime | None = Field(default=None, description="Time the provider call started, including its UTC offset.")

    @field_validator("started_at")
    @classmethod
    def normalize_start_time(cls, value: datetime | None) -> datetime | None:
        # Retries can express the same instant with different offsets.
        try:
            return value.astimezone(UTC) if value is not None else None
        except OverflowError:
            raise ValueError("Call start time is outside the supported UTC range.") from None

    @model_validator(mode="after")
    def cached_tokens_are_part_of_input(self):
        if self.cached_input_tokens + self.cache_write_input_tokens > self.input_tokens:
            raise ValueError("Cache reads and writes together cannot exceed total input tokens.")
        if self.cache_write_1h_input_tokens > self.cache_write_input_tokens:
            raise ValueError("One-hour cache writes cannot exceed total cache writes.")
        return self

    def stored_call(self) -> dict:
        # Reports stored before cache writes were supported already include cached_input_tokens, even at zero.
        return self.model_dump(mode="json", exclude_defaults=True) | {"cached_input_tokens": self.cached_input_tokens}


class JudgeUsageReport(Input):
    calls: Annotated[list[JudgeCallUsage], Field(
        min_length=1, max_length=MAX_REPORT_CALLS, description="Usage for every call made by the evaluator task.",
    )]

    @model_validator(mode="after")
    def call_ids_are_unique(self):
        if len({call.call_id for call in self.calls}) != len(self.calls):
            raise ValueError("Each call must have a unique ID.")
        return self


class JudgeUsageBearer(HTTPBearer):
    async def __call__(self, request: Request) -> int:
        if (verified := getattr(request.state, "judge_usage_attempt", None)) is not None:
            return verified

        unauthorized = HTTPException(
            401, "A Kitaru credential for this evaluator task is required.", headers={"WWW-Authenticate": "Bearer"},
        )
        credential = read_credential(request, "")
        if credential is None:
            raise unauthorized
        try:
            task_id = UUID(request.path_params["task_id"])
        except ValueError:
            raise HTTPException(422, "Invalid judge usage report.") from None
        try:
            attempt = await KitaruApi(request.app.state.kitaru, credential).verify_evaluator_task(task_id)
        except KitaruForbidden:
            raise unauthorized from None
        except KitaruTransient:
            raise HTTPException(503, "Kitaru could not verify the evaluator task.") from None
        request.state.judge_usage_attempt = attempt
        return attempt


judge_usage_bearer = JudgeUsageBearer(
    auto_error=False, scheme_name="KitaruTaskBearer",
    description="The Kitaru task credential provided to the evaluator process.",
)


class JudgeUsageRoute(APIRoute):
    def get_route_handler(self):
        handle = super().get_route_handler()

        async def route(request: Request) -> Response:
            # FastAPI reads JSON before resolving dependencies. Verify once before consuming any body bytes.
            await judge_usage_bearer(request)
            received_bytes = 0

            async def receive() -> Message:
                nonlocal received_bytes
                message = await request.receive()
                received_bytes += len(message.get("body", b""))
                if received_bytes > MAX_REPORT_BYTES:
                    raise HTTPException(413, "Judge usage report exceeds the 256 KiB limit.")
                return message

            try:
                return await handle(Request(request.scope, receive=receive))
            except RequestValidationError:
                raise HTTPException(422, "Invalid judge usage report.") from None

        return route


router = APIRouter(
    prefix="/v1/evaluator-tasks", tags=["Judge usage"], route_class=JudgeUsageRoute,
    responses=errors(401, 409, 413, 422, 503),
)


@router.post(
    "/{task_id}/usage", status_code=204,
)
async def report_judge_usage(
    task_id: UUID, body: JudgeUsageReport, store: LoopStore, attempt: Annotated[int, Depends(judge_usage_bearer)],
) -> Response:
    """Record all calls of one evaluator task, with a 256 KiB request limit. An identical retry returns 204."""
    calls = [call.stored_call() for call in sorted(body.calls, key=lambda call: call.call_id)]
    result = await to_thread(store.record_judge_usage, task_id, attempt, calls)
    if result == "conflict":
        raise HTTPException(409, "This evaluator task attempt already reported different usage.")
    return Response(status_code=204)
