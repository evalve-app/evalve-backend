"""The model catalog used by New Loop and published by the deployment CLI."""

from asyncio import gather, to_thread
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import AwareDatetime, BaseModel, Field, StrictInt, field_validator
from starlette.exceptions import HTTPException as StarletteHTTPException

from evalve_backend.auth import verify_account
from evalve_backend.kitaru_api import KitaruApi, KitaruForbidden, KitaruNotFound, KitaruRejected, KitaruTransient, canonical
from evalve_backend.loop_models import Input
from evalve_backend.loops_api import Caller, LoopStore, SignedIn, errors, get_caller
from evalve_backend.preflight import run_spec_hash
from evalve_backend.store import CATALOG_ATTEMPT_RETENTION

CATALOG_PATH = "/{agent_version_id}/model-catalog"
ATTEMPT_PATH = CATALOG_PATH + "/attempts/{request_id}"
BEARER_ONLY = {"x-evalve-bearer-only": True}
FALLBACK_TTL = timedelta(hours=24)
RunSpecFingerprint = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
AttemptNumber = Annotated[StrictInt, Field(gt=0, le=2**63 - 1)]

FailureReason = Literal[
    "ambiguous_binding", "unsupported_provider", "binding_unreadable", "credential_restricted", "provider_unavailable",
]
CatalogReason = FailureReason | Literal[
    "not_checked", "run_spec_changed", "binding_changed", "binding_verification_unavailable",
    "expired", "no_compatible_models",
]

REASONS: dict[CatalogReason, str] = {
    "ambiguous_binding": "The CLI could not identify the OpenAI key used by this agent version.",
    "unsupported_provider": "The CLI could not verify a first-party OpenAI replay binding.",
    "binding_unreadable": "The CLI could not read the replay credential in Kitaru.",
    "credential_restricted": "OpenAI refused to list models for the replay credential.",
    "provider_unavailable": "The OpenAI model list was unavailable.",
    "not_checked": "Model discovery has not completed for this agent version.",
    "run_spec_changed": "The agent version's run spec changed after model discovery.",
    "binding_changed": "An attached replay secret changed after model discovery.",
    "binding_verification_unavailable": "Evalve could not verify the replay binding in Kitaru.",
    "expired": "The model catalog expired. Refresh it to enable model changes.",
    "no_compatible_models": "Discovery found no compatible models for this agent version.",
}


class ModelCatalogRoute(APIRoute):
    def get_route_handler(self):
        handle = super().get_route_handler()

        async def route(request: Request) -> Response:
            try:
                response = await handle(request)
            except RequestValidationError as error:
                # Validation feedback must not echo arbitrary publisher input.
                if error.errors()[0]["type"] == "json_invalid":
                    await _authorize_malformed_publication(request)
                raise HTTPException(422, "Invalid model catalog request.") from None
            except StarletteHTTPException as error:
                if error.status_code != 400 or not isinstance(error.__cause__, UnicodeDecodeError):
                    raise
                await _authorize_malformed_publication(request)
                raise HTTPException(422, "Invalid model catalog request.") from None
            response.headers["Cache-Control"] = "no-store"
            return response

        return route


router = APIRouter(
    prefix="/v1/agent-versions", tags=["Model catalog"], route_class=ModelCatalogRoute,
    responses=errors(401, 403, 404, 422, 503),
)


class CatalogModel(Input):
    id: Annotated[str, Field(min_length=1, max_length=512, pattern=r"^[^\s\x00-\x1f\x7f-\x9f]+$")]
    display_name: Annotated[str, Field(min_length=1, max_length=256, pattern=r"^[^\x00-\x1f\x7f]+$")] | None = None


class CatalogPublication(Input):
    attempt_number: AttemptNumber


class DiscoveryResult(CatalogPublication):
    status: Literal["discovered"]
    provider: Literal["openai"]
    run_spec_fingerprint: RunSpecFingerprint = Field(
        description="SHA-256 of the Kitaru run spec and capabilities used to resolve the replay binding."
    )
    binding_id: UUID
    credential_revision: AwareDatetime | None = None
    models: Annotated[list[CatalogModel], Field(max_length=4000)]

    @field_validator("models")
    @classmethod
    def sort_unique_models(cls, models: list[CatalogModel]) -> list[CatalogModel]:
        if len({model.id for model in models}) != len(models):
            raise ValueError("Model IDs must be unique.")
        return sorted(models, key=lambda model: model.id)


class DiscoveryUnavailable(CatalogPublication):
    status: Literal["unavailable"]
    provider: Literal["openai"]
    reason: FailureReason


Publication = Annotated[DiscoveryResult | DiscoveryUnavailable, Field(discriminator="status")]


class ModelCatalogAttempt(BaseModel):
    request_id: UUID
    attempt_number: AttemptNumber
    run_spec_fingerprint: RunSpecFingerprint
    started_at: datetime
    can_publish_models: bool = Field(description="Whether this reservation can accept a discovered result.")


