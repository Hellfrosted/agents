---
name: code-locality
description: >-
  Keep changes where the context lives and delete unneeded code instead of
  leaving bloat behind. Use when the user asks for code locality, says 'avoid
  new files' or 'delete the bloat', or wants a change kept in the files that
  already hold the context.
disable-model-invocation: true
---

Prioritize code locality: extend the file that already holds the context, keep related logic together in one read, and remove unneeded code instead of leaving bloat behind. Create a new file only when no existing home fits, and say why.
