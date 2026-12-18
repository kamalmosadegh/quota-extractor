# Codex quota burn / Claude Code usage limit diagnosis — free local extractor

Your Codex or Claude Code quota burned faster than the work you did. This
single-file Python script reads your own local session logs, classifies how
the quota burned, and prints the one number that discriminates the cause.
Free, standard library only, no network calls, nothing uploaded anywhere.

## Run it

```bash
python3 quota_extract.py            # auto-detects ~/.codex/sessions and ~/.claude/projects
python3 quota_extract.py --json     # machine-readable report
python3 quota_extract.py --codex-dir PATH --claude-dir PATH
```

Requires Python 3.8+. No dependencies, no API key, no account.

## What it reads

- **Codex**: `~/.codex/sessions/**/rollout-*.jsonl` — only `token_count`
  records: token usage counters (including cached input) and the
  `rate_limits` snapshot (`used_percent`, window, reset time) in each.
- **Claude Code**: `~/.claude/projects/**/*.jsonl` — only the `usage`
  counters on assistant lines (uncached input, cache creation, cache read,
  output) and timestamps. Duplicated usage lines and resumed-session
  re-appends are deduplicated by message/request id, so totals are not
  inflated 3–4x the way a naive sum inflates them.

Output is aggregate counters, timestamps, and rate-limit snapshots only.
Message content is never read into the report, file paths are never printed
(counts only), and any field matching an obvious secret pattern
(`sk-…`, GitHub/AWS/Slack token shapes, private-key headers, `password=…`)
is refused — dropped and counted, never emitted.

## What it never reads

Hard-coded never-read list, printed on every run: `auth.json`
(`~/.codex/auth.json`), `.claude.json`, `settings.json`,
`settings.local.json`, `.env`, `credentials.json`, `.credentials.json`.
The script contains no network code at all — read it before you run it;
it is meant to be read. That is the trust model: you run it, on your logs,
and you inspect the output before sharing anything with anyone.

## The three burn classes

1. **Mis-counting** — quota `used_percent` moved while local token delta
   was zero. Discriminating number: quota points moved with 0 local tokens
   in between. This is the only shape that fits a billing/delivery-error
   support case.
2. **Cache-rebuild** — cache share collapsed between requests (drop of
   40+ points on a large input), so a huge context was rebuilt at full
   uncached price. Discriminating number: share before → after, and the
   uncached tokens rebuilt in one request.
3. **Polling-resend** — repeated large inputs (≥50k tokens) with near-zero
   output and barely-growing input: the whole history resent, e.g. by a
   background command polling every few seconds. Discriminating number:
   run length and total input tokens for near-zero output.

If none of the three shapes is present, it says **no anomaly found** —
it does not invent a diagnosis.

## Honest limits

- Your logs prove local volume and cache behaviour. They do **not** prove
  server-side mis-metering; the conversion from tokens to quota percent
  happens on the vendor's side and is not in your logs.
- Vendors' written policy is that individual quota resets/refunds for
  burn are not granted; remedies so far have been mass resets after the
  vendor admitted a systemic metering bug. This tool promises no refund,
  no reset, and no support outcome.
- Copilot is not covered: its local logs do not carry the counters this
  diagnosis needs.
- Thresholds (40-point cache-share drop, 50k polling input) are stated in
  the source and tuned to catch the shapes reported in public issues, not
  every possible anomaly. A clean result means "none of these three
  shapes", not "your quota was billed perfectly".

## Tests

```bash
python3 tests/test_quota_extract.py   # 9 synthetic-fixture tests
```

Fixtures are generated at run time: normal session, Codex and Claude cache
collapse, quota-moved-with-no-calls, polling-resend, duplicated Claude
usage lines, secret-pattern refusal, never-read enforcement, no-logs case.

**Status, honestly:** all 9 tests pass on synthetic fixtures. This tool has
not yet been validated on real user logs — the first real runs are the real
test. If it misreads your logs, open an issue with the aggregate report
(never your raw logs or credentials).

## Free 48-hour diagnosis

Ran it and the number looks wrong, or your pipeline fails silently in a way
you cannot see? I run a free 48-hour silent-failure diagnosis, three slots
a week: silentfailureaudit@proton.me — send the aggregate report only,
never raw logs or credentials.

## License

MIT — see [LICENSE](LICENSE).
