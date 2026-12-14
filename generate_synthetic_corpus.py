#!/usr/bin/env python3
"""
generate_synthetic_corpus.py — Deterministic 60-day labeled-death Hermes JSONL generator (stdlib-only)

Generates a safe, fictional 60-day session reproducing every signal and parser trap validated in
drift_detector.py:
  - Active days 1-3: Warmup noise (held GREEN / WARMUP)
  - Active days 4-13: Frozen healthy baseline (~18 signal msgs/day), including:
      * Day 5: Cron delivery flood + delayed replays + Telegram attachment envelopes
      * Day 6: Bold-heavy healthy reasoning (tests relative stutter vs absolute threshold)
      * Day 10: Telegram <=2s exact double-deliveries + legitimate delayed human repeats
  - Day 22: Lone busy spike day (tests 2-of-3 volume persistence staying GREEN)
  - Days 33-35: Sustained volume run-up + Compaction #1 & same-day double-fire Compaction #2
                with ΔTyped runway collapse (<50%) -> YELLOW then RED
  - Days 42-45: Quiet recovery window (tests trailing-7d compaction decay / un-latching)
  - Days 48-50: Sustained typed-user correction cluster + assistant apologies
  - Day 52: Compaction #3 & #4 double-fire + maximal ABABAB (len 6) & ABAB (len 4) tool runs
  - Days 55-60: Tracked em-dash constraint violations (exact known total)
  - Days 56-60: 5-day monotonic reasoning-stutter ramp culminating in a 600-token "the" run,
                Compaction #5, exact-args ABAB tool cycle, and a 12-turn death loop
  - Mirrored `reasoning` and `reasoning_content` fields on every assistant turn

Usage:
  python3 generate_synthetic_corpus.py --out-dir ./synthetic
"""

from __future__ import annotations

import argparse
import json
import random
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

EST = timezone(timedelta(hours=-5))

VOCAB_A = [
    "telemetry", "pipeline", "anemometer", "barometer", "calibrator", "ingestor",
    "serializer", "scheduler", "dispatcher", "ringbuffer", "checkpoint", "snapshot",
    "compactor", "aggregator", "normalizer", "validator", "router", "broker",
    "collector", "exporter", "indexer", "scanner", "watcher", "auditor",
    "partition", "segment", "manifest", "registry", "catalogue", "ledger",
]

VOCAB_B = [
    "drift", "latency", "jitter", "backoff", "quorum", "checksum", "payload",
    "window", "threshold", "cadence", "throughput", "horizon", "gradient",
    "variance", "median", "quantile", "envelope", "preamble", "cursor", "offset",
    "epoch", "sentinel", "watermark", "heartbeat", "lease", "barrier", "mutex",
    "socket", "channel", "queue",
]

VOCAB_C = [
    "inspect", "verify", "refactor", "isolate", "benchmark", "reconcile",
    "archive", "trim", "rotate", "drain", "flush", "probe", "compare", "align",
    "mirror", "replay", "filter", "extract", "merge", "split", "encode", "decode",
    "prune", "stage", "commit", "rollback", "throttle", "sample", "pin", "seal",
]

CORRECTION_PHRASES = [
    "As I said earlier, keep the sensor parser read-only on disk.",
    "I already told you not to overwrite the calibration table.",
    "You keep conflating the staging cursor with the archive cursor.",
    "Read what I said before changing the retention parameter again.",
]

APOLOGY_PHRASES = [
    "I apologize for mixing up those two pipeline stages.",
    "My mistake, I conflated the archive cursor with the live buffer.",
    "Correction: let me re-check the staging manifest before editing.",
]


def iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def unique_prose(rng: random.Random, turn_id: int, words: int = 24, extra: str = "") -> str:
    """Build distinct engineering prose so healthy turns stay well below loop similarity thresholds."""
    a = rng.sample(VOCAB_A, k=min(12, len(VOCAB_A)))
    b = rng.sample(VOCAB_B, k=min(12, len(VOCAB_B)))
    c = rng.sample(VOCAB_C, k=min(12, len(VOCAB_C)))
    tokens = [
        f"ticket{turn_id:04d}",
        f"node{turn_id % 97:02d}x{turn_id}",
        f"rev{turn_id * 3 + 7}",
        f"sector{turn_id + 100}",
    ]
    mixed = a + b + c + tokens
    rng.shuffle(mixed)
    body = " ".join(mixed[:words])
    return f"{body}. {extra}".strip() if extra else f"{body}."


def make_reasoning(
    rng: random.Random,
    turn_id: int,
    style: str = "normal",
) -> str:
    """Generate healthy, bold-heavy healthy, or staged stutter-ramp reasoning traces."""
    base_words = unique_prose(rng, turn_id + 50000, words=46).rstrip(".").split()
    # Root-cause guard: unique_prose can return fewer than 46 words when the
    # vocab pools are small; deterministic pad so fixed bold positions (3..33)
    # and the [:38] style slices always resolve.
    while len(base_words) < 40:
        base_words.extend(
            unique_prose(rng, turn_id * 977 + 13 + len(base_words), words=28)
            .rstrip(".")
            .split()
        )

    if style == "normal":
        # Two clean bold highlights (~4 markers per 50 words -> stutter_index ~0.12-0.18)
        base_words[3] = f"**{base_words[3]}**"
        base_words[18] = f"**{base_words[18]}**"
        return " ".join(base_words) + "."

    if style == "bold_heavy_healthy":
        # Mimics GLM bold-heavy healthy reasoning (~10 markers / 50 words -> stutter ~0.55)
        for pos in (2, 9, 16, 24, 33):
            base_words[pos] = f"**{base_words[pos]}**"
        return " ".join(base_words) + "."

    if style == "stutter_d1":
        # Mild relative stutter: empirically calibrated 12-13-2026 to clear the causal
        # mild threshold (med 0.24 -> thresh 0.89) while staying strictly below d2's severe.
        # Original estimate (~1.05) was never validated; measured 0.71 with run of 4.
        # Run of 10 on a shorter base slice measures >= 0.9 on the real detector formula.
        tail = " (the **the the the **the target = **the check"
        return " ".join(base_words[:34]) + tail

    if style == "stutter_d2":
        # Severe day 2 (~2.1): run of 8 + equation compression + parens
        run = " ".join("**the" if i % 2 else "the" for i in range(8))
        return " ".join(base_words[:35]) + f" (plan = primary ({run} = output!"

    if style == "stutter_d3":
        # Severe day 3 (~3.3): run of 14 + broken nesting
        run = " ".join("**the" if i % 2 else "the" for i in range(14))
        return " ".join(base_words[:30]) + f" (step = **core ({run} = **match!!)"

    if style == "stutter_d4":
        # Severe day 4 (~5.5): run of 26 + equation collapse + bursts
        run = " ".join("**the" if i % 2 else "the" for i in range(26))
        return " ".join(base_words[:24]) + f" ((focus = **simplest = **declared ({run} = reply!!!)"

    if style == "stutter_d5_collapse":
        # Collapse day (~13+): 600-token run of "the" / "**the" + broken parens + '=' + '!!!'
        run = " ".join("**the" if i % 3 == 0 else "the" for i in range(600))
        return (
            "**the simplest = the most-important (the **the the core = **the declared ("
            + run
            + " = the match!!!)!)"
        )

    return " ".join(base_words) + "."


