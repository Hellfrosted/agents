---
name: code-locality
description: "Keep changes where the context lives; delete bloat. Use for /code-locality."
disable-model-invocation: true
---

Prioritize code locality: extend the file that already holds the context, keep related logic together in one read, and remove unneeded code instead of leaving bloat behind. Create a new file only when no existing home fits, and say why.
