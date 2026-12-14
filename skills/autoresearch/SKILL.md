---
name: autoresearch
description: >-
  Set up and run an autonomous experiment loop for any optimization target in
  OpenCode: gather what to optimize, configure the session with the
  autoresearch MCP tools, then loop edit → experiment → keep/discard forever.
  Use when asked to "run autoresearch", "optimize X in a loop", "set up
  autoresearch for X", "start experiments", or to pause, resume, finalize,
  clear, export, or check status of an existing autoresearch session. This is
  a port of pi-autoresearch v2.4.0 (same .auto/ session files and log format —
  a session can be started, paused, resumed, and finalized from either pi or
  OpenCode).
---

# Autoresearch (OpenCode port of pi-autoresearch v2.4.0)

*Try an idea, measure it, keep what works, discard what doesn't, repeat forever.*

Verified against upstream pi-autoresearch v2.4.0 (2026-12-04) and OpenCode
v2.4.5. The engine is a single dependency-free Python MCP server
(`server.py` beside this skill); the only TypeScript is the thin plugin
shim (`plugin.ts`) that wires it into OpenCode.

## Install

**Recommended — plugin (one line, pi-style).** The plugin shim (`plugin.ts`
beside this file — the only TypeScript in the port, ~15 lines of wiring)
registers the MCP server, this skill, and the `/autoresearch` command with
OpenCode. All engine logic stays in the dependency-free Python server
(`server.py`).

From GitHub (no npm account or publishing needed) — the installer accepts a
git specifier; `#path:` selects this directory inside the monorepo:

```bash
opencode plugin add "git+https://github.com/Hellfrosted/agents.git#path:skills/autoresearch"
```

That is the whole install (adds the entry to your global config and installs
the package). Update any time with `opencode plugin update autoresearch`;
uninstall with `opencode plugin remove autoresearch`.

Development alternative — load straight from a local clone by adding one
entry to `plugins` in `~/.config/opencode/opencode.json` (or a project's
`opencode.json(c)`):

```jsonc
{
  "plugins": [
    "E:/path/to/agents-toolkit/skills/autoresearch"
  ]
}
```

