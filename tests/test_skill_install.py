"""Tests for the installable agent-agnostic SKILL.md and installer script."""

from __future__ import annotations

from pathlib import Path
import subprocess

REPO_ROOT = Path(__file__).resolve().parent.parent
SKILL_MD = REPO_ROOT / "skills" / "agent-assist-migrator" / "SKILL.md"
INSTALL_SH = REPO_ROOT / "scripts" / "install-skill.sh"


def test_skill_markdown_has_valid_frontmatter() -> None:
    text = SKILL_MD.read_text(encoding="utf-8")
    assert text.startswith("---\n")
    parts = text.split("---\n", 2)
    assert len(parts) == 3
    frontmatter, body = parts[1], parts[2]
    assert "name: agent-assist-migrator" in frontmatter
    assert "description:" in frontmatter
    assert "Use when" in frontmatter
    assert "Don't use" in frontmatter
    assert "convert-bpmn" in body
    assert "migrate-ai-coach" in body
    assert "AA_MIGRATE_READONLY" in body


def test_install_skill_script_copy_symlink_and_uninstall(
    tmp_path: Path,) -> None:
    target_dir = tmp_path / "agent_skills"

    # Copy install
    res = subprocess.run(
        ["bash", str(INSTALL_SH), "--target",
         str(target_dir), "--copy"],
        capture_output=True,
        text=True,
        check=True,
    )
    installed = target_dir / "agent-assist-migrator"
    assert installed.is_dir() and not installed.is_symlink()
    assert (installed / "SKILL.md").is_file()
    assert "Installed" in res.stdout

    # Symlink install replaces copy cleanly
    res_sym = subprocess.run(
        ["bash",
         str(INSTALL_SH), "--target",
         str(target_dir), "--symlink"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert installed.is_symlink()
    assert (installed / "SKILL.md").is_file()
    assert "Symlinked" in res_sym.stdout

    # Uninstall removes it cleanly
    res_rm = subprocess.run(
        ["bash",
         str(INSTALL_SH), "--target",
         str(target_dir), "--uninstall"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert not installed.exists() and not installed.is_symlink()
    assert "Removed" in res_rm.stdout
