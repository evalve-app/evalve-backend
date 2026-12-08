"""Run the deploy CLI's agent build through MCP."""

import argparse
import asyncio
import io
import os
import subprocess
import sys
import tempfile
from inspect import Parameter, Signature
from types import SimpleNamespace
from typing import Annotated
from unittest.mock import patch

from evalve import EvalveError, build, publish
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from pydantic import Field, StrictBool, StrictInt

BUILD_LOG_TAIL_BYTES = 8192


class BuildParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise ToolError(message)


def run_build(args: argparse.Namespace, server_url: str) -> str:
    report = io.StringIO()
    read_settings = build.read_settings

    def settings(env_file):
        values = read_settings(env_file)
        if not values.get("KITARU_API_URL", "").strip():
            values["KITARU_API_URL"] = server_url.rstrip("/").removesuffix("/evalve")
        return values

    with tempfile.TemporaryFile() as log:
        def run(argv, *, capture_output=True, **kwargs):
            if not capture_output:
                kwargs.update(stdout=log, stderr=subprocess.STDOUT)
            # Git and registry login pass explicit input through a private pipe.
            if kwargs.get("input") is None:
                kwargs["stdin"] = subprocess.DEVNULL
            return build.run_program(argv, capture_output=capture_output, **kwargs)

        # Capture CLI messages without redirecting the MCP transport's streams.
        def capture(*values, file=None, **kwargs):
            if file is None or file is sys.stdout or file is sys.stderr:
                file = report
            print(*values, file=file, **kwargs)

        try:
            with (
                patch.object(build, "print", capture, create=True),
                patch.object(publish, "print", capture, create=True),
                patch.object(build, "read_settings", settings),
                # Use the CLI's missing-secret error even if the server has a terminal.
                patch.object(publish, "sys", SimpleNamespace(stdin=None)),
            ):
                build.build(args, run=run)
        except EvalveError as error:
            end = log.seek(0, os.SEEK_END)
            log.seek(max(0, end - BUILD_LOG_TAIL_BYTES))
            tail = log.read().decode("utf-8", errors="replace").strip()
            message = str(error)
            captured_report = report.getvalue().strip()
            if captured_report:
                message = f"{captured_report}\n\n{message}"
            if tail:
                message = f"{message}\n\nBuild log (end):\n{tail}"
            raise ToolError(message) from error
    return report.getvalue().strip()


def register_agent_build(server: FastMCP, server_url: str) -> None:
    parser = BuildParser(prog="evalve")
    commands = parser.add_subparsers(dest="command", required=True)
    build.add_parser(commands)
    lock = asyncio.Lock()
    active_builds: set[asyncio.Task[str]] = set()

    options = {}
    parameters = []
    # Argparse exposes the declared options through the subparser's actions.
    for action in commands.choices["build"]._actions:
        flag = next((flag for flag in action.option_strings if flag.startswith("--")), None)
        if flag is None or flag == "--help":
            continue
        name = flag[2:].replace("-", "_")
        options[name] = (flag, action)
        if isinstance(action, argparse._StoreTrueAction):
            value_type = StrictBool
        elif isinstance(action, argparse._AppendAction):
            value_type = list[str]
        elif action.type is build.positive_integer:
            value_type = StrictInt
        else:
            value_type = str
        if action.default is None and not action.required:
            value_type = value_type | None
        parameters.append(
            Parameter(
                name,
                Parameter.KEYWORD_ONLY,
                default=Parameter.empty if action.required else action.default,
                annotation=Annotated[value_type, Field(description=action.help)],
            )
        )

    async def evalve_agent_build(**inputs) -> str:
        argv = ["build"]
        for name, value in inputs.items():
            flag, action = options[name]
            if isinstance(action, argparse._StoreTrueAction):
                if value:
                    argv.append(flag)
            elif value is not None:
                values = value if isinstance(action, argparse._AppendAction) else [value]
                argv.extend(f"{flag}={item}" for item in values)
        args = parser.parse_args(argv)
        await lock.acquire()

        async def build_and_release() -> str:
            try:
                return await asyncio.to_thread(run_build, args, server_url)
            finally:
                lock.release()

        def finished(task: asyncio.Task[str]) -> None:
            active_builds.discard(task)
            if not task.cancelled():
                task.exception()

        task = asyncio.create_task(build_and_release())
        active_builds.add(task)
        task.add_done_callback(finished)
        # A cancelled request must leave the lock with the running build.
        return await asyncio.shield(task)

    evalve_agent_build.__signature__ = Signature(parameters, return_annotation=str)
    server.add_tool(
        evalve_agent_build,
        description=(
            "Build, check, push and register an agent image. Requires Docker or Podman and a clean "
            "committed tree. Start the MCP server in the agent repository. The call lasts as long "
            "as the build. Provide values for new secrets in the server environment."
        ),
        structured_output=False,
    )
