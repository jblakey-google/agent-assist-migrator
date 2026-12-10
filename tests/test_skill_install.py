"""Tests for the bundled agent-agnostic SKILL.md and ``install-skill`` CLI."""

from __future__ import annotations

from pathlib import Path

from agent_assist_migrator.cli import main
from agent_assist_migrator.skill_installer import (
    load_skill_markdown,
    resolve_target_roots,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
SKILL_MD = REPO_ROOT / "skills" / "agent-assist-migrator" / "SKILL.md"


def test_skill_markdown_has_valid_frontmatter() -> None:
    text = load_skill_markdown()
    assert text == SKILL_MD.read_text(encoding="utf-8")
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


def test_cli_install_skill_copy_symlink_and_uninstall(tmp_path: Path) -> None:
    target_dir = tmp_path / "agent_skills"
    installed = target_dir / "agent-assist-migrator"

    # Copy install
    assert main(["install-skill", "--target", str(target_dir)]) == 0
    assert installed.is_dir() and not installed.is_symlink()
    assert (installed / "SKILL.md").is_file()

    # Symlink install replaces copy cleanly
    assert main(["install-skill", "--target",
                 str(target_dir), "--symlink"]) == 0
    assert installed.is_symlink()
    assert (installed / "SKILL.md").is_file()

    # Uninstall removes it cleanly
    assert main(["install-skill", "--target",
                 str(target_dir), "--uninstall"]) == 0
    assert not installed.exists() and not installed.is_symlink()

    # Target resolution for --jetski / --claude / --codex
    roots = resolve_target_roots(
        jetski=True,
        claude=True,
        codex=True,
        home=tmp_path,
    )
    assert roots == [
        tmp_path / ".gemini" / "config" / "skills",
        tmp_path / ".claude" / "skills",
        tmp_path / ".codex" / "skills",
    ]
