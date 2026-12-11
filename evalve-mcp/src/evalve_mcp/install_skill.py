"""Install the bundled investigation skill for a local coding agent."""

import argparse
import os
from collections.abc import Iterator
from importlib.resources import files
from pathlib import Path
from tempfile import NamedTemporaryFile

SKILL = "evalve-investigation"
DIRECTORIES = {
    "codex": ".agents",
    "cursor": ".agents",
    "gemini": ".agents",
    "claude": ".claude",
    "copilot": ".github",
}


def _replace(target: Path, content: bytes) -> None:
    """Complete the file in a temporary sibling before replacing its current copy."""
    target.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=target.parent, delete=False) as staged:
        temporary = Path(staged.name)
        try:
            staged.write(content)
            staged.close()
            # The staged file is owner-only; give it the mode a new file in this project would get.
            mask = os.umask(0)
            os.umask(mask)
            temporary.chmod(0o666 & ~mask)
            temporary.replace(target)
        finally:
            temporary.unlink(missing_ok=True)


def install(project: Path, client: str) -> Path:
    """Install the skill and its references while preserving unrelated files."""
    resource = files("evalve_mcp").joinpath("skills", SKILL)
    if not resource.joinpath("SKILL.md").is_file():
        # Editable installs use the source that the wheel bundles as resources.
        resource = Path(__file__).resolve().parents[2] / "skills" / SKILL
    content = {Path("SKILL.md"): resource.joinpath("SKILL.md").read_bytes()}
    for name in ("LICENSE", "NOTICE"):
        if resource.joinpath(name).is_file():
            content[Path(name)] = resource.joinpath(name).read_bytes()
    references = resource.joinpath("references")
    if references.is_dir():
        for reference in references.iterdir():
            if reference.is_file() and reference.name.endswith(".md"):
                content[Path("references", reference.name)] = reference.read_bytes()

    project = project.resolve()
    folder = project / DIRECTORIES[client] / "skills" / SKILL
    for relative in content:
        target = folder / relative
        if not target.parent.resolve().is_relative_to(project) or target.is_symlink():
            raise OSError(f"The skill destination {target} redirects outside the project or is a symlink.")
    # Install supporting resources before publishing the instructions that link to them.
    for relative, data in content.items():
        if relative != Path("SKILL.md"):
            _replace(folder / relative, data)
    target = folder / "SKILL.md"
    _replace(target, content[Path("SKILL.md")])
    # Remove references that an earlier version installed and this bundle no longer has.
    installed = folder / "references"
    if installed.is_dir() and not installed.is_symlink():
        for stale in installed.glob("*.md"):
            if stale.is_file() and not stale.is_symlink() and Path("references", stale.name) not in content:
                stale.unlink()
    return target


def distinct_clients() -> list[str]:
    """One client for each distinct project skill directory."""
    return list({directory: name for name, directory in DIRECTORIES.items()}.values())


def install_for_clients(project: Path, client: str | None = None) -> Iterator[Path]:
    """Install once per distinct project skill directory."""
    clients = (client,) if client else distinct_clients()
    for selected in clients:
        yield install(project, selected)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Install or update the Evalve investigation skill in this project.")
    parser.add_argument(
        "--client", choices=DIRECTORIES, help="Install for one client. Omit to install to all supported locations.",
    )
    options = parser.parse_args(argv)
    try:
        for target in install_for_clients(Path.cwd(), options.client):
            print(f"Installed {SKILL} at {target}.")
    except OSError as error:
        parser.exit(1, f"evalve-install-skill: {error}\n")
    print("Reload your coding agent if needed.")
