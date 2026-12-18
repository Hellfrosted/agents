---
name: figure-it-out
description: >-
  Design an auditable playbook when no narrower one fits: a large migration, an
  ambitious multi-part change, or work a human reviews after stepping away. Use
  when the user says 'figure it out' or when the work needs a plan a human can
  audit later.
disable-model-invocation: true
---

When no narrower playbook fits, design one. The first deliverable is the
workflow itself: phases that scale rigor to the task and leave a decision
trail a human can audit after stepping away (`show-me-your-work`). Bias
toward more rigor — building the wrong thing costs more than being careful.

1. Frame: state done as a falsifiable predicate, scope in rough units, and
   the rigor level (one-way doors and wide blast radius get more; reversible
   low-stakes steps get less). Present framing before a long run commits.
2. Decompose into atomic, independently verifiable units; sequence
   riskiest-unknown first. Build the verification harness and capture the
   pre-change baseline before the work, so checks read old vs new.
3. Run a hypothesis loop per unit: predict, change, measure against the
   predicate, log the decision and its evidence.
4. Parallelize only across seams; keep one log, one done predicate.
