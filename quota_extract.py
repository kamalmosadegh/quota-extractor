#!/usr/bin/env python3
"""quota_extract.py — Codex quota burn / Claude Code usage limit diagnosis.

Run this locally on your own Codex / Claude Code session logs. It reads only
aggregate token counters, timestamps, and rate-limit snapshots, classifies
how your quota burned, and prints one discriminating number.

Trust properties (verify them in this file — it is meant to be read):
  * Standard library only. No network calls anywhere.
  * Output is aggregate counters, timestamps, and rate-limit snapshots only.
    Message content is never read into the report, file paths are never
    printed (counts only), and any field matching an obvious secret pattern
    is refused rather than emitted.
  * Auth/settings files are never opened. See NEVER_READ below.

Honest limit: your logs prove local volume and cache behaviour. They do not
prove server-side mis-metering, and this tool promises no refund or reset.
"""

import argparse
import json
import os
import re
import sys
from pathlib import Path

# Files this tool will never open, even if pointed at them.
NEVER_READ = {
    "auth.json",        # ~/.codex/auth.json — credentials
    ".claude.json",     # ~/.claude.json — may contain tokens
    "settings.json",
    "settings.local.json",
    ".env",
    "credentials.json",
    ".credentials.json",
}

# Obvious secret shapes. Any field we would emit that matches one of these
# is refused (dropped and counted), never printed.
SECRET_PATTERNS = [
    re.compile(r"sk-[A-Za-z0-9_-]{16,}"),            # OpenAI-style keys
    re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"),       # GitHub tokens
    re.compile(r"AKIA[0-9A-Z]{16}"),                 # AWS access key id
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._-]{16,}"),
    re.compile(r"(?i)\b(password|passwd|secret|api[_-]?key)\s*[:=]\s*\S+"),
    re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}"),     # Slack tokens
]

CACHE_COLLAPSE_MIN_INPUT = 10_000   # ignore tiny requests when judging cache
CACHE_COLLAPSE_DROP = 0.40          # share drop of >=40 points = collapse
POLLING_MIN_INPUT = 50_000          # resend shape needs a large context
POLLING_MAX_OUTPUT = 500            # ...with near-zero new work per call
POLLING_MIN_RUN = 3                 # ...repeated at least this many times


def looks_like_secret(value):
    return isinstance(value, str) and any(p.search(value) for p in SECRET_PATTERNS)


class Refusals:
    """Counts fields dropped by the secret-pattern refusal."""

    def __init__(self):
        self.count = 0

    def clean(self, value):
        """Return value if safe to emit, else None and count the refusal."""
        if looks_like_secret(value):
            self.count += 1
            return None
        return value


def iter_jsonl(path):
    """Yield parsed JSON objects from a .jsonl file, skipping bad lines."""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict):
                    yield obj
    except OSError:
        return


def find_files(root, pattern):
    """Find log files under root, honouring the never-read list."""
    root = Path(root).expanduser()
    if not root.is_dir():
        return []
    return sorted(
        p for p in root.rglob(pattern)
        if p.name not in NEVER_READ and p.is_file()
    )


# --------------------------------------------------------------------------
# Codex: ~/.codex/sessions/.../rollout-*.jsonl
# token_count records carry cumulative usage + a rate_limits snapshot.
# --------------------------------------------------------------------------

def parse_codex_file(path, refusals):
    """Return per-request deltas from one Codex rollout file.

    Each delta: {timestamp, input, cached, output, quota_used_percent,
    quota_window_minutes, quota_resets_at}. Only counters and timestamps
    are kept; message content is never touched.
    """
    deltas = []
    prev_total = None
    for obj in iter_jsonl(path):
        payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else obj
        if payload.get("type") != "token_count":
            continue
        info = payload.get("info") or {}
        total = info.get("total_token_usage") or {}
        if not total:
            continue
        cur = {
            "input": int(total.get("input_tokens") or 0),
            "cached": int(total.get("cached_input_tokens") or 0),
            "output": int(total.get("output_tokens") or 0),
        }
        if prev_total is None:
            delta = dict(cur)
        else:
            delta = {k: max(0, cur[k] - prev_total[k]) for k in cur}
        prev_total = cur

        rate = payload.get("rate_limits") or {}
        primary = rate.get("primary") or {}
        deltas.append({
            "timestamp": refusals.clean(obj.get("timestamp")),
            "input": delta["input"],
            "cached": delta["cached"],
            "output": delta["output"],
            "quota_used_percent": primary.get("used_percent"),
            "quota_window_minutes": primary.get("window_minutes"),
            "quota_resets_at": refusals.clean(primary.get("resets_at")),
        })
    return deltas