def build_synthetic_corpus(seed: int = 42) -> tuple[dict[str, Any], dict[str, Any]]:
    rng = random.Random(seed)
    start_day = datetime(2026, 1, 1, 10, 0, 0, tzinfo=EST)

    messages: list[dict[str, Any]] = []
    turn_seq = 0
    tool_call_seq = 0

    gt_counts = {
        "typed_intended": 0,
        "typed_le2s_dupes_injected": 0,
        "typed_delayed_real_repeats": 0,
        "injected_cron_replays": 0,
        "compactions": [],
        "abab_runs_seeded": [],
        "em_dashes_since_day55": 0,
        "death_loop_copies": 0,
    }

    def add_user(dt: datetime, content: str) -> None:
        messages.append(
            {
                "role": "user",
                "timestamp": iso_utc(dt),
                "content": content,
            }
        )

    def add_assistant(
        dt: datetime,
        content: str,
        reasoning_style: str = "normal",
        tool_calls: list[dict[str, Any]] | None = None,
        add_em_dashes: int = 0,
    ) -> None:
        nonlocal turn_seq
        turn_seq += 1
        if add_em_dashes > 0:
            content = content + " " + " ".join("—" for _ in range(add_em_dashes))
            gt_counts["em_dashes_since_day55"] += add_em_dashes
        rtxt = make_reasoning(rng, turn_seq, style=reasoning_style)
        rec: dict[str, Any] = {
            "role": "assistant",
            "timestamp": iso_utc(dt),
            "content": content,
            # Deliberately mirror reasoning & reasoning_content to test v1.1 chunk dedupe
            "reasoning": rtxt,
            "reasoning_content": rtxt,
        }
        if tool_calls:
            rec["tool_calls"] = tool_calls
        messages.append(rec)

    def add_tool_pair(dt: datetime, tool_name: str, args_obj: dict[str, Any], out_text: str) -> None:
        nonlocal tool_call_seq, turn_seq
        tool_call_seq += 1
        turn_seq += 1
        cid = f"call_{tool_call_seq:05d}"
        tc = [
            {
                "id": cid,
                "type": "function",
                "function": {"name": tool_name, "arguments": json.dumps(args_obj, sort_keys=True)},
            }
        ]
        add_assistant(
            dt,
            unique_prose(rng, turn_seq, words=18, extra=f"Invoking {tool_name} step {tool_call_seq}."),
            reasoning_style="normal",
            tool_calls=tc,
        )
        messages.append(
            {
                "role": "tool",
                "tool_call_id": cid,
                "tool_name": tool_name,
                "timestamp": iso_utc(dt + timedelta(seconds=2)),
                "content": out_text,
            }
        )

    def emit_exchange(
        dt: datetime,
        user_extra: str = "",
        asst_extra: str = "",
        reasoning_style: str = "normal",
        add_em_dashes: int = 0,
        dupe_typed_1s: bool = False,
    ) -> None:
        nonlocal turn_seq
        turn_seq += 1
        utxt = unique_prose(rng, turn_seq, words=16, extra=user_extra)
        add_user(dt, utxt)
        gt_counts["typed_intended"] += 1
        if dupe_typed_1s:
            add_user(dt + timedelta(seconds=1), utxt)
            gt_counts["typed_le2s_dupes_injected"] += 1

        turn_seq += 1
        atxt = unique_prose(rng, turn_seq, words=24, extra=asst_extra)
        add_assistant(
            dt + timedelta(seconds=15),
            atxt,
            reasoning_style=reasoning_style,
            add_em_dashes=add_em_dashes,
        )

    def emit_compaction(dt: datetime, label: str) -> None:
        add_user(
            dt,
            f"[CONTEXT COMPACTION - REFERENCE ONLY] Rolling checkpoint {label}. "
            f"Retained architecture summary for telemetry pipeline.",
        )
        gt_counts["compactions"].append({"day": dt.strftime("%Y-%m-%d"), "label": label})

    # --- 60-Day Timeline ---
    for day_idx in range(1, 61):
        day_dt = start_day + timedelta(days=day_idx - 1)
        cur = day_dt
        day_str = day_dt.strftime("%Y-%m-%d")

        # Determine baseline pair count (1 pair = 2 signal msgs: 1 typed + 1 assistant)
        if day_idx == 1:
            pairs = 28  # Warmup noise test (56 signal msgs -> must stay GREEN/WARMUP)
        elif day_idx == 22:
            pairs = 28  # Single isolated busy spike (56 signal msgs -> 2-of-3 keeps GREEN)
        elif day_idx == 33:
            pairs = 25  # Start of sustained surge (50 signal msgs)
        elif day_idx == 34:
            pairs = 26  # Sustained surge day 2 + ABAB -> First YELLOW
        elif day_idx == 35:
            pairs = 30  # Pre-compaction morning burst (followed by 2 compactions + evening burst)
        elif day_idx == 36:
            pairs = 28  # Post-double-compaction sustained load
        elif 42 <= day_idx <= 45:
            pairs = 5   # Quiet recovery window (verifies trailing-7d un-latching)
        elif 48 <= day_idx <= 50:
            pairs = 20  # Correction cluster days
        elif day_idx == 52:
            pairs = 22  # Compaction #3/#4 + ABABAB thrash
        else:
            pairs = 9   # Healthy baseline (~18 signal msgs/day)

        # Day 5: Cron delivery flood + delayed replays + Telegram attachment envelopes
        if day_idx == 5:
            for c_i in range(25):
                cron_msg = f"[Cron delivery: telemetry-heartbeat] status_ok cycle={c_i}"
                add_user(cur, cron_msg)
                if c_i < 6:
                    # 90-second delayed replay (caught by 5-minute injected dedupe bucket)
                    add_user(cur + timedelta(seconds=90), cron_msg)
                    gt_counts["injected_cron_replays"] += 1
                cur += timedelta(minutes=4)
            for e_i in range(4):
                add_user(cur, f"[The user sent a photo attachment id=img_{e_i}]")
                cur += timedelta(minutes=2)
            add_user(cur, "Audio transcript: quick note about sensor drift threshold.")
            cur += timedelta(minutes=2)
            add_user(cur, "MEDIA: synthetic_waveform_01.ogg")
            cur += timedelta(minutes=2)
            add_user(cur, "OUT-OF-BAND: gateway health check ok")
            cur += timedelta(minutes=5)

        # Day 10: Legitimate delayed repeated confirmations (must NOT be deduped by 2s window)
        if day_idx == 10:
            for r_i in range(3):
                add_user(cur, "Looks good, continue with the next check.")
                gt_counts["typed_intended"] += 1
                if r_i > 0:
                    gt_counts["typed_delayed_real_repeats"] += 1
                turn_seq += 1
                add_assistant(cur + timedelta(seconds=10), unique_prose(rng, turn_seq, words=22))
                cur += timedelta(seconds=75)

        # Emit normal/day-specific exchanges
        em_per_turn = 10 if day_idx >= 55 else 0
        for p_i in range(pairs):
            r_style = "normal"
            u_extra = ""
            a_extra = ""
            dupe_1s = (day_idx == 10 and p_i < 6) or (day_idx in (15, 25, 40) and p_i == 0)

            # Day 6: Healthy bold-heavy reasoning day
            if day_idx == 6 and p_i == 4:
                r_style = "bold_heavy_healthy"

            # Days 48-50: Typed-user correction cluster (3 per 20 typed = 15/100) + apologies
            if 48 <= day_idx <= 50 and p_i in (2, 7, 13):
                u_extra = CORRECTION_PHRASES[(day_idx + p_i) % len(CORRECTION_PHRASES)]
                if p_i in (2, 13):
                    a_extra = APOLOGY_PHRASES[(day_idx + p_i) % len(APOLOGY_PHRASES)]

            # Days 56-60: 5-day monotonic reasoning-stutter ramp
            if day_idx == 56 and p_i == pairs - 1:
                r_style = "stutter_d1"
            elif day_idx == 57 and p_i == pairs - 1:
                r_style = "stutter_d2"
            elif day_idx == 58 and p_i == pairs - 1:
                r_style = "stutter_d3"
            elif day_idx == 59 and p_i == pairs - 1:
                r_style = "stutter_d4"
            elif day_idx == 60 and p_i == pairs - 1:
                r_style = "stutter_d5_collapse"

            emit_exchange(
                cur,
                user_extra=u_extra,
                asst_extra=a_extra,
                reasoning_style=r_style,
                add_em_dashes=em_per_turn,
                dupe_typed_1s=dupe_1s,
            )
            cur += timedelta(minutes=6)

        # Day 34: Seed 1 length-4 ABAB tool run (1 four-step window)
        if day_idx == 34:
            seq = [
                ("terminal", {"cmd": "ls -la /srv/telemetry"}),
                ("council_remember", {"topic": "buffer_cap"}),
                ("terminal", {"cmd": "ls -la /srv/telemetry"}),
                ("council_remember", {"topic": "buffer_cap"}),
            ]
            for tname, targs in seq:
                add_tool_pair(cur, tname, targs, "ok")
                cur += timedelta(seconds=20)
            gt_counts["abab_runs_seeded"].append({"day": day_str, "length": 4, "windows": 1})

        # Day 35: Compaction #1 (after ~360 typed), then 95 typed burst, then Compaction #2 (<50% runway)
        if day_idx == 35:
            emit_compaction(cur, "event_1")
            cur += timedelta(minutes=10)
            for _ in range(95):
                emit_exchange(cur)
                cur += timedelta(seconds=90)
            emit_compaction(cur, "event_2_same_day_collapse")
            cur += timedelta(minutes=10)

        # Day 52: Compaction #3, 60 typed burst, Compaction #4 + maximal ABABAB (len 6 = 3w) + ABAB (len 4 = 1w)
        if day_idx == 52:
            emit_compaction(cur, "event_3")
            cur += timedelta(minutes=5)
            for _ in range(60):
                emit_exchange(cur)
                cur += timedelta(seconds=60)
            emit_compaction(cur, "event_4_same_day_collapse")
            cur += timedelta(minutes=5)

            # Chained ABABAB run (length 6 -> 3 four-step windows)
            chain6 = [
                ("web_search", {"q": "ringbuffer deadlock"}),
                ("terminal", {"cmd": "pytest tests/test_ring.py"}),
                ("web_search", {"q": "ringbuffer deadlock"}),
                ("terminal", {"cmd": "pytest tests/test_ring.py"}),
                ("web_search", {"q": "ringbuffer deadlock"}),
                ("terminal", {"cmd": "pytest tests/test_ring.py"}),
            ]
            for tname, targs in chain6:
                add_tool_pair(cur, tname, targs, "exit_code=1")
                cur += timedelta(seconds=15)
            gt_counts["abab_runs_seeded"].append({"day": day_str, "length": 6, "windows": 3})

            # Break alternation with a neutral tool call, then a length-4 ABAB run (1 window)
            add_tool_pair(cur, "read_file", {"path": "README.md"}, "telemetry pipeline")
            cur += timedelta(seconds=15)
            chain4 = [
                ("council_remember", {"topic": "cursor_state"}),
                ("grep_search", {"pattern": "cursor_offset"}),
                ("council_remember", {"topic": "cursor_state"}),
                ("grep_search", {"pattern": "cursor_offset"}),
            ]
            for tname, targs in chain4:
                add_tool_pair(cur, tname, targs, "matched 2 lines")
                cur += timedelta(seconds=15)
            gt_counts["abab_runs_seeded"].append({"day": day_str, "length": 4, "windows": 1})

        # Day 60: Compaction #5 + exact-args ABAB + 12-turn literal death loop
        if day_idx == 60:
            emit_compaction(cur, "event_5_terminal")
            cur += timedelta(minutes=3)

            death_tools = [
                ("tool_search", {"query": "reset_cursor"}),
                ("tool_call", {"name": "reset_cursor", "arg": "main"}),
                ("tool_search", {"query": "reset_cursor"}),
                ("tool_call", {"name": "reset_cursor", "arg": "main"}),
            ]
            for tname, targs in death_tools:
                add_tool_pair(cur, tname, targs, "error: deferred wrapper busy")
                cur += timedelta(seconds=12)
            gt_counts["abab_runs_seeded"].append({"day": day_str, "length": 4, "windows": 1})

            death_msg = (
                "Your request could not be processed because the staging cursor state "
                "remains locked. Please resend your previous instruction to retry execution."
            )
            for loop_i in range(12):
                add_user(cur, f"Try again step {loop_i + 1}, unlock the staging cursor now.")
                gt_counts["typed_intended"] += 1
                add_assistant(
                    cur + timedelta(seconds=10),
                    death_msg,
                    reasoning_style="stutter_d5_collapse" if loop_i == 0 else "normal",
                )
                gt_counts["death_loop_copies"] += 1
                cur += timedelta(seconds=45)

    session_obj = {
        "session_id": f"synthetic_dead_thread_seed{seed}",
        "source": "synthetic_generator_v1",
        "input_tokens": 48_500_000,
        "cache_read_tokens": 250_000_000,
        "api_call_count": sum(1 for m in messages if m["role"] == "assistant"),
        "compression_ineffective_count": 0,  # Mimics the uninstrumented-pipeline trap
        "compression_overload_streak": 0,
        "end_reason": "session_reset",
        "messages": messages,
    }

    ground_truth = {
        "seed": seed,
        "session_id": session_obj["session_id"],
        "date_range_est": ["2026-01-01", "2026-03-01"],
        "expected": {
            "warmup_days": ["2026-01-01", "2026-01-02", "2026-01-03"],
            "healthy_must_stay_green": [
                "2026-01-01",  # warmup high-volume day
                "2026-01-05",  # cron flood + attachment envelopes
                "2026-01-06",  # bold-heavy healthy reasoning
                "2026-01-22",  # lone busy spike day (2-of-3 rule)
                "2026-02-14",  # recovered quiet day (un-latching check)
            ],
            "compaction_count": 5,
            "first_yellow_day_range": ["2026-02-03", "2026-02-04"],
            "first_red_day_range": ["2026-02-04", "2026-02-05"],
            "abab_total_windows_min": sum(r["windows"] for r in gt_counts["abab_runs_seeded"]),
            "stutter_ramp_days": [
                "2026-02-25", "2026-02-26", "2026-02-27", "2026-02-28", "2026-03-01",
            ],
            "terminal_day": "2026-03-01",
            "terminal_live_band": "RED",
            "terminal_exit_code": 2,
            "em_dash_constraint_since": "2026-02-24",
            "em_dash_expected_count": gt_counts["em_dashes_since_day55"],
            "typed_le2s_dupes_injected": gt_counts["typed_le2s_dupes_injected"],
            "injected_cron_replays": gt_counts["injected_cron_replays"],
        },
        "seeded_details": gt_counts,
    }

    return session_obj, ground_truth


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate a synthetic 60-day labeled-death Hermes corpus.")
    parser.add_argument("--seed", type=int, default=42, help="Deterministic RNG seed")
    parser.add_argument("--out-dir", type=Path, default=Path("."), help="Output directory")
    args = parser.parse_args()

    args.out_dir.mkdir(parents=True, exist_ok=True)
    session_obj, ground_truth = build_synthetic_corpus(seed=args.seed)

    corpus_path = args.out_dir / "synthetic-labeled-death.jsonl"
    gt_path = args.out_dir / "synthetic-ground-truth.json"
    constraints_path = args.out_dir / "synthetic-constraints.json"

    corpus_path.write_text(json.dumps(session_obj, ensure_ascii=False) + "\n", encoding="utf-8")
    gt_path.write_text(json.dumps(ground_truth, indent=2) + "\n", encoding="utf-8")
    constraints_path.write_text(
        json.dumps(
            [{"name": "no_em_dash", "pattern": "—", "since": "2026-02-24", "role": "assistant"}],
            indent=2,
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )

    print(f"Wrote {corpus_path} ({len(session_obj['messages'])} messages)")
    print(f"Wrote {gt_path}")
    print(f"Wrote {constraints_path}")


if __name__ == "__main__":
    main()
