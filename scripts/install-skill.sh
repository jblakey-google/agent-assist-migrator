#!/usr/bin/env bash
# Install the agent-agnostic agent-assist-migrator skill into one or more AI
# coding agent skill directories (Jetski / Gemini, Claude Code, Codex, or any
# custom --target directory).

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
SKILL_NAME="agent-assist-migrator"
SKILL_SRC="${REPO_ROOT}/skills/${SKILL_NAME}"

MODE="copy"
ACTION="install"
TARGETS=()

usage() {
  cat <<'EOF'
Usage: scripts/install-skill.sh [OPTIONS]

Install or uninstall the agent-agnostic `agent-assist-migrator` skill.

Targets (may be combined; defaults to --all if none specified):
  --jetski, --gemini   Install to ~/.gemini/config/skills/agent-assist-migrator
  --claude             Install to ~/.claude/skills/agent-assist-migrator
  --codex              Install to ~/.codex/skills/agent-assist-migrator
  --target <dir>       Install into <dir>/agent-assist-migrator (e.g. .agents/skills)
  --all                Install to all detected agent config dirs (or Gemini + Claude)

Options:
  --copy               Copy skill files (default; safe after deleting clone)
  --symlink            Symlink skill directory (live updates from local checkout)
  --uninstall          Remove installed skill from selected target(s)
  -h, --help           Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --jetski|--gemini)
      TARGETS+=("${HOME}/.gemini/config/skills")
      shift
      ;;
    --claude)
      TARGETS+=("${HOME}/.claude/skills")
      shift
      ;;
    --codex)
      TARGETS+=("${HOME}/.codex/skills")
      shift
      ;;
    --target)
      if [[ $# -lt 2 ]]; then
        echo "Error: --target requires a directory argument" >&2
        exit 2
      fi
      TARGETS+=("$2")
      shift 2
      ;;
    --all)
      for base in "${HOME}/.gemini/config" "${HOME}/.claude" "${HOME}/.codex"; do
        if [[ -d "${base}" ]]; then
          TARGETS+=("${base}/skills")
        fi
      done
      if [[ ${#TARGETS[@]} -eq 0 ]]; then
        TARGETS+=("${HOME}/.gemini/config/skills" "${HOME}/.claude/skills")
      fi
      shift
      ;;
    --copy)
      MODE="copy"
      shift
      ;;
    --symlink)
      MODE="symlink"
      shift
      ;;
    --uninstall)
      ACTION="uninstall"
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Error: unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

if [[ ${#TARGETS[@]} -eq 0 ]]; then
  for base in "${HOME}/.gemini/config" "${HOME}/.claude" "${HOME}/.codex"; do
    if [[ -d "${base}" ]]; then
      TARGETS+=("${base}/skills")
    fi
  done
  if [[ ${#TARGETS[@]} -eq 0 ]]; then
    TARGETS+=("${HOME}/.gemini/config/skills" "${HOME}/.claude/skills")
  fi
fi

if [[ "${ACTION}" == "install" && ! -f "${SKILL_SRC}/SKILL.md" ]]; then
  echo "Error: skill source not found at ${SKILL_SRC}/SKILL.md" >&2
  exit 1
fi

for target_root in "${TARGETS[@]}"; do
  dest="${target_root}/${SKILL_NAME}"
  if [[ "${ACTION}" == "uninstall" ]]; then
    if [[ -L "${dest}" || -d "${dest}" ]]; then
      rm -rf "${dest}"
      echo "Removed ${dest}"
    else
      echo "Not installed: ${dest}"
    fi
    continue
  fi

  mkdir -p "${target_root}"
  rm -rf "${dest}"
  if [[ "${MODE}" == "symlink" ]]; then
    ln -s "${SKILL_SRC}" "${dest}"
    echo "Symlinked ${dest} -> ${SKILL_SRC}"
  else
    cp -R "${SKILL_SRC}" "${dest}"
    echo "Installed ${dest}"
  fi
done
