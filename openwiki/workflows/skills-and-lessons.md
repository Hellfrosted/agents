---
type: workflow
title: Skill workflows and lessons
description: Routes maintainers to repo-owned skill contracts, upstream workflows, and skill-authoring material.
tags: [codex, skills, maintenance]
verified:
  - by: openwiki/0.9.0
    at: 2026-11-18T13:14:44.411Z
sources:
  - id: openwiki-source-a9b55a65712732f6bcf808ba
    resource: repo://docs/agent-native-boundary.md
  - id: openwiki-source-7a21a87b4a02e711c924dcaa
    resource: repo://lessons/0001-prompting-for-codex-skills.html
  - id: openwiki-source-9c7448bd1a45150e267e7b46
    resource: repo://reference/skill-prompting-checklist.html
generated: { by: "pi", at: "2026-11-18T13:14:44.411Z" }
---

# Skill workflows and lessons

Start with the relevant `SKILL.md` for invocation rules and workflow limits:

| Task | Source |
| --- | --- |
| Review a diff for reuse, consistency, or unnecessary abstractions | [Code Refactor Review](../../skills/code-refactor-review/SKILL.md) |


## Edit a skill

Open the [interactive prompting lesson](../../lessons/0001-prompting-for-codex-skills.html) for examples and decision exercises, then use the [printable checklist](../../reference/skill-prompting-checklist.html) to check placement and whether repeated work has clear bounds. Edit the repository source first; don't overwrite active skills as part of routine maintenance.

## What belongs upstream

Use Codex's built-in visualization for conversational charts and diagrams. General visual plans and recaps belong to the installed BuilderIO Agent-Native skills. See the [ownership notes](../../docs/agent-native-boundary.md) for the full list of upstream commands and the install boundary, or the [quickstart](../quickstart.md) for other repository tasks.