class ModelCatalog(BaseModel):
    agent_version_id: UUID
    status: Literal["ready", "empty", "missing", "stale", "unavailable"]
    provider: Literal["openai"] | None = None
    checked_at: datetime | None = None
    expires_at: datetime | None = None
    models: list[CatalogModel] = Field(default_factory=list)
    reason: CatalogReason | None = None
    message: str | None = None


def _utc_revision(value: str | datetime | None) -> str | None:
    try:
        revision = value if isinstance(value, datetime) else datetime.fromisoformat(value)
        return revision.astimezone(timezone.utc).isoformat() if revision.tzinfo is not None else None
    except (TypeError, ValueError, OverflowError):
        return None


def _api(request: Request, caller: Caller) -> KitaruApi:
    return KitaruApi(request.app.state.kitaru, caller.credential)


async def _version(api: KitaruApi, version_id: UUID) -> dict:
    try:
        version = await api.get_agent_version(str(version_id))
    except KitaruNotFound:
        raise HTTPException(404, "Agent version was not found.") from None
    except KitaruForbidden:
        raise HTTPException(403, "Kitaru denied access to this agent version.") from None
    except (KitaruTransient, KitaruRejected):
        raise HTTPException(503, "Kitaru could not confirm the agent version.") from None
    if not isinstance(version, dict) or version.get("id") != str(version_id):
        raise HTTPException(503, "Kitaru could not confirm the agent version.")
    return version


async def _owned_version(agent_version_id: UUID, request: Request, caller: SignedIn) -> dict:
    if caller.kind != "bearer":
        raise HTTPException(403, "A Kitaru Bearer credential is required to publish a model catalog.")
    version = await _version(_api(request, caller), agent_version_id)
    if version.get("owner_id") != caller.id:
        raise HTTPException(403, "Only the agent version owner can publish its model catalog.")
    return version


OwnedVersion = Annotated[dict, Depends(_owned_version)]


async def _authorize_malformed_publication(request: Request) -> None:
    # FastAPI can reject malformed JSON before evaluating the publication dependencies.
    caller = get_caller(request, await verify_account(request))
    try:
        version_id = UUID(request.path_params["agent_version_id"])
    except ValueError:
        return
    await _owned_version(version_id, request, caller)


def _secret_ids(version: dict) -> tuple[str, ...]:
    spec = version.get("run_spec")
    if spec is None:
        return ()
    if not isinstance(spec, dict) or not isinstance(ids := spec.get("secret_ids", []), list):
        raise HTTPException(503, "Kitaru could not confirm the attached replay secrets.")
    try:
        return tuple(dict.fromkeys(str(UUID(secret_id)) for secret_id in ids))
    except (ValueError, AttributeError, TypeError):
        raise HTTPException(503, "Kitaru could not confirm the attached replay secrets.") from None


async def _binding_revisions(api: KitaruApi, ids: tuple[str, ...]) -> dict[str, str | None]:
    # Kitaru merges all attached secrets into the replay environment. A change to any of them
    # can change the effective OpenAI key, even if the previously selected secret is unchanged.
    secrets = await gather(*(api.get_secret_metadata(secret_id) for secret_id in ids))
    revisions = {}
    for secret_id, secret in zip(ids, secrets, strict=True):
        if not isinstance(secret, dict) or secret.get("id") != secret_id:
            raise KitaruTransient
        revisions[secret_id] = _utc_revision(secret.get("updated"))
    return revisions


@router.put(ATTEMPT_PATH, response_model=ModelCatalogAttempt, responses=errors(409), openapi_extra=BEARER_ONLY)
async def begin_model_catalog_discovery(
    agent_version_id: UUID, request_id: UUID, request: Request, caller: SignedIn, store: LoopStore,
    version: OwnedVersion,
) -> dict:
    """Reserve an ordered discovery attempt before the CLI queries OpenAI. Retry with the same UUID."""
    api = _api(request, caller)
    attempt = await to_thread(store.get_model_catalog_attempt, agent_version_id, request_id)
    if attempt is None:
        try:
            revisions = await _binding_revisions(api, _secret_ids(version))
        except (KitaruTransient, KitaruRejected):
            # The CLI can still report an unavailable result for an authorized version.
            revisions = None
        attempt = await to_thread(
            store.begin_model_catalog_attempt, agent_version_id, request_id, caller.id,
            run_spec_hash(version), revisions, datetime.now(timezone.utc),
        )
    if attempt["owner_account_id"] != caller.id or attempt["run_spec_fingerprint"] != run_spec_hash(version):
        raise HTTPException(409, "Reserve a new discovery attempt for the current agent version.")
    cutoff = datetime.now(timezone.utc) - CATALOG_ATTEMPT_RETENTION
    if attempt["result_hash"] is None and attempt["started_at"] <= cutoff:
        raise HTTPException(409, "This discovery attempt expired. Reserve a new request UUID.")
    return attempt | {
        "attempt_number": attempt["number"],
        "can_publish_models": bool(attempt["binding_revisions"]),
    }