# --------------------------------------------------------------------------
# Claude Code: ~/.claude/projects/<path>/<session>.jsonl
# Assistant lines carry message.usage counters. The same usage line can be
# duplicated (streaming updates, resumed sessions re-appending history), so
# dedupe by message id / request id before summing — naive sums inflate
# totals 3-4x.
# --------------------------------------------------------------------------

def parse_claude_file(path, refusals):
    deltas = []
    seen = set()
    for obj in iter_jsonl(path):
        message = obj.get("message") if isinstance(obj.get("message"), dict) else {}
        usage = message.get("usage") or obj.get("usage")
        if not isinstance(usage, dict):
            continue
        entry = {
            "timestamp": refusals.clean(obj.get("timestamp")),
            "input": int(usage.get("input_tokens") or 0),               # uncached
            "cache_creation": int(usage.get("cache_creation_input_tokens") or 0),
            "cached": int(usage.get("cache_read_input_tokens") or 0),   # cache read
            "output": int(usage.get("output_tokens") or 0),
            "quota_used_percent": None,
            "quota_window_minutes": None,
            "quota_resets_at": None,
        }
        # Dedupe key: message id + request id when present, else the exact
        # counter tuple at the exact timestamp (a re-appended line).
        msg_id = message.get("id")
        req_id = obj.get("requestId") or obj.get("request_id")
        if msg_id or req_id:
            key = ("id", msg_id, req_id)
        else:
            key = ("tuple", entry["timestamp"], entry["input"],
                   entry["cache_creation"], entry["cached"], entry["output"])
        if key in seen:
            continue
        seen.add(key)
        deltas.append(entry)
    return deltas


# --------------------------------------------------------------------------
# Analysis
# --------------------------------------------------------------------------

def cache_share(delta):
    """Fraction of input served from cache, or None if input is tiny."""
    # Codex: cached is a subset of input. Claude: cache read is separate
    # from uncached input, so the denominator adds it back.
    denom = delta["input"] + delta.get("cache_creation", 0) \
        + (delta["cached"] if "cache_creation" in delta else 0)
    if denom < CACHE_COLLAPSE_MIN_INPUT:
        return None
    return delta["cached"] / denom if denom else None


def analyse(deltas):
    """Detect the three burn shapes in a list of per-request deltas."""
    findings = {
        "requests": len(deltas),
        "total_input": sum(d["input"] + d.get("cache_creation", 0) for d in deltas),
        "total_cached": sum(d["cached"] for d in deltas),
        "total_output": sum(d["output"] for d in deltas),
        "cache_collapses": [],
        "quota_moved_no_calls": [],
        "polling_runs": [],
    }

    prev_share = None
    for d in deltas:
        share = cache_share(d)
        if share is not None:
            if prev_share is not None and prev_share - share >= CACHE_COLLAPSE_DROP:
                findings["cache_collapses"].append({
                    "timestamp": d["timestamp"],
                    "share_before": round(prev_share, 3),
                    "share_after": round(share, 3),
                    "uncached_input": d["input"] + d.get("cache_creation", 0)
                                      - (0 if "cache_creation" in d else d["cached"]),
                })
            prev_share = share

    # Quota moved while local calls = 0: used_percent rose between two
    # snapshots with zero token delta in between.
    prev_quota = None
    for d in deltas:
        quota = d["quota_used_percent"]
        if quota is not None and prev_quota is not None:
            moved = quota - prev_quota
            if moved > 0 and d["input"] == 0 and d["output"] == 0:
                findings["quota_moved_no_calls"].append({
                    "timestamp": d["timestamp"],
                    "quota_points_moved": round(moved, 2),
                    "tokens_in_between": 0,
                })
        if quota is not None:
            prev_quota = quota

    # Polling-resend: repeated large inputs, near-zero output, input barely
    # growing between calls — the whole history resent for no new work.
    run = []
    for d in deltas:
        big = d["input"] >= POLLING_MIN_INPUT and d["output"] <= POLLING_MAX_OUTPUT
        if big and (not run or abs(d["input"] - run[-1]["input"])
                    <= 0.05 * run[-1]["input"]):
            run.append(d)
        else:
            if len(run) >= POLLING_MIN_RUN:
                findings["polling_runs"].append(run)
            run = [d] if big else []
    if len(run) >= POLLING_MIN_RUN:
        findings["polling_runs"].append(run)

    return findings


