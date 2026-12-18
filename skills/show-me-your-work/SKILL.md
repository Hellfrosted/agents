---
name: show-me-your-work
description: >-
  Keep a reviewable decision trail for long-running or unattended work: a TSV
  log with one row per decision (what, why, evidence, result). Use when the
  user says 'show me your work', or for autonomous, multi-phase, or long-running
  work a human reviews after stepping away.
disable-model-invocation: true
---

Keep one canonical decision log: a single TSV file, one row per decision.
Cells stay single-line; evidence is a pointer, never a paragraph.

```
ts	phase	decision	why	evidence	result
```

- **ts** — ISO8601 timestamp.
- **phase** — phase or workstream.
- **decision** — what was chosen or done, one line.
- **why** — the reason in plain words; name a principle plainly, not as jargon.
- **evidence** — commit SHA, PR number, `file:line`, or artifact/trace/test path.
- **result** — outcome or predicate state (`tests green`, `reverted`, `open`).

Write each row as you'd tell a teammate. Local by default; commit the log
only when a reviewer needs the trail to trust the result.
