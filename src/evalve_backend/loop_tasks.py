"""The rules for the channel between a Loop task and the backend. No I/O.

The Supervisor in a Loop task polls the backend for its Assignments, and it shows the secret of the
Loop task. The backend holds only the SHA-256 of the secret.

The agent image of an agent version names the image of the Loop task and the contract version of its
Supervisor. The preflight and the start of a Loop task read it with `agent_image`.
"""

import re
from dataclasses import dataclass
from hashlib import sha256

from evalve_backend.auth import MAX_HEADER_LENGTH

SCHEME = "EvalveLoopTask"
# The contract versions of the Supervisor that this backend supports.
MIN_CONTRACT_VERSION = 1
MAX_CONTRACT_VERSION = 1
# The variables of the run spec in which `evalve build` writes its agent image (contract version 1).
DIGEST_VARIABLE = "EVALVE_AGENT_IMAGE_DIGEST"
CONTRACT_VERSION_VARIABLE = "EVALVE_SUPERVISOR_CONTRACT_VERSION"


@dataclass(frozen=True)
class AgentImage:
    """The agent image of an agent version. A value that is missing or malformed is None."""
    digest: str | None
    contract_version: int | None


def agent_image(agent_version: dict) -> AgentImage:
    """The agent image that `evalve build` wrote in the `env` of the run spec of the agent version."""
    run_spec = agent_version.get("run_spec")
    env = run_spec.get("env") if isinstance(run_spec, dict) else None
    env = env if isinstance(env, dict) else {}
    digest = env.get(DIGEST_VARIABLE)
    version = env.get(CONTRACT_VERSION_VARIABLE)
    # Each Kitaru account can write the values. A contract version of more than 9 digits is not one
    # that a Supervisor uses, and Python refuses to read a number of more than 4300 digits.
    return AgentImage(
        digest if isinstance(digest, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", digest) else None,
        int(version) if isinstance(version, str) and re.fullmatch(r"-?[0-9]{1,9}", version) else None,
    )


def hash_secret(secret: str) -> str:
    """What the backend stores and compares in place of the secret."""
    return sha256(secret.encode()).hexdigest()


def read_secret(authorization: str | None) -> str | None:
    """The secret in an `Authorization: EvalveLoopTask <secret>` header, or None for each other header."""
    if not authorization or len(authorization) > MAX_HEADER_LENGTH:
        return None
    if not authorization.isascii() or not authorization.isprintable():
        return None
    scheme, _, secret = authorization.partition(" ")
    secret = secret.strip()
    return secret if scheme.lower() == SCHEME.lower() and secret else None


def refused_version_reason(contract_version: int) -> str | None:
    """Why the backend refuses a contract version, or None when it supports the version."""
    if MIN_CONTRACT_VERSION <= contract_version <= MAX_CONTRACT_VERSION:
        return None
    return (f"The Supervisor of the agent image uses contract version {contract_version}. "
            f"The backend supports versions {MIN_CONTRACT_VERSION} to {MAX_CONTRACT_VERSION}.")
