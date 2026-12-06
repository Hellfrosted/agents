---
description: Start, resume, pause, finalize, clear, export, or configure an autoresearch session
---

Autoresearch command. The argument is exactly: $ARGUMENTS

First load the `autoresearch` skill (tool `skill` with id `autoresearch`) and
follow it. Then interpret the argument as follows — match the FIRST word
(case-insensitive) only when the whole argument is that subcommand; otherwise
treat the entire argument as the goal/context text:

- _(empty)_, `help`, `-h`, `--help` → Show usage without starting anything:
  `/autoresearch <goal…>` start/resume · `pause` · `resume` · `off` ·
  `finalize` · `clear` · `export` · `dashboard` · `config` · `help`.
  Explain briefly that `dashboard` here prints the status table (use
  `export` for the browser dashboard).
- `pause` → call `autoresearch_experiment_set` with `mode: "paused"`. If an
  experiment is mid-run, let it finish first, then pause. Confirm paused.
- `off` → if `.auto/prompt.md` exists, pause instead (call with
  `mode: "paused"`); otherwise call with `mode: "off"`.
- `resume`, `on` → call `autoresearch_experiment_set` with `mode: "on"`,
  then read `.auto/prompt.md`, call `autoresearch_status`, and continue the
  loop. If there is no `.auto/prompt.md` and no log, say there is nothing to
  resume and ask for a goal instead.
- `finalize` → follow the Finalize section of the skill: stop the loop
  (`mode: "off"` via `autoresearch_experiment_set`), read
  `.auto/log.jsonl`, propose keep-groupings, wait for approval, then run the
  skill's `finalize.sh`. If no experiments are logged, say so and start
  nothing.
- `clear` → call `autoresearch_clear`. It backs up the log first, then
  deletes it; the session stays paused when a playbook exists.
- `export` → call `autoresearch_status` with `export: true` and report the
  dashboard path/URL it returns.
- `dashboard` → call `autoresearch_status` and present its output as the
  dashboard. Offer `export` for the browser view.
- `config` → read `.auto/config.json` (if any) and call
  `autoresearch_status`; show current strategy, weights, directions,
  regression floor, max iterations, and time goal. Apply any changes the
  user asks for via `autoresearch_experiment_set` (e.g. `strategy`,
  `objective_weights`, `time_goal_seconds`, `max_iterations`) — never by
  hand-editing the log.
- `create <goal…>` → start a NEW session for that goal even if a playbook
  exists: follow the skill's Setup section (call `experiment_set` first,
  then write `.auto/prompt.md` / `.auto/measure.sh` / gates). Note that
  re-running setup for a different target archives the previous segment —
  confirm with the user before overwriting an existing playbook.
- _anything else_ (goal text) → if `.auto/prompt.md` exists, resume the
  session with this text as new context: call `autoresearch_experiment_set`
  with `mode: "on"`, re-read `.auto/prompt.md` and
  `autoresearch_status` (`summary: true` if the context was compacted), then
  continue the loop. If no playbook exists, follow the skill's Setup section
  with this text as the goal: call `autoresearch_experiment_set` as soon as
  the metric/objectives are known, then write the session files.

Hard rules: never run the benchmark yourself (every attempt goes through
`autoresearch_experiment`); never edit `.auto/log.jsonl` by hand; while
paused/off do not work around the refusal with shell commands.
