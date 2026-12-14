# agents-toolkit Documentation

Focused docs for the scripts, skills, and operator workflows in this repository.

## Core Docs

| Topic | Doc | Use it for |
| --- | --- | --- |
| Hook guardrails | [hook-guardrails.md](hook-guardrails.md) | WSL shell footgun guardrails, repo-local Impeccable hook adapter, install shape, and focused verification. |
| Visualization and Agent-Native boundary | [agent-native-boundary.md](agent-native-boundary.md) | What built-in Codex visualization and BuilderIO/Agent-Native skills own, and what remains in this repo. |
| Maintainer guide | [maintainer-guide.md](maintainer-guide.md) | Source-first workflow, common checks, install freshness checks, and design rationale. |
| Autoresearch (OpenCode port) | [../skills/autoresearch/SKILL.md](../skills/autoresearch/SKILL.md) | pi-autoresearch v2.4-compatible autonomous experiment loop for OpenCode: Python MCP engine (`server.py`), skill workflow, `/autoresearch` command, and finalize script. Same `.auto/` session files and log format as pi, so sessions can start, pause, resume, and finalize from either harness. |

## Root Context

| Doc | Use it for |
| --- | --- |
| [../MISSION.md](../MISSION.md) | Durable project purpose, success criteria, constraints, and non-goals. |
| [../PRODUCT.md](../PRODUCT.md) | Product posture, users, design principles, and anti-references. |
| [../RESOURCES.md](../RESOURCES.md) | Repo-owned contracts and external references used when validating changes. |

## Repo Areas

| Path | Purpose |
| --- | --- |
| `hooks/` | Source and tests for repo-owned Codex workstation hook guardrails. Active global hook installs are repaired only on request. |
| `skills/` | Repo-owned Codex skill sources. In this repository, "work on skills" means this directory unless a task says otherwise. |

## Public Boundary

The root README stays intentionally short. Detailed local maintenance notes live
in this directory so the public project entry point explains the repository
without doubling as a workstation runbook.

Workstation setup and shell configuration belong in
`/mnt/e/dev/dotfiles`.
