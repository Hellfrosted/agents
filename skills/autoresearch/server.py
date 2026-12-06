#!/usr/bin/env python3
"""autoresearch for OpenCode — MCP server (no JS/TS).

A faithful, dependency-free Python port of pi-autoresearch v2.4.0's
host-neutral engine (davebcn87/pi-autoresearch), adapted to OpenCode V2 as a
local MCP server so the experiment loop keeps pi's atomic semantics:

  * experiment_set  — session config: single metric or 2+ Pareto objectives,
                      strategy (geomean|pareto), weights/directions, regression
                      floor, max iterations, time goal, ignore/unignore runs,
                      lifecycle mode (on|paused|off). Persists a config entry
                      to .auto/log.jsonl and excludes .auto/ in .git/info/exclude.
  * experiment      — atomic turn: run measure command, tee full output from
                      byte 0 to a temp log, parse METRIC/TIMING lines, run
                      .auto/checks.sh when present, decide
                      keep|discard|crash|checks_failed (scalar best, weighted
                      geomean knee, or Pareto dominance), append to
                      .auto/log.jsonl, auto-commit clean code on keep
                      (maintaining autoresearch/frontier/run-<N> branches in
                      pareto mode), and on non-keep save the attempt under
                      refs/autoresearch/attempts/<run> and revert to the last
                      kept code. Fires .auto/hooks/{before,after}.sh.
  * autoresearch_status — projection over .auto/log.jsonl: baseline/best/
                      confidence/secondary/objectives view; view="compaction"
                      returns the deterministic compaction summary; view=
                      "export" writes a static .auto/dashboard.html.
  * autoresearch_clear  — delete the log (with a timestamped backup first),
                      remain paused when a playbook exists, else off.

The .auto/log.jsonl format is byte-compatible with pi-autoresearch v2.4:
config entries, run entries, ignore/unignore entries and hook entries use the
same field names and semantics, so a log written here can be read by
pi-autoresearch and vice versa (verified by reconstructing pi's own fixtures).

Host-bound pi features with no non-TS OpenCode equivalent are adapted, not
faked: session-tree persistence -> .auto/log.jsonl is primary; the TUI widget
and fullscreen overlay -> autoresearch_status text/HTML; the settle-boundary
auto-continue machine -> the agent's own loop driven by the skill (the tools
enforce mode/maxIterations). Deterministic LLM-compaction replacement ->
status view="compaction" plus re-reading .auto/prompt.md (skill rule).

Transport: MCP over stdio (initialize/tools/list/tools/call/ping), stdlib only.
Run:  python3 server.py            (MCP stdio server)
      python3 server.py --self-test (end-to-end exercise in a temp git repo)
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
from pathlib import Path

VERSION = "2.4.0"

# ---------------------------------------------------------------------------
# constants (mirroring pi-autoresearch)
# ---------------------------------------------------------------------------
AUTO_DIR = ".auto"
EXPERIMENT_MAX_LINES = 10
EXPERIMENT_MAX_BYTES = 4 * 1024
DEFAULT_COMMAND_TIMEOUT = 600
DEFAULT_CHECKS_TIMEOUT = 300
DEFAULT_TIME_GOAL_SECONDS = 300
HOOK_TIMEOUT_S = 30
HOOK_STDOUT_MAX_BYTES = 8 * 1024
GIT_STEP_TIMEOUT_MS = 10000
FRONTIER_BRANCH_PREFIX = "autoresearch/frontier/run-"
ATTEMPT_REF_PREFIX = "refs/autoresearch/attempts"
BENCHMARK_GUARDRAIL = (
    "Be careful not to overfit to the benchmarks and do not cheat on the benchmarks."
)
RESERVED_TIMING_NAMES = {
    "experiment",
    "experiment_run",
    "run_experiment",
    "checks",
    "agent/other",
}
DENIED_METRIC_NAMES = {"__proto__", "constructor", "prototype"}
SESSION_FILE_EXCLUDES = [
    f":(exclude,glob)**/{AUTO_DIR}",
    f":(exclude,glob)**/{AUTO_DIR}/**",
    ":(exclude,glob)**/autoresearch.*",
    ":(exclude,glob)**/autoresearch.*/**",
]
SESSION_FILE_CLEAN_EXCLUDES = [
    "-e",
    AUTO_DIR,
    "-e",
    f"**/{AUTO_DIR}/**",
    "-e",
    "autoresearch.*",
    "-e",
    "**/autoresearch.*/**",
]
CODE_PATHSPEC = ["--", ".", *SESSION_FILE_EXCLUDES]
LONG_STREAK_THRESHOLD = 5

LOG_LOCK = threading.RLock()
# loopSeconds window per canonical workdir: start ms of the current iteration
# (pi runtime.iterationStartedAt). Set when the loop turns on, lapped after
# every logged experiment, cleared when paused/off.
_LOOP_WINDOWS: dict[str, int] = {}


def now_ms() -> int:
    return int(time.time() * 1000)


def _canon(p: Path) -> str:
    try:
        return str(p.resolve())
    except OSError:
        return str(p)


def log_debug(msg: str) -> None:
    if os.environ.get("AUTORESEARCH_MCP_DEBUG"):
        print(f"[autoresearch-mcp] {msg}", file=sys.stderr, flush=True)


# ---------------------------------------------------------------------------
# session file paths (port of pi paths.ts, incl. legacy flat-file fallback)
# ---------------------------------------------------------------------------
SESSION_FILE_NAMES = {
    "log": ("log.jsonl", "autoresearch.jsonl"),
    "prompt": ("prompt.md", "autoresearch.md"),
    "ideas": ("ideas.md", "autoresearch.ideas.md"),
    "checks": ("checks.sh", "autoresearch.checks.sh"),
    "prechecks": ("prechecks.sh", "autoresearch.prechecks.sh"),
    "measure": ("measure.sh", "autoresearch.sh"),
    "config": ("config.json", "autoresearch.config.json"),
}


def _current_layout_exists(d: Path) -> bool:
    for cur_name, _ in SESSION_FILE_NAMES.values():
        if (d / AUTO_DIR / cur_name).exists():
            return True
    return (d / AUTO_DIR / "hooks").exists()


def session_file_candidates(d: Path, kind: str) -> tuple[Path, Path]:
    cur_name, legacy_name = SESSION_FILE_NAMES[kind]
    return d / AUTO_DIR / cur_name, d / legacy_name


def session_file_path(d: Path, kind: str) -> Path:
    current, legacy = session_file_candidates(d, kind)
    if _current_layout_exists(d):
        return current
    return legacy if legacy.exists() else current


def hook_script_path(workdir: Path, stage: str) -> Path:
    current = workdir / AUTO_DIR / "hooks" / f"{stage}.sh"
    legacy = workdir / "autoresearch.hooks" / f"{stage}.sh"
    if _current_layout_exists(workdir):
        return current
    return legacy if legacy.exists() else current


def ensure_parent(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)


# ---------------------------------------------------------------------------
# small formatting helpers (ports of pi index.ts/jison equivalents)
# ---------------------------------------------------------------------------


def commas(n: float) -> str:
    s = str(int(round(n)))
    sign = ""
    if s.startswith("-"):
        sign, s = "-", s[1:]
    groups = []
    while len(s) > 3:
        groups.insert(0, s[-3:])
        s = s[:-3]
    groups.insert(0, s)
    return sign + ",".join(groups)


def fmt_num(n: float, decimals: int = 0) -> str:
    if decimals and n != round(n):
        int_part = math.floor(abs(n))
        frac = ("%.2f" % (abs(n) - int_part))[1:]  # ".3" style with 2 digits
        frac = "%.2f" % (abs(n) - int_part)
        frac = frac[frac.index(".") :]
        return ("-" if n < 0 else "") + commas(int_part) + frac
    return commas(n)


def format_num(value, unit: str) -> str:
    if value is None:
        return "—"
    u = unit or ""
    if value == round(value):
        return fmt_num(value) + u
    return fmt_num(value, 2) + u


def format_duration(seconds: float) -> str:
    if not math.isfinite(seconds) or seconds < 0:
        return "—"
    total = int(round(seconds))
    if total < 60:
        return f"{total}s"
    if total < 3600:
        return f"{total // 60}m {total % 60}s"
    return f"{total // 3600}h {(total // 60) % 60}m {total % 60}s"


def format_elapsed(ms: float) -> str:
    total_sec = int(ms // 1000)
    m, s = divmod(total_sec, 60)
    return f"{m}m {s:02d}s" if m else f"{s}s"


def median(values) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    mid = len(s) // 2
    if len(s) % 2 == 0:
        return (s[mid - 1] + s[mid]) / 2
    return s[mid]


def delta_percent(val: float, base: float):
    if not (math.isfinite(val) and math.isfinite(base)) or base == 0:
        return None
    return ((val - base) / abs(base)) * 100


def is_better(current: float, best: float, direction: str) -> bool:
    return current < best if direction == "lower" else current > best


METRIC_RE = re.compile(r"^METRIC\s+([\w.µ]+)=(\S+)\s*$", re.M)


def parse_metric_lines(output: str) -> dict:
    metrics: dict[str, float] = {}
    for m in METRIC_RE.finditer(output):
        name, raw = m.group(1), m.group(2)
        if name in DENIED_METRIC_NAMES:
            continue
        try:
            value = float(raw)
        except ValueError:
            continue
        if math.isfinite(value):
            metrics[name] = value  # last occurrence wins; insertion order of first
    return metrics


def truncate_tail(text: str, max_lines: int, max_bytes: int):
    """Port of pi-coding-agent truncateTail behaviour used for LLM-visible output."""
    lines = text.split("\n")
    total_lines = len(lines)
    truncated = False
    truncated_by = None
    if total_lines > max_lines:
        lines = lines[-max_lines:]
        truncated = True
        truncated_by = "lines"
    content = "\n".join(lines)
    if len(content.encode("utf-8")) > max_bytes:
        # keep the tail within byte budget, on a line boundary when possible
        encoded = content.encode("utf-8")
        tail = encoded[-max_bytes:]
        nl = tail.find(b"\n")
        if nl >= 0:
            tail = tail[nl + 1 :]
        content = tail.decode("utf-8", errors="ignore")
        truncated = True
        if truncated_by is None:
            truncated_by = "bytes"
    out_lines = content.count("\n") + 1 if content else 0
    return {
        "content": content,
        "truncated": truncated,
        "truncatedBy": truncated_by,
        "totalLines": total_lines,
        "outputLines": out_lines,
    }


# ---------------------------------------------------------------------------
# timing (port of timing.ts, simplified collector over captured output lines)
# ---------------------------------------------------------------------------
TIMING_RE = re.compile(
    r"^TIMING (start|end) ([A-Za-z0-9_.:/-]{1,80})(?: (\d+(?:\.\d+)?))?$"
)


class TimingCollector:
    def __init__(self, started_at_ms: int):
        self.started_at = started_at_ms
        self.spans: list[dict] = []
        self.warnings: list[str] = []
        self._open: dict[str, list[float]] = {}
        self._markers = 0

    def _warn(self, msg: str):
        if len(self.warnings) < 8:
            self.warnings.append(msg)

    def feed(self, line: str, now: int):
        line = line.strip()
        if not line.startswith("TIMING "):
            return
        self._markers += 1
        if self._markers > 512:
            self._warn("TIMING marker limit reached (512)")
            return
        m = TIMING_RE.match(line)
        if not m:
            self._warn("Ignored malformed TIMING marker")
            return
        event, name, ts = m.group(1), m.group(2), m.group(3)
        if name in RESERVED_TIMING_NAMES:
            self._warn(f"Reserved TIMING span name: {name}")
            return
        at = float(ts) if ts is not None else float(now)
        if not math.isfinite(at) or at < self.started_at:
            self._warn(f"Invalid TIMING timestamp: {name}")
            return
        if event == "start":
            self._open.setdefault(name, []).append(at)
            return
        stack = self._open.get(name) or []
        if not stack or at < stack[-1]:
            self._warn(f"Unmatched TIMING end: {name}")
            return
        start = stack.pop()
        if at < start:
            self._warn(f"Unmatched TIMING end: {name}")
            return
        self.spans.append(
            {"name": name, "startedAt": start, "endedAt": at, "source": "custom"}
        )

    def feed_text(self, text: str, now: int):
        for line in text.split("\n"):
            self.feed(line, now)

    def finish(self, ended_at_ms: int):
        for name, starts in self._open.items():
            if starts:
                self._warn(f"Unclosed TIMING span: {name}")
        self._open.clear()
        out = []
        for sp in self.spans:
            if sp["endedAt"] <= ended_at_ms:
                out.append(sp)
            else:
                self._warn(f"TIMING span outside run: {sp['name']}")
        return out


def _union_ms(spans, start: float, end: float) -> float:
    intervals = sorted(
        (
            max(start, (s["startedAt"] for s in spans).__class__ and s["startedAt"]),
            min(end, s["endedAt"]),
        )
        for s in spans
    )
    intervals = [(max(start, s["startedAt"]), min(end, s["endedAt"])) for s in spans]
    intervals = sorted((a, b) for a, b in intervals if b > a)
    covered = 0.0
    cursor = start
    for a, b in intervals:
        if b > cursor:
            covered += b - max(a, cursor)
        cursor = max(cursor, b)
    return covered


def summarize_timing(spans, loop_start=None, loop_end=None) -> dict:
    def secs(name):
        return sum(
            max(0.0, s["endedAt"] - s["startedAt"]) / 1000.0
            for s in spans
            if s["source"] == "automatic" and s["name"] == name
        )

    has_loop = (
        loop_start is not None and loop_end is not None and loop_end >= loop_start
    )
    phases: dict[str, float] = {}
    exclusive: dict[str, list[dict]] = {}
    for span in spans:
        children = [
            o
            for o in spans
            if o is not span
            and o["startedAt"] >= span["startedAt"]
            and o["endedAt"] <= span["endedAt"]
            and (
                o["startedAt"] > span["startedAt"]
                or o["endedAt"] < span["endedAt"]
                or (span["source"] == "automatic" and o["source"] == "custom")
            )
        ]
        intervals = exclusive.setdefault(span["name"], [])
        cursor = span["startedAt"]
        for child in sorted(children, key=lambda c: c["startedAt"]):
            if child["startedAt"] > cursor:
                intervals.append(
                    {**span, "startedAt": cursor, "endedAt": child["startedAt"]}
                )
            cursor = max(cursor, child["endedAt"])
        if cursor < span["endedAt"]:
            intervals.append({**span, "startedAt": cursor})
    for name, ivs in exclusive.items():
        phases[name] = _union_ms(ivs, -math.inf, math.inf) / 1000.0
    if has_loop:
        phases["agent/other"] = (
            max(0.0, loop_end - loop_start - _union_ms(spans, loop_start, loop_end))
            / 1000.0
        )
    longest = None
    if phases:
        name, secs_v = max(phases.items(), key=lambda kv: kv[1])
        longest = {"name": name, "seconds": secs_v}
    out = {}
    if has_loop:
        out["loopSeconds"] = (loop_end - loop_start) / 1000.0
    out["runSeconds"] = (
        secs("experiment") or secs("experiment_run") or secs("run_experiment")
    )
    out["checksSeconds"] = secs("checks")
    out["spans"] = spans
    if longest:
        out["longest"] = longest
    return out


def parse_timing(value):
    if not isinstance(value, dict):
        return None
    rs, cs, spans = (
        value.get("runSeconds"),
        value.get("checksSeconds"),
        value.get("spans"),
    )
    if not (
        isinstance(rs, (int, float))
        and not isinstance(rs, bool)
        and math.isfinite(rs)
        and rs >= 0
    ):
        return None
    if not (
        isinstance(cs, (int, float))
        and not isinstance(cs, bool)
        and math.isfinite(cs)
        and cs >= 0
    ):
        return None
    if not isinstance(spans, list):
        return None
    clean = []
    for sp in spans:
        if not isinstance(sp, dict):
            continue
        if not isinstance(sp.get("name"), str):
            continue
        if not (
            isinstance(sp.get("startedAt"), (int, float))
            and math.isfinite(sp["startedAt"])
        ):
            continue
        if not (
            isinstance(sp.get("endedAt"), (int, float))
            and math.isfinite(sp["endedAt"])
            and sp["endedAt"] >= sp["startedAt"]
        ):
            continue
        if sp.get("source") not in ("custom", "automatic"):
            continue
        clean.append(
            {
                "name": sp["name"],
                "startedAt": sp["startedAt"],
                "endedAt": sp["endedAt"],
                "source": sp["source"],
            }
        )
    result = dict(value)
    result["spans"] = clean
    ls = value.get("loopSeconds")
    result["loopSeconds"] = (
        ls if (isinstance(ls, (int, float)) and math.isfinite(ls) and ls >= 0) else None
    )
    lg = value.get("longest")
    result["longest"] = (
        {"name": lg["name"], "seconds": lg["seconds"]}
        if isinstance(lg, dict)
        and isinstance(lg.get("name"), str)
        and isinstance(lg.get("seconds"), (int, float))
        and math.isfinite(lg["seconds"])
        and lg["seconds"] >= 0
        else None
    )
    wr = value.get("warnings")
    result["warnings"] = (
        [w for w in wr if isinstance(w, str)][:8] if isinstance(wr, list) else None
    )
    return result


def timing_summary(timing) -> str:
    if not timing:
        return ""
    loop = (
        ""
        if timing.get("loopSeconds") is None
        else f"Loop {format_duration(timing['loopSeconds'])} · "
    )
    s = f"{loop}run {format_duration(timing.get('runSeconds', 0))}"
    if timing.get("checksSeconds"):
        s += f" · checks {format_duration(timing['checksSeconds'])}"
    if timing.get("longest"):
        s += f" · longest: {timing['longest']['name']} {format_duration(timing['longest']['seconds'])}"
    return s


# ---------------------------------------------------------------------------
# pareto / geomean engine (port of pareto.ts)
# ---------------------------------------------------------------------------


def build_pareto_candidates(results, segment, primary_name):
    out = []
    for i, r in enumerate(results):
        if r.get("ignored") or r.get("segment") != segment or r.get("status") != "keep":
            continue
        values = {primary_name: r["metric"]}
        values.update(r.get("metrics") or {})
        out.append(
            {
                "run": i + 1,
                "commit": r.get("commit", ""),
                "description": r.get("description", ""),
                "values": values,
            }
        )
    return out


def frontier_branch_name(run: int) -> str:
    return f"{FRONTIER_BRANCH_PREFIX}{run}"


def _is_strictly_better(a, b, direction):
    return a < b if direction == "lower" else a > b


def _is_at_least_as_good(a, b, direction):
    return a <= b if direction == "lower" else a >= b


def has_valid_objectives(values, objectives) -> bool:
    for o in objectives:
        v = values.get(o["name"])
        if v is None or not isinstance(v, (int, float)) or not math.isfinite(v):
            return False
        if o.get("direction") == "higher" and v <= 0:
            return False
        if o.get("direction") != "higher" and v < 0:
            return False
    return True


def _obj_weight(o) -> float:
    w = o.get("weight")
    return (
        float(w) if isinstance(w, (int, float)) and math.isfinite(w) and w > 0 else 1.0
    )


def compute_geomean_score(candidate, baseline, objectives, max_regression_percent=None):
    if not has_valid_objectives(candidate, objectives) or not has_valid_objectives(
        baseline, objectives
    ):
        return None
    weight_sum = 0.0
    log_sum = 0.0
    gain_pct, raw_pct, violated = {}, {}, []
    for obj in objectives:
        vc, vb = candidate[obj["name"]], baseline[obj["name"]]
        if vc <= 0 or vb <= 0:
            return None
        w = _obj_weight(obj)
        ratio_i = vc / vb if obj["direction"] == "higher" else vb / vc
        weight_sum += w
        log_sum += w * math.log(ratio_i)
        raw_pct[obj["name"]] = ((vc - vb) / abs(vb)) * 100
        gain_pct[obj["name"]] = (ratio_i - 1) * 100
        if (
            isinstance(max_regression_percent, (int, float))
            and max_regression_percent > 0
        ):
            regression = (1 - ratio_i) * 100
            if regression > max_regression_percent:
                violated.append({"name": obj["name"], "regressionPct": regression})
    if weight_sum <= 0:
        return None
    ratio = math.exp(log_sum / weight_sum)
    return {
        "ratio": ratio,
        "deltaPct": (ratio - 1) * 100,
        "perObjectiveGainPct": gain_pct,
        "perObjectiveRawPct": raw_pct,
        "violatedFloors": violated,
    }


def find_valid_baseline(candidates, objectives):
    for c in candidates:
        if has_valid_objectives(c["values"], objectives):
            return c
    return None


def find_geomean_best(candidates, objectives, max_regression_percent=None):
    baseline = find_valid_baseline(candidates, objectives)
    if baseline is None:
        return None
    best = baseline
    best_score = compute_geomean_score(
        baseline["values"], baseline["values"], objectives, max_regression_percent
    )
    if best_score is None:
        return None
    for c in candidates:
        sc = compute_geomean_score(
            c["values"], baseline["values"], objectives, max_regression_percent
        )
        if not sc or sc["violatedFloors"]:
            continue
        if sc["ratio"] > best_score["ratio"]:
            best, best_score = c, sc
    return {"baseline": baseline, "best": best, "score": best_score}


def _fmt_pct(p: float) -> str:
    rounded = round(p, 2)
    if float(rounded).is_integer():
        return f"{int(rounded)}%"
    return f"{rounded:.2f}%"


def compute_geomean_min_delta_percent(objectives) -> float:
    weight_sum = sum(_obj_weight(o) for o in objectives)
    if weight_sum <= 0:
        return 0.0
    variance = 0.0
    for obj in objectives:
        delta = obj.get("minDeltaPercent")
        if not (isinstance(delta, (int, float)) and math.isfinite(delta) and delta > 0):
            continue
        term = (_obj_weight(obj) / weight_sum) * math.log(1 + delta / 100)
        variance += term * term
    if variance <= 0:
        return 0.0
    return (math.exp(math.sqrt(variance)) - 1) * 100


def classify_geomean_candidate(
    candidate, existing_kept, objectives, max_regression_percent=None, keep_on_tie=False
):
    if not has_valid_objectives(candidate, objectives):
        return {
            "status": "discard",
            "score": None,
            "reason": "invalid or zero objective value",
        }
    best_so_far = find_geomean_best(existing_kept, objectives, max_regression_percent)
    if best_so_far is None:
        self_score = compute_geomean_score(candidate, candidate, objectives, None)
        return {"status": "keep", "score": self_score}
    score = compute_geomean_score(
        candidate, best_so_far["baseline"]["values"], objectives, max_regression_percent
    )
    if score is None:
        return {"status": "discard", "score": None, "reason": "invalid objective ratio"}
    if score["violatedFloors"]:
        desc = ", ".join(
            f"{f['name']} (-{f['regressionPct']:.1f}%)" for f in score["violatedFloors"]
        )
        return {
            "status": "discard",
            "score": score,
            "reason": f"exceeded max regression floor: {desc}",
        }
    improvement_pct = ((score["ratio"] / best_so_far["score"]["ratio"]) - 1) * 100
    min_delta = compute_geomean_min_delta_percent(objectives)
    if score["ratio"] > best_so_far["score"]["ratio"] and (
        min_delta <= 0 or improvement_pct >= min_delta
    ):
        return {"status": "keep", "score": score}
    if keep_on_tie and abs(improvement_pct) < 1e-6:
        return {"status": "keep", "score": score}
    if improvement_pct > 0:
        reason = f"geo-mean gain +{improvement_pct:.2f}% below effective min_delta_percent ({_fmt_pct(min_delta)})"
    elif abs(improvement_pct) < 1e-6:
        bs = best_so_far["score"]["deltaPct"]
        reason = f"geo-mean tied best ({'+' if bs >= 0 else ''}{bs:.1f}%; pass keep_on_tie: true to keep)"
    else:
        s, bs = score["deltaPct"], best_so_far["score"]["deltaPct"]
        reason = (
            f"geo-mean {'+' if s >= 0 else ''}{s:.1f}% did not beat best "
            f"({'+' if bs >= 0 else ''}{bs:.1f}%)"
        )
    return {"status": "discard", "score": score, "reason": reason}


def dominates(a, b, objectives) -> bool:
    strictly_better = False
    for obj in objectives:
        va, vb = a.get(obj["name"]), b.get(obj["name"])
        if va is None or vb is None or not math.isfinite(va) or not math.isfinite(vb):
            return False
        if not _is_at_least_as_good(va, vb, obj["direction"]):
            return False
        if _is_strictly_better(va, vb, obj["direction"]):
            strictly_better = True
    return strictly_better


def classify_candidate(candidate, current_frontier, objectives, keep_on_tie=False):
    if not has_valid_objectives(candidate, objectives):
        return {
            "status": "discard",
            "dominatedBy": [],
            "isTie": False,
            "reason": "invalid or zero objective value",
        }
    dominated_by = [
        e["run"]
        for e in current_frontier
        if dominates(e["values"], candidate, objectives)
    ]
    if dominated_by:
        runs = ", ".join(f"#{n}" for n in dominated_by)
        return {
            "status": "discard",
            "dominatedBy": dominated_by,
            "isTie": False,
            "reason": f"dominated by frontier run{'s' if len(dominated_by) > 1 else ''} {runs}",
        }
    if not keep_on_tie:
        tied = [
            e
            for e in current_frontier
            if all(
                e["values"].get(o["name"]) == candidate.get(o["name"])
                for o in objectives
            )
        ]
        if tied:
            runs = ", ".join(f"#{t['run']}" for t in tied)
            return {
                "status": "discard",
                "dominatedBy": [t["run"] for t in tied],
                "isTie": True,
                "reason": (
                    f"exact tie with frontier run{'s' if len(tied) > 1 else ''} {runs} "
                    f"(pass keep_on_tie: true to keep)"
                ),
            }
        if (
            any((o.get("minDeltaPercent") or 0) > 0 for o in objectives)
            and current_frontier
        ):

            def clears_noise(existing):
                for obj in objectives:
                    vc, ve = candidate[obj["name"]], existing[obj["name"]]
                    if not _is_strictly_better(vc, ve, obj["direction"]):
                        continue
                    min_pct = obj.get("minDeltaPercent") or 0
                    if min_pct <= 0 or ve == 0:
                        return True
                    if abs(vc - ve) / abs(ve) * 100 >= min_pct:
                        return True
                return False

            within = [e for e in current_frontier if not clears_noise(e["values"])]
            if within:
                runs = ", ".join(f"#{w['run']}" for w in within)
                return {
                    "status": "discard",
                    "dominatedBy": [w["run"] for w in within],
                    "isTie": True,
                    "reason": (
                        f"within min_delta_percent noise margin of frontier run"
                        f"{'s' if len(within) > 1 else ''} {runs}"
                    ),
                }
    dominated_runs = [
        e["run"]
        for e in current_frontier
        if dominates(candidate, e["values"], objectives)
    ]
    return {"status": "keep", "dominatedRuns": dominated_runs}


def compute_pareto_frontier(candidates, objectives):
    frontier = []
    for c in candidates:
        if not has_valid_objectives(c["values"], objectives):
            continue
        verdict = classify_candidate(c["values"], frontier, objectives, False)
        if verdict["status"] == "keep":
            pruned = set(verdict.get("dominatedRuns", []))
            frontier = [f for f in frontier if f["run"] not in pruned] + [c]
    champions = {}
    for obj in objectives:
        best = None
        for pt in frontier:
            if best is None or _is_strictly_better(
                pt["values"][obj["name"]], best["values"][obj["name"]], obj["direction"]
            ):
                best = pt
        if best is not None:
            champions[obj["name"]] = best
    return {
        "objectives": list(objectives),
        "frontier": frontier,
        "champions": champions,
    }


def find_crossover_pair(pf):
    entries = list(pf["champions"].items())
    for i in range(len(entries)):
        for j in range(i + 1, len(entries)):
            (obj_a, cand_a), (obj_b, cand_b) = entries[i], entries[j]
            if cand_a["run"] != cand_b["run"]:
                return {
                    "left": cand_a,
                    "leftObjective": obj_a,
                    "right": cand_b,
                    "rightObjective": obj_b,
                }
    return None


# ---------------------------------------------------------------------------
# jsonl reconstruction (port of jsonl.ts + projection.ts helpers)
# ---------------------------------------------------------------------------


def _is_number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def infer_metric_unit(name: str) -> str:
    if name.endswith("µs"):
        return "µs"
    if name.endswith("_ms"):
        return "ms"
    if name.endswith("_s") or name.endswith("_sec"):
        return "s"
    if name.endswith("_kb"):
        return "kb"
    if name.endswith("_mb"):
        return "mb"
    return ""


def parse_jsonl_entry(line: str):
    try:
        value = json.loads(line)
    except Exception:
        return None
    return value if isinstance(value, dict) else None


def _objectives_from(value):
    if not isinstance(value, list):
        return []
    out = []
    for item in value:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        if not isinstance(name, str) or not name.strip():
            continue
        obj = {
            "name": name.strip(),
            "unit": item.get("unit") if isinstance(item.get("unit"), str) else "",
            "direction": "higher" if item.get("direction") == "higher" else "lower",
        }
        w = item.get("weight")
        if _is_number(w) and w > 0:
            obj["weight"] = w
        # Deliberate fix vs pi 2.4 (whose objectivesFrom drops it): noise guards
        # must survive a reload, otherwise a stateless engine loses them entirely.
        md = item.get("minDeltaPercent")
        if _is_number(md) and md > 0:
            obj["minDeltaPercent"] = md
        out.append(obj)
    return out


def reconstruct_jsonl_state(text: str) -> dict:
    state = {
        "name": None,
        "metricName": "metric",
        "metricUnit": "",
        "bestDirection": "lower",
        "objectives": [],
        "selectionStrategy": None,
        "maxRegressionPercent": None,
        "hasMaxRegression": False,
        "maxIterations": None,
        "hasMaxIterations": False,
        "experimentTimeGoalSeconds": None,
        "objectiveWeights": None,
        "objectiveDirections": None,
        "currentSegment": 0,
        "results": [],
        "secondaryMetrics": [],
        "_malformed": 0,
        "_hookEntries": 0,
    }
    segment = 0
    for line in text.split("\n"):
        if not line.strip():
            continue
        entry = parse_jsonl_entry(line)
        if entry is None:
            state["_malformed"] += 1
            continue
        if entry.get("type") == "hook":
            state["_hookEntries"] += 1
            continue
        if entry.get("type") == "config":
            should_reset = entry.get("resetBaseline") is not False
            if isinstance(entry.get("name"), str):
                state["name"] = entry["name"]
            if isinstance(entry.get("metricName"), str):
                state["metricName"] = entry["metricName"]
            if isinstance(entry.get("metricUnit"), str):
                state["metricUnit"] = entry["metricUnit"]
            if entry.get("bestDirection") in ("lower", "higher"):
                state["bestDirection"] = entry["bestDirection"]
            if isinstance(entry.get("objectives"), list):
                state["objectives"] = _objectives_from(entry["objectives"])
            if entry.get("selectionStrategy") in ("geomean", "pareto"):
                state["selectionStrategy"] = entry["selectionStrategy"]
                w = entry.get("objectiveWeights")
                state["objectiveWeights"] = (
                    {k: v for k, v in w.items() if _is_number(v)}
                    if isinstance(w, dict)
                    else None
                ) or None
                d = entry.get("objectiveDirections")
                state["objectiveDirections"] = (
                    {k: v for k, v in d.items() if v in ("lower", "higher")}
                    if isinstance(d, dict)
                    else None
                ) or None
            if (
                entry.get("maxRegressionPercent") is None
                and "maxRegressionPercent" in entry
            ):
                state["maxRegressionPercent"] = None
                state["hasMaxRegression"] = True
            elif (
                _is_number(entry.get("maxRegressionPercent"))
                and entry["maxRegressionPercent"] > 0
            ):
                state["maxRegressionPercent"] = entry["maxRegressionPercent"]
                state["hasMaxRegression"] = True
            if entry.get("maxIterations") is None and "maxIterations" in entry:
                state["maxIterations"] = None
                state["hasMaxIterations"] = True
            elif _is_number(entry.get("maxIterations")) and entry["maxIterations"] > 0:
                state["maxIterations"] = entry["maxIterations"]
                state["hasMaxIterations"] = True
            etg = entry.get("experimentTimeGoalSeconds")
            if _is_number(etg) and etg > 0:
                state["experimentTimeGoalSeconds"] = etg
            if should_reset:
                if state["results"]:
                    state["secondaryMetrics"] = []
                    segment += 1
                state["currentSegment"] = segment
            continue
        if entry.get("type") == "ignore" and isinstance(entry.get("run"), (int, float)):
            target = next(
                (r for r in state["results"] if r["run"] == entry["run"]), None
            )
            if target is not None:
                target["ignored"] = True
                target["ignoreReason"] = (
                    entry.get("reason")
                    if isinstance(entry.get("reason"), str)
                    else None
                )
            continue
        if entry.get("type") == "unignore" and isinstance(
            entry.get("run"), (int, float)
        ):
            target = next(
                (r for r in state["results"] if r["run"] == entry["run"]), None
            )
            if target is not None:
                target["ignored"] = False
                target["ignoreReason"] = None
            continue
        if not isinstance(entry.get("run"), (int, float)):
            continue
        metrics_raw = entry.get("metrics")
        metrics = (
            {k: v for k, v in metrics_raw.items() if _is_number(v)}
            if isinstance(metrics_raw, dict)
            else {}
        )
        run = {
            "run": entry["run"],
            "commit": entry.get("commit")
            if isinstance(entry.get("commit"), str)
            else "",
            "metric": entry.get("metric") if _is_number(entry.get("metric")) else 0,
            "metrics": metrics,
            "status": entry.get("status")
            if entry.get("status") in ("discard", "crash", "checks_failed")
            else "keep",
            "description": entry.get("description")
            if isinstance(entry.get("description"), str)
            else "",
            "timestamp": entry.get("timestamp")
            if _is_number(entry.get("timestamp"))
            else 0,
            "segment": segment,
            "confidence": entry.get("confidence")
            if _is_number(entry.get("confidence"))
            else None,
            "asi": entry.get("asi") if isinstance(entry.get("asi"), dict) else None,
            "timing": parse_timing(entry.get("timing")),
            "metricName": state["metricName"],
            "metricUnit": state["metricUnit"],
            "direction": state["bestDirection"],
        }
        state["results"].append(run)
        for name in metrics:
            if not any(m["name"] == name for m in state["secondaryMetrics"]):
                state["secondaryMetrics"].append(
                    {"name": name, "unit": infer_metric_unit(name)}
                )
    return state


def first_successful_run(runs, segment):
    for r in runs:
        if (
            not r.get("ignored")
            and r.get("segment") == segment
            and r.get("status") == "keep"
            and _is_number(r.get("metric"))
        ):
            return r
    return None


def first_comparable_baseline(runs, metric_name, metric_unit, direction):
    for r in runs:
        if (
            r.get("ignored")
            or r.get("status") != "keep"
            or not _is_number(r.get("metric"))
        ):
            continue
        if (
            r.get("metricName") == metric_name
            and r.get("metricUnit") == metric_unit
            and r.get("direction") == direction
        ):
            return r
    return None


def current_results(results, segment):
    return [r for r in results if r.get("segment") == segment]


def find_baseline_metric(results, segment):
    r = first_successful_run(results, segment)
    return r["metric"] if r else None


def find_best_metric(results, segment, direction):
    kept = [
        r["metric"]
        for r in current_results(results, segment)
        if not r.get("ignored") and r.get("status") == "keep"
    ]
    if not kept:
        return None
    return min(kept) if direction == "lower" else max(kept)


def find_baseline_secondary(results, segment, known_metrics=None):
    cur = [
        r
        for r in current_results(results, segment)
        if r.get("status") in ("keep", "discard")
    ]
    baseline = first_successful_run(cur, segment)
    base = dict(baseline["metrics"]) if baseline else {}
    if known_metrics:
        for sm in known_metrics:
            if sm["name"] not in base:
                for r in cur:
                    if sm["name"] in r.get("metrics", {}):
                        base[sm["name"]] = r["metrics"][sm["name"]]
                        break
    return base


def compute_confidence(results, segment, direction):
    cur = [
        r
        for r in current_results(results, segment)
        if r.get("status") in ("keep", "discard")
        and _is_number(r.get("metric"))
        and r["metric"] > 0
    ]
    if len(cur) < 3:
        return None
    values = [r["metric"] for r in cur]
    med = median(values)
    mad = median([abs(v - med) for v in values])
    steps = [abs(values[i] - values[i - 1]) for i in range(1, len(values))]
    steps = [d for d in steps if d > 0]
    step_median = median(steps) if steps else 0.0
    noise = (
        min(mad, step_median) if (mad > 0 and step_median > 0) else (mad or step_median)
    )
    if not noise:
        return None
    baseline = find_baseline_metric(results, segment)
    if baseline is None:
        return None
    best_kept = None
    prev_best = None
    for r in cur:
        if r.get("status") == "keep" and r["metric"] > 0:
            if best_kept is None:
                best_kept = r["metric"]
            elif is_better(r["metric"], best_kept, direction):
                prev_best = best_kept
                best_kept = r["metric"]
    if best_kept is None or best_kept == baseline:
        return None
    reference = prev_best if prev_best is not None else baseline
    return abs(best_kept - reference) / noise


HIGHER_IS_BETTER_RE = re.compile(
    r"(^|[\s_\-.])(tps|tok_?s|throughput|ops|qps|rps|fps|bw|bandwidth|gbps|gbs|tbs|hit_?rate|"
    r"accept(ance)?|acc(uracy)?|score|f1|pass_?rate|speedup|util(ization)?)($|[\s_\-.])|tok/s",
    re.I,
)
LOWER_IS_BETTER_RE = re.compile(
    r"(^|[\s_\-.])((us|ms|sec|s|latency|lat|ttft|itl|tpot|time|duration|kb|mb|gb|mib|gib|bytes|"
    r"mem|vram|hbm|rss|spill(s)?|stall(s)?|loss|err(or)?|ppl|perplexity|brier|kl))($|[\s_\-.])|µs",
    re.I,
)


def resolve_secondary_direction(sm, fallback):
    if sm.get("direction") in ("lower", "higher"):
        return sm["direction"]
    haystack = f"{sm.get('name', '')} {sm.get('unit', '')}".strip()
    if HIGHER_IS_BETTER_RE.search(haystack):
        return "higher"
    if LOWER_IS_BETTER_RE.search(haystack):
        return "lower"
    return fallback


def project_log(text: str) -> dict:
    st = reconstruct_jsonl_state(text)
    cur = current_results(st["results"], st["currentSegment"])
    counts = {
        "total": len(cur),
        "keep": 0,
        "discard": 0,
        "crash": 0,
        "checks_failed": 0,
    }
    for r in cur:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    base_run = first_successful_run(cur, st["currentSegment"])
    baseline = (
        {
            "run": base_run["run"],
            "metric": base_run["metric"],
            "metrics": dict(base_run["metrics"]),
        }
        if base_run
        else None
    )
    first_run = first_comparable_baseline(
        st["results"], st["metricName"], st["metricUnit"], st["bestDirection"]
    )
    first_baseline = (
        {
            "run": first_run["run"],
            "segment": first_run["segment"],
            "metric": first_run["metric"],
        }
        if first_run
        else None
    )
    best_run = None
    for r in cur:
        if (
            r.get("status") == "keep"
            and _is_number(r.get("metric"))
            and r["metric"] > 0
        ):
            if best_run is None or is_better(
                r["metric"], best_run["metric"], st["bestDirection"]
            ):
                best_run = r
    best = None
    if best_run:
        best = {
            "run": best_run["run"],
            "metric": best_run["metric"],
            "metrics": dict(best_run["metrics"]),
            "deltaPct": delta_percent(best_run["metric"], baseline["metric"])
            if baseline
            else None,
            "overallDeltaPct": (
                delta_percent(best_run["metric"], first_baseline["metric"])
                if first_baseline and first_baseline["segment"] != st["currentSegment"]
                else None
            ),
        }
    secondary = []
    for sm in st["secondaryMetrics"]:
        direction = resolve_secondary_direction(sm, st["bestDirection"])
        bv = baseline["metrics"].get(sm["name"]) if baseline else None
        val = best["metrics"].get(sm["name"]) if best else None
        secondary.append(
            {
                "name": sm["name"],
                "unit": sm.get("unit", ""),
                "direction": direction,
                "baseline": bv,
                "best": val,
                "deltaPct": delta_percent(val, bv)
                if (bv is not None and val is not None)
                else None,
                "better": (
                    is_better(val, bv, direction)
                    if (bv is not None and val is not None and val != bv)
                    else None
                ),
            }
        )
    learnings = []
    for r in cur:
        asi = r.get("asi") or {}
        hyp = asi.get("hypothesis") if isinstance(asi.get("hypothesis"), str) else None
        learn = (
            asi.get("learning")
            if isinstance(asi.get("learning"), str)
            else (
                asi.get("prev_learning")
                if isinstance(asi.get("prev_learning"), str)
                else None
            )
        )
        if hyp or learn or r.get("status") == "keep":
            entry = {
                "run": r["run"],
                "status": r["status"],
                "description": r.get("description", ""),
            }
            if hyp:
                entry["hypothesis"] = hyp
            if learn:
                entry["learning"] = learn
            learnings.append(entry)
    return {
        "name": st["name"],
        "primary": {
            "name": st["metricName"],
            "unit": st["metricUnit"],
            "direction": st["bestDirection"],
        },
        "currentSegment": st["currentSegment"],
        "counts": counts,
        "baseline": baseline,
        "firstBaseline": first_baseline,
        "best": best,
        "secondary": secondary,
        "learnings": learnings,
        "runs": st["results"],
        "malformedLines": st.get("_malformed", 0),
    }


def project_objectives(state):
    objectives = state.get("objectives") or []
    if len(objectives) < 2:
        return None
    candidates = build_pareto_candidates(
        state["results"], state["currentSegment"], state["metricName"]
    )
    knee = find_geomean_best(candidates, objectives, state.get("maxRegressionPercent"))
    baseline = knee["baseline"] if knee else find_valid_baseline(candidates, objectives)
    selected = knee["best"] if knee else None

    def finite_or_none(v):
        return v if _is_number(v) else None

    def change(name, unit, direction, weight):
        base = finite_or_none(baseline["values"].get(name)) if baseline else None
        val = finite_or_none(selected["values"].get(name)) if selected else None
        comparable = base is not None and val is not None
        return {
            "name": name,
            "unit": unit,
            "direction": direction,
            "weight": weight,
            "baseline": base,
            "value": val,
            "deltaPct": delta_percent(val, base) if comparable else None,
            "better": (
                is_better(val, base, direction) if comparable and val != base else None
            ),
        }

    frontier_runs = []
    if state.get("selectionStrategy") == "pareto":
        frontier_runs = [
            c["run"]
            for c in compute_pareto_frontier(candidates, objectives)["frontier"]
        ]
    objective_names = {o["name"] for o in objectives}
    monitors = []
    defs = [
        {
            "name": state["metricName"],
            "unit": state["metricUnit"],
            "direction": state["bestDirection"],
        }
    ]
    defs += list(state.get("secondaryMetrics") or [])
    for d in defs:
        if d["name"] in objective_names:
            continue
        monitors.append(
            change(
                d["name"],
                d.get("unit", ""),
                resolve_secondary_direction(d, state["bestDirection"]),
                0,
            )
        )
    return {
        "strategy": state.get("selectionStrategy", "geomean"),
        "baselineRun": baseline["run"] if baseline else None,
        "kneeRun": selected["run"] if selected else None,
        "kneeDeltaPct": knee["score"]["deltaPct"] if knee else None,
        "frontierRuns": frontier_runs,
        "objectives": [
            change(o["name"], o.get("unit", ""), o["direction"], _obj_weight(o))
            for o in objectives
        ],
        "monitors": monitors,
    }


# ---------------------------------------------------------------------------
# config file (.auto/config.json) — pi readConfig/writeConfigPatch etc.
# ---------------------------------------------------------------------------


def read_config(cwd: Path) -> dict:
    path = session_file_path(cwd, "config")
    try:
        if not path.exists():
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def write_config_patch(cwd: Path, patch: dict) -> dict:
    path = session_file_path(cwd, "config")
    ensure_parent(path)
    nxt = {**read_config(cwd), **patch}
    # pi: maxIterations null becomes undefined (dropped on serialize)
    if patch.get("maxIterations") is None and "maxIterations" in patch:
        nxt.pop("maxIterations", None)
    path.write_text(json.dumps(nxt, indent=2) + "\n", encoding="utf-8")
    return nxt


def read_max_experiments(cwd: Path):
    v = read_config(cwd).get("maxIterations")
    return int(v) if _is_number(v) and v > 0 else None


def read_experiment_time_goal(cwd: Path) -> float:
    v = read_config(cwd).get("experimentTimeGoalSeconds")
    return v if _is_number(v) and v > 0 else DEFAULT_TIME_GOAL_SECONDS


def resolve_workdir(cwd: Path) -> Path:
    wd = read_config(cwd).get("workingDir")
    if not wd:
        return cwd
    p = Path(wd)
    return p if p.is_absolute() else (cwd / p).resolve()


def validate_workdir(cwd: Path):
    workdir = resolve_workdir(cwd)
    if _canon(workdir) == _canon(cwd):
        return None
    if not workdir.is_dir():
        return f'workingDir "{workdir}" (from .auto/config.json) does not exist.'
    if not workdir.is_dir():
        return f'workingDir "{workdir}" (from .auto/config.json) is not a directory.'
    return None


def refresh_config_limits(cwd: Path, state: dict) -> None:
    """Port of pi refreshConfigLimits, operating on a reconstructed state dict."""
    cfg = read_config(cwd)
    state["maxExperiments"] = read_max_experiments(cwd)
    if cfg.get("selectionStrategy") in ("geomean", "pareto"):
        state["selectionStrategy"] = cfg["selectionStrategy"]
    if cfg.get("maxRegressionPercent") is None and "maxRegressionPercent" in cfg:
        state["maxRegressionPercent"] = None
    elif (
        _is_number(cfg.get("maxRegressionPercent")) and cfg["maxRegressionPercent"] > 0
    ):
        state["maxRegressionPercent"] = cfg["maxRegressionPercent"]
    directions = cfg.get("objectiveDirections")
    if isinstance(directions, dict):
        primary_dir = directions.get(state["metricName"])
        if primary_dir in ("lower", "higher"):
            state["bestDirection"] = primary_dir
        for sm in state.get("secondaryMetrics", []):
            d = directions.get(sm["name"])
            if d in ("lower", "higher"):
                sm["direction"] = d
    weights = cfg.get("objectiveWeights")
    if isinstance(weights, dict):
        known: dict[str, dict] = {}
        known[state["metricName"]] = {
            "name": state["metricName"],
            "unit": state["metricUnit"],
            "direction": state["bestDirection"],
            "weight": 1,
        }
        for o in state.get("objectives") or []:
            known[o["name"]] = dict(o)
        for sm in state.get("secondaryMetrics", []):
            if sm["name"] not in known:
                known[sm["name"]] = {
                    "name": sm["name"],
                    "unit": sm.get("unit", ""),
                    "direction": resolve_secondary_direction(
                        sm, state["bestDirection"]
                    ),
                    "weight": 0,
                }
        next_active = []
        for name, definition in known.items():
            override_dir = (
                directions.get(name) if isinstance(directions, dict) else None
            )
            direction = (
                override_dir
                if override_dir in ("lower", "higher")
                else definition.get("direction", "lower")
            )
            w = weights.get(name)
            if _is_number(w):
                eff = w
            else:
                existing = next(
                    (o for o in (state.get("objectives") or []) if o["name"] == name),
                    None,
                )
                eff = (
                    _obj_weight(existing)
                    if existing
                    else (1 if name == state["metricName"] else 0)
                )
            if eff > 0:
                entry = dict(definition)
                entry["direction"] = direction
                entry["weight"] = eff
                next_active.append(entry)
        if len(next_active) >= 2:
            state["objectives"] = next_active
        elif len(next_active) == 1:
            state["objectives"] = []
            state["metricName"] = next_active[0]["name"]
            state["metricUnit"] = next_active[0].get("unit", "")
            state["bestDirection"] = next_active[0].get("direction", "lower")
    elif isinstance(directions, dict):
        for o in state.get("objectives") or []:
            d = directions.get(o["name"])
            if d in ("lower", "higher"):
                o["direction"] = d
    if not state.get("selectionStrategy"):
        state["selectionStrategy"] = "geomean"


def load_state(cwd: Path, workdir: Path) -> dict:
    text = ""
    log_path = session_file_path(workdir, "log")
    if log_path.exists():
        try:
            text = log_path.read_text(encoding="utf-8")
        except OSError:
            text = ""
    state = reconstruct_jsonl_state(text)
    # applyReconstructedState equivalents
    state.setdefault("selectionStrategy", None)
    if state.get("maxIterations") is not None:
        state["maxExperiments"] = state["maxIterations"]
    else:
        state["maxExperiments"] = None
    state["bestMetric"] = find_baseline_metric(
        state["results"], state["currentSegment"]
    )
    state["confidence"] = compute_confidence(
        state["results"], state["currentSegment"], state["bestDirection"]
    )
    refresh_config_limits(cwd, state)
    return state


def append_log(workdir: Path, entry: dict) -> None:
    path = session_file_path(workdir, "log")
    ensure_parent(path)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())


def config_entry_payload(state: dict, cwd: Path, starts_new_baseline: bool) -> dict:
    cfg = read_config(cwd)
    payload = {
        "name": state.get("name"),
        "metricName": state["metricName"],
        "metricUnit": state["metricUnit"],
        "bestDirection": state["bestDirection"],
        "selectionStrategy": state.get("selectionStrategy") or "geomean",
        "maxRegressionPercent": state.get("maxRegressionPercent"),
        "maxIterations": state.get("maxExperiments"),
        "experimentTimeGoalSeconds": read_experiment_time_goal(cwd),
    }
    if len(state.get("objectives") or []) >= 2 or not starts_new_baseline:
        payload["objectives"] = state.get("objectives") or []
    if cfg.get("objectiveWeights"):
        payload["objectiveWeights"] = cfg["objectiveWeights"]
    if cfg.get("objectiveDirections"):
        payload["objectiveDirections"] = cfg["objectiveDirections"]
    if not starts_new_baseline:
        payload["resetBaseline"] = False
    return payload


# ---------------------------------------------------------------------------
# git exclusion + attempts (ports of session-log.ts / attempts.ts)
# ---------------------------------------------------------------------------


def ensure_auto_git_excluded(workdir: Path, auto_dir: str = AUTO_DIR) -> bool:
    try:
        dot_git = workdir / ".git"
        if not dot_git.exists():
            return False
        git_dir = dot_git
        if dot_git.is_file():
            m = re.match(r"gitdir:\s*(.+)", dot_git.read_text(encoding="utf-8").strip())
            if not m:
                return False
            git_dir = (workdir / m.group(1).strip()).resolve()
        common_file = git_dir / "commondir"
        target = (
            (git_dir / common_file.read_text(encoding="utf-8").strip()).resolve()
            if common_file.exists()
            else git_dir
        )
        info_dir = target / "info"
        info_dir.mkdir(parents=True, exist_ok=True)
        exclude_path = info_dir / "exclude"
        pattern = f"{auto_dir}/"
        existing = (
            exclude_path.read_text(encoding="utf-8") if exclude_path.exists() else ""
        )
        lines = [l.strip() for l in existing.splitlines()]
        if pattern in lines or auto_dir in lines:
            return True
        prefix = "\n" if existing and not existing.endswith("\n") else ""
        with exclude_path.open("a", encoding="utf-8") as f:
            f.write(f"{prefix}# pi-autoresearch local session files\n{pattern}\n")
        return True
    except Exception:
        return False


def git_exec(workdir: Path, args, timeout_s: float = GIT_STEP_TIMEOUT_MS / 1000.0):
    try:
        r = subprocess.run(
            ["git", *args],
            cwd=str(workdir),
            capture_output=True,
            text=True,
            timeout=timeout_s,
            errors="replace",
        )
        return r.returncode, r.stdout or "", r.stderr or ""
    except Exception as e:
        return -1, "", str(e)


def restore_attempt_command(sha: str) -> str:
    return f"git cherry-pick -n {sha}"


def _save_attempt(workdir: Path, run: int, status: str) -> str:
    git_exec(workdir, ["add", "-A", *CODE_PATHSPEC])
    code, _, _ = git_exec(workdir, ["diff", "--cached", "--quiet", *CODE_PATHSPEC])
    if code == 0:
        return ""
    code, tree, _ = git_exec(workdir, ["write-tree"])
    if code != 0:
        return ""
    code, sha, _ = git_exec(
        workdir,
        [
            "commit-tree",
            tree.strip(),
            "-p",
            "HEAD",
            "-m",
            f"autoresearch #{run} {status} (not kept)",
        ],
    )
    sha = sha.strip() if code == 0 else ""
    if not sha:
        return ""
    git_exec(workdir, ["update-ref", f"{ATTEMPT_REF_PREFIX}/{run}", sha])
    return sha[:7]


def _discard_uncommitted_code(workdir: Path) -> str:
    steps = [
        ["reset", "-q", "HEAD", *CODE_PATHSPEC],
        ["checkout", *CODE_PATHSPEC],
        ["clean", "-fdq", *SESSION_FILE_CLEAN_EXCLUDES],
    ]
    for step in steps:
        code, out, err = git_exec(workdir, step)
        if code != 0:
            return f"git {step[0]}: {(out + err).strip()[:200]}"
    return ""


def restore_last_kept_code(workdir: Path, run: int, status: str) -> str:
    try:
        code, out, _ = git_exec(workdir, ["rev-parse", "--is-inside-work-tree"])
        if code != 0 or out.strip() != "true":
            return ""
        attempt = _save_attempt(workdir, run, status)
        failure = _discard_uncommitted_code(workdir)
        if failure:
            return f"\n⚠️ Git revert failed: {failure}"
        if attempt:
            return (
                f"\n📝 Git: reverted to the last kept code ({status}). "
                f"Attempt saved: `{restore_attempt_command(attempt)}` brings it back."
            )
        return f"\n📝 Git: reverted to the last kept code ({status})."
    except Exception as e:
        return f"\n⚠️ Git revert failed: {e}"


# ---------------------------------------------------------------------------
# hooks (port of hooks.ts) — stdout is delivered inline in tool results
# ---------------------------------------------------------------------------


def _truncate_hook_stdout(data: bytes) -> str:
    if len(data) <= HOOK_STDOUT_MAX_BYTES:
        return data.decode("utf-8", errors="replace")
    cut = data[:HOOK_STDOUT_MAX_BYTES]
    nl = cut.rfind(b"\n")
    if nl >= 0:
        cut = cut[: nl + 1]
    else:
        # trim at last complete UTF-8 char
        cut = cut.decode("utf-8", errors="ignore").encode("utf-8")
    return (
        cut.decode("utf-8", errors="replace")
        + "\n…[truncated: hook stdout exceeded 8KB]"
    )


def is_executable_file(path: Path) -> bool:
    try:
        if path.suffix == ".sh" and os.name == "nt":
            return path.is_file()
        return path.is_file() and os.access(path, os.X_OK)
    except OSError:
        return False


def _bash_executable() -> str | None:
    override = os.environ.get("AUTORESEARCH_BASH")
    if override:
        resolved = shutil.which(override) or (
            override if os.path.isfile(override) else None
        )
        if resolved:
            return resolved
    if os.name == "nt":
        # Prefer Git Bash over WSL's bash.exe: measure/checks scripts routinely
        # call Windows binaries (e.g. python) with Windows paths, which fail
        # under WSL bash (exit 127). WSL bash remains the fallback via PATH.
        candidates = []
        for var in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
            base = os.environ.get(var)
            if base:
                candidates += [
                    os.path.join(base, "Git", "bin", "bash.exe"),
                    os.path.join(base, "Git", "usr", "bin", "bash.exe"),
                    os.path.join(base, "Programs", "Git", "bin", "bash.exe"),
                ]
        userprofile = os.environ.get("USERPROFILE", "")
        if userprofile:
            candidates += [
                os.path.join(
                    userprofile, "scoop", "apps", "git", "current", "bin", "bash.exe"
                ),
                os.path.join(
                    userprofile,
                    "scoop",
                    "apps",
                    "git",
                    "current",
                    "usr",
                    "bin",
                    "bash.exe",
                ),
            ]
        for candidate in candidates:
            if os.path.isfile(candidate):
                return candidate
    return shutil.which("bash")


def run_hook(payload: dict) -> dict:
    script = hook_script_path(Path(payload["cwd"]), payload["event"])
    not_fired = {
        "fired": False,
        "stdout": "",
        "stderr": "",
        "exitCode": None,
        "timedOut": False,
        "durationMs": 0,
    }
    if not is_executable_file(script):
        return not_fired
    t0 = time.monotonic()
    bash = _bash_executable() or "bash"
    try:
        r = subprocess.run(
            [bash, str(script)],
            cwd=payload["cwd"],
            input=json.dumps(payload).encode("utf-8"),
            capture_output=True,
            timeout=HOOK_TIMEOUT_S,
        )
        return {
            "fired": True,
            "stdout": _truncate_hook_stdout(r.stdout or b""),
            "stderr": (r.stderr or b"").decode("utf-8", errors="replace"),
            "exitCode": r.returncode,
            "timedOut": False,
            "durationMs": int((time.monotonic() - t0) * 1000),
        }
    except subprocess.TimeoutExpired:
        return {
            "fired": True,
            "stdout": "",
            "stderr": "",
            "exitCode": None,
            "timedOut": True,
            "durationMs": int((time.monotonic() - t0) * 1000),
        }
    except Exception as e:
        return {
            "fired": True,
            "stdout": "",
            "stderr": str(e),
            "exitCode": None,
            "timedOut": False,
            "durationMs": int((time.monotonic() - t0) * 1000),
        }


def steer_message_for(stage: str, result: dict):
    if not result.get("fired"):
        return None
    if result.get("timedOut"):
        return f"[{stage} hook timed out after {HOOK_TIMEOUT_S}s]"
    if result.get("exitCode") != 0:
        parts = [f"[{stage} hook exited {result.get('exitCode')}]"]
        err = (result.get("stderr") or "").strip()
        out = (result.get("stdout") or "").strip()
        if err:
            parts.append(err)
        if out:
            parts.append(out)
        return "\n".join(parts)
    out = (result.get("stdout") or "").strip()
    return out or None


def has_config_header(text: str) -> bool:
    for line in text.split("\n"):
        entry = parse_jsonl_entry(line) if line.strip() else None
        if entry and entry.get("type") == "config":
            return True
    return False


def fire_hook(payload: dict, workdir: Path):
    result = run_hook(payload)
    if result.get("fired"):
        log_path = session_file_path(workdir, "log")
        try:
            text = log_path.read_text(encoding="utf-8") if log_path.exists() else ""
            if text and has_config_header(text):
                entry = {
                    "type": "hook",
                    "stage": payload["event"],
                    "exit_code": result.get("exitCode"),
                    "duration_ms": result.get("durationMs"),
                    "stdout_bytes": len((result.get("stdout") or "").encode("utf-8")),
                    "timed_out": bool(result.get("timedOut")),
                }
                with log_path.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(entry) + "\n")
        except OSError:
            pass
    return steer_message_for(payload["event"], result)


def build_session_snapshot(state: dict) -> dict:
    return {
        "metric_name": state["metricName"],
        "metric_unit": state["metricUnit"],
        "direction": state["bestDirection"],
        "baseline_metric": find_baseline_metric(
            state["results"], state["currentSegment"]
        ),
        "best_metric": find_best_metric(
            state["results"], state["currentSegment"], state["bestDirection"]
        ),
        "run_count": len(state["results"]),
        "goal": state.get("name") or "",
    }


def read_last_run(workdir: Path):
    log_path = session_file_path(workdir, "log")
    if not log_path.exists():
        return None
    try:
        lines = log_path.read_text(encoding="utf-8").split("\n")
    except OSError:
        return None
    for line in reversed(lines):
        if not line.strip():
            continue
        entry = parse_jsonl_entry(line)
        if entry and isinstance(entry.get("run"), (int, float)):
            return entry
    return None


# ---------------------------------------------------------------------------
# tips (port of tips.ts, throttled coaching)
# ---------------------------------------------------------------------------


def select_experiment_tips(ctx: dict) -> list[str]:
    tips: list[str] = []
    goal_secs = ctx.get("timeGoalSeconds") or DEFAULT_TIME_GOAL_SECONDS
    if not (_is_number(goal_secs) and goal_secs > 0):
        goal_secs = DEFAULT_TIME_GOAL_SECONDS
    slow_count = ctx.get("slowRunCount", 1)
    if ctx["durationSeconds"] > goal_secs and (slow_count <= 1 or slow_count % 3 == 0):
        mins = f"{ctx['durationSeconds'] / 60:.1f}"
        goal_mins = (
            f"{goal_secs / 60:.0f}" if goal_secs % 60 == 0 else f"{goal_secs / 60:.1f}"
        )
        pole_note = (
            f" Longest pole: {ctx['longestPole']}." if ctx.get("longestPole") else ""
        )
        marker_note = (
            ""
            if ctx.get("hasCustomTimingSpans")
            else " Consider adding `TIMING start <stage>` / `TIMING end <stage>` markers in "
            "`.auto/measure.sh` to pinpoint where time goes."
        )
        tips.append(
            f"⏱️ Slow run ({mins}m > {goal_mins}m target): optimize `.auto/measure.sh` to reach "
            f"benchmarkable signal faster (or raise `experimentTimeGoalSeconds` in "
            f"`.auto/config.json`).{pole_note}{marker_note}"
        )
    if (
        ctx["status"] == "keep"
        and ctx.get("hasPriorDiscards")
        and not ctx.get("limitReached")
    ):
        tips.append(
            "↻ New keep: if this discovery invalidates a prior discard's assumption, weigh a "
            "targeted retry (pass `revisits_run`); otherwise move on without reviving unchanged discards."
        )
    crossover = ctx.get("crossover")
    if crossover and not ctx.get("limitReached"):
        ba, bb = (
            frontier_branch_name(crossover["left"]["run"]),
            frontier_branch_name(crossover["right"]["run"]),
        )
        tips.append(
            f"🧬 Pareto frontier specialists: #{crossover['left']['run']} "
            f"(best {crossover['leftObjective']}, branch `{ba}`) & #{crossover['right']['run']} "
            f"(best {crossover['rightObjective']}, branch `{bb}`) — run `git diff {ba}..{bb}` to combine both wins."
        )
    if ctx["status"] == "keep" and ctx.get("secondaryRegressions"):
        lst = ", ".join(
            f"{r['name']} ({'+' if r['deltaPct'] > 0 else ''}{r['deltaPct']:.1f}%)"
            for r in ctx["secondaryRegressions"]
        )
        tips.append(
            f"⚖️ Secondary tradeoff on keep: {lst} regressed >=5% vs baseline — verify this tradeoff is acceptable."
        )
    if (ctx.get("consecutiveCrashes") or 0) >= 2:
        log_ref = ctx.get("checksLogPath") or ctx.get("fullOutputPath")
        hint = f" Read `{log_ref}` directly instead of guessing." if log_ref else ""
        tips.append(
            f"🔎 {ctx['consecutiveCrashes']} consecutive crashes/check failures.{hint}"
        )
    nonkeep = ctx.get("consecutiveNonKeep") or 0
    if 2 <= nonkeep < LONG_STREAK_THRESHOLD:
        if ctx.get("hasIdeas"):
            tips.append(
                f"💡 {nonkeep} consecutive non-keep runs: consider reading `.auto/ideas.md` for fresh "
                f"directions and pruning/updating it with what you just learned."
            )
        else:
            tips.append(
                f"💡 {nonkeep} consecutive non-keep runs: consider maintaining `.auto/ideas.md` with "
                f"hypotheses and dead-ends so you don't repeat work."
            )
    if nonkeep >= LONG_STREAK_THRESHOLD:
        tips.append(
            f"🧭 {nonkeep} consecutive non-keep runs: capture what you learned (append a short note to "
            f"`.auto/ideas.md` or pass `prev_learning` on your next `experiment`), then try something "
            f"structurally different. The tree is already on the last kept code."
        )
    seg_count = ctx.get("segmentCount") or 0
    if seg_count > 0 and seg_count % 10 == 0 and not ctx.get("limitReached"):
        tips.append(
            f"🎯 Periodic check (#{seg_count}): remember — do not overfit to the benchmark. Favor "
            f"general, principled improvements that help real workloads over benchmark-specific shortcuts."
        )
    missing = ctx.get("missingParams") or []
    if missing and (seg_count <= 2 or seg_count % 5 == 0):
        tips.append(
            f"💡 Tip: optional experiment params {', '.join(missing)} (plus keep_on_tie, revisits_run, "
            f"asi) preserve structured learnings across reverts & compactions."
        )
    return tips


# ---------------------------------------------------------------------------
# subprocess runner with tee (port of pi experiment spawn)
# ---------------------------------------------------------------------------


def _kill_tree(pid: int) -> None:
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                capture_output=True,
                timeout=10,
            )
            return
        except Exception:
            pass
    try:
        os.killpg(pid, 15)
        time.sleep(0.5)
        try:
            os.killpg(pid, 9)
        except OSError:
            pass
    except OSError:
        pass


def run_command_tee(
    command: str,
    workdir: Path,
    timeout_ms: float,
    tee_path: Path,
    collector: TimingCollector,
):
    """Spawn via bash -c, tee merged stdout/stderr from byte 0 to tee_path.
    Returns (exit_code, timed_out, output_text, ended_ms)."""
    creationflags = 0
    start_new_session = False
    if os.name == "nt":
        creationflags = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        start_new_session = True
    timed_out = False
    chunks: list[bytes] = []
    total_bytes = 0
    tee_path.parent.mkdir(parents=True, exist_ok=True)
    with open(tee_path, "wb") as tee:
        proc = subprocess.Popen(
            [_bash_executable() or "bash", "-c", command],
            cwd=str(workdir),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=start_new_session,
            creationflags=creationflags,
        )
        assert proc.stdout is not None
        deadline = None if timeout_ms <= 0 else time.monotonic() + timeout_ms / 1000.0
        exit_code = None
        try:
            while True:
                if deadline is not None and time.monotonic() > deadline:
                    timed_out = True
                    _kill_tree(proc.pid)
                    break
                chunk = (
                    proc.stdout.read1(65536)
                    if hasattr(proc.stdout, "read1")
                    else proc.stdout.read(65536)
                )
                if not chunk:
                    break
                tee.write(chunk)
                tee.flush()
                total_bytes += len(chunk)
                chunks.append(chunk)
                collector.feed_text(chunk.decode("utf-8", errors="replace"), now_ms())
            try:
                exit_code = proc.wait(timeout=10 if timed_out else None)
            except subprocess.TimeoutExpired:
                _kill_tree(proc.pid)
                try:
                    exit_code = proc.wait(timeout=10)
                except Exception:
                    exit_code = None
        except Exception:
            if proc.poll() is None:
                _kill_tree(proc.pid)
            raise
    ended_ms = now_ms()
    output = b"".join(chunks).decode("utf-8", errors="replace")
    # bounded memory note: full output also lives in tee_path; `output` may be
    # large for chatty benchmarks — callers slice tails from it.
    return exit_code, timed_out, output, ended_ms


def is_measure_command(command: str) -> bool:
    # Normalize Windows separators: agents on Windows may pass .\.auto\measure.sh
    cmd = command.strip().replace("\\", "/").replace("\\", "/").replace("\\", "/")
    cmd = re.sub(r"^(?:\w+=\S*\s+)+", "", cmd)
    prev = None
    while prev != cmd:
        prev = cmd
        cmd = re.sub(r"^(?:env|time|nice|nohup)(?:\s+-\S+(?:\s+\d+)?)*\s+", "", cmd)
    return (
        re.match(
            r"^(?:(?:bash|sh|source)\s+(?:-\w+\s+)*)?(?:/|\.{1,2}/|[\w.\-]+/)*"
            r"(?:autoresearch\.sh|\.auto/measure\.sh)(?:\s|$)",
            cmd,
        )
        is not None
    )


def temp_log_path(workdir: Path, kind: str) -> Path:
    tag = hashlib.sha256(str(workdir).encode("utf-8")).hexdigest()[:8]
    return Path(tempfile.gettempdir()) / f"autoresearch-{tag}-last-{kind}.log"


# ---------------------------------------------------------------------------
# tool: experiment_set
# ---------------------------------------------------------------------------


def tool_experiment_set(params: dict, cwd: Path) -> str:
    err = validate_workdir(cwd)
    if err:
        return f"❌ {err}"
    workdir = resolve_workdir(cwd)
    ensure_auto_git_excluded(workdir)
    state = load_state(cwd, workdir)
    changes: list[str] = []

    # 1. ignore / unignore (audit-preserving, entries appended unconditionally like pi)
    for item in params.get("ignore_runs") or []:
        if not isinstance(item, dict) or not isinstance(item.get("run"), int):
            continue
        run_no, reason = item["run"], str(item.get("reason") or "")
        if 1 <= run_no <= len(state["results"]):
            state["results"][run_no - 1]["ignored"] = True
            state["results"][run_no - 1]["ignoreReason"] = reason
        append_log(workdir, {"type": "ignore", "run": run_no, "reason": reason})
        changes.append(f"ignored #{run_no} ({reason})")
    for run_no in params.get("unignore_runs") or []:
        if not isinstance(run_no, int):
            continue
        if 1 <= run_no <= len(state["results"]):
            state["results"][run_no - 1]["ignored"] = False
            state["results"][run_no - 1]["ignoreReason"] = None
        append_log(workdir, {"type": "unignore", "run": run_no})
        changes.append(f"unignored #{run_no}")

    # 2. config patch
    cfg_patch: dict = {}
    if params.get("strategy") in ("geomean", "pareto"):
        state["selectionStrategy"] = params["strategy"]
        cfg_patch["selectionStrategy"] = params["strategy"]
        changes.append(f"strategy={params['strategy']}")
    if "max_regression_percent" in params:
        state["maxRegressionPercent"] = params["max_regression_percent"]
        cfg_patch["maxRegressionPercent"] = params["max_regression_percent"]
        changes.append(
            f"max_regression_percent={params['max_regression_percent'] if params['max_regression_percent'] is not None else 'off'}"
        )
    if "max_iterations" in params:
        state["maxExperiments"] = params["max_iterations"]
        cfg_patch["maxIterations"] = params["max_iterations"]
        changes.append(
            f"max_iterations={params['max_iterations'] if params['max_iterations'] is not None else 'unlimited'}"
        )
    if _is_number(params.get("time_goal_seconds")) and params["time_goal_seconds"] > 0:
        cfg_patch["experimentTimeGoalSeconds"] = params["time_goal_seconds"]
        changes.append(f"time_goal_seconds={params['time_goal_seconds']}")
    if isinstance(params.get("objective_weights"), dict):
        cfg_patch["objectiveWeights"] = {
            k: v for k, v in params["objective_weights"].items() if _is_number(v)
        }
        changes.append("objective_weights updated")
    if isinstance(params.get("objective_directions"), dict):
        cfg_patch["objectiveDirections"] = {
            k: v
            for k, v in params["objective_directions"].items()
            if v in ("lower", "higher")
        }
        changes.append("objective_directions updated")
    if cfg_patch:
        try:
            write_config_patch(cwd, cfg_patch)
        except OSError:
            pass

    # 3. session config update
    has_config_update = (
        params.get("name") is not None
        or params.get("metric_name") is not None
        or params.get("objectives") is not None
        or params.get("reset_baseline") is True
    )
    is_reinit = params.get("reset_baseline") is True or (
        len(state["results"]) > 0
        and (
            params.get("metric_name") is not None
            or params.get("objectives") is not None
        )
        and params.get("mode") is None
        and not params.get("ignore_runs")
        and not params.get("unignore_runs")
    )
    if has_config_update:
        if params.get("name") is not None:
            state["name"] = params["name"]
        objectives_param = params.get("objectives")
        if isinstance(objectives_param, list) and objectives_param:
            all_defs = []
            for o in objectives_param:
                if not isinstance(o, dict) or not str(o.get("name") or "").strip():
                    continue
                d = {
                    "name": str(o["name"]).strip(),
                    "unit": o.get("unit") if isinstance(o.get("unit"), str) else "",
                    "direction": "higher"
                    if o.get("direction") == "higher"
                    else "lower",
                    "weight": float(o["weight"]) if _is_number(o.get("weight")) else 1,
                }
                if (
                    _is_number(o.get("min_delta_percent"))
                    and o["min_delta_percent"] > 0
                ):
                    d["minDeltaPercent"] = o["min_delta_percent"]
                all_defs.append(d)
            active = [d for d in all_defs if d.get("weight", 1) > 0]
            state["objectives"] = active if len(active) >= 2 else []
            lead = active[0] if active else (all_defs[0] if all_defs else None)
            if lead:
                state["metricName"] = lead["name"]
                state["metricUnit"] = lead.get("unit", "")
                state["bestDirection"] = lead["direction"]
                state["secondaryMetrics"] = [
                    {
                        "name": d["name"],
                        "unit": d.get("unit", ""),
                        "direction": d["direction"],
                    }
                    for d in all_defs
                    if d["name"] != lead["name"]
                ]
        else:
            if params.get("metric_name") is not None:
                state["objectives"] = []
                state["metricName"] = params["metric_name"]
            if params.get("metric_unit") is not None:
                state["metricUnit"] = params["metric_unit"]
            if params.get("direction") in ("lower", "higher"):
                state["bestDirection"] = params["direction"]
        if is_reinit:
            state["currentSegment"] += 1
            state["bestMetric"] = None
            state["confidence"] = None
        refresh_config_limits(cwd, state)
        starts_new = is_reinit or len(state["results"]) == 0
        payload = config_entry_payload(state, cwd, starts_new)
        try:
            append_log(workdir, {"type": "config", **payload})
        except OSError as e:
            return f"⚠️ Failed to write .auto/log.jsonl: {e}"
    else:
        if cfg_patch:
            # settings-only snapshot (pi recordSettings): no new baseline segment
            refresh_config_limits(cwd, state)
            append_log(
                workdir, {"type": "config", **config_entry_payload(state, cwd, False)}
            )
        state["bestMetric"] = find_baseline_metric(
            state["results"], state["currentSegment"]
        )
        state["confidence"] = compute_confidence(
            state["results"], state["currentSegment"], state["bestDirection"]
        )

    # 4. lifecycle (recorded in .auto/config.json `mode`; enforced by experiment)
    mode = params.get("mode")
    hook_steer = None
    if mode == "paused":
        write_config_patch(cwd, {"mode": "paused"})
        _LOOP_WINDOWS.pop(_canon(workdir), None)
        changes.append("mode=paused")
    elif mode == "off":
        write_config_patch(cwd, {"mode": "off"})
        _LOOP_WINDOWS.pop(_canon(workdir), None)
        changes.append("mode=off")
    elif mode == "on" or has_config_update:
        write_config_patch(cwd, {"mode": "on"})
        key = _canon(workdir)
        if key not in _LOOP_WINDOWS:
            _LOOP_WINDOWS[key] = now_ms()
        if mode == "on":
            changes.append("mode=on")
        # announce_iteration: fire before-hook for the next iteration
        hook_steer = fire_hook(
            {
                "event": "before",
                "cwd": str(workdir),
                "next_run": len(state["results"]) + 1,
                "last_run": read_last_run(workdir),
                "session": build_session_snapshot(state),
            },
            workdir,
        )

    refresh_config_limits(cwd, state)
    eff_min_delta = (
        compute_geomean_min_delta_percent(state.get("objectives") or [])
        if len(state.get("objectives") or []) >= 2
        and state.get("selectionStrategy", "geomean") == "geomean"
        else 0
    )
    min_delta_note = (
        f" (effective geo-mean min_delta_percent: {eff_min_delta:.2f}%)"
        if eff_min_delta > 0
        else ""
    )
    if len(state.get("objectives") or []) >= 2:
        strat_label = (
            "weighted geo-mean Pareto knee"
            if state.get("selectionStrategy", "geomean") == "geomean"
            else "full Pareto frontier"
        )
        objs = ", ".join(
            f"{o['name']} ({o.get('unit') or 'unitless'}, {o.get('direction', 'lower')}"
            f"{', ' + str(o.get('weight', 1)) + '×' if (o.get('weight') or 1) != 1 else ''}"
            f"{', min Δ ' + str(o['minDeltaPercent']) + '%' if o.get('minDeltaPercent') else ''})"
            for o in state["objectives"]
        )
        objectives_summary = (
            f"\nMulti-objective ({strat_label}): {objs}{min_delta_note} "
            f"— edit weights/strategy anytime via /autoresearch config"
        )
    else:
        objectives_summary = (
            f"\nMetric: {state['metricName']} ({state['metricUnit'] or 'unitless'}, "
            f"{state['bestDirection']} is better)"
        )
    reinit_note = (
        " (re-initialized — previous results archived, new baseline needed)"
        if is_reinit
        else ""
    )
    limit_note = (
        f"\nMax iterations: {state['maxExperiments']} (from .auto/config.json)"
        if state.get("maxExperiments") is not None
        else ""
    )
    workdir_note = (
        f"\nWorking directory: {workdir}" if _canon(workdir) != _canon(cwd) else ""
    )
    changes_note = f"\nUpdated: {', '.join(changes)}" if changes else ""
    text = (
        f'✅ Experiment configured: "{state.get("name") or "Autoresearch"}"{reinit_note}'
        f"{objectives_summary}{changes_note}{limit_note}{workdir_note}"
    )
    if hook_steer:
        text += f"\n\n[before-hook for next iteration]\n{hook_steer}"
    return text


def _append_prev_learning(workdir: Path, run_number: int, learning: str) -> None:
    log_path = session_file_path(workdir, "log")
    if not log_path.exists():
        return
    try:
        lines = log_path.read_text(encoding="utf-8").split("\n")
    except OSError:
        return
    for i in range(len(lines) - 1, -1, -1):
        if not lines[i].strip():
            continue
        entry = parse_jsonl_entry(lines[i])
        if entry and entry.get("run") == run_number:
            asi = dict(entry["asi"]) if isinstance(entry.get("asi"), dict) else {}
            asi["learning"] = learning
            entry["asi"] = asi
            lines[i] = json.dumps(entry, ensure_ascii=False)
            try:
                log_path.write_text("\n".join(lines), encoding="utf-8")
            except OSError:
                pass
            return


# ---------------------------------------------------------------------------
# tool: experiment (atomic run — the core turn)
# ---------------------------------------------------------------------------


def tool_experiment(params: dict, cwd: Path) -> str:
    err = validate_workdir(cwd)
    if err:
        return f"❌ {err}"
    workdir = resolve_workdir(cwd)

    # lifecycle gate: paused/off sessions refuse (tools stay callable to resume)
    mode = read_config(cwd).get("mode")
    if mode in ("paused", "off"):
        return (
            f'❌ Autoresearch is {mode}. Resume with experiment_set mode="on" or '
            f"`/autoresearch resume` before running experiments."
        )

    state = load_state(cwd, workdir)
    max_exp = state.get("maxExperiments")
    seg_count_before = len(current_results(state["results"], state["currentSegment"]))
    if max_exp is not None and seg_count_before >= int(max_exp):
        return (
            f"🛑 Maximum experiments reached ({max_exp}). The experiment loop is done. "
            f"To continue, call experiment_set to start a new segment."
        )

    timeout_s = params.get("timeout_seconds")
    timeout_ms = (
        timeout_s if _is_number(timeout_s) else DEFAULT_COMMAND_TIMEOUT
    ) * 1000
    measure_path = session_file_path(workdir, "measure")
    has_measure = measure_path.exists()
    try:
        measure_rel = measure_path.relative_to(workdir).as_posix()
    except ValueError:
        measure_rel = measure_path.name
    command_param = params.get("command")
    command = (
        command_param.strip()
        if isinstance(command_param, str) and command_param.strip()
        else (f"./{measure_rel}" if has_measure else "")
    )
    if not command:
        return f"❌ No command provided and no {measure_rel} found. Pass command or create .auto/measure.sh."
    description = (params.get("description") or "").strip() or command

    if has_measure and not is_measure_command(command):
        return (
            f"❌ {measure_rel} exists — you must run it instead of a custom command.\n\n"
            f"Found: {measure_path}\nYour command: {command}\n\n"
            f'Omit command (defaults to ./{measure_rel}) or pass command: "./{measure_rel}".'
        )

    had_prior_run = len(state["results"]) > 0
    prev_learning = (
        params.get("prev_learning").strip()
        if isinstance(params.get("prev_learning"), str)
        else ""
    )
    if prev_learning and had_prior_run:
        _append_prev_learning(workdir, len(state["results"]), prev_learning)
        # reflect in-memory like pi (prevRun.asi.learning)
        prev_run = state["results"][-1]
        asi_prev = dict(prev_run.get("asi") or {})
        asi_prev["learning"] = prev_learning
        prev_run["asi"] = asi_prev

    key = _canon(workdir)
    loop_start = _LOOP_WINDOWS.get(key)
    t0 = now_ms()
    collector = TimingCollector(t0)
    full_output_path = temp_log_path(workdir, "run")
    automatic_start = f"TIMING start experiment {t0}"

    # Pre-gate (evo-style): optional .auto/prechecks.sh runs BEFORE the benchmark
    # so cheap invariants (benchmark/gate files untouched, diff non-empty,
    # compiles) abort the attempt without spending a benchmark run. Failure
    # logs as checks_failed with metric 0 and reverts like any non-keep.
    prechecks_path = session_file_path(workdir, "prechecks")
    precheck_failed = False
    prechecks_timed_out = False
    prechecks_output = ""
    prechecks_duration = 0.0
    pre_spans: list[dict] = []
    if prechecks_path.exists():
        pt0 = now_ms()
        pre_timeout = (
            params.get("checks_timeout_seconds")
            if _is_number(params.get("checks_timeout_seconds"))
            else DEFAULT_CHECKS_TIMEOUT
        )
        try:
            pr = subprocess.run(
                [_bash_executable() or "bash", str(prechecks_path)],
                cwd=str(workdir),
                capture_output=True,
                timeout=pre_timeout,
                errors="replace",
            )
            prechecks_output = ((pr.stdout or "") + "\n" + (pr.stderr or "")).strip()
            precheck_failed = pr.returncode != 0
        except subprocess.TimeoutExpired:
            precheck_failed = True
            prechecks_timed_out = True
            prechecks_output = ""
        prechecks_duration = (now_ms() - pt0) / 1000
        pre_spans.append(
            {
                "name": "prechecks",
                "startedAt": pt0,
                "endedAt": now_ms(),
                "source": "automatic",
            }
        )

    if precheck_failed:
        exit_code = None
        timed_out = prechecks_timed_out
        output = prechecks_output
        run_ended_at = now_ms()
        duration_seconds = prechecks_duration
        try:
            full_output_path.write_text(output, encoding="utf-8")
        except OSError:
            pass
        spans = list(pre_spans)
        run_timing = {**summarize_timing(spans), "warnings": list(collector.warnings)}
    else:
        try:
            exit_code, timed_out, output, run_ended_at = run_command_tee(
                command, workdir, timeout_ms, full_output_path, collector
            )
        except Exception as e:
            return f"❌ Could not run benchmark: {e}\n{automatic_start}\nNot logged."
        duration_seconds = (run_ended_at - t0) / 1000
        spans = collector.finish(run_ended_at)
        spans.append(
            {
                "name": "experiment",
                "startedAt": t0,
                "endedAt": run_ended_at,
                "source": "automatic",
            }
        )
        spans = pre_spans + spans
        run_timing = {**summarize_timing(spans), "warnings": list(collector.warnings)}
    run_timing = {**summarize_timing(spans), "warnings": list(collector.warnings)}
    benchmark_passed = exit_code == 0 and not timed_out

    # backpressure checks
    checks_pass = None
    checks_timed_out = False
    checks_output = ""
    checks_duration = 0.0
    checks_log_path = None
    checks_path = session_file_path(workdir, "checks")
    if benchmark_passed and checks_path.exists():
        ct0 = now_ms()
        checks_timeout_ms = (
            params.get("checks_timeout_seconds")
            if _is_number(params.get("checks_timeout_seconds"))
            else DEFAULT_CHECKS_TIMEOUT
        ) * 1000
        checks_log_path = temp_log_path(workdir, "checks")
        # checks run via pi.exec (buffered); port: buffered capture, tee to temp after
        try:
            cr = subprocess.run(
                [_bash_executable() or "bash", str(checks_path)],
                cwd=str(workdir),
                capture_output=True,
                timeout=(checks_timeout_ms or None) / 1000
                if _is_number(params.get("checks_timeout_seconds"))
                else DEFAULT_CHECKS_TIMEOUT,
                errors="replace",
            )
            checks_timed_out = False
            checks_pass = cr.returncode == 0
            checks_output = ((cr.stdout or "") + "\n" + (cr.stderr or "")).strip()
        except subprocess.TimeoutExpired:
            checks_timed_out = True
            checks_pass = False
            checks_output = ""
        checks_duration = (now_ms() - ct0) / 1000
        try:
            checks_log_path.write_text(checks_output, encoding="utf-8")
        except OSError:
            checks_log_path = None
        run_timing["spans"].append(
            {
                "name": "checks",
                "startedAt": ct0,
                "endedAt": now_ms(),
                "source": "automatic",
            }
        )

    run_timing = {
        **summarize_timing(run_timing["spans"]),
        "warnings": list(collector.warnings),
    }
    parsed_metrics = parse_metric_lines(output)
    parsed_primary = parsed_metrics.get(state["metricName"])
    parsed_secondary = {
        k: v for k, v in parsed_metrics.items() if k != state["metricName"]
    }

    is_multi = len(state.get("objectives") or []) >= 2
    is_pareto_mode = is_multi and state.get("selectionStrategy", "geomean") == "pareto"
    if is_multi:
        missing = [
            o["name"] for o in state["objectives"] if o["name"] not in parsed_metrics
        ]
    else:
        missing = [state["metricName"]] if parsed_primary is None else []
    invalid_higher = []
    if is_multi and not missing:
        invalid_higher = [
            f"{o['name']}={parsed_metrics.get(o['name'])}"
            for o in state["objectives"]
            if o["direction"] == "higher" and (parsed_metrics.get(o["name"]) or 0) <= 0
        ]

    llm_tail = truncate_tail(output, EXPERIMENT_MAX_LINES, EXPERIMENT_MAX_BYTES)

    if benchmark_passed and checks_pass is not False and (missing or invalid_higher):
        if missing:
            err_text = (
                f"❌ Incompatible benchmark output — command exited 0 in {format_duration(duration_seconds)} "
                f"but did not emit required METRIC line(s): "
                + ", ".join(f'"METRIC {k}=<number>"' for k in missing)
                + ".\n"
            )
        else:
            err_text = (
                f"❌ Invalid benchmark output — higher-is-better objective(s) must be > 0 "
                f"(got {', '.join(invalid_higher)}); fix .auto/measure.sh so a broken zero "
                f"never anchors the baseline/frontier.\n"
            )
        if parsed_metrics:
            err_text += f"Found METRIC keys: {', '.join(parsed_metrics.keys())}.\n"
        err_text += "Not logged yet; working tree was NOT committed or reverted. Fix the benchmark output format and re-run experiment.\n"
        err_text += f"{automatic_start}\nTIMING end experiment {run_ended_at}\n"
        err_text += f"⏱ {timing_summary(run_timing)}\n"
        err_text += f"\n{llm_tail['content']}"
        if llm_tail["truncated"]:
            err_text += f"\n\n[Truncated. Full output: {full_output_path}]"
        return err_text

    prev_best = find_best_metric(
        state["results"], state["currentSegment"], state["bestDirection"]
    )
    status = None
    metric = 0.0
    pareto_dominated_runs: list[int] = []
    pareto_dominated_by: list[int] = []
    geo_note = ""
    discard_reason = ""
    if precheck_failed:
        status, metric = "checks_failed", 0
        checks_pass = False
        checks_timed_out = prechecks_timed_out
        checks_output = prechecks_output
        checks_duration = prechecks_duration
    elif not benchmark_passed:
        status, metric = "crash", 0
    elif checks_pass is False:
        status, metric = (
            "checks_failed",
            (parsed_primary if parsed_primary is not None else 0),
        )
    elif is_multi and state.get("selectionStrategy", "geomean") == "geomean":
        metric = parsed_primary
        existing_kept = build_pareto_candidates(
            state["results"], state["currentSegment"], state["metricName"]
        )
        cand_values = {state["metricName"]: metric, **parsed_secondary}
        verdict = classify_geomean_candidate(
            cand_values,
            existing_kept,
            state["objectives"],
            state.get("maxRegressionPercent"),
            params.get("keep_on_tie") is True,
        )
        status = verdict["status"]
        if verdict.get("score"):
            sc = verdict["score"]
            per_obj = ", ".join(
                f"{o['name']} {'+' if sc['perObjectiveRawPct'].get(o['name'], 0) >= 0 else ''}"
                f"{sc['perObjectiveRawPct'].get(o['name'], 0):.1f}%"
                for o in state["objectives"]
            )
            geo_note = (
                f"Knee (geomean): {'+' if sc['deltaPct'] >= 0 else ''}{sc['deltaPct']:.1f}% "
                f"vs baseline ({per_obj})"
            )
        if status == "discard":
            discard_reason = verdict.get("reason", "")
    elif is_pareto_mode:
        metric = parsed_primary
        prev_frontier = compute_pareto_frontier(
            build_pareto_candidates(
                state["results"], state["currentSegment"], state["metricName"]
            ),
            state["objectives"],
        )["frontier"]
        cand_values = {state["metricName"]: metric, **parsed_secondary}
        verdict = classify_candidate(
            cand_values,
            prev_frontier,
            state["objectives"],
            params.get("keep_on_tie") is True,
        )
        if verdict["status"] == "keep":
            status = "keep"
            pareto_dominated_runs = verdict.get("dominatedRuns", [])
        else:
            status = "discard"
            pareto_dominated_by = verdict.get("dominatedBy", [])
            discard_reason = verdict.get("reason", "")
    else:
        metric = parsed_primary
        improved = prev_best is None or is_better(
            metric, prev_best, state["bestDirection"]
        )
        keep_tie = (
            params.get("keep_on_tie") is True
            and prev_best is not None
            and metric == prev_best
        )
        status = "keep" if (improved or keep_tie) else "discard"
        if status == "discard" and prev_best is not None:
            if metric == prev_best:
                discard_reason = (
                    f"tied best {state['metricName']} "
                    f"({format_num(prev_best, state['metricUnit'])}; pass keep_on_tie: true to keep)"
                )
            else:
                pct_note = (
                    f" ({'+' if metric > prev_best else ''}"
                    f"{((metric - prev_best) / abs(prev_best) * 100):.1f}%)"
                    if prev_best != 0
                    else ""
                )
                discard_reason = (
                    f"{state['metricName']} {format_num(metric, state['metricUnit'])} did not beat "
                    f"best {format_num(prev_best, state['metricUnit'])}{pct_note}"
                )

    raw_asi = dict(params["asi"]) if isinstance(params.get("asi"), dict) else {}
    if (
        isinstance(params.get("hypothesis"), str)
        and params["hypothesis"].strip()
        and not raw_asi.get("hypothesis")
    ):
        raw_asi["hypothesis"] = params["hypothesis"].strip()
    if isinstance(params.get("revisits_run"), int) and params["revisits_run"] > 0:
        raw_asi["revisits_run"] = params["revisits_run"]
    if status == "crash" and not raw_asi.get("rollback_reason"):
        raw_asi["rollback_reason"] = (
            f"benchmark timeout ({format_duration(duration_seconds)})"
            if timed_out
            else f"benchmark failed (exit {exit_code})"
        )
    elif status == "checks_failed" and not raw_asi.get("rollback_reason"):
        if precheck_failed:
            raw_asi["rollback_reason"] = (
                f"prechecks timeout ({format_duration(checks_duration)}); benchmark not run"
                if checks_timed_out
                else "prechecks.sh failed; benchmark not run"
            )
        else:
            raw_asi["rollback_reason"] = (
                f"checks timeout ({format_duration(checks_duration)})"
                if checks_timed_out
                else "checks.sh failed"
            )
    elif status == "discard" and discard_reason and not raw_asi.get("discard_reason"):
        raw_asi["discard_reason"] = discard_reason
    if is_pareto_mode and status == "keep":
        raw_asi["frontier_branch"] = frontier_branch_name(len(state["results"]) + 1)
        if pareto_dominated_runs:
            raw_asi["dominated_runs"] = pareto_dominated_runs
    elif is_pareto_mode and status == "discard" and pareto_dominated_by:
        raw_asi["dominated_by"] = pareto_dominated_by

    loop_ended_at = now_ms()
    full_timing = {
        **summarize_timing(run_timing["spans"], loop_start, loop_ended_at),
        "warnings": list(collector.warnings),
    }
    if loop_start is not None:
        _LOOP_WINDOWS[key] = loop_ended_at

    secondary_metrics = {} if status == "crash" else dict(parsed_secondary)

    commit_sha = ""
    code, out, _ = git_exec(workdir, ["rev-parse", "--short=7", "HEAD"], timeout_s=5)
    if code == 0:
        commit_sha = out.strip()[:7]

    experiment_rec = {
        "commit": commit_sha,
        "metric": metric,
        "metrics": secondary_metrics,
        "status": status,
        "description": description,
        "timestamp": loop_ended_at,
        "segment": state["currentSegment"],
        "confidence": None,
        "timing": full_timing,
        "metricName": state["metricName"],
        "metricUnit": state["metricUnit"],
        "direction": state["bestDirection"],
    }
    if raw_asi:
        experiment_rec["asi"] = raw_asi
    state["results"].append({**experiment_rec, "run": len(state["results"]) + 1})
    run_number = len(state["results"])
    for name in secondary_metrics:
        if not any(m["name"] == name for m in state["secondaryMetrics"]):
            state["secondaryMetrics"].append(
                {"name": name, "unit": infer_metric_unit(name)}
            )

    baseline_metric = find_baseline_metric(state["results"], state["currentSegment"])
    state["bestMetric"] = baseline_metric
    confidence = compute_confidence(
        state["results"], state["currentSegment"], state["bestDirection"]
    )
    state["confidence"] = confidence
    experiment_rec["confidence"] = confidence
    state["results"][-1]["confidence"] = confidence
    segment_count = len(current_results(state["results"], state["currentSegment"]))

    git_summary = ""
    if status == "keep":
        try:
            result_data = {
                "status": status,
                state["metricName"] or "metric": metric,
                **secondary_metrics,
            }
            commit_msg = f"{description}\n\nResult: {json.dumps(result_data)}"
            distress = None
            acode, aout, aerr = git_exec(workdir, ["add", "-A", *CODE_PATHSPEC])
            if acode != 0:
                raise RuntimeError(
                    f"git add failed (exit {acode}): {(aout + aerr).strip()[:200]}"
                )
            dcode, _, _ = git_exec(workdir, ["diff", "--cached", "--quiet"])
            if dcode == 0:
                git_summary += "\n📝 Git: nothing to commit (code tree clean)"
            else:
                gcode, gout, gerr = git_exec(workdir, ["commit", "-m", commit_msg])
                combined = (gout + gerr).strip()
                if gcode == 0:
                    first = combined.split("\n")[0] if combined else ""
                    git_summary += f"\n📝 Git: committed — {first}"
                    scode, sout, _ = git_exec(
                        workdir, ["rev-parse", "--short=7", "HEAD"], timeout_s=5
                    )
                    new_sha = sout.strip()
                    if scode == 0 and len(new_sha) >= 7:
                        experiment_rec["commit"] = new_sha
                        state["results"][-1]["commit"] = new_sha
                else:
                    git_summary += (
                        f"\n⚠️ Git commit failed (exit {gcode}): {combined[:200]}"
                    )
            if is_pareto_mode:
                branch = frontier_branch_name(run_number)
                bcode, _, _ = git_exec(workdir, ["branch", "-f", branch, "HEAD"])
                if bcode == 0:
                    git_summary += f"\n🌿 Frontier branch: {branch}"
                for dom_run in pareto_dominated_runs:
                    git_exec(workdir, ["branch", "-D", frontier_branch_name(dom_run)])
                if pareto_dominated_runs:
                    git_summary += f" (pruned dominated: {', '.join('#' + str(n) for n in pareto_dominated_runs)})"
        except Exception as e:
            git_summary += f"\n⚠️ Git commit error: {e}"

    ensure_auto_git_excluded(workdir)
    log_entry = {"run": run_number, **experiment_rec}
    try:
        append_log(workdir, log_entry)
    except OSError as e:
        git_summary += f"\n⚠️ Failed to write .auto/log.jsonl mirror: {e}"

    if status != "keep":
        git_summary += restore_last_kept_code(workdir, run_number, status)

    badge = {
        "keep": "✅ KEEP",
        "discard": "– DISCARD",
        "checks_failed": "⚠️ CHECKS FAILED",
        "crash": "💥 CRASH",
    }[status]
    text = f"{badge} #{run_number}: {description}\n"
    if precheck_failed:
        text += (
            f"💥 Pre-gate failed (.auto/prechecks.sh) in {format_duration(checks_duration)}"
            f"{' (timeout)' if checks_timed_out else ''} — benchmark not run\n"
        )
    elif timed_out:
        text += f"⏰ TIMEOUT after {format_duration(duration_seconds)}\n"
    elif not benchmark_passed:
        text += f"💥 Benchmark failed (exit code {exit_code}) in {format_duration(duration_seconds)}\n"
    elif checks_timed_out:
        text += f"⏰ Checks timeout (.auto/checks.sh) after {format_duration(checks_duration)}\n"
    elif checks_pass is False:
        text += f"💥 Checks failed (.auto/checks.sh) in {format_duration(checks_duration)}\n"
    elif status == "discard" and discard_reason:
        text += f"Discard reason: {discard_reason}\n"

    if baseline_metric is not None:
        text += f"Baseline {state['metricName']}: {format_num(baseline_metric, state['metricUnit'])}"
        if segment_count > 1 and metric and status in ("keep", "discard"):
            deltas = []
            if prev_best is not None and prev_best != 0 and metric != prev_best:
                db = metric - prev_best
                deltas.append(
                    f"{'+' if db > 0 else ''}{db / abs(prev_best) * 100:.1f}% vs best"
                )
            if baseline_metric != 0 and metric != baseline_metric:
                d0 = metric - baseline_metric
                deltas.append(
                    f"{'+' if d0 > 0 else ''}{d0 / abs(baseline_metric) * 100:.1f}% vs baseline"
                )
            text += f" | this: {format_num(metric, state['metricUnit'])}" + (
                f" ({', '.join(deltas)})" if deltas else ""
            )
        elif status == "keep" and metric:
            text += " (new baseline)"
        text += "\n"

    original = first_comparable_baseline(
        state["results"],
        state["metricName"],
        state["metricUnit"],
        state["bestDirection"],
    )
    if (
        original
        and original.get("segment") != state["currentSegment"]
        and original.get("metric") not in (0, None)
        and status == "keep"
    ):
        pct = (metric - original["metric"]) / abs(original["metric"]) * 100
        text += f"Overall: {'+' if pct >= 0 else ''}{pct:.1f}% from first baseline\n"

    text += f"{automatic_start}\nTIMING end experiment {run_ended_at}\n"
    text += f"⏱ {timing_summary(full_timing)}\n"
    if collector.warnings:
        text += f"Timing notes: {'; '.join(collector.warnings)}\n"

    if secondary_metrics:
        baselines = find_baseline_secondary(
            state["results"], state["currentSegment"], state["secondaryMetrics"]
        )
        parts = []
        for name, value in secondary_metrics.items():
            sdef = next(
                (m for m in state["secondaryMetrics"] if m["name"] == name),
                {"unit": ""},
            )
            part = f"{name}: {format_num(value, sdef.get('unit', ''))}"
            bv = baselines.get(name)
            if bv is not None and len(state["results"]) > 1 and bv != 0:
                part += f" ({'+' if value - bv > 0 else ''}{((value - bv) / bv * 100):.1f}%)"
            parts.append(part)
        text += f"Secondary: {'  '.join(parts)}\n"

    if status == "keep" and confidence is not None:
        cs = f"{confidence:.1f}"
        if confidence >= 2.0:
            text += f"📊 Marginal confidence: {cs}× noise floor — gain over previous best is likely real\n"
        elif confidence >= 1.0:
            text += f"📊 Marginal confidence: {cs}× noise floor — gain over previous best is marginal\n"
        else:
            text += (
                f"⚠️ Marginal confidence: {cs}× noise floor — gain over previous best is within noise. "
                f"Consider a verification rerun.\n"
            )

    text += f"({segment_count} experiments{'' if max_exp is None else f' / {max_exp} max'}){git_summary}"
    text += f"\n📄 Full run log: {full_output_path}"
    if checks_log_path:
        text += f"\n📄 Full checks log: {checks_log_path}"

    seg_runs = current_results(state["results"], state["currentSegment"])
    consecutive_nonkeep = 0
    for r in reversed(seg_runs):
        if r.get("status") == "keep":
            break
        consecutive_nonkeep += 1
    consecutive_crashes = 0
    for r in reversed(seg_runs):
        if r.get("status") not in ("crash", "checks_failed"):
            break
        consecutive_crashes += 1
    time_goal = read_experiment_time_goal(cwd)
    slow_run_count = sum(
        1
        for r in seg_runs
        if ((r.get("timing") or {}).get("runSeconds") or 0) > time_goal
    )
    if (
        duration_seconds > time_goal
        and (full_timing.get("runSeconds") or 0) <= time_goal
    ):
        slow_run_count += 1

    secondary_regressions = []
    if status == "keep" and secondary_metrics and len(seg_runs) > 1:
        baselines = find_baseline_secondary(
            state["results"], state["currentSegment"], state["secondaryMetrics"]
        )
        for name, value in secondary_metrics.items():
            bv = baselines.get(name)
            if bv is None or bv == 0 or value == bv:
                continue
            sdef = next(
                (m for m in state["secondaryMetrics"] if m["name"] == name),
                {"name": name, "unit": ""},
            )
            direction = resolve_secondary_direction(sdef, state["bestDirection"])
            if not is_better(value, bv, direction):
                pct = (value - bv) / abs(bv) * 100
                if abs(pct) >= 5.0:
                    secondary_regressions.append({"name": name, "deltaPct": pct})

    has_custom_spans = any(
        s.get("source") == "custom" for s in full_timing.get("spans") or []
    )
    longest = full_timing.get("longest")
    longest_pole = (
        f"{longest['name']} ({format_duration(longest['seconds'])})"
        if longest
        else None
    )
    ideas_path = session_file_path(workdir, "ideas")
    has_ideas = ideas_path.exists() and bool(
        ideas_path.read_text(encoding="utf-8", errors="replace").strip()
    )
    has_prior_discards = any(r.get("status") == "discard" for r in seg_runs[:-1])
    limit_reached = max_exp is not None and segment_count >= int(max_exp)
    missing_params = []
    if not raw_asi.get("hypothesis"):
        missing_params.append("hypothesis")
    if had_prior_run and not prev_learning:
        missing_params.append("prev_learning")

    crossover = None
    if is_pareto_mode:
        updated_pareto = compute_pareto_frontier(
            build_pareto_candidates(
                state["results"], state["currentSegment"], state["metricName"]
            ),
            state["objectives"],
        )
        crossover = find_crossover_pair(updated_pareto)
    else:
        updated_pareto = None

    if geo_note:
        text += f"\n🎯 {geo_note}"
    if updated_pareto and updated_pareto["frontier"]:
        pts = ", ".join(
            f"#{p['run']} ({frontier_branch_name(p['run'])})"
            for p in updated_pareto["frontier"]
        )
        text += f"\n🧬 Pareto frontier ({len(updated_pareto['frontier'])}): {pts}"

    for tip in select_experiment_tips(
        {
            "status": status,
            "segmentCount": segment_count,
            "durationSeconds": duration_seconds,
            "timeGoalSeconds": time_goal,
            "slowRunCount": slow_run_count,
            "consecutiveNonKeep": consecutive_nonkeep,
            "consecutiveCrashes": consecutive_crashes,
            "hasCustomTimingSpans": has_custom_spans,
            "hasIdeas": has_ideas,
            "hasPriorDiscards": has_prior_discards,
            "limitReached": limit_reached,
            "longestPole": longest_pole,
            "fullOutputPath": str(full_output_path),
            "checksLogPath": str(checks_log_path) if checks_log_path else None,
            "secondaryRegressions": secondary_regressions,
            "crossover": crossover,
            "missingParams": missing_params,
        }
    ):
        text += f"\n{tip}"

    # hooks: after (this run) then before (next iteration). pi delivers these as
    # steer messages; here they are appended to the result the agent just read.
    snapshot = build_session_snapshot(state)
    after_steer = fire_hook(
        {
            "event": "after",
            "cwd": str(workdir),
            "run_entry": log_entry,
            "session": snapshot,
        },
        workdir,
    )
    if after_steer:
        text += f"\n\n[after-hook]\n{after_steer}"
    before_steer = fire_hook(
        {
            "event": "before",
            "cwd": str(workdir),
            "next_run": run_number + 1,
            "last_run": log_entry,
            "session": snapshot,
        },
        workdir,
    )
    if before_steer:
        text += f"\n\n[before-hook for next iteration]\n{before_steer}"

    if limit_reached:
        text += f"\n\n🛑 Maximum experiments reached ({max_exp}). STOP the experiment loop now."

    text += f"\n\n{llm_tail['content']}"
    if llm_tail["truncated"]:
        if llm_tail["truncatedBy"] == "lines":
            text += f"\n\n[Showing last {llm_tail['outputLines']} of {llm_tail['totalLines']} lines.]"
        else:
            text += f"\n\n[Showing last {llm_tail['outputLines']} lines (4KB limit).]"
    if checks_pass is False:
        tail = "\n".join(checks_output.split("\n")[-80:])
        text += f"\n\n── Checks output (last 80 lines) ──\n{tail}"
    _maybe_refresh_dashboard(workdir, cwd)
    return text


# ---------------------------------------------------------------------------
# status / compaction summary / dashboard export / clear
# ---------------------------------------------------------------------------


def _git_porcelain(workdir: Path) -> tuple[str, int]:
    code, out, _ = git_exec(workdir, ["status", "--porcelain", "-b"], timeout_s=5)
    if code != 0:
        return "", 0
    branch = ""
    dirty = 0
    for line in out.splitlines():
        if line.startswith("## "):
            m = re.match(r"## (\S+)", line)
            if m:
                branch = m.group(1).split("...")[0]
        elif line.strip():
            dirty += 1
    return branch, dirty


def tool_status(params: dict, cwd: Path) -> str:
    err = validate_workdir(cwd)
    if err:
        return f"❌ {err}"
    workdir = resolve_workdir(cwd)
    if params.get("summary") is True:
        return build_compaction_summary(cwd, workdir)
    if params.get("export") is True:
        return export_dashboard(cwd, workdir)
    state = load_state(cwd, workdir)
    view = project_log(read_log_text(workdir))
    # apply live config limits (weights/directions/strategy) like pi's dashboardView
    view["primary"] = {
        "name": state["metricName"],
        "unit": state["metricUnit"],
        "direction": state["bestDirection"],
    }
    objectives_view = project_objectives(state)
    mode = read_config(cwd).get("mode") or "on"
    lines: list[str] = []
    header = f"Autoresearch: {state.get('name') or 'Autoresearch'}"
    lines.append(header)
    lines.append(
        f"Mode: {mode} · Segment: {state['currentSegment']} · "
        f"Runs: {view['counts']['total']} ({view['counts']['keep']} keep, {view['counts']['discard']} discard, "
        f"{view['counts']['crash']} crash, {view['counts']['checks_failed']} checks_failed)"
    )
    if len(state.get("objectives") or []) >= 2:
        lines.append(
            f"Objectives ({state.get('selectionStrategy', 'geomean')}): "
            + ", ".join(
                f"{o['name']} ({o.get('unit') or 'unitless'}, {o['direction']}"
                f"{', ' + str(o.get('weight')) + '×' if (o.get('weight') or 1) != 1 else ''})"
                for o in state["objectives"]
            )
        )
    else:
        lines.append(
            f"Metric: {state['metricName']} ({state['metricUnit'] or 'unitless'}, {state['bestDirection']} is better)"
        )
    if view["baseline"]:
        lines.append(
            f"Baseline: ★ {format_num(view['baseline']['metric'], state['metricUnit'])} #{view['baseline']['run']}"
        )
    if view["best"]:
        d = (
            f" ({view['best']['deltaPct']:+.1f}% vs baseline)"
            if view["best"].get("deltaPct") is not None
            else ""
        )
        lines.append(
            f"Best: ★ {format_num(view['best']['metric'], state['metricUnit'])} #{view['best']['run']}{d}"
        )
    if (
        view["firstBaseline"]
        and view["firstBaseline"]["segment"] != state["currentSegment"]
    ):
        lines.append(
            f"First baseline: #{view['firstBaseline']['run']} = {format_num(view['firstBaseline']['metric'], state['metricUnit'])}"
        )
    if state.get("confidence") is not None:
        c = state["confidence"]
        label = "likely real" if c >= 2 else ("marginal" if c >= 1 else "within noise")
        lines.append(f"Confidence: {c:.1f}× noise floor ({label})")
    if view["secondary"]:
        # reuse live state directions: secondary names from state
        lines.append("Secondary (baseline → best):")
        for s in view["secondary"]:
            better = "" if s["better"] is None else (" ✓" if s["better"] else " ✗")
            d = f" ({s['deltaPct']:+.1f}%)" if s["deltaPct"] is not None else ""
            lines.append(
                f"  {s['name']}: {format_num(s['baseline'], s['unit'])} → {format_num(s['best'], s['unit'])}{d}{better}"
            )
    if objectives_view:
        ov = objectives_view
        lines.append(
            f"Knee: #{ov['kneeRun']} ({ov['kneeDeltaPct']:+.1f}%)"
            if ov["kneeDeltaPct"] is not None
            else f"Knee: #{ov['kneeRun']}"
        )
        if ov["frontierRuns"]:
            lines.append(
                f"Frontier ({len(ov['frontierRuns'])}): "
                + ", ".join(f"#{n}" for n in ov["frontierRuns"])
            )
        for o in ov["objectives"]:
            d = f" ({o['deltaPct']:+.1f}%)" if o["deltaPct"] is not None else ""
            lines.append(
                f"  {o['name']}: {format_num(o['baseline'], o['unit'])} → {format_num(o['value'], o['unit'])}{d}"
            )
    ignored = [r for r in state["results"] if r.get("ignored")]
    if ignored:
        lines.append("Ignored: " + ", ".join(f"#{r['run']}" for r in ignored))
    latest_timing = None
    cur = current_results(state["results"], state["currentSegment"])
    if cur and cur[-1].get("timing"):
        latest_timing = cur[-1]["timing"]
        lines.append(f"Last run: {timing_summary(latest_timing)}")
    branch, dirty = _git_porcelain(workdir)
    if branch or dirty:
        lines.append(
            f"Git: branch {branch or '?'} · {'clean' if dirty == 0 else f'dirty ({dirty} entries)'}"
        )
    if view.get("malformedLines"):
        lines.append(f"⚠️ {view['malformedLines']} malformed log line(s) skipped")
    lines.append("")
    lines.append(
        f"{'#':>4} {'commit':<8} {state['metricName']:<16} {'status':<15} description"
    )
    for i, r in enumerate(state["results"]):
        label = format_num(r["metric"], state["metricUnit"])
        star = "★" if view["baseline"] and r["run"] == view["baseline"]["run"] else " "
        lines.append(
            f"{r['run']:>4} {(r.get('commit') or '—'):<8} {star}{label:<15} {r['status']:<15} "
            f"{('[ignored] ' if r.get('ignored') else '')}{r.get('description', '')}"
        )
    lines.append("")
    lines.append("Recent learnings:")
    seg_learnings = [
        l for l in view["learnings"] if l["run"] in {r["run"] for r in cur}
    ]
    for l in seg_learnings[-10:]:
        bits = [f"#{l['run']} {l['status']}: {l['description']}"]
        if l.get("hypothesis"):
            bits.append(f"hyp: {l['hypothesis']}")
        if l.get("learning"):
            bits.append(f"learned: {l['learning']}")
        lines.append("  " + " | ".join(bits))
    if not seg_learnings:
        lines.append("  (none yet)")
    lines.append("")
    lines.append(
        f"Log: {session_file_path(workdir, 'log')} · Playbook: {session_file_path(workdir, 'prompt')}"
    )
    return "\n".join(lines)


def build_compaction_summary(cwd: Path, workdir: Path) -> str:
    """Port of compaction.ts: deterministic summary from persisted state."""
    state = load_state(cwd, workdir)
    results = state["results"]
    cur = current_results(results, state["currentSegment"])

    def fmt_metric(v, unit):
        if not _is_number(v):
            return "—"
        return (str(int(v)) if float(v).is_integer() else f"{v:.2f}") + unit

    def fmt_delta(v, base):
        if base is None or base == 0 or v == base:
            return ""
        pct = ((v - base) / base) * 100
        return f" ({'+' if pct > 0 else ''}{pct:.1f}%)"

    sections: list[str] = []
    sections.append(
        "# Autoresearch Compaction Summary\n\n"
        "The conversation history was discarded; the persisted autoresearch state below is the source of truth.\n"
        "Continue the experiment loop using only what is included here plus the live tools."
    )
    # session
    sess = [
        "## Session",
        "",
        f"Goal: {state.get('name') or '—'}",
        f"Metric: {state['metricName']} — {state['bestDirection']} is better",
    ]
    if not cur:
        sess.append("Runs so far: 0")
    else:
        counts = {
            s: sum(1 for r in cur if r["status"] == s)
            for s in ("keep", "discard", "crash", "checks_failed")
        }
        parts = [f"{counts['keep']} keep"]
        for s in ("discard", "crash", "checks_failed"):
            if counts[s]:
                parts.append(f"{counts[s]} {s}")
        sess.append(f"Runs so far: {len(cur)} ({' · '.join(parts)})")
        baseline_run = next(
            (r for r in cur if r["status"] == "keep" and _is_number(r.get("metric"))),
            None,
        )
        if baseline_run:
            sess.append(
                f"Baseline (#{baseline_run['run']}): {fmt_metric(baseline_run['metric'], state['metricUnit'])}"
            )
            kept = [
                r for r in cur if r["status"] == "keep" and _is_number(r.get("metric"))
            ]
            best = kept[0]
            for r in kept[1:]:
                if is_better(r["metric"], best["metric"], state["bestDirection"]):
                    best = r
            if best["run"] != baseline_run["run"]:
                line = f"Best     (#{best['run']}): {fmt_metric(best['metric'], state['metricUnit'])}{fmt_delta(best['metric'], baseline_run['metric'])}"
                original = first_comparable_baseline(
                    results,
                    state["metricName"],
                    state["metricUnit"],
                    state["bestDirection"],
                )
                if (
                    original
                    and original.get("segment") != state["currentSegment"]
                    and original.get("metric") not in (0, None)
                ):
                    pct = (
                        (best["metric"] - original["metric"]) / abs(original["metric"])
                    ) * 100
                    line += (
                        f" ({'+' if pct >= 0 else ''}{pct:.1f}% from first baseline)"
                    )
                sess.append(line)
    sections.append("\n".join(sess))
    # milestones
    kept_cur = [r for r in cur if r["status"] == "keep" and _is_number(r.get("metric"))]
    if len(kept_cur) > 1:
        baseline_run = kept_cur[0]
        mlines = []
        for r in kept_cur[-15:]:
            finding = ""
            asi = r.get("asi") or {}
            if isinstance(asi.get("finding"), str) and asi["finding"].strip():
                finding = f" — {asi['finding'].strip()[:180]}"
            mlines.append(
                f"- #{r['run']} {fmt_metric(r['metric'], state['metricUnit'])}"
                f"{fmt_delta(r['metric'], baseline_run['metric'])}: {r.get('description') or '(no description)'}{finding}"
            )
        sections.append("## Kept Milestones (current segment)\n\n" + "\n".join(mlines))

    def readable(p: Path) -> str:
        try:
            rel = str(p.relative_to(workdir))
            return rel if rel and not rel.startswith("..") else str(p)
        except ValueError:
            return str(p)

    def read_trimmed(p: Path) -> str:
        try:
            return p.read_text(encoding="utf-8").strip() if p.exists() else ""
        except OSError:
            return ""

    prompt_path = session_file_path(workdir, "prompt")
    content = read_trimmed(prompt_path)
    if content:
        sections.append(f"## Experiment Rules ({readable(prompt_path)})\n\n{content}")
    ideas_path = session_file_path(workdir, "ideas")
    content = read_trimmed(ideas_path)
    if content:
        sections.append(f"## Ideas Backlog ({readable(ideas_path)})\n\n{content}")

    recent = results[-50:]
    if not recent:
        sections.append(
            "## Recent Runs\n\nNo runs yet — start with the first hypothesis."
        )
    else:
        rlines = []
        for r in recent:
            if r["status"] in ("crash", "checks_failed"):
                base = None
            else:
                b = first_successful_run(results, r["segment"])
                base = b["metric"] if b else None
            head = (
                f"#{r['run']} {r['status'].ljust(len('checks_failed'))} "
                f"{fmt_metric(r['metric'], '') if _is_number(r.get('metric')) else '—'}"
                f"{fmt_delta(r['metric'], base) if _is_number(r.get('metric')) else ''}"
            )
            parts = [head]
            if r.get("description"):
                parts.append(f"desc: {r['description']}")
            if r.get("timing"):
                parts.append(timing_summary(r["timing"]))
            asi = r.get("asi") or {}
            for key, label in (
                ("hypothesis", "hyp"),
                ("next_action_hint", "next"),
                ("rollback_reason", "rollback"),
            ):
                v = asi.get(key)
                if isinstance(v, str) and v.strip():
                    parts.append(f"{label}: {v.strip()}")
            rlines.append(" | ".join(parts))
        sections.append(
            f"## Recent Runs (last {len(recent)})\n\n"
            "Format: `#run status metric (delta) | desc | hyp: ... | next: ... | rollback: ...`\n\n"
            + "\n".join(rlines)
            + f"\n\nIf you need more details, read additional lines from {readable(session_file_path(workdir, 'log'))}."
        )
    # Deduped discard reasons (evo-style "what not to try" scratchpad section):
    # retrying an unchanged discard is the most common wasted run in a long loop.
    discard_reasons: list[str] = []
    seen_reasons: set[str] = set()
    for r in reversed(cur):
        if r["status"] == "keep":
            continue
        asi = r.get("asi") or {}
        reason = None
        for key in ("discard_reason", "rollback_reason"):
            v = asi.get(key)
            if isinstance(v, str) and v.strip():
                reason = v.strip()
                break
        if reason and reason not in seen_reasons:
            seen_reasons.add(reason)
            discard_reasons.append(reason)
    if discard_reasons:
        sections.append(
            "## Discards — do not retry unchanged\n\n"
            + "\n".join(f"- {r}" for r in discard_reasons[:15])
            + "\n\nRetry one only when its `rollback:`/`discard_reason` assumption no longer holds "
            "(pass `revisits_run`)."
        )
    sections.append(
        "## Next Step\n\n"
        "Pick the most promising hypothesis (from the ideas backlog or the latest `next:` hints in recent runs)\n"
        "and run the next experiment immediately. Do not stop until interrupted."
    )
    return "\n\n".join(s for s in sections if s)


def _svg_line_chart(
    series: dict[str, list[tuple[int, float]]], width=760, height=220
) -> str:
    """Static SVG line chart (no JS). series: label -> [(run, value)].
    Left margin sized to the widest tick label (pi 2.4 axis fix)."""
    import html as _html

    all_vals = [v for pts in series.values() for _, v in pts]
    if not all_vals:
        return ""
    lo, hi = min(all_vals), max(all_vals)
    if hi == lo:
        hi = lo + (abs(lo) * 0.1 or 1)
    pad = (hi - lo) * 0.08
    lo, hi = lo - pad, hi + pad
    ticks = [lo + (hi - lo) * i / 4 for i in range(5)]

    def fmt(v):
        return f"{v:.2f}" if abs(v) < 100 else f"{v:.0f}"

    label_w = max(len(fmt(t)) for t in ticks) * 7 + 8
    left, right, top, bottom = label_w, 12, 14, 24
    plot_w, plot_h = width - left - right, height - top - bottom
    runs = sorted({r for pts in series.values() for r, _ in pts})
    rmin, rmax = (min(runs), max(runs)) if runs else (0, 1)
    if rmax == rmin:
        rmax = rmin + 1

    def x(r):
        return left + (r - rmin) / (rmax - rmin) * plot_w

    def y(v):
        return top + (1 - (v - lo) / (hi - lo)) * plot_h

    colors = ["#4da3ff", "#ffb04d", "#7dd87d", "#e0739a", "#b48ce0"]
    out = [
        f'<svg viewBox="0 0 {width} {height}" width="{width}" height="{height}" '
        f'role="img" style="background:#181818;border:1px solid #333">'
    ]
    for t in ticks:
        yy = y(t)
        out.append(
            f'<line x1="{left}" y1="{yy:.1f}" x2="{width - right}" y2="{yy:.1f}" stroke="#2c2c2c"/>'
        )
        out.append(
            f'<text x="{left - 6}" y="{yy + 3:.1f}" fill="#999" font-size="10" text-anchor="end">{_html.escape(fmt(t))}</text>'
        )
    for r in runs[:: max(1, len(runs) // 8)]:
        out.append(
            f'<text x="{x(r):.1f}" y="{height - 6}" fill="#999" font-size="10" text-anchor="middle">#{r}</text>'
        )
    for idx, (label, pts) in enumerate(series.items()):
        if len(pts) < 1:
            continue
        color = colors[idx % len(colors)]
        points = " ".join(f"{x(r):.1f},{y(v):.1f}" for r, v in pts)
        out.append(
            f'<polyline points="{points}" fill="none" stroke="{color}" stroke-width="2"/>'
        )
        for r, v in pts:
            out.append(
                f'<circle cx="{x(r):.1f}" cy="{y(v):.1f}" r="2.5" fill="{color}"/>'
            )
        out.append(
            f'<text x="{left + 6}" y="{top + 12 + idx * 14}" fill="{color}" font-size="11">{_html.escape(label)}</text>'
        )
    out.append("</svg>")
    return "".join(out)


def render_dashboard_html(cwd: Path, workdir: Path, state: dict) -> str:
    import html as _html

    view = project_log(read_log_text(workdir))
    ov = project_objectives(state)
    title = _html.escape(state.get("name") or "Autoresearch")
    counts = view["counts"]
    parts = [
        '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">',
        f"<title>{title} — autoresearch dashboard</title>",
        "<style>body{font-family:system-ui,sans-serif;background:#111;color:#ddd;margin:2em} "
        "table{border-collapse:collapse;margin:1em 0}td,th{border:1px solid #333;padding:.35em .7em;text-align:left} "
        ".keep{color:#8e8}.discard{color:#db8}.crash,.checks_failed{color:#e88} .muted{color:#888}</style></head><body>",
        f"<h1>{title}</h1>",
        f'<p class="muted">Segment {state["currentSegment"]} · {counts["total"]} runs '
        f"({counts['keep']} keep · {counts['discard']} discard · {counts['crash']} crash · "
        f"{counts['checks_failed']} checks_failed) · generated by OpenCode autoresearch (static snapshot)</p>",
    ]
    if ov:
        parts.append(
            f"<p>Knee: <b>#{ov['kneeRun']}</b> ({ov['kneeDeltaPct']:+.1f}% vs baseline #{ov['baselineRun']}, {ov['strategy']})</p>"
        )
        # % change from baseline per objective + monitors
        series = {}
        cands = build_pareto_candidates(
            state["results"], state["currentSegment"], state["metricName"]
        )
        base = find_valid_baseline(cands, state["objectives"])
        if base:
            for o in ov["objectives"] + ov["monitors"]:
                pts = []
                for c in cands:
                    v = c["values"].get(o["name"])
                    b = base["values"].get(o["name"])
                    if v is not None and b not in (None, 0) and _is_number(v):
                        pts.append((c["run"], ((v - b) / abs(b)) * 100))
                if pts:
                    series[f"{o['name']} %Δ"] = pts
            if series:
                parts.append(
                    "<h2>% change from baseline</h2>" + _svg_line_chart(series)
                )
        parts.append(
            "<h2>Objectives at the knee</h2><table><tr><th>metric</th><th>baseline</th><th>knee</th><th>Δ%</th></tr>"
        )
        for o in ov["objectives"] + ov["monitors"]:
            d = f"{o['deltaPct']:+.1f}%" if o["deltaPct"] is not None else "—"
            parts.append(
                f"<tr><td>{_html.escape(o['name'])}</td><td>{_html.escape(format_num(o['baseline'], o['unit']))}</td>"
                f"<td>{_html.escape(format_num(o['value'], o['unit']))}</td><td>{d}</td></tr>"
            )
        parts.append("</table>")
    else:
        pts = [
            (r["run"], r["metric"])
            for r in state["results"]
            if r["status"] == "keep" and _is_number(r.get("metric"))
        ]
        if pts:
            parts.append(
                "<h2>Primary metric (kept runs)</h2>"
                + _svg_line_chart({state["metricName"]: pts})
            )
    parts.append(
        "<h2>Runs</h2><table><tr><th>#</th><th>commit</th><th>"
        + _html.escape(state["metricName"])
        + "</th><th>status</th><th>description</th></tr>"
    )
    for r in state["results"]:
        parts.append(
            f'<tr class="{_html.escape(r["status"])}"><td>{r["run"]}</td><td>{_html.escape(r.get("commit") or "—")}</td>'
            f"<td>{_html.escape(format_num(r['metric'], state['metricUnit']))}</td><td>{_html.escape(r['status'])}</td>"
            f"<td>{_html.escape(r.get('description', ''))}</td></tr>"
        )
    parts.append("</table></body></html>")
    return "\n".join(parts)


def _maybe_refresh_dashboard(workdir: Path, cwd: Path) -> None:
    dash = workdir / AUTO_DIR / "dashboard.html"
    if dash.exists():
        try:
            state = load_state(cwd, workdir)
            dash.write_text(
                render_dashboard_html(cwd, workdir, state), encoding="utf-8"
            )
        except OSError:
            pass


def export_dashboard(cwd: Path, workdir: Path) -> str:
    log_path = session_file_path(workdir, "log")
    if not log_path.exists():
        return f"❌ No {log_path.name} found — run some experiments first"
    state = load_state(cwd, workdir)
    dash = workdir / AUTO_DIR / "dashboard.html"
    ensure_parent(dash)
    dash.write_text(render_dashboard_html(cwd, workdir, state), encoding="utf-8")
    url = dash.resolve().as_uri()
    try:
        webbrowser.open(url)
    except Exception:
        pass
    return f"Dashboard: {url}\n(static snapshot at {dash}; refreshed on each experiment while it exists)"


def tool_clear(params: dict, cwd: Path) -> str:
    workdir = resolve_workdir(cwd)
    playbook = session_file_path(workdir, "prompt").exists()
    deleted: list[str] = []
    for log_path in session_file_candidates(workdir, "log"):
        if not log_path.exists():
            continue
        shown = (
            str(log_path.relative_to(workdir))
            if _is_relative_to(log_path, workdir)
            else log_path.name
        )
        # backup before destructive delete (keep last 5 per file stem)
        try:
            ts = time.strftime("%Y%m%d-%H%M%S")
            backup = log_path.with_name(f"{log_path.name}.bak-{ts}")
            shutil.copy2(log_path, backup)
            siblings = sorted(log_path.parent.glob(f"{log_path.name}.bak-*"))
            while len(siblings) > 5:
                siblings.pop(0).unlink(missing_ok=True)
        except OSError:
            pass
        log_path.unlink(missing_ok=True)
        deleted.append(shown)
    _LOOP_WINDOWS.pop(_canon(workdir), None)
    mode = "paused" if playbook else "off"
    write_config_patch(cwd, {"mode": mode})
    note = ", ".join(deleted) if deleted else "No session log found"
    return f"{note} deleted (backups kept as {session_file_path(workdir, 'log').name}.bak-*). Autoresearch {mode}."


def _is_relative_to(p: Path, parent: Path) -> bool:
    try:
        p.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


# ---------------------------------------------------------------------------
# MCP server (stdio JSON-RPC)
# ---------------------------------------------------------------------------


def err_text(msg: str) -> dict:
    return {"content": [{"type": "text", "text": msg}], "isError": True}


def ok_text(msg: str) -> dict:
    return {"content": [{"type": "text", "text": msg}], "isError": False}


TOOLS = [
    {
        "name": "experiment_set",
        "description": (
            "Initialize or update an autoresearch session: set the name and a single primary metric "
            "(metric_name/metric_unit/direction) or 2+ co-equal Pareto objectives (name/unit/direction/weight/"
            "min_delta_percent), selection strategy (geomean knee or pareto frontier), regression floor, iteration "
            "limit, time goal, or mark runs ignored/unignored. Persists config to .auto/log.jsonl, excludes .auto/ "
            "via .git/info/exclude, and enables the experiment loop (mode on). Call once at session start; call again "
            "to retarget, re-baseline (reset_baseline), tune settings, or set mode paused/off without a new baseline."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "mode": {
                    "type": "string",
                    "enum": ["on", "paused", "off"],
                    "description": "Lifecycle: on=(re)start loop, paused=pause keeping history, off=stop session.",
                },
                "name": {
                    "type": "string",
                    "description": "Human-readable session name / goal.",
                },
                "metric_name": {
                    "type": "string",
                    "description": "Primary metric name for single-metric mode (e.g. total_ms, bundle_kb, val_bpb).",
                },
                "metric_unit": {
                    "type": "string",
                    "description": 'Unit (µs, ms, s, kb, mb, or "" for unitless). Default "".',
                },
                "direction": {
                    "type": "string",
                    "enum": ["lower", "higher"],
                    "description": "Which direction is better. Default lower.",
                },
                "objectives": {
                    "type": "array",
                    "description": "2+ co-equal objectives for multi-objective mode (1 active collapses to single-metric).",
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["name", "direction"],
                        "properties": {
                            "name": {
                                "type": "string",
                                "description": "Metric name emitted on METRIC lines.",
                            },
                            "unit": {"type": "string"},
                            "direction": {
                                "type": "string",
                                "enum": ["lower", "higher"],
                            },
                            "weight": {
                                "type": "number",
                                "description": "Relative importance (0 = monitor-only; default 1).",
                            },
                            "min_delta_percent": {
                                "type": "number",
                                "description": "Minimum % improvement to keep (noise guard).",
                            },
                        },
                    },
                },
                "strategy": {
                    "type": "string",
                    "enum": ["geomean", "pareto"],
                    "description": "Selection for 2+ objectives: geomean knee (default) or full pareto frontier.",
                },
                "max_regression_percent": {
                    "type": ["number", "null"],
                    "minimum": 0,
                    "description": "Max regression % floor per objective in geomean mode (null = disabled).",
                },
                "reset_baseline": {
                    "type": "boolean",
                    "description": "Start a new baseline segment (changed benchmark/workload).",
                },
                "max_iterations": {
                    "type": ["integer", "null"],
                    "minimum": 1,
                    "description": "Max experiments before auto-stop (null = unlimited).",
                },
                "time_goal_seconds": {
                    "type": "number",
                    "minimum": 1,
                    "description": "Target max wall time per experiment (default 300); overruns trigger coaching tips.",
                },
                "objective_weights": {
                    "type": "object",
                    "additionalProperties": {"type": "number"},
                    "description": "Per-metric weights map stored in .auto/config.json (0 = monitor-only).",
                },
                "objective_directions": {
                    "type": "object",
                    "additionalProperties": {
                        "type": "string",
                        "enum": ["lower", "higher"],
                    },
                    "description": "Per-metric direction overrides stored in .auto/config.json.",
                },
                "ignore_runs": {
                    "type": "array",
                    "description": "Mark prior runs ignored (excluded from baseline/best/frontier/confidence; kept in audit log).",
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["run", "reason"],
                        "properties": {
                            "run": {"type": "integer", "minimum": 1},
                            "reason": {
                                "type": "string",
                                "description": "Required reason (broken harness, jitter, overfit...).",
                            },
                        },
                    },
                },
                "unignore_runs": {
                    "type": "array",
                    "items": {"type": "integer", "minimum": 1},
                    "description": "Re-include previously ignored run numbers.",
                },
            },
        },
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": False,
        },
    },
    {
        "name": "experiment",
        "description": (
            "Run one experiment attempt end-to-end (use for EVERY attempt instead of bash): runs .auto/measure.sh "
            "(default) or the given command, tees full output to a temp log, parses METRIC/TIMING lines, runs "
            ".auto/checks.sh when present, decides keep/discard/crash/checks_failed (single-metric best, weighted "
            "geomean knee, or Pareto dominance), appends to .auto/log.jsonl, auto-commits clean code on keep "
            "(maintaining autoresearch/frontier/run-<N> branches in pareto mode), and on non-keep saves the attempt "
            "under refs/autoresearch/attempts/<run> and reverts to the last kept code ('git cherry-pick -n <sha>' "
            "from the result brings it back). Passing commands missing required METRIC lines return a format error "
            "without logging or touching git."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["description"],
            "properties": {
                "description": {
                    "type": "string",
                    "description": "What this experiment tries (commit message on keep; log description).",
                },
                "hypothesis": {
                    "type": "string",
                    "description": "Why you expect improvement (recorded before seeing results).",
                },
                "command": {
                    "type": "string",
                    "description": "Shell command; defaults to ./.auto/measure.sh. When it exists, only it may run.",
                },
                "timeout_seconds": {
                    "type": "number",
                    "description": "Kill benchmark after N seconds (default 600).",
                },
                "checks_timeout_seconds": {
                    "type": "number",
                    "description": "Kill .auto/checks.sh after N seconds (default 300).",
                },
                "keep_on_tie": {
                    "type": "boolean",
                    "description": "Keep even when the metric ties the current best.",
                },
                "revisits_run": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "Earlier discarded run retried after its assumptions changed.",
                },
                "prev_learning": {
                    "type": "string",
                    "description": "Takeaway from the previous run (retro-attached to its ASI record).",
                },
                "asi": {
                    "type": "object",
                    "description": "Extra structured notes (key/value) persisted with the run.",
                },
            },
        },
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": False,
            "openWorldHint": True,
        },
    },
    {
        "name": "autoresearch_status",
        "description": (
            "Show autoresearch session status derived from .auto/log.jsonl: mode, baseline, best, confidence, "
            "secondary metrics, knee/frontier (multi-objective), ignored runs, git branch/dirty state, recent runs "
            "table and learnings. With summary=true returns the deterministic compaction summary (use after context "
            "compaction); with export=true writes .auto/dashboard.html and opens it in the browser."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "summary": {
                    "type": "boolean",
                    "description": "Return the deterministic compaction summary instead of status.",
                },
                "export": {
                    "type": "boolean",
                    "description": "Write .auto/dashboard.html and open it.",
                },
            },
        },
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "autoresearch_clear",
        "description": (
            "Delete .auto/log.jsonl (a timestamped backup .auto/log.jsonl.bak-* is kept first) and reset results. "
            "Remains paused when a playbook (.auto/prompt.md) exists, otherwise off — mirror of pi's `/autoresearch clear`."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {},
        },
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": False,
            "openWorldHint": False,
        },
    },
]

SERVER_INSTRUCTIONS = (
    "Tools for an autonomous autoresearch experiment loop (port of pi-autoresearch). "
    "Flow: experiment_set once at session start (single metric or 2+ objectives), then experiment for every "
    "attempt — edit code, call experiment with a short description/hypothesis, read its KEEP/DISCARD verdict and "
    "tips, repeat. Verify with checks via .auto/checks.sh; benchmark output must emit `METRIC name=number` lines "
    "(and optional `TIMING start|end <stage>` markers) from .auto/measure.sh. Session state lives in .auto/ "
    "(log.jsonl, prompt.md, ideas.md); start every session — and every post-compaction turn — by reading "
    ".auto/prompt.md and calling autoresearch_status. " + BENCHMARK_GUARDRAIL
)


def handle_call(name: str, arguments: dict, cwd: Path) -> dict:
    with LOG_LOCK:
        try:
            if name == "experiment_set":
                return ok_text(tool_experiment_set(arguments, cwd))
            if name == "experiment":
                return ok_text(tool_experiment(arguments, cwd))
            if name == "autoresearch_status":
                return ok_text(tool_status(arguments, cwd))
            if name == "autoresearch_clear":
                return ok_text(tool_clear(arguments, cwd))
            return err_text(f"Unknown tool: {name}")
        except Exception as e:  # never crash the transport on a tool error
            log_debug(f"tool {name} failed: {e!r}")
            return err_text(f"❌ {type(e).__name__}: {e}")


def serve() -> None:
    cwd = Path.cwd()
    out = sys.stdout.buffer
    for raw_line in sys.stdin.buffer:
        line = raw_line.decode("utf-8", errors="replace").strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception:
            continue
        if not isinstance(req, dict):
            continue
        method = req.get("method", "")
        req_id = req.get("id")
        params = req.get("params") or {}
        resp = None
        if method == "initialize":
            requested = params.get("protocolVersion") or "2024-11-05"
            resp = {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": requested,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "autoresearch", "version": VERSION},
                    "instructions": SERVER_INSTRUCTIONS,
                },
            }
        elif method == "ping":
            resp = {"jsonrpc": "2.0", "id": req_id, "result": {}}
        elif method == "tools/list":
            resp = {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
        elif method == "tools/call":
            arguments = params.get("arguments") or {}
            if not isinstance(arguments, dict):
                arguments = {}
            resp = {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": handle_call(params.get("name", ""), arguments, cwd),
            }
        elif method.startswith("notifications/"):
            resp = None
        elif req_id is not None:
            resp = {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            }
        if resp is not None:
            out.write((json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8"))
            out.flush()


# ---------------------------------------------------------------------------
# self-test (temp git repo, no network): exercises the engine end-to-end
# ---------------------------------------------------------------------------


def _run(cmd, cwd, **kw):
    return subprocess.run(
        cmd, cwd=str(cwd), capture_output=True, text=True, errors="replace", **kw
    )


def self_test() -> int:
    root = Path(tempfile.mkdtemp(prefix="autoresearch-selftest-"))
    failures: list[str] = []

    def check(cond, label):
        print(f"{'PASS' if cond else 'FAIL'}  {label}")
        if not cond:
            failures.append(label)

    try:
        _run(["git", "init", "-q"], root)
        _run(["git", "config", "user.email", "selftest@example.invalid"], root)
        _run(["git", "config", "user.name", "selftest"], root)
        (root / "bench.py").write_text(
            "print('METRIC total_ms=100')\nprint('METRIC mem_mb=42')\n",
            encoding="utf-8",
        )
        _run(["git", "add", "-A"], root)
        _run(["git", "commit", "-qm", "baseline code"], root)

        out = tool_experiment_set(
            {
                "name": "selftest",
                "metric_name": "total_ms",
                "metric_unit": "ms",
                "direction": "lower",
                "command_hint": None,
            }
            if False
            else {
                "name": "selftest",
                "metric_name": "total_ms",
                "metric_unit": "ms",
                "direction": "lower",
            },
            root,
        )
        check("Experiment configured" in out, "experiment_set configures session")
        check(
            (root / ".git" / "info" / "exclude").exists()
            and ".auto/" in (root / ".git" / "info" / "exclude").read_text(),
            ".auto/ excluded",
        )

        (root / AUTO_DIR).mkdir(exist_ok=True)
        (root / AUTO_DIR / "measure.sh").write_text(
            "#!/usr/bin/env bash\npython bench.py\n", encoding="utf-8", newline="\n"
        )
        try:
            os.chmod(root / AUTO_DIR / "measure.sh", 0o755)
        except OSError:
            pass

        # baseline: keep (new baseline)
        r1 = tool_experiment({"description": "baseline"}, root)
        check(
            "KEEP" in r1 and "new baseline" in r1,
            f"first run establishes baseline :: {r1.splitlines()[:2]}",
        )

        # improvement -> keep + commit
        (root / "bench.py").write_text(
            "print('METRIC total_ms=80')\nprint('METRIC mem_mb=40')\n", encoding="utf-8"
        )
        r2 = tool_experiment(
            {"description": "improve to 80", "hypothesis": "trim work"}, root
        )
        check("KEEP" in r2, f"improvement kept :: {r2.splitlines()[:2]}")
        log = _run(["git", "log", "--oneline"], root).stdout
        check("improve to 80" in log, "keep auto-committed")

        # regression -> discard, tree reverted to last kept code, attempt saved
        (root / "bench.py").write_text(
            "print('METRIC total_ms=120')\n", encoding="utf-8"
        )
        r3 = tool_experiment({"description": "regress to 120"}, root)
        check(
            "DISCARD" in r3 and "reverted to the last kept code" in r3,
            f"regression discarded+reverted :: {r3.splitlines()[:2]}",
        )
        check(
            "total_ms=80" in (root / "bench.py").read_text(),
            "tree back on last kept code",
        )
        refs = _run(
            ["git", "for-each-ref", "--format=%(refname)", ATTEMPT_REF_PREFIX], root
        ).stdout
        check(
            f"{ATTEMPT_REF_PREFIX}/3" in refs,
            "attempt saved under refs/autoresearch/attempts/<run>",
        )

        # crash -> logged, reverted
        (root / "bench.py").write_text(
            "import sys; print('boom', file=sys.stderr); sys.exit(3)\n",
            encoding="utf-8",
        )
        (root / "extra.py").write_text("x=1\n", encoding="utf-8")
        r4 = tool_experiment({"description": "crashing change"}, root)
        check("CRASH" in r4, f"crash logged :: {r4.splitlines()[:2]}")
        check(not (root / "extra.py").exists(), "crash reverted untracked attempt file")

        # pre-gate: failing .auto/prechecks.sh aborts before the benchmark runs
        (root / AUTO_DIR / "prechecks.sh").write_text(
            "#!/usr/bin/env bash\nexit 1\n", encoding="utf-8", newline="\n"
        )
        (root / "bench.py").write_text(
            "print('METRIC total_ms=10')\n", encoding="utf-8"
        )
        rp = tool_experiment({"description": "great metric, pre-gate fails"}, root)
        precheck_runs = reconstruct_jsonl_state(read_log(root))["results"]
        check(
            "Pre-gate failed" in rp
            and precheck_runs[-1]["status"] == "checks_failed"
            and precheck_runs[-1]["metric"] == 0,
            f"pre-gate failure logged checks_failed(0), benchmark skipped :: {rp.splitlines()[:2]}",
        )
        check(
            "total_ms=80" in (root / "bench.py").read_text(encoding="utf-8"),
            "pre-gate failure reverts to last kept code",
        )
        (root / AUTO_DIR / "prechecks.sh").unlink(missing_ok=True)

        # checks gate
        (root / AUTO_DIR / "checks.sh").write_text(
            "#!/usr/bin/env bash\ngrep -q 'total_ms=999' bench.py\n",
            encoding="utf-8",
            newline="\n",
        )
        (root / "bench.py").write_text(
            "print('METRIC total_ms=70')\n", encoding="utf-8"
        )
        r5 = tool_experiment({"description": "faster but checks fail"}, root)
        check(
            "CHECKS FAILED" in r5,
            f"checks failure blocks keep :: {r5.splitlines()[:2]}",
        )

        # incompatible output: passing command without METRIC -> format error, not logged
        (root / AUTO_DIR / "checks.sh").unlink(missing_ok=True)
        (root / AUTO_DIR / "measure.sh").write_text(
            "#!/usr/bin/env bash\necho hello\n", encoding="utf-8", newline="\n"
        )
        before = len(reconstruct_jsonl_state(read_log(root))["results"])
        r6 = tool_experiment({"description": "no metric emitted"}, root)
        after = len(reconstruct_jsonl_state(read_log(root))["results"])
        check(
            "Incompatible benchmark output" in r6 and after == before,
            "missing METRIC -> format error, not logged",
        )

        # multi-objective geomean smoke
        (root / AUTO_DIR / "measure.sh").write_text(
            "#!/usr/bin/env bash\n"
            "python - <<'PY'\n"
            "import fileinput,sys\n"
            "vals={}\n"
            "for line in open('bench.py'):\n"
            "    pass\n"
            "PY\n"
            "cat multi.txt\n",
            encoding="utf-8",
            newline="\n",
        )
        (root / "multi.txt").write_text(
            "METRIC tps=100\nMETRIC lat_ms=50\n", encoding="utf-8"
        )
        tool_experiment_set(
            {
                "objectives": [
                    {"name": "tps", "unit": "tok/s", "direction": "higher"},
                    {"name": "lat_ms", "unit": "ms", "direction": "lower"},
                ],
                "strategy": "geomean",
                "reset_baseline": True,
            },
            root,
        )
        r7 = tool_experiment({"description": "multi baseline"}, root)
        check("KEEP" in r7, f"geomean baseline kept :: {r7.splitlines()[:3]}")
        (root / "multi.txt").write_text(
            "METRIC tps=120\nMETRIC lat_ms=45\n", encoding="utf-8"
        )
        r8 = tool_experiment({"description": "both improve"}, root)
        check(
            "KEEP" in r8 and "geomean" in r8.lower(),
            f"geomean improvement kept :: {r8.splitlines()[:3]}",
        )

        # status / compaction / export
        s = tool_status({}, root)
        check("Baseline" in s or "baseline" in s.lower(), "status renders")
        comp = tool_status({"summary": True}, root)
        check(
            "Compaction Summary" in comp and "Kept Milestones" in comp,
            "compaction summary renders",
        )
        exp = tool_status({"export": True}, root)
        check(
            (root / AUTO_DIR / "dashboard.html").exists(),
            f"dashboard export writes html :: {exp.splitlines()[:1]}",
        )

        # pause gate + clear
        tool_experiment_set({"mode": "paused"}, root)
        rp = tool_experiment({"description": "must be refused"}, root)
        check("paused" in rp, "experiment refused while paused")
        tool_experiment_set({"mode": "on"}, root)
        rc = tool_clear({}, root)
        check(
            "deleted" in rc and not (root / AUTO_DIR / "log.jsonl").exists(),
            "clear deletes log (backup kept)",
        )
        check(
            any((root / AUTO_DIR).glob("log.jsonl.bak-*")),
            "clear kept timestamped backup",
        )

        print(f"\n{'ALL PASS' if not failures else 'FAILURES: ' + '; '.join(failures)}")
        print(f"(self-test repo left at {root} for inspection)")
        return 1 if failures else 0
    finally:
        pass


def read_log_text(workdir: Path) -> str:
    p = session_file_path(workdir, "log")
    return p.read_text(encoding="utf-8") if p.exists() else ""


read_log = read_log_text


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--self-test":
        sys.exit(self_test())
    serve()