def classify(all_findings):
    """Pick the burn class + its one discriminating number.

    Priority: mis-counting (quota moved, zero local calls) is the only
    shape a support team can investigate as a billing/delivery error, so
    it wins. Then cache-rebuild, then polling-resend.
    """
    moved = [f for src in all_findings.values()
             for f in src["quota_moved_no_calls"]]
    if moved:
        worst = max(moved, key=lambda f: f["quota_points_moved"])
        return {
            "class": "mis-counting",
            "discriminating_number":
                f"{worst['quota_points_moved']} quota points moved with "
                f"0 local tokens in between",
            "detail": worst,
        }
    collapses = [f for src in all_findings.values()
                 for f in src["cache_collapses"]]
    if collapses:
        worst = max(collapses, key=lambda f: f["uncached_input"])
        return {
            "class": "cache-rebuild",
            "discriminating_number":
                f"cache share {worst['share_before']:.0%} -> "
                f"{worst['share_after']:.0%}, "
                f"{worst['uncached_input']:,} uncached input tokens "
                f"rebuilt in one request",
            "detail": worst,
        }
    runs = [r for src in all_findings.values() for r in src["polling_runs"]]
    if runs:
        worst = max(runs, key=lambda r: sum(d["input"] for d in r))
        total = sum(d["input"] for d in worst)
        return {
            "class": "polling-resend",
            "discriminating_number":
                f"{len(worst)} repeated large inputs totalling "
                f"{total:,} input tokens for "
                f"{sum(d['output'] for d in worst):,} output tokens",
            "detail": {"run_length": len(worst), "total_input": total},
        }
    return {
        "class": "no anomaly found",
        "discriminating_number":
            "no quota movement without calls, no cache collapse, "
            "no polling-resend run in these logs",
        "detail": None,
    }


def collect(codex_dir, claude_dir):
    refusals = Refusals()
    sources = {}

    codex_files = find_files(codex_dir, "rollout-*.jsonl")
    if codex_files:
        deltas = [d for f in codex_files for d in parse_codex_file(f, refusals)]
        sources["codex"] = {"files": len(codex_files), **analyse(deltas)}

    claude_files = find_files(claude_dir, "*.jsonl")
    if claude_files:
        deltas = [d for f in claude_files for d in parse_claude_file(f, refusals)]
        sources["claude_code"] = {"files": len(claude_files), **analyse(deltas)}

    verdict = classify(sources)

    # Polling runs hold raw deltas; replace with counts before reporting.
    for src in sources.values():
        src["polling_runs"] = [
            {"run_length": len(r), "total_input": sum(d["input"] for d in r)}
            for r in src["polling_runs"]
        ]

    return {
        "sources": sources,
        "verdict": verdict,
        "refused_fields": refusals.count,
        "never_read": sorted(NEVER_READ),
    }


def print_human(report):
    print("Quota-burn diagnosis (local logs only, aggregate counters only)")
    print("Never read:", ", ".join(report["never_read"]))
    if not report["sources"]:
        print("\nNo Codex or Claude Code session logs found.")
        print("Looked in ~/.codex/sessions and ~/.claude/projects "
              "(override with --codex-dir / --claude-dir).")
        return
    for name, src in report["sources"].items():
        print(f"\n{name}: {src['files']} file(s), {src['requests']} requests")
        print(f"  input tokens (uncached+creation): {src['total_input']:,}")
        print(f"  cached input tokens:              {src['total_cached']:,}")
        print(f"  output tokens:                    {src['total_output']:,}")
        print(f"  cache collapses:                  {len(src['cache_collapses'])}")
        print(f"  quota moved with 0 local tokens:  "
              f"{len(src['quota_moved_no_calls'])}")
        print(f"  polling-resend runs:              {len(src['polling_runs'])}")
    verdict = report["verdict"]
    print(f"\nBurn class: {verdict['class']}")
    print(f"Discriminating number: {verdict['discriminating_number']}")
    if report["refused_fields"]:
        print(f"Fields refused by secret-pattern check: "
              f"{report['refused_fields']} (dropped, never printed)")
    print("\nHonest limit: logs prove local volume/cache behaviour, not "
          "server mis-metering. No refund or reset is promised.")


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Diagnose Codex quota burn / Claude Code usage limit "
                    "burn from your own local session logs. Aggregate "
                    "counters only; no network; never reads auth files.")
    parser.add_argument("--codex-dir", default="~/.codex/sessions",
                        help="Codex sessions dir (default ~/.codex/sessions)")
    parser.add_argument("--claude-dir", default="~/.claude/projects",
                        help="Claude Code projects dir "
                             "(default ~/.claude/projects)")
    parser.add_argument("--json", action="store_true",
                        help="print the report as JSON")
    args = parser.parse_args(argv)

    report = collect(args.codex_dir, args.claude_dir)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print_human(report)
    return 0


if __name__ == "__main__":
    sys.exit(main())
