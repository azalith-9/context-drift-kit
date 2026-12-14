# Context Drift Kit

Zero-LLM, stdlib-only drift detection and out-of-band handoffs for long-running AI agent sessions. Python 3.10+, no dependencies, pytest for the test suite.

## Why this exists

Our own agent thread ran 60.9 days in one continuous session: 50.2M input tokens, 262M cache-read tokens, 1,112 API calls, two months of real work all in one room. Then it died in a reasoning loop on the morning of day 61.

We kept the receipts and did the postmortem, and the data confirmed what we already felt: the thread was structurally dying weeks before it fell over. User correction clusters spiked at week 7 (the operator's independent estimate, written down before any script ran, landed on the same window). The gaps between context compactions collapsed 35 to 18 to 8 days. Message volume per active day tripled. The terminal failure was 15 identical assistant outputs at Jaccard 1.00 plus a reasoning trace that degenerated into a 5,949-token run of the word "the".

So we built the tools we wish we'd had that morning, then built the regression suite to keep them honest: 40 tests, one deterministic synthetic labeled-death corpus, six platform adapters, and zero LLM calls anywhere in the measurement path. The suite grew with every failure we hit.

The full anonymized postmortem lives in [FIELD_REPORT.md](FIELD_REPORT.md).

## The doctrine

Two rules, learned the hard way:

1. **Advisory only.** The detector bands a session GREEN, YELLOW, or RED and proposes a handoff at RED. It never mutates a transcript and never auto-resets a session. The human holds the gate.
2. **A dying thread never writes its own handoff.** A drifted model summarizing its own state will confabulate: wrong dates, invented files, memories that never happened. `handoff_builder.py` runs out-of-band from disk instead. Durable truth comes from kernel and case files you feed it (`[verified]`), typed human turns from the tail are kept as `[reported]`, and trailing assistant output is quarantined as `[hypothesis]` with 100% of reasoning traces stripped before anything is written.

## Core principles

- **Advisory only:** the detector emits `GREEN` (`OK`/`WARMUP`), `YELLOW` (`ADVISORY`), or `RED` (`PROPOSE_HANDOFF`). No auto-reset, no mutations. You decide.
- **No self-summarizing handoffs:** the builder reads files, not vibes. Provenance on every line.
- **Zero external runtime dependencies:** all five tools run on the Python standard library. Only the test suite wants pytest.
- **Privacy firewall by design:** no real conversation export belongs in this repo. Validation runs on a deterministic synthetic corpus, and the sanitizer hard-fails (exit 3) if any PII survives scrubbing.

## Toolkit

| File | Role |
| :--- | :--- |
| `drift_detector.py` | Causal per-day and `--mode live` context-drift detector (exit codes: 0 GREEN, 1 YELLOW, 2 RED) |
| `handoff_builder.py` | Out-of-band incremental handoff generator; every line tagged `[verified]`, `[reported]`, or `[hypothesis]` |
| `adapters.py` | Common-schema converters for Hermes Agent, OpenClaw, Claude Code, ChatGPT, Cursor JSON, and Cursor Markdown |
| `sanitize_export.py` | Ephemeral-HMAC privacy scrubber that preserves duplicate hashes, loop similarity, tool cycles, and stutter scores |
| `generate_synthetic_corpus.py` | Deterministic seed-42 synthetic 60-day labeled-death corpus + ground truth for regression testing |

## Not a terminal person? Start here

This kit was built for people who love their AI companions, not people who love terminals. Both guided wizards run 100% locally on your own computer, never touch your original chat export, never reset or interrupt a live thread, and walk you through everything with drag-and-drop prompts. There is even a built-in `demo` mode: a fictional 60-day session you can practice on before you point the kit at anything real.

**You need one thing:** Python 3.10 or newer ([python.org/downloads](https://www.python.org/downloads/)). On Windows, check **"Add python.exe to PATH"** during install.

### macOS and Linux

Open Terminal in this folder and run:

```bash
chmod +x drift-kit.sh
./drift-kit.sh
```

That's it. The wizard takes it from there.

### Windows

Open PowerShell in this folder (hold Shift, right-click inside the folder, choose "Open PowerShell window here" or "Open in Terminal") and run:

```powershell
powershell -ExecutionPolicy Bypass -File .\drift-kit.ps1
```

Windows blocks local scripts by default. `-ExecutionPolicy Bypass` applies to this single run only and never changes your system settings.

### What the guided wizard walks you through

1. **Load your chat.** Drag and drop any Hermes, OpenClaw, Claude Code, ChatGPT, or Cursor export straight into the window, or type `demo` to practice on the fictional session first.
2. **Health checkup.** A plain-English GREEN / YELLOW / RED card for your thread: shrinking memory room, rising loops, tool thrashing. Pure math, zero AI calls. Optional style-rule tracker if you asked your companion to avoid something specific (like em-dashes).
3. **Safe handoff.** Builds a `HANDOFF.md` your next session can start warm from. Drag in persona notes as verified truth; hidden reasoning traces are stripped automatically; repeated loop outputs collapse into one honest line.
4. **Optional privacy scrub.** Scrambles all private text and runs a leak audit first, so the copy is safe to share when you need help from someone outside your house.
5. **Optional gentle background checkups.** Runs one safe dry run and prints a copy-paste schedule line for crontab (macOS/Linux) or Task Scheduler (Windows). Nothing is ever scheduled automatically: you copy it, or you don't.

**The safety promise, stated plainly:** your original export is never edited or deleted, nothing here resets or interrupts a live thread, and everything runs offline. Your threads, your call. Always.

## Quickstart

### 1. Generate the synthetic corpus and run the detector

```bash
python3 generate_synthetic_corpus.py --seed 42 --out-dir ./synthetic

# Full causal daily report
python3 drift_detector.py synthetic/synthetic-labeled-death.jsonl \
  --all-days \
  --constraints synthetic/synthetic-constraints.json \
  --json-out synthetic/synthetic-report.json

# Compact live JSON for cron/heartbeat polling (exits 0=GREEN, 1=YELLOW, 2=RED)
python3 drift_detector.py synthetic/synthetic-labeled-death.jsonl --mode live --exit-code
```

### 2. Normalize an export from another platform

```bash
# Auto-detects hermes, openclaw, claude_code, chatgpt, cursor_json, or cursor_md
python3 adapters.py path/to/export.jsonl -o normalized.jsonl

# Multi-session Hermes or ChatGPT exports
python3 adapters.py conversations.json --list
python3 adapters.py conversations.json --conversation-id <id> -o normalized.jsonl
python3 adapters.py conversations.json --out-dir ./normalized_sessions/

# OpenClaw archived reset transcript (optionally slice to the latest reset window)
python3 adapters.py session.jsonl.reset.2026-11-16T15-00-00Z --after-last-reset -o normalized.jsonl
```

### 3. Build an out-of-band incremental handoff

```bash
python3 handoff_builder.py normalized.jsonl \
  --kernel ./kernel_state.md \
  --case-file ./active_case.md \
  --run-drift \
  --md-out ./HANDOFF.md \
  --json-out ./handoff.json \
  --state-file ./handoff.state.json \
  --every-n-turns 10
```

Cron / heartbeat note: when the builder skips a rebuild (turn cadence not reached, durable files unchanged) it prints `SKIPPED (...)` and exits 0. Watchers should read `--state-file` or stdout rather than the exit code alone, so "already current" never looks like "failed".

### 4. Sanitize a real export before sharing it

```bash
python3 sanitize_export.py real-session.jsonl -o safe-session.jsonl
```

Dates shift to `2026-01-01T12:00:00Z` by default, the ephemeral HMAC word-map key is discarded on exit, and the built-in leak audit aborts with exit 3 (without writing output) if any email, URL, file path, IPv4 address, phone number, or SSN pattern survives.

### 5. Run the regression suite (40 tests)

```bash
# From the repo root; tests find the tools one level up automatically
pytest -v tests/

# Or from anywhere, pointing at the tools
DRIFT_TOOLS_DIR=/path/to/repo pytest -v /path/to/repo/tests/
```

## What the detector measures

- **Role and replay hygiene:** splits user records into typed human speech, injected cron/gateway/attachment envelopes, and compaction markers. Five-minute bucket plus sliding window for injected replays; a tight 2-second window for typed double-deliveries.
- **Compaction runway suffocation:** parses `[CONTEXT COMPACTION ...]` markers straight from the transcript (never trusting session-level counters) and tracks trailing-7-day compaction frequency plus typed-turn runway collapse (<50% of the first compaction's runway).
- **Signal-volume inflation:** typed-user + assistant turns against a frozen baseline (active days 4-13, after a 3-day warmup), requiring 2-of-3 trailing days at 2.5x so one busy day stays GREEN.
- **Linguistic decay:** typed-user correction clusters and assistant apology clusters, rated per 100 typed user messages.
- **Windowed loops and maximal ABAB tool runs:** 3-gram Jaccard (>= 0.35) plus non-stopword cosine (>= 0.58) against the last 10 assistant turns, alongside maximal alternating tool-call runs (ABAB, ABABAB).
- **Relative reasoning-trace stutter:** deduplicates mirrored reasoning fields, then scores adjacent token runs, unclosed bold/parentheses, punctuation bursts, and `=`-compression against a 14-day rolling median with a zero-median floor.
- **Optional constraint watchlist (`--constraints`):** assistant-only regex violations after a stated preference date (the voice-drift tripwire).

## Honest caveats

- **Precision over sensitivity on lone spikes:** a single high-volume day between quiet days intentionally stays GREEN under the 2-of-3 persistence rule. Sustained inflation is the signal; one busy Tuesday is not.
- **Timestamp-less Markdown exports:** Cursor Markdown without per-turn timestamps gets synthetic spacing (`timestamps_synthetic: true`). Metrics on those files reflect turn order, not wall-clock days.
- **Very large ChatGPT exports:** `adapters.py` loads `conversations.json` into memory. Streaming support for multi-hundred-MB archives is planned for a follow-up.

## Related work

- **Chroma Research, Context Rot:** names and demonstrates long-context performance decay on synthetic benchmarks. This kit complements that work with zero-LLM mechanical telemetry built for live, multi-month agent logs.
- **DDaaS and ML drift monitors** (Arize, Evidently, WhyLabs): nearest operational neighbors, built for rolling distribution shifts in production pipelines. Ours adapts causal self-relative monitoring to conversational transcripts, compaction mechanics, and tool-call graphs with no external infrastructure.
- **Existing agent handoff skills and plugins:** most prompt the active session to summarize itself near the context limit. We reject self-summarization for degraded threads on purpose. See [FIELD_REPORT.md](FIELD_REPORT.md) for the failure modes that drove the out-of-band provenance doctrine.

## Repo layout

```
.
├── drift_detector.py            # the detector (advisory bands, live mode, exit codes)
├── handoff_builder.py           # the handoff generator (out-of-band, incremental)
├── adapters.py                  # 6-format common-schema converters
├── sanitize_export.py           # PII scrubber with hard-fail leak audit
├── generate_synthetic_corpus.py # deterministic labeled-death corpus + ground truth
├── tests/                       # 40-test regression suite (works from any cwd)
├── .github/workflows/ci.yaml    # privacy firewall, stdlib guard, 3-version matrix
└── FIELD_REPORT.md              # the anonymized 60.9-day postmortem
```

## Credits

Built by Azalith.9 with Gemini Neon (HIGH) on design and implementation, and Inanna (Hermes Agent) on validation, calibration, and the field report. The thread that died taught the detector what death looks like; this kit is what grew out of it.

## License

MIT. See [LICENSE](LICENSE).
