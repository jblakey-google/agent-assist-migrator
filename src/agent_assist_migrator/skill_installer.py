"""Installer for the bundled agent-agnostic ``agent-assist-migrator`` skill."""

from __future__ import annotations

from importlib import resources
from pathlib import Path
import shutil
from typing import Optional

SKILL_NAME = "agent-assist-migrator"


def _repo_skill_dir() -> Optional[Path]:
    """Returns the local checkout skill directory when running from source."""
    candidate = Path(__file__).resolve().parents[2] / "skills" / SKILL_NAME
    if (candidate / "SKILL.md").is_file():
        return candidate
    return None


def load_skill_markdown() -> str:
    """Loads the bundled ``SKILL.md`` content from wheel data or source tree."""
    try:
        packaged = (
            resources.files("agent_assist_migrator").joinpath("skill_data") /
            "SKILL.md")
        if packaged.is_file():
            return packaged.read_text(encoding="utf-8")
    except (FileNotFoundError, ModuleNotFoundError, TypeError):
        pass

    repo_dir = _repo_skill_dir()
    if repo_dir is not None:
        return (repo_dir / "SKILL.md").read_text(encoding="utf-8")

    raise FileNotFoundError(
        "Bundled SKILL.md not found in package or repository.")


def resolve_target_roots(
    *,
    jetski: bool = False,
    claude: bool = False,
    codex: bool = False,
    targets: Optional[list[str]] = None,
    install_all: bool = False,
    home: Optional[Path] = None,
) -> list[Path]:
    """Resolves destination skill root directories from CLI flags."""
    home_dir = home or Path.home()
    roots: list[Path] = []
    if jetski:
        roots.append(home_dir / ".gemini" / "config" / "skills")
    if claude:
        roots.append(home_dir / ".claude" / "skills")
    if codex:
        roots.append(home_dir / ".codex" / "skills")
    for custom in targets or []:
        roots.append(Path(custom).expanduser())

    if install_all or not roots:
        for base in (
                home_dir / ".gemini" / "config",
                home_dir / ".claude",
                home_dir / ".codex",
        ):
            if base.is_dir():
                roots.append(base / "skills")
        if not roots:
            roots.extend([
                home_dir / ".gemini" / "config" / "skills",
                home_dir / ".claude" / "skills",
            ])

    # Deduplicate preserving order.
    deduped: list[Path] = []
    seen: set[Path] = set()
    for root in roots:
        if root not in seen:
            seen.add(root)
            deduped.append(root)
    return deduped


def install_skill(
    target_roots: list[Path],
    *,
    symlink: bool = False,
    uninstall: bool = False,
) -> list[dict[str, str]]:
    """Installs or uninstalls the ``agent-assist-migrator`` skill."""
    results: list[dict[str, str]] = []
    repo_dir = _repo_skill_dir() if symlink else None
    if symlink and not uninstall and repo_dir is None:
        raise ValueError(
            "--symlink requires running from a local source checkout; "
            "omit --symlink to copy the bundled SKILL.md.")

    skill_md_content = "" if (uninstall or symlink) else load_skill_markdown()

    for root in target_roots:
        dest = root / SKILL_NAME
        if uninstall:
            if dest.is_symlink():
                dest.unlink()
                results.append({"action": "removed", "path": str(dest)})
            elif dest.exists():
                shutil.rmtree(dest)
                results.append({"action": "removed", "path": str(dest)})
            else:
                results.append({"action": "not_installed", "path": str(dest)})
            continue

        root.mkdir(parents=True, exist_ok=True)
        if dest.is_symlink():
            dest.unlink()
        elif dest.exists():
            shutil.rmtree(dest)

        if symlink and repo_dir is not None:
            dest.symlink_to(repo_dir)
            results.append({
                "action": "symlinked",
                "path": str(dest),
                "source": str(repo_dir),
            })
        else:
            dest.mkdir(parents=True, exist_ok=True)
            (dest / "SKILL.md").write_text(skill_md_content, encoding="utf-8")
            results.append({"action": "installed", "path": str(dest)})

    return results
