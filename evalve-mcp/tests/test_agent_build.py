"""Agent builds share the MCP server's process with other requests."""

import argparse
import asyncio
import io
import json
import queue
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from evalve import EvalveError, build, publish
from evalve.cli import parser as cli_parser
from mcp.server.fastmcp.exceptions import ToolError

from evalve_mcp.agent_build import run_build
from helpers import FakeBackend, session, text


class AgentBuildToolTest(unittest.IsolatedAsyncioTestCase):
    async def test_tool_schema_and_arguments_match_the_cli(self):
        observed = []
        required = {"agent": "studybot", "command": "python agent.py --verbose"}
        options = {
            "working_dir": "/app/work",
            "dockerfile": "docker/Agent.Dockerfile",
            "env_file": ".env.build",
            "no_push": True,
            "keep_image": True,
            "timeout_seconds": 90,
            "tool": ["search", "calculator"],
            "secret": ["SEARCH_KEY", "API_KEY"],
            "env": ["SETTING=-example", "EMPTY="],
        }
        discovery = {"secret": ["API_KEY"], "discover_openai_models": "API_KEY"}
        cli = ["build", "--agent", "studybot", "--command", "python agent.py --verbose"]

        def fake_build(args, *, run):
            observed.append(args)
            run(["fake-engine"], capture_output=False)

        async def run_inline(function, *args):
            return function(*args)

        with (
            patch.object(build, "build", fake_build),
            patch.object(build, "run_program") as runner,
            patch("evalve_mcp.agent_build.asyncio.to_thread", run_inline),
        ):
            async with session(FakeBackend()) as client:
                tools = {tool.name: tool for tool in (await client.list_tools()).tools}
                schema = tools["evalve_agent_build"].inputSchema
                self.assertEqual(set(schema["properties"]), set(required | options | discovery))
                self.assertEqual(set(schema["required"]), set(required))
                for inputs in (required, required | options, required | discovery):
                    result = await client.call_tool("evalve_agent_build", inputs)
                    self.assertFalse(result.isError, text(result))
                invalid = await client.call_tool("evalve_agent_build", required | {"timeout_seconds": 0})
                self.assertTrue(invalid.isError)
                self.assertIn("must be a positive integer", text(invalid))
        self.assertEqual(runner.call_count, 3)
        self.assertEqual(observed, [
            cli_parser().parse_args(cli),
            cli_parser().parse_args(cli + [
                "--working-dir", "/app/work", "--dockerfile", "docker/Agent.Dockerfile",
                "--env-file", ".env.build", "--no-push", "--keep-image", "--timeout-seconds", "90",
                "--tool", "search", "--tool", "calculator", "--secret", "SEARCH_KEY",
                "--secret", "API_KEY", "--env", "SETTING=-example", "--env", "EMPTY=",
            ]),
            cli_parser().parse_args(cli + ["--secret", "API_KEY", "--discover-openai-models", "API_KEY"]),
        ])

    async def test_evalve_error_is_an_mcp_error_with_the_end_of_the_log(self):
        def fail(args, *, run):
            run([sys.executable, "-c", "print('container engine output')"], capture_output=False)
            raise EvalveError("Image build failed.")

        async def run_inline(function, *args):
            return function(*args)

        with (
            patch.object(build, "build", fail),
            patch("evalve_mcp.agent_build.asyncio.to_thread", run_inline),
        ):
            async with session(FakeBackend()) as client:
                result = await client.call_tool("evalve_agent_build", {
                    "agent": "studybot", "command": "python agent.py",
                })
        self.assertTrue(result.isError)
        self.assertIn("Image build failed.\n\nBuild log (end):\ncontainer engine output", text(result))


