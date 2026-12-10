"""Hand-written HTTP calls to the Evalve backend: the key, the time limits, the repeats and the messages."""

import asyncio
import json
from collections.abc import Awaitable, Callable
from urllib.parse import quote, urlsplit
from uuid import uuid4

import httpx

from evalve_mcp.draft_pr import draft_pr_instruction, wants_draft_pr
from evalve_mcp.loop_text import status_lines

# The backend runs the preflight and starts a run before it answers a start or a proposal.
# The 60 seconds is an estimate with no measurement.
SLOW_SECONDS = 60
FAST_SECONDS = 15
REPEAT_DELAYS = (2, 5)
INSTALL = 'uv add "evalve-mcp @ git+https://github.com/evalve-app/evalve-backend@v{version}#subdirectory=evalve-mcp"'

NO_KEY = (
    "KITARU_API_KEY is not set. Set KITARU_API_KEY to your Kitaru API key in the environment "
    "of the coding agent. Then start the coding agent again."
)
BAD_KEY = "The backend refused the key (401). Make sure that KITARU_API_KEY is a valid Kitaru API key for this server."
NOT_LOST = "The Loop is not lost. Call evalve_loop_status again in a minute."
NAME_IN_USE = "Call evalve_loop_list to find the Loop that has this name."
# Preflight refuses a start with a message that has one of these phrases (`preflight.py` of the backend). The
# message alone tells the coding agent to send an estimate or to build the agent version, and each of those
# changes a setup that a Teammate approved. The text after the phrase says what to do on each path.
START_RECOVERY = {
    "No cost is recorded for this cohort on this agent version.": (
        "On the Handoff path: do not send `control_estimate_usd`, and start nothing. Tell the Teammate to select or "
        "prepare a cohort version whose sessions were recorded on the approved agent version and have a usable "
        "cost, then to approve the setup again in New Loop and paste the new handoff prompt. On the direct path: "
        "the Teammate can give `control_estimate_usd`."
    ),
    "records no commit, so the Loop cannot get a draft PR.": (
        "On the Handoff path: do not call `evalve_agent_build`, and do not start with a different agent version. "
        "Tell the Teammate the two ways to a later start. One: approve the setup again in New Loop with **Create a "
        "draft PR** not checked; if the Loop passes, the Teammate applies the winning change. Two: build the agent "
        "version again, select the new agent version in New Loop, approve the setup, and paste the new handoff "
        "prompt."
    ),
}


