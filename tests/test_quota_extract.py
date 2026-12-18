#!/usr/bin/env python3
"""Tests for quota_extract.py using synthetic fixtures only.

Fixtures are generated into a temp directory at run time; no real logs,
no secrets, no network. Run: python3 -m pytest tests/  (or plain python3
tests/test_quota_extract.py for a pass count without pytest).
"""

import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import quota_extract as qe  # noqa: E402


def write_jsonl(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n",
                    encoding="utf-8")


def codex_row(ts, total_in, total_cached, total_out, quota):
    return {
        "timestamp": ts,
        "type": "event_msg",
        "payload": {
            "type": "token_count",
            "info": {"total_token_usage": {
                "input_tokens": total_in,
                "cached_input_tokens": total_cached,
                "output_tokens": total_out,
            }},
            "rate_limits": {"primary": {
                "used_percent": quota, "window_minutes": 300,
                "resets_at": "2026-12-16T23:00:00Z",
            }},
        },
    }


def claude_row(ts, msg_id, uncached, creation, read, out):
    return {
        "timestamp": ts,
        "requestId": f"req_{msg_id}",
        "message": {"id": msg_id, "usage": {
            "input_tokens": uncached,
            "cache_creation_input_tokens": creation,
            "cache_read_input_tokens": read,
            "output_tokens": out,
        }},
    }


def collect(tmp, codex_rows=None, claude_rows=None):
    codex_dir = Path(tmp) / "codex"
    claude_dir = Path(tmp) / "claude"
    if codex_rows is not None:
        write_jsonl(codex_dir / "2026" / "rollout-test.jsonl", codex_rows)
    if claude_rows is not None:
        write_jsonl(claude_dir / "proj" / "session.jsonl", claude_rows)
    return qe.collect(str(codex_dir), str(claude_dir))


def test_normal_session_no_anomaly():
    with tempfile.TemporaryDirectory() as tmp:
        rows = [
            codex_row("2026-12-16T10:00:00Z", 20_000, 18_000, 500, 5.0),
            codex_row("2026-12-16T10:01:00Z", 41_000, 37_000, 1_100, 6.0),
            codex_row("2026-12-16T10:02:00Z", 63_000, 57_000, 1_800, 7.0),
        ]
        report = collect(tmp, codex_rows=rows)
        assert report["verdict"]["class"] == "no anomaly found"
        assert report["sources"]["codex"]["requests"] == 3


def test_codex_cache_collapse():
    with tempfile.TemporaryDirectory() as tmp:
        rows = [
            # 90% cached, then cache share collapses to 5% on a big input.
            codex_row("2026-12-16T10:00:00Z", 100_000, 90_000, 500, 10.0),
            codex_row("2026-12-16T10:05:00Z", 200_000, 95_000, 900, 30.0),
        ]
        report = collect(tmp, codex_rows=rows)
        assert report["verdict"]["class"] == "cache-rebuild"
        assert "95,000" in report["verdict"]["discriminating_number"]


def test_quota_moved_no_calls():
    with tempfile.TemporaryDirectory() as tmp:
        rows = [
            codex_row("2026-12-16T10:00:00Z", 50_000, 45_000, 500, 10.0),
            # Quota +20 points, zero token delta in between.
            codex_row("2026-12-16T10:01:00Z", 50_000, 45_000, 500, 30.0),
        ]
        report = collect(tmp, codex_rows=rows)
        assert report["verdict"]["class"] == "mis-counting"
        assert "20" in report["verdict"]["discriminating_number"]


def test_polling_resend():
    with tempfile.TemporaryDirectory() as tmp:
        rows, total_in, total_cached, total_out = [], 0, 0, 0
        for i in range(4):
            total_in += 150_000
            total_cached += 145_000
            total_out += 50
            rows.append(codex_row(f"2026-12-16T10:0{i}:00Z",
                                  total_in, total_cached, total_out,
                                  10.0 + i))
        report = collect(tmp, codex_rows=rows)
        assert report["verdict"]["class"] == "polling-resend"
        assert "600,000" in report["verdict"]["discriminating_number"]


def test_claude_duplicated_usage_lines_deduped():
    with tempfile.TemporaryDirectory() as tmp:
        row = claude_row("2026-12-16T10:00:00Z", "msg_1",
                         1_000, 2_000, 90_000, 400)
        # Same line re-appended 3x (resume) + one genuinely new line.
        rows = [row, row, row,
                claude_row("2026-12-16T10:02:00Z", "msg_2",
                           1_000, 0, 92_000, 300)]
        report = collect(tmp, claude_rows=rows)
        src = report["sources"]["claude_code"]
        assert src["requests"] == 2
        assert src["total_cached"] == 182_000  # not 3x inflated


def test_claude_cache_collapse():
    with tempfile.TemporaryDirectory() as tmp:
        rows = [
            claude_row("2026-12-16T10:00:00Z", "msg_1", 5_000, 0, 95_000, 400),
            claude_row("2026-12-16T10:05:00Z", "msg_2", 90_000, 5_000, 5_000, 300),
        ]
        report = collect(tmp, claude_rows=rows)
        assert report["verdict"]["class"] == "cache-rebuild"


def test_secret_pattern_refusal():
    with tempfile.TemporaryDirectory() as tmp:
        bad_ts = "sk-" + "A" * 32  # synthetic, not a real key
        rows = [
            codex_row(bad_ts, 100_000, 90_000, 500, 10.0),
            codex_row("2026-12-16T10:05:00Z", 200_000, 95_000, 900, 30.0),
        ]
        report = collect(tmp, codex_rows=rows)
        assert report["refused_fields"] >= 1
        assert bad_ts not in json.dumps(report)


def test_never_read_auth_files():
    with tempfile.TemporaryDirectory() as tmp:
        codex_dir = Path(tmp) / "codex"
        write_jsonl(codex_dir / "auth.json",
                    [codex_row("2026-12-16T10:00:00Z", 1, 1, 1, 99.0)])
        write_jsonl(codex_dir / "rollout-ok.jsonl",
                    [codex_row("2026-12-16T10:00:00Z", 20_000, 18_000, 500, 5.0)])
        found = qe.find_files(str(codex_dir), "*.json*")
        assert all(p.name != "auth.json" for p in found)
        assert "auth.json" in qe.NEVER_READ


def test_no_logs_found():
    with tempfile.TemporaryDirectory() as tmp:
        report = qe.collect(str(Path(tmp) / "nope"), str(Path(tmp) / "nope2"))
        assert report["sources"] == {}
        assert report["verdict"]["class"] == "no anomaly found"


if __name__ == "__main__":
    tests = [(n, f) for n, f in sorted(globals().items())
             if n.startswith("test_") and callable(f)]
    passed = failed = 0
    for name, fn in tests:
        try:
            fn()
            passed += 1
            print(f"PASS {name}")
        except AssertionError as exc:
            failed += 1
            print(f"FAIL {name}: {exc}")
    print(f"\n{passed}/{passed + failed} tests passed")
    sys.exit(1 if failed else 0)