class AgentBuildResultTest(unittest.TestCase):
    def test_model_discovery_warning_appears_with_the_registered_version(self):
        def register_then_warn(args, *, run):
            publish.print("Agent version: registered-id (number 2)")
            build.print(
                "Model discovery: Could not reserve model discovery with the Evalve backend. HTTP 503.",
                file=sys.stderr,
            )

        with (
            patch.object(build, "build", register_then_warn),
            patch.object(sys, "stderr", io.StringIO()) as stderr,
        ):
            report = run_build(argparse.Namespace(), "https://kitaru.example.test")

        self.assertEqual(report, (
            "Agent version: registered-id (number 2)\n"
            "Model discovery: Could not reserve model discovery with the Evalve backend. HTTP 503."
        ))
        self.assertEqual(stderr.getvalue(), "")

    def test_the_build_preserves_the_cli_url_before_falling_back_to_the_server(self):
        def report_settings(args, *, run):
            build.print(build.read_settings(args.env_file)["KITARU_API_URL"])

        with tempfile.TemporaryDirectory() as directory, patch.object(build, "build", report_settings):
            env_file = Path(directory) / ".env"
            env_file.write_text("KITARU_API_URL=https://file.example.test\nKITARU_API_KEY=test-key\n")
            for env, path, expected in (
                ({"KITARU_API_URL": "https://kitaru.example.test"}, env_file, "https://kitaru.example.test"),
                ({}, env_file, "https://file.example.test"),
                ({}, None, "https://evalve.example.test"),
                ({"KITARU_API_URL": " "}, None, "https://evalve.example.test"),
            ):
                with self.subTest(env=env, env_file=path), patch.dict("os.environ", env, clear=True):
                    self.assertEqual(
                        run_build(argparse.Namespace(env_file=path), "https://evalve.example.test/evalve"),
                        expected,
                    )

    def test_build_error_includes_only_the_end_of_the_child_log(self):
        def fail(args, *, run):
            run([
                sys.executable, "-c",
                "import sys; print('old log line'); print('x' * 9000); "
                "print('last child stdout', flush=True); print('last child stderr', file=sys.stderr)",
            ], capture_output=False, check=True, timeout=3)
            raise EvalveError("Image build failed.")

        with patch.object(build, "build", fail), self.assertRaises(ToolError) as raised:
            run_build(argparse.Namespace(), "https://evalve.example.test/evalve")

        message = str(raised.exception)
        self.assertTrue(message.startswith("Image build failed.\n\nBuild log (end):\n"))
        self.assertNotIn("old log line", message)
        self.assertTrue(message.endswith("last child stdout\nlast child stderr"))
        self.assertLessEqual(len(message.split("Build log (end):\n", 1)[1]), 8192)

    def test_cleanup_error_preserves_the_registered_version(self):
        def fail_after_registration(args, *, run):
            publish.print("Agent version: registered-id (number 2)")
            raise EvalveError("Image cleanup failed.")

        with patch.object(build, "build", fail_after_registration), self.assertRaises(ToolError) as raised:
            run_build(argparse.Namespace(), "https://evalve.example.test/evalve")

        self.assertEqual(str(raised.exception), "Agent version: registered-id (number 2)\n\nImage cleanup failed.")

    def test_a_missing_new_secret_uses_the_cli_error_without_prompting(self):
        secret = "SC679_MISSING_TEST_SECRET"

        def prepare(args, *, run):
            publish.prepare(args, "https://kitaru.example.test", "test-key")

        with (
            patch.dict("os.environ", {}, clear=True),
            patch.object(build, "build", prepare),
            patch.object(publish.Api, "find", side_effect=["agent-id", None]),
            patch.object(publish.sys, "stdin") as terminal,
            patch.object(publish.getpass, "getpass") as prompt,
            self.assertRaises(ToolError) as raised,
        ):
            terminal.isatty.return_value = True
            run_build(argparse.Namespace(agent="studybot", secret=[secret]), "https://kitaru.example.test")

        prompt.assert_not_called()
        self.assertEqual(str(raised.exception), (
            "Kitaru has no secret SC679_MISSING_TEST_SECRET, and the command has no value for it. "
            "Set the environment variable SC679_MISSING_TEST_SECRET, or run the command in a terminal and type the value."
        ))