(Windows: use the clone's absolute path with forward slashes, as above.)
Or, once published to npm: `opencode plugin add opencode-autoresearch`.

Verify: `python server.py --self-test` (end-to-end in a temp git repo), then
`opencode mcp list` shows `autoresearch` connected and `/mcps` agrees.
Requirements: Python 3.10+ (`python` on Windows, `python3` elsewhere — the
shim picks per-OS), git, and `bash` on PATH (Git for Windows or WSL; on
Windows the server prefers Git Bash automatically — set
`AUTORESEARCH_BASH` to override).

Existing `.auto/` sessions are untouched by install/update/uninstall (and
remain readable by pi-autoresearch).

**Manual fallback** (no plugin): copy this directory to
`~/.config/opencode/skills/autoresearch/`, copy `commands/autoresearch.md`
to `~/.config/opencode/commands/autoresearch.md`, and register the MCP
server directly:

```jsonc
{
  "mcp": {
    "servers": {
      "autoresearch": {
        "type": "local",
        "protocol": "legacy",
        "codemode": false,
        "command": ["python", "/abs/path/to/skills/autoresearch/server.py"]
      }
    }
  }
}
```

Tools appear as `autoresearch_experiment_set`, `autoresearch_experiment`,
`autoresearch_status`, `autoresearch_clear`. `protocol: "legacy"` skips
OpenCode's 2026-07-28 probe (faster, deterministic startup).

## Tools

| Tool | What it does |
|------|--------------|
| `autoresearch_experiment_set` | Session config: single metric **or** 2+ Pareto `objectives` (weight, `min_delta_percent`); strategy (`geomean`\* / `pareto`), regression floor, `max_iterations`, time goal, `objective_weights`/`objective_directions`, `ignore_runs`/`unignore_runs`, lifecycle `mode` (`on`/`paused`/`off`). Writes config entries to `.auto/log.jsonl`, auto-excludes `.auto/` via `.git/info/exclude`. |
| `autoresearch_experiment` | **Every attempt goes through this.** Runs `.auto/measure.sh` (default) + optional `.auto/prechecks.sh` (before) and `.auto/checks.sh` (after), tees full output from byte 0 to a temp log, parses `METRIC`/`TIMING`, decides keep/discard/crash/checks_failed (scalar best, geomean knee, or Pareto dominance), logs, auto-commits clean code on keep (Pareto mode: maintains/prunes `autoresearch/frontier/run-<N>` branches), and on non-keep saves the attempt under `refs/autoresearch/attempts/<run>` and reverts to the last kept code (`git cherry-pick -n <sha>` from the result brings it back). Fires `.auto/hooks/{before,after}.sh`. |
| `autoresearch_status` | Dashboard text from the log (counts, baseline/best, confidence, secondary tradeoffs, knee/frontier, ignored runs, git branch/dirty, runs table, learnings). `summary=true` → deterministic compaction summary. `export=true` → writes `.auto/dashboard.html` (static, no JS; refreshed on every logged experiment once it exists) and opens it. |
| `autoresearch_clear` | Deletes `.auto/log.jsonl` (timestamped backup kept beside it, last 5) and the dashboard; stays **paused** if `.auto/prompt.md` exists, else **off**. |

Never replace these tools with handwritten logs or shell-only loops.

## Cross-harness compatibility (pi ↔ OpenCode)

A session is just files — `.auto/log.jsonl` is byte-compatible with
pi-autoresearch v2.4.x (config/run/ignore/unignore/hook records, same field
names and segment semantics). **Start a session in either harness, pause in
one, resume and finalize in the other.** Resume is always explicit on the
target harness: pi ≥2.3 requires `/autoresearch resume`; here, load this
skill (or `/autoresearch resume`) and call `experiment_set` with `mode: "on"`.

Known, deliberate divergences (all safe, documented):

- **Mode storage is harness-local.** Pi records on/paused/off in its session
  tree; this port records it in `.auto/config.json` (`"mode"`, ignored by pi).
  Pausing in pi does not flip OpenCode's flag and vice versa — always resume
  explicitly on the harness you switch to.
- **Pi drops `minDeltaPercent` when it reconstructs objectives from the log**
  (upstream reader quirk). This port preserves it. A noise guard set here
  still applies here; after a pi reload it may silently vanish in pi.
- **Pre-gates are additive.** `.auto/prechecks.sh` runs only in OpenCode;
  pi ignores the file (its `.auto/checks.sh` gate still applies). Likewise
  `.auto/dashboard.html` and `log.jsonl.bak-*` backups are ignored by pi.
- **Clear + pi tree:** clearing here deletes the on-disk log; a still-open pi
  session can resurrect runs from its own session tree. Fresh pi sessions
  start clean from the (deleted) log.

## Setup (create)

1. Ask (or infer) the **Goal** and **Metric(s)** — single primary metric, or
   2–4 co-equal `objectives` (omit `min_delta_percent` on clean benchmarks, or
   keep it small — typically 0.5–2.0% matching your measured A/A jitter;
   never invent huge margins that discard real incremental wins) — then call
   `experiment_set` **immediately**, before implementation or lengthy
   exploration.
2. Infer **Command**, **Files in scope**, and **Constraints**. Work on a
   dedicated branch (e.g. `autoresearch/<goal>-<date>`), starting from a
   **clean tree** — the engine commits/reverts the whole code tree (excluding
   `.auto/`), so unrelated dirty files would be swept into keeps/reverts.
   Discards are recoverable via attempt refs, but don't rely on that.
3. Read enough source to define a representative benchmark. Write
   `.auto/prompt.md`, `.auto/measure.sh`, and any required gates
   (`.auto/prechecks.sh`, `.auto/checks.sh`).
4. Call `experiment` for every attempt. Crashes and failed checks log and
   revert to the last kept code (full logs at the temp paths in the result);
   neither establishes a baseline. A passing command that omits a required
   `METRIC` line returns a format error without logging — fix the script.
   **The first successful run establishes the baseline** (and initial
   frontier point in Pareto mode).
5. Continue the loop immediately. Never stop until interrupted, the
   iteration cap is reached, or the user pauses/finalizes.

**Safety precondition:** start from a clean tree on a dedicated branch.
`experiment` commits all code changes on keep and reverts them on non-keep
(attempt saved first), so unrelated dirty work would be swept along.

### `.auto/prompt.md` (the playbook)

A fresh agent (or a resumed session after compaction) must be able to run the
loop from this file alone. Keep it current:

```markdown
# Autoresearch: <goal>

## Objective
<Specific description of what we're optimizing and the workload.>

## Metrics
- **Primary / Objectives**: <name(s)> (<unit>, lower/higher is better)
- **Secondary**: <name>, <name>, ... — independent tradeoff monitors

## How to Run
`./.auto/measure.sh` — outputs `METRIC name=number` lines.

## Files in Scope
<Every file the agent may modify, with a brief note on what it does.>

## Off Limits
<What must NOT be touched.>

## Constraints
<Hard rules: tests must pass, preserve precision/quality, no benchmark
overfitting, benchmark/gates locked once the loop starts, etc.>

## What's Been Tried
<Key wins, architectural insights, dead ends — with the conditions that
would justify retrying a discarded idea.>
```

### `.auto/measure.sh`

Bash script (`set -euo pipefail`) that pre-checks fast, runs the workload,
and prints structured lines to stdout:

- `METRIC name=value` — required for the primary metric (or every configured
  objective) plus any optional secondary metrics. Names: word chars, dots,
  `µ`. Values must be finite numbers.
- **Optional timing:** `TIMING start <stage>` / `TIMING end <stage>` (names:
  letters/digits/`_ . : / -`, ≤80 chars; reserved: `experiment`, `checks`,
  `agent/other`). A trailing Unix-ms timestamp avoids buffering artifacts.
- Fast/noisy benchmarks (<5s): run multiple iterations inside the script and
  emit the **median** — one grouped aggregate, never the best replicate.
- Target ≤5 min per run (`experimentTimeGoalSeconds`, default 300). Slower
  runs get throttled coaching tips, not failures.
- Measure A/A jitter (two runs, no change) before choosing any
  `min_delta_percent`.

If `.auto/measure.sh` exists, `experiment` refuses any other command — the
benchmark is locked for the session. **Changing the benchmark, workload,
dataset, metric, or gates invalidates comparisons**: call `experiment_set`
with `reset_baseline: true` (new segment = new epoch; baseline/best/frontier
are computed within the current segment only).

### Gates: `.auto/prechecks.sh` and `.auto/checks.sh` (optional)

- `prechecks.sh` — **pre-gate**: cheap invariants before spending a benchmark
  run (benchmark/gate files untouched, diff non-empty, compiles). Failure
  logs `checks_failed` (metric 0), benchmark not run, code reverted.
- `checks.sh` — **post-gate**: correctness checks after every passing
  benchmark (tests, types, lint, invariants). Failure logs `checks_failed`
  and reverts like a discard. Its runtime never affects the primary metric.
- Prefer a **held-out slice gate** when the benchmark is a proxy (different
  seed/slice/fixture): add a score floor on the held-out slice to
  `checks.sh` so the loop can't overfit the visible workload. Without gates
  the search will find ways to return a constant or skip work.
- Gates are inherited by every experiment in the segment. Trials must never
  edit their own benchmark or gates mid-loop.

### `.auto/config.json` (optional)

Read fresh on every tool call, so edits take effect immediately:
`maxIterations`, `experimentTimeGoalSeconds` (default 300), `compactEvery`
(periodic compaction-summary reminder), `selectionStrategy`,
`objectiveWeights`, `objective_directions` (via `objectiveDirections`),
`maxRegressionPercent`, `workingDir` (session files/commands/git root;
config file itself always stays under the session cwd), and `mode`
(managed by `experiment_set`).

## Loop rules

**LOOP FOREVER.** Never ask "should I continue?"

- **Every attempt starts clean.** Edits → `experiment` → next. To fix an
  attempt instead of redoing it, run the printed `git cherry-pick -n <sha>`,
  then call `experiment` again.
- **Annotate every run.** Pass `description` + `hypothesis` (before seeing
  results) and `prev_learning` (the previous run's takeaway, retro-attached
  at zero extra turns). Record facts in `asi` (exact errors, sources), not
  narratives. Read `.auto/prompt.md` at session start and after compaction;
  use `autoresearch_status` (`summary=true`) to rebuild context instead of
  re-reading the raw log.
- **Route failures by class** (`asi.failure_class`):
  `build` (edit/compilation broke before measurement — fix and retry the
  same idea once), `eval` (artifact fine, harness/scoring wrong — fix the
  harness, retest), `hypothesis` (ran clean, didn't help — discard; don't
  retry the same idea unchanged, branch a new idea from the last kept code).
  Cap retries of one idea at ~3 evaluated attempts, and only with a
  materially different diff.
- **Revisits need a reason.** Discarded runs stay in the log with their
  rollback reason (see the compaction summary's "Discards" section). Retry
  one only when its assumption was invalidated — pass `revisits_run: <n>`.
  Check whether a new keep invalidates a prior discard before starting a
  fresh direction (the tool tips remind you).
- **Watch the confidence score.** ≥2.0× the noise floor = likely real;
  1.0–2.0× = marginal; <1.0× = within noise. On a low-confidence keep of a
  timing metric, confirm with a verification rerun (`keep_on_tie: true`)
  before building on it. Secondary regressions ≥5% on a keep are flagged —
  verify the tradeoff or promote the metric to an objective.
- **Stall protocol.** The tool surfaces streaks (ideas reminder at 2–4
  non-keeps, structural-change advice at 5+, periodic check every 10 runs).
  On a stall, stop and scan before the next attempt: (a) three structurally
  distinct hypotheses plateauing at the same score ⇒ you're on the wrong
  axis — change axis; (b) the same failure class ≥2× ⇒ fix it structurally,
  don't retry variants; (c) healthy internal signal but flat metric ⇒
  suspect the harness/score definition, not the code. Write findings into
  `.auto/prompt.md` ("What's Been Tried") and candidates into
  `.auto/ideas.md` (prune tried/stale entries).
- **Optional worklog.** For human-readable narrative, you may keep
  `.auto/worklog.md` (per run: what changed / result+delta / insight / next).
  The engine never reads or writes it; the log + prompt.md are authoritative.

### Tree search (optional, advanced)

The default loop is a hill climb from the last kept code. The durable
artifacts support forking: kept commits form the spine, discarded attempts
live under `refs/autoresearch/attempts/<run>`, and Pareto specialists live
on `autoresearch/frontier/run-<N>` branches. When a direction stalls, fork
instead of grinding: cherry-pick an attempt (`git cherry-pick -n <sha>`),
check out a frontier branch, or start a kept commit's tree again — then run
`experiment` (the log records the fork via `asi` notes / `revisits_run`;
parent selection when several bases compete: argmax by default, occasional
exploration of a non-best specialist ~1 in 10). Parallel forks in separate
git worktrees/Agent sessions each keep their own `.auto/` log — merge kept
commits manually, and for timing metrics serialize confirmation (sibling
load biases timings; solo-confirm winners).

**Never stop** unless interrupted, the iteration cap is reached, or native
recovery is exhausted. Respect pause: while paused/off, `experiment`
refuses — resume only via `experiment_set` `mode: "on"` when the user asks.

## Multi-objective mode (2+ objectives)

- Pass `objectives: [{name, unit, direction, weight?, min_delta_percent?}]`.
  Any metric with weight 0 is monitor-only.
- **`geomean` (default):** weighted geometric-mean Pareto knee on one linear
  branch. Per-objective `min_delta_percent` margins propagate in log-space
  quadrature into one effective keep threshold (printed by
  `experiment_set`). Optional `max_regression_percent` floor per objective.
- **`pareto`:** full non-dominated frontier. Every non-dominated keep
  creates/updates `autoresearch/frontier/run-<N>` at HEAD; strictly dominated
  branches are pruned automatically. Switch specialists with
  `git checkout autoresearch/frontier/run-<N>`; synthesize crossovers with
  `git diff <branchA>..<branchB>` (the tool tips suggest pairs).
- Keep `min_delta_percent` evidence-based (measured A/A jitter, typically
  0.5–2%). Oversized margins silently lock out real incremental wins — check
  the `Discard reason:` line to tell a real regression from an overly strict
  guard. Switch strategy/weights anytime via `experiment_set` (no new
  baseline).

## Hooks (optional): `.auto/hooks/{before,after}.sh`

Executable scripts fired around iterations, transparent to the loop:

- `before.sh` — at activation and after every logged experiment (prospective:
  research fetching, idea rotation). Payload (one JSON line on stdin):
  `{event:"before", cwd, next_run, last_run|null, session}`.
- `after.sh` — after every logged experiment (retrospective: learnings
  journal, notifications, auto-tagging). Payload:
  `{event:"after", cwd, run_entry, session}`.
- `session` = `{metric_name, metric_unit, direction, baseline_metric,
  best_metric, run_count, goal}` (snake_case, snapshot at fire time).
- **Stdout** (≤8 KB) is appended to the tool result the agent just read
  (`[before-hook …]` / `[after-hook]`); empty = silent. Non-zero exit or
  >30s timeout surfaces an error note. Every fired hook appends a
  `{"type":"hook",…}` entry to `.auto/log.jsonl` for observability.
- Read whatever the agent naturally writes (`asi.hypothesis`,
  `asi.next_focus`, `description`…); don't invent a hook-input field.
  Silent by default; one concern per script; parse stdin with `jq`:

  ```bash
  #!/usr/bin/env bash
  # .auto/hooks/after.sh — journal every kept run's learning
  input=$(cat)
  run=$(printf '%s' "$input" | jq -r '.run_entry.run // empty')
  [ -n "$run" ] || exit 0
  printf '%s' "$input" | jq -r '"#\(.run_entry.run) \(.run_entry.status) \(.run_entry.metric)"' >> .auto/worklog.md
  ```

## Finalize

`/autoresearch finalize` (or ask) stops the loop (`mode: "off"`) and turns
the noisy branch into clean, independent branches — one per logical change,
each starting from the merge-base. **Wait for user approval of the grouping**
before creating branches.

1. Read `.auto/log.jsonl` (kept runs only) and `.auto/prompt.md`. Expand
   short hashes (`git rev-parse <short>`), get `git merge-base HEAD <trunk>`,
   and per kept commit the diff stat (`$BASE..<commit>` for the first,
   `<prev_kept>..<commit>` after).
2. Group kept commits into logical changesets: preserve application order;
   **no two groups may touch the same file** (merge overlapping groups);
   flag cross-file dependencies (group B needs group A's API ⇒ review
   together or merge). Present the proposal (files + metric delta per group)
   and wait for approval.
3. Write `groups.json` (`base`, `trunk`, `final_tree`, `goal`, `groups[]`
   with `title`, `body` incl. experiment/metric lines, full `last_commit`,
   `slug`) and run `bash <skill-dir>/finalize.sh <groups.json>` — the script
   sits beside this SKILL.md (your harness reports this skill's base
   directory when it loads it). It preflights (no overlapping files, branch
   names free), creates one branch per group from the merge-base
   (`autoresearch/<goal>/NN-<slug>`), verifies the union matches the original
   branch, and rolls back (branches deleted, original restored, stash
   popped) on creation failure; verification failures leave branches intact
   for inspection.
4. Report: branches created, overall baseline → best improvement, and the
   script's cleanup commands.

Edge cases: Pareto sessions list `git branch --list 'autoresearch/frontier/*'`
with per-branch objective values from the log and ask which specialist (or
crossover commit) to finalize; a single kept experiment needs no split;
non-experiment commits on the branch are skipped.

## Session files & subcommands

All session state lives in `.auto/` at the working-directory root (excluded
via `.git/info/exclude`; legacy flat `autoresearch.*` files still read):

| File | Purpose |
|------|---------|
| `.auto/prompt.md` | Playbook: objective, metrics, scope, what's been tried |
| `.auto/measure.sh` | Benchmark — emits `METRIC`/`TIMING` lines |
| `.auto/log.jsonl` | Append-only log (config/run/ignore/hook records) — the shared source of truth, pi-compatible |
| `.auto/prechecks.sh` | *(optional)* Pre-benchmark gate (OpenCode port addition) |
| `.auto/checks.sh` | *(optional)* Post-benchmark correctness gate |
| `.auto/ideas.md` | *(optional)* Ideas backlog & dead ends |
| `.auto/hooks/{before,after}.sh` | *(optional)* Iteration lifecycle hooks |
| `.auto/config.json` | *(optional)* Session config (see Setup) |
| `.auto/dashboard.html` | *(optional)* Static dashboard snapshot (export) |

`/autoresearch` subcommands (see the command file): plain text = goal or
resume-with-context · `pause` · `resume`/`on` · `off` (pauses when a
playbook exists) · `finalize` · `clear` · `export` (browser dashboard) ·
`dashboard` (status text) · `config` (show/apply settings via
`experiment_set`) · `help`. There is no fullscreen TUI dashboard and no
auto-continue machinery in this port — the agent's own loop drives
iterations, Esc/user interrupt is the pause, and context compaction is
handled by re-reading `.auto/prompt.md` plus `autoresearch_status`
(`summary=true`) instead of an LLM summary (pi replaces its compaction
summary deterministically from the same files, so either harness resumes
cleanly after the other's compactions).

## Safety

`.auto/measure.sh`, `.auto/checks.sh`, `.auto/prechecks.sh`, and
`.auto/hooks/*.sh` are executable code that runs on your machine — review
them before each session and keep credentials out of scope. Run autoresearch
on a dedicated branch/worktree with a clean working tree. The tools commit
and revert code by design (`experiment` never touches `.auto/` itself, and
discarded attempts are saved under refs before reverting).