async def _verify_publication(api: KitaruApi, version: dict, attempt: dict, result: dict) -> None:
    reserved_fingerprint = attempt["run_spec_fingerprint"]
    if reserved_fingerprint != run_spec_hash(version):
        raise HTTPException(409, "The run spec changed. Start discovery again.")
    if result["status"] == "unavailable":
        return
    if not attempt["binding_revisions"]:
        raise HTTPException(
            409, "This attempt can only report unavailable discovery. Start discovery again to publish models.",
        )
    # The version may have changed and then been restored while the CLI checked a different binding.
    if result["run_spec_fingerprint"] != reserved_fingerprint:
        raise HTTPException(409, "Discovery used a different run spec. Start discovery again.")
    ids = _secret_ids(version)
    binding_id = result["binding_id"]
    if binding_id not in ids:
        raise HTTPException(403, "The reported binding is not attached to this agent version.")
    try:
        revisions = await _binding_revisions(api, ids)
    except KitaruNotFound:
        raise HTTPException(409, "An attached replay secret is missing. Start discovery again.") from None
    except KitaruForbidden:
        raise HTTPException(403, "Kitaru denied access to an attached replay secret.") from None
    except (KitaruTransient, KitaruRejected):
        raise HTTPException(503, "Kitaru could not verify the replay binding.") from None
    if attempt["binding_revisions"] != revisions or revisions[binding_id] != result["credential_revision"]:
        raise HTTPException(409, "The replay binding changed or could not be verified. Start discovery again.")


@router.put(ATTEMPT_PATH + "/result", status_code=204, responses=errors(409), openapi_extra=BEARER_ONLY)
async def publish_model_catalog_result(
    agent_version_id: UUID, request_id: UUID, body: Publication, request: Request, caller: SignedIn, store: LoopStore,
    version: OwnedVersion,
) -> Response:
    """Publish one result for a reserved attempt. An exact retry accepts the saved result."""
    api = _api(request, caller)
    attempt = await to_thread(store.get_model_catalog_attempt, agent_version_id, request_id)
    if attempt is None or attempt["owner_account_id"] != caller.id or attempt["number"] != body.attempt_number:
        raise HTTPException(404, "Discovery attempt was not found for this agent version.")
    result = body.model_dump(mode="json", exclude={"attempt_number"})
    if isinstance(body, DiscoveryResult):
        result["credential_revision"] = _utc_revision(body.credential_revision)
        if body.credential_revision is not None and result["credential_revision"] is None:
            raise HTTPException(422, "The credential revision must be a valid timestamp.")
    result_hash = sha256(canonical(result)).hexdigest()
    if attempt["result_hash"] is None:
        await _verify_publication(api, version, attempt, result)
    outcome = await to_thread(
        store.publish_model_catalog, agent_version_id, request_id, body.attempt_number,
        result, result_hash, datetime.now(timezone.utc),
    )
    if outcome == "missing":
        raise HTTPException(404, "Discovery attempt was not found for this agent version.")
    if outcome == "conflict":
        raise HTTPException(409, "This attempt already has a different result.")
    if outcome == "superseded":
        raise HTTPException(409, "A newer discovery result is already saved.")
    return Response(status_code=204)


def _unusable(catalog: ModelCatalog, status: Literal["empty", "missing", "stale", "unavailable"],
              reason: CatalogReason) -> ModelCatalog:
    return catalog.model_copy(update={"status": status, "reason": reason, "message": REASONS[reason]})


@router.get(CATALOG_PATH)
async def read_model_catalog(
    agent_version_id: UUID, request: Request, caller: SignedIn, store: LoopStore,
) -> ModelCatalog:
    """Read the current catalog using the caller's access to the selected Kitaru version."""
    api = _api(request, caller)
    version = await _version(api, agent_version_id)
    saved = await to_thread(store.get_model_catalog, agent_version_id)
    catalog = ModelCatalog(agent_version_id=agent_version_id, status="missing")
    if saved is None:
        return _unusable(catalog, "missing", "not_checked")
    result = saved["result"]
    catalog.provider = result["provider"]
    catalog.checked_at = saved["started_at"].astimezone(timezone.utc)
    if saved["run_spec_fingerprint"] != run_spec_hash(version):
        return _unusable(catalog, "stale", "run_spec_changed")
    if result["status"] == "unavailable":
        return _unusable(catalog, "unavailable", result["reason"])

    try:
        revisions = await _binding_revisions(api, _secret_ids(version))
    except KitaruNotFound:
        return _unusable(catalog, "stale", "binding_changed")
    except (KitaruTransient, KitaruRejected):
        return _unusable(catalog, "unavailable", "binding_verification_unavailable")
    if revisions != saved["binding_revisions"]:
        return _unusable(catalog, "stale", "binding_changed")
    if None in revisions.values():
        catalog.expires_at = catalog.checked_at + FALLBACK_TTL
        if datetime.now(timezone.utc) >= catalog.expires_at:
            return _unusable(catalog, "stale", "expired")
    if not result["models"]:
        return _unusable(catalog, "empty", "no_compatible_models")
    catalog.status = "ready"
    catalog.models = [CatalogModel.model_validate(model) for model in result["models"]]
    return catalog