class BackendError(Exception):
    """A message for the coding agent, with the status of the backend answer when there is one."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def checked_server_url(url: str) -> str:
    """Return the backend URL with no end slash. Raises ValueError if the URL is not safe to use."""
    problem = f"--server must be the URL of the Evalve backend, for example https://<host>/evalve. Got {url!r}."
    try:
        target = urlsplit(url)
        host = target.hostname
    except ValueError:
        raise ValueError(problem) from None
    if not host or target.scheme not in ("http", "https") or target.query or target.fragment or target.username:
        raise ValueError(problem)
    if target.scheme == "http" and host not in ("localhost", "127.0.0.1", "::1"):
        raise ValueError("--server must use HTTPS unless the host is localhost.")
    return url.rstrip("/")


class Backend:
    """Each method calls one backend route and returns the text that the tool gives to the coding agent."""

    def __init__(
        self, server_url: str, key: str | None, *, version: str,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ):
        self.server_url = checked_server_url(server_url)
        self.version = version
        self.warning: str | None = None
        self._key = key or None
        self._sleep = sleep
        self._client = httpx.AsyncClient(transport=transport)
        self._account_id: str | None = None

    async def close(self) -> None:
        await self._client.aclose()

    async def read_backend_version(self) -> None:
        """Compare the backend version with this package. A health call with no usable answer gives no warning."""
        try:
            # The server waits for this call before it gives the tools. The outer limit applies to the full call.
            async with asyncio.timeout(FAST_SECONDS):
                response = await self._client.get(f"{self.server_url}/health", timeout=FAST_SECONDS)
            theirs = response.json()["version"]
        except (httpx.HTTPError, TimeoutError, ValueError, KeyError, TypeError):
            return
        if isinstance(theirs, str) and theirs.split(".")[:2] != self.version.split(".")[:2]:
            self.warning = (
                f"Warning: evalve-mcp {self.version} does not agree with the backend {theirs}. "
                f"Install the correct version: {INSTALL.format(version=theirs)}"
            )

    async def baseline_preview(self, cohort_version_id: str, agent_version: str | None) -> str:
        params = {"cohort_version_id": cohort_version_id}
        if agent_version is not None:
            params["agent_version"] = agent_version
        return await self._call("GET", "/v1/loops/baseline-preview", params=params, timeout=SLOW_SECONDS,
                                retry_hint="Retry evalve_loop_baseline_preview before starting the Loop.")

    async def start_loop(self, setup: dict) -> str:
        # One key for each tool call. The repeats of this call send the same key, so they make one Loop.
        headers = {"Idempotency-Key": str(uuid4())}
        return await self._call("POST", "/v1/loops", refusal_text=_with_recovery, body=setup, headers=headers,
                                timeout=SLOW_SECONDS, hints={409: NAME_IN_USE})

    async def loop_status(self, loop_id: str) -> list[str]:
        """Return the backend JSON as the first content block, so that a client can parse that block as JSON.

        The version warning, the Rigor, Target and spend lines and the draft PR instruction are text, so each one is a
        block of its own after the JSON.
        """
        try:
            text = (await self._send("GET", f"/v1/loops/{_segment(loop_id)}", params={"compact": "true"})).text
        except BackendError as error:
            return [self._with_warning(str(error))]
        status = _json_object(text)
        if status is None:
            return [self._with_warning(text)]
        lines = "\n".join(status_lines(status))
        blocks = [text, self.warning, lines, await self._draft_pr_instruction(status)]
        return [block for block in blocks if block]

    async def _draft_pr_instruction(self, status: dict) -> str | None:
        """The instruction for the Loop owner, or None. A status that the MCP cannot read or check has none."""
        try:
            if not wants_draft_pr(status):
                return None
            # The last check, because it can need a call. The backend refuses the report of another account.
            if status["owner_account_id"] != await self._caller_account_id():
                return None
            return draft_pr_instruction(status)
        except (ValueError, KeyError, TypeError, BackendError):
            return None

    async def list_loops(self, status: str | None, cursor: str | None) -> str:
        # The list route returns the Loops of each account. The filter needs the caller's account ID.
        try:
            account_id = await self._caller_account_id()
        except BackendError as error:
            return self._with_warning(str(error))
        params = {"owner_account_id": account_id, "status": status, "cursor": cursor}
        params = {name: value for name, value in params.items() if value is not None}
        return await self._call("GET", "/v1/loops", params=params)

    async def _caller_account_id(self) -> str:
        if self._account_id is None:
            try:
                self._account_id = str((await self._send("GET", "/v1/me")).json()["id"])
            except (ValueError, KeyError, TypeError):
                raise BackendError(f"The backend at {self.server_url} gave no account ID. {NOT_LOST}") from None
        return self._account_id

    async def record_draft_pr(self, loop_id: str, report: dict) -> str:
        """Unlike the other calls, a refusal is an error that the tool raises, so it never looks like a stored report."""
        text = (await self._send("PUT", f"/v1/loops/{_segment(loop_id)}/draft-pr", body=report)).text
        return self._with_warning(text)

    async def propose_experiment(self, loop_id: str, proposal: dict) -> str:
        return await self._call("POST", f"/v1/loops/{_segment(loop_id)}/experiments", body=proposal, timeout=SLOW_SECONDS)

    async def cancel_loop(self, loop_id: str) -> str:
        return await self._call("POST", f"/v1/loops/{_segment(loop_id)}/cancel")

    async def experiment_prompt(self, loop_id: str, experiment: int) -> str:
        return await self._call("GET", f"/v1/loops/{_segment(loop_id)}/experiments/{experiment}/prompt")

    async def run_evidence(
        self, loop_id: str, experiment: int, run: int, offset: int, replays: str, page_size: int | None = None,
    ) -> str:
        params = {"offset": offset, "replays": replays}
        if page_size is not None:
            params["page_size"] = page_size
        return await self._call("GET", f"/v1/loops/{_segment(loop_id)}/experiments/{experiment}/runs/{run}",
                                params=params)

    async def replay_chunk(
        self, loop_id: str, experiment: int, run: int, replay_id: str, offset: int, revision: str | None,
    ) -> str:
        path = f"/v1/loops/{_segment(loop_id)}/experiments/{experiment}/runs/{run}/replays/{_segment(replay_id)}/chunk"
        params = {"offset": offset}
        if revision is not None:
            params["revision"] = revision
        return await self._call("GET", path, params=params)

    async def _call(
        self, method: str, path: str, *, refusal_text: Callable[[BackendError], str] = str, **options,
    ) -> str:
        try:
            text = (await self._send(method, path, **options)).text
        except BackendError as error:
            text = refusal_text(error)
        return self._with_warning(text)

    def _with_warning(self, text: str) -> str:
        return f"{self.warning}\n{text}" if self.warning else text

    async def _send(
        self, method: str, path: str, *, body: dict | None = None, params: dict | None = None,
        headers: dict | None = None, timeout: float | None = None, hints: dict[int, str] | None = None,
        retry_hint: str = NOT_LOST,
    ) -> httpx.Response:
        if self._key is None:
            raise BackendError(NO_KEY)
        headers = {**(headers or {}), "Authorization": f"Bearer {self._key}"}
        limit = FAST_SECONDS if timeout is None else timeout
        failure = ""
        for delay in (*REPEAT_DELAYS, None):
            try:
                # The httpx limit applies to each phase. The outer limit applies to the full call.
                async with asyncio.timeout(limit):
                    response = await self._client.request(
                        method, self.server_url + path, json=body, params=params, headers=headers, timeout=limit,
                    )
            except (httpx.TransportError, TimeoutError):
                failure = (
                    f"The backend at {self.server_url} did not answer. {retry_hint} If the server URL changed, "
                    "tell the Teammate to run: evalve-mcp setup --server <URL>"
                )
            else:
                if response.status_code != 503:
                    return _accepted(response, hints or {})
                failure = f"The backend cannot answer now (503). {retry_hint}"
            if delay is not None:
                await self._sleep(delay)
        raise BackendError(failure)


def _accepted(response: httpx.Response, hints: dict[int, str]) -> httpx.Response:
    """Return a successful answer. Each other answer becomes a message, with no repeat."""
    if response.is_success:
        return response
    if response.status_code == 401:
        raise BackendError(BAD_KEY)
    message = " ".join(filter(None, (_detail(response), hints.get(response.status_code))))
    raise BackendError(message, response.status_code)


def _with_recovery(refusal: BackendError) -> str:
    """The message of a refused start, with the recovery text when Preflight refused it for one of the two reasons."""
    message = str(refusal)
    # Preflight answers 422. A refusal with a different status is not one of the two, also when it has a phrase.
    if refusal.status == 422:
        for phrase, recovery in START_RECOVERY.items():
            if phrase in message:
                return f"{message}\n{recovery}"
    return message


def _json_object(text: str) -> dict | None:
    """Return None for a text that is not a JSON object, because only a Loop status gets the added lines."""
    try:
        value = json.loads(text)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _segment(value: str) -> str:
    return quote(value, safe="")


def _detail(response: httpx.Response) -> str:
    """The backend message, with no change when the backend gives one."""
    try:
        detail = response.json()["detail"]
    except (ValueError, KeyError, TypeError):
        detail = None
    if isinstance(detail, str) and detail:
        return detail
    return f"The backend answered {response.status_code}: {response.text}"