class AgentBuildTransportTest(unittest.TestCase):
    def test_stdio_stays_clean_and_a_second_build_waits_while_other_calls_complete(self):
        with tempfile.TemporaryFile(mode="w+t") as stderr:
            with subprocess.Popen(
                [sys.executable, "-B", str(Path(__file__).resolve())],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr,
                text=True, encoding="utf-8",
            ) as process:
                lines = queue.Queue()

                def read_stdout():
                    for line in process.stdout:
                        lines.put(line)
                    lines.put("")

                threading.Thread(target=read_stdout, daemon=True).start()

                def send(method, request_id=None, params=None):
                    message = {"jsonrpc": "2.0", "method": method}
                    if request_id is not None:
                        message["id"] = request_id
                    if params is not None:
                        message["params"] = params
                    process.stdin.write(json.dumps(message) + "\n")
                    process.stdin.flush()

                def receive():
                    line = lines.get(timeout=10)
                    self.assertTrue(line, "The MCP server closed stdout before responding.")
                    message = json.loads(line)
                    self.assertNotIn("error", message)
                    return message

                def call(name, request_id, **arguments):
                    send("tools/call", request_id, {"name": name, "arguments": arguments})

                try:
                    send("initialize", 1, {
                        "protocolVersion": "2025-06-18",
                        "capabilities": {},
                        "clientInfo": {"name": "test", "version": "1"},
                    })
                    self.assertEqual(receive()["id"], 1)
                    send("notifications/initialized")

                    call("evalve_agent_build", 2, agent="first", command="python agent.py")
                    call("ping_during_build", 3)
                    reply = receive()
                    self.assertEqual(reply["id"], 3)
                    self.assertEqual(reply["result"]["content"][0]["text"], "pong")

                    call("evalve_agent_build", 4, agent="second", command="python agent.py")
                    call("release_build", 5)
                    replies = {}
                    for _ in range(3):
                        reply = receive()
                        self.assertFalse(reply["result"].get("isError"), reply)
                        replies[reply["id"]] = reply["result"]["content"][0]["text"]
                    self.assertEqual(replies, {
                        2: "Build progress\nAgent version: first-id (number 2)",
                        4: "Build progress\nAgent version: second-id (number 2)",
                        5: "second build was waiting",
                    })
                    process.stdin.close()
                    self.assertEqual(process.wait(timeout=5), 0)
                    self.assertEqual(lines.get(timeout=5), "")
                    stderr.seek(0)
                    self.assertNotIn("child stderr", stderr.read())
                finally:
                    if process.poll() is None:
                        process.kill()


async def serve_fake_build():
    from mcp.server.fastmcp import FastMCP

    from evalve_mcp.agent_build import register_agent_build

    ready = threading.Event()
    released = threading.Event()
    second_started = threading.Event()
    server = FastMCP("build-test")
    register_agent_build(server, "https://evalve.example.test/evalve")

    @server.tool(structured_output=False)
    async def ping_during_build() -> str:
        if not await asyncio.to_thread(ready.wait, 4):
            raise AssertionError("The fake build did not reach the runner.")
        return "pong"

    @server.tool(structured_output=False)
    async def release_build() -> str:
        # Give the queued request time to dispatch before releasing the first build.
        await asyncio.sleep(0.1)
        early = second_started.is_set()
        released.set()
        return "second build started early" if early else "second build was waiting"

    def fake_build(args, *, run):
        build.print("Build progress", flush=True)
        if args.agent == "first":
            run([
                sys.executable, "-c",
                "import sys; assert sys.stdin.read() == ''; print('child stdout'); "
                "print('child stderr', file=sys.stderr)",
            ], capture_output=False, check=True, timeout=3)
            piped = run(
                [sys.executable, "-c", "import sys; print(sys.stdin.read())"],
                input="explicit input", check=True,
            )
            if piped.stdout.strip() != "explicit input":
                raise AssertionError("The build runner dropped explicit input.")
            ready.set()
            if not released.wait(5):
                raise TimeoutError("The build did not receive a concurrent MCP request.")
        else:
            second_started.set()
        publish.print(f"Agent version: {args.agent}-id (number 2)")

    with patch.object(build, "build", fake_build):
        await server.run_stdio_async()


if __name__ == "__main__":
    loop = asyncio.new_event_loop()

    def tick():
        # Keep the fixture responsive where the sandbox filters thread wakeups.
        loop.call_later(0.02, tick)

    tick()
    try:
        loop.run_until_complete(serve_fake_build())
        loop.run_until_complete(loop.shutdown_default_executor())
    finally:
        loop.close()
