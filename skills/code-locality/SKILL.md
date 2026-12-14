---
name: code-locality
description: "Prioritize code locality: avoid creating new files, do not add excess code or split logic across scattered files, keep context easy to retrieve, and remove unneeded code instead of leaving bloat behind. Use for 'code locality', 'avoid new files', or 'delete the bloat'."
disable-model-invocation: true
---

Prioritize code locality.

- Avoid creating new files. Put the change where the context already lives;
  a new file is a retrieval cost every future reader pays.
- Do not add excess code, and do not split logic across scattered files.
  Keep related logic together so the whole story is one read away.
- Keep context easy to retrieve: obvious names, one home per fact, no
  indirection a reader must chase through three layers.
- Remove unneeded code instead of leaving bloat behind. Deletion is the
  default cleanup: dead code, unused helpers, speculative abstractions.
