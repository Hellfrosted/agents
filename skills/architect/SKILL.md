---
name: architect
description: >-
  Sketch types, signatures, and module structure before writing code, then stay
  in the loop while implementation fills them in. Use when the user asks to
  architect or design a change, or when jumping to code would lock in the wrong
  shape.
disable-model-invocation: true
---

Design before implementing. Sketch types, signatures, class shapes and module
boundaries with `not implemented` bodies and pseudocode — no real logic yet.

1. Ground: trace how the systems this touches actually work today (callers,
   ownership, layering), not just the files you'll edit.
2. Design it twice: at least two structurally distinct sketches, even if the
   first looks sufficient. Compare on interface depth — prefer the shape that
   hides more complexity behind a smaller API.
3. Agree the shape, then implement against the sketch, staying in the loop.
4. If implementation proves the sketch wrong, throw it out and redesign.
   Never patch a disproven shape into working.
