"""Configure Evalve MCP and install its bundled project skill."""

import json
from pathlib import Path

from evalve_mcp.install_skill import install_for_clients


class SetupError(Exception):
    """A setup failure the Teammate can correct and retry."""


def setup_project(server_url: str) -> tuple[Path, list[Path]]:
    """Install the skill and update the Evalve entry while preserving other configuration."""
    project = Path.cwd()
    path = project / ".mcp.json"
    config: dict = {}
    if path.exists():
        try:
            config = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            raise SetupError(f"{path} is not valid JSON. Correct the file, then run the command again.") from None
        if not isinstance(config, dict) or not isinstance(config.get("mcpServers", {}), dict):
            raise SetupError(f"{path} is not an MCP config: it must be a JSON object with an `mcpServers` object.")
    config.setdefault("mcpServers", {})["evalve"] = {
        "command": "uv", "args": ["run", "evalve-mcp", "--server", server_url],
    }
    try:
        skills = list(install_for_clients(project))
        path.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
    except OSError as error:
        raise SetupError(f"Could not complete project setup in {project}. {error}") from None
    return path, skills
