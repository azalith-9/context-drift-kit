#!/usr/bin/env python3
"""
drift_detector.py — Mechanical v1.0 Context Drift & Degradation Detector (stdlib-only, zero LLM)

Incorporates:
  v1.1 patches:
    1. extract_reasoning() chunk deduplication (fixes reasoning / reasoning_content mirroring)
    2. Expanded INJECTED_RE (The user sent | Audio transcript | MEDIA | OUT-OF-BAND)
    3. Signal-only volume proxy (typed_user + assistant_msgs; thresholds 40 & 4.0x / 30 & 2.5x)
    4. Reasoning stutter max_run contribution capped at 50 (raw max_repeat_run still reported)
    5. Configurable local timezone day bucketing (defaults to EST, UTC-5)

  v1.2 upgrades:
    6. Warmup rule: first 3 active days held at GREEN / WARMUP (metrics still logged)
    7. Volume persistence: requires 2-of-3 trailing active days >= 2.5x (>= 30 signal msgs)
    8. Relative stutter calibration vs trailing 14-day median with zero-median floor
       (mild >= max(2.5*med, med+0.65); severe >= max(4.0*med, med+1.50))
    9. Maximal alternating ABAB tool-call run detector (tracks run length + equivalent 4-step windows)
   10. Trailing-7d compaction count + runway-collapse check (latest ΔTyped < 50% of first ΔTyped),
       replacing permanent lifetime RED latching so recovered sessions can clear
   11. Frozen live baseline locked to active days 4..13 (causal provisional baseline on days 4..12)
   12. Compact --mode live JSON output (+ optional --exit-code 0/1/2 for cron/heartbeat wiring)
   13. Tight 2-second retry dedupe for typed speech (keeps 5-minute bucket for injected replays only)

Strictly advisory: never mutates corpora or resets sessions. Human holds the handoff gate.

Usage:
  python3 drift_detector.py synthetic/synthetic-labeled-death.jsonl --all-days --json-out synthetic/synthetic-report.json
  python3 drift_detector.py synthetic/synthetic-labeled-death.jsonl --mode live
  python3 drift_detector.py synthetic/synthetic-labeled-death.jsonl --mode live --exit-code
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import statistics
import sys
from collections import Counter, defaultdict, deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "1.0"

# --- Patterns ---

COMPACTION_RE = re.compile(r"\[CONTEXT COMPACTION\b", re.I)

INJECTED_RE = re.compile(
    r"^\s*(?:"
    r"\[(?:Cron delivery|System event|Heartbeat|Scheduled|Gateway|Auto-reminder|"
    r"The user sent|Audio transcript|MEDIA|OUT-OF-BAND)\b"
    r"|(?:Audio transcript|MEDIA|OUT-OF-BAND)\s*:"
    r")",
    re.I,
)

USER_CORRECTION_RE = re.compile(
    r"\b("
    r"as i said|i already told you|already told you|you keep|"
    r"you're conflating|you are conflating|you conflated|you forgot|"
    r"not what i asked|you're looping|you are looping|repeating yourself|"
    r"stop repeating|we already tried|we already did|read what i said|"
    r"no,\s*i meant|that's not what i|still broken|wrong file|hallucinat"
    r")\b",
    re.I,
)

ASSISTANT_APOLOGY_RE = re.compile(
    r"\b("
    r"i apologize|my apologies|my mistake|i conflated|correction:|"
    r"sorry about that|i misspoke|i overlooked|let me try again|"
    r"let me re-?check|wait,\s*actually|i got that wrong"
    r")\b",
    re.I,
)

THINK_BLOCK_RE = re.compile(r"<think>(.*?)</think>", re.S | re.I)
PUNCT_BURST_RE = re.compile(r"(!{2,}|\?{2,}|={1,}\s*\*+|\*\*\s*\w+\s+\*\*)")
WORD_RE = re.compile(r"[a-z0-9']+")

STOPWORDS = {
    "the", "and", "for", "that", "this", "with", "from", "have", "your",
    "you", "are", "was", "were", "will", "would", "could", "should", "into",
    "about", "there", "their", "what", "when", "where", "which", "while",
    "just", "like", "then", "than", "also", "been", "being", "some", "more",
    "not", "but", "all", "can", "had", "has", "her", "his", "its", "one",
    "our", "out", "she", "they", "them", "very", "here", "make", "only",
}


# --- Loading & Normalization ---

def load_corpus(path: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Load Hermes session JSON or JSONL (single-line session object or per-message lines)."""
    raw = path.read_text(encoding="utf-8").strip()
    if not raw:
        return {}, []

    records: list[Any] = []
    try:
        parsed = json.loads(raw)
        records = parsed if isinstance(parsed, list) else [parsed]
    except json.JSONDecodeError:
        for line in raw.splitlines():
            line = line.strip()
            if line:
                records.append(json.loads(line))

    session_meta: dict[str, Any] = {}
    messages: list[dict[str, Any]] = []
    for rec in records:
        if isinstance(rec, dict) and isinstance(rec.get("messages"), list):
            if not session_meta:
                session_meta = {k: v for k, v in rec.items() if k != "messages"}
            messages.extend(rec["messages"])
        elif isinstance(rec, dict) and "role" in rec:
            messages.append(rec)

    return session_meta, messages


def normalize_hash(text: str) -> str:
    norm = re.sub(r"\s+", " ", text.strip())
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]


def extract_text(content: Any) -> str:
    """Flatten string or structured block content (excluding dedicated thinking blocks)."""
    if content is None:
        return ""
    if isinstance(content, str):
        return THINK_BLOCK_RE.sub("", content).strip()
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(THINK_BLOCK_RE.sub("", block))
            elif isinstance(block, dict):
                btype = (block.get("type") or "").lower()
                if btype in ("thinking", "reasoning"):
                    continue
                txt = block.get("text") or block.get("content") or ""
                if txt:
                    parts.append(THINK_BLOCK_RE.sub("", str(txt)))
        return "\n".join(parts).strip()
    return str(content).strip()


def extract_reasoning(msg: dict[str, Any]) -> str:
    """
    Pull chain-of-thought text from dedicated fields, content blocks, or <think> tags.
    v1.1 patch #1: deduplicates identical chunks so mirrored reasoning/reasoning_content
    fields are never doubled.
    """
    raw_chunks: list[str] = []
    for key in ("reasoning_content", "reasoning", "thought", "thinking"):
        val = msg.get(key)
        if isinstance(val, str) and val.strip():
            raw_chunks.append(val.strip())
        elif isinstance(val, list):
            for item in val:
                if isinstance(item, str) and item.strip():
                    raw_chunks.append(item.strip())
                elif isinstance(item, dict):
                    txt = item.get("text") or item.get("thinking") or item.get("content") or ""
                    if txt:
                        raw_chunks.append(str(txt).strip())

    content = msg.get("content")
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and (block.get("type") or "").lower() in ("thinking", "reasoning"):
                txt = block.get("thinking") or block.get("text") or block.get("content") or ""
                if txt:
                    raw_chunks.append(str(txt).strip())
    elif isinstance(content, str):
        raw_chunks.extend(m.strip() for m in THINK_BLOCK_RE.findall(content) if m.strip())

    deduped: list[str] = []
    seen_hashes: set[str] = set()
    for chunk in raw_chunks:
        h = normalize_hash(chunk)
        if h not in seen_hashes:
            seen_hashes.add(h)
            deduped.append(chunk)

    return "\n".join(deduped).strip()


def parse_timestamp(msg: dict[str, Any]) -> float | None:
    """Parse unix seconds, unix milliseconds, or ISO-8601 timestamp into UTC epoch seconds."""
    ts = msg.get("timestamp") or msg.get("created_at") or msg.get("ts") or msg.get("time")
    if ts is None:
        return None
    if isinstance(ts, (int, float)):
        return float(ts) / 1000.0 if ts > 1e12 else float(ts)
    if isinstance(ts, str):
        s = ts.strip()
        if not s:
            return None
        try:
            num = float(s)
            return num / 1000.0 if num > 1e12 else num
        except ValueError:
            pass
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            return None
    return None


def epoch_to_day(ts: float | None, tz: timezone) -> str:
    if ts is None:
        return "unknown"
    return datetime.fromtimestamp(ts, tz=tz).strftime("%Y-%m-%d")


def day_to_ordinal(day: str) -> int | None:
    if day == "unknown":
        return None
    try:
        return datetime.strptime(day, "%Y-%m-%d").date().toordinal()
    except ValueError:
        return None


def classify_user_message(text: str) -> str:
    """Separate human speech from cron/media/gateway injections and compaction summaries."""
    if COMPACTION_RE.search(text):
        return "compaction"
    if INJECTED_RE.search(text) or "[Cron delivery:" in text:
        return "injected"
    return "typed"


def estimate_tokens(msg: dict[str, Any], text: str, reasoning: str) -> int:
    usage = msg.get("usage")
    if isinstance(usage, dict):
        for k in ("total_tokens", "input_tokens", "prompt_tokens"):
            if isinstance(usage.get(k), int) and usage[k] > 0:
                return usage[k]
    return max(1, (len(text) + len(reasoning)) // 4)


def extract_tool_calls(msg: dict[str, Any]) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for tc in msg.get("tool_calls") or []:
        if isinstance(tc, dict):
            fn = tc.get("function") or {}
            name = str(fn.get("name") or tc.get("name") or "unknown")
            args = fn.get("arguments") or tc.get("arguments") or tc.get("input") or ""
            if not isinstance(args, str):
                args = json.dumps(args, sort_keys=True, default=str)
            out.append((name, normalize_hash(args)))
        else:
            out.append((str(tc)[:40], normalize_hash(str(tc))))
    return out


# --- Metrics ---

def tokenize(text: str) -> list[str]:
    return WORD_RE.findall(text.lower())


def shingle_set(tokens: list[str], n: int = 3) -> set[tuple[str, ...]]:
    if len(tokens) < n:
        return set()
    return {tuple(tokens[i : i + n]) for i in range(len(tokens) - n + 1)}


def jaccard(a: set[Any], b: set[Any]) -> float:
    if not a or not b:
        return 0.0
    union = len(a | b)
    return len(a & b) / union if union else 0.0


def feature_counter(tokens: list[str]) -> Counter[str]:
    filtered = [t for t in tokens if len(t) >= 3 and t not in STOPWORDS]
    counts: Counter[str] = Counter(filtered)
    for i in range(len(filtered) - 1):
        counts[f"{filtered[i]}_{filtered[i + 1]}"] += 1
    return counts


def cosine_sim(a: Counter[str], b: Counter[str]) -> float:
    if not a or not b:
        return 0.0
    if len(a) > len(b):
        a, b = b, a
    dot = sum(v * b[k] for k, v in a.items() if k in b)
    if dot == 0:
        return 0.0
    norm_a = math.sqrt(sum(v * v for v in a.values()))
    norm_b = math.sqrt(sum(v * v for v in b.values()))
    return dot / (norm_a * norm_b) if norm_a and norm_b else 0.0


def score_reasoning_stutter(text: str, max_run_cap: int = 50) -> dict[str, Any]:
    """
    Detect token-level stutter ('**the **the **the the'), unclosed formatting, and '=' collapse.
    v1.1 patch #4: caps max_run score contribution at max_run_cap (default 50) while
    preserving the raw max_repeat_run in telemetry.
    """
    if not text:
        return {
            "words": 0,
            "adj_repeat_rate": 0.0,
            "max_repeat_run": 0,
            "bold_per_100": 0.0,
            "paren_imbalance": 0,
            "stutter_index": 0.0,
        }

    raw_tokens = text.split()
    n = len(raw_tokens)
    if n < 4:
        return {
            "words": n,
            "adj_repeat_rate": 0.0,
            "max_repeat_run": 1,
            "bold_per_100": 0.0,
            "paren_imbalance": 0,
            "stutter_index": 0.0,
        }

    norm = [re.sub(r"^[*_`(~\"']+|[.,!?;:\"'`*~)]+$", "", t.lower()) for t in raw_tokens]
    adj_repeats = 0
    max_run = 1
    cur_run = 1
    for i in range(1, n):
        if norm[i] and norm[i] == norm[i - 1]:
            adj_repeats += 1
            cur_run += 1
            if cur_run > max_run:
                max_run = cur_run
        else:
            cur_run = 1

    bold_markers = text.count("**")
    bold_per_100 = (bold_markers / n) * 100.0
    unclosed_bold = bold_markers % 2
    paren_imbalance = abs(text.count("(") - text.count(")"))
    bursts = len(PUNCT_BURST_RE.findall(text))
    eq_density = (text.count(" = ") / n) * 100.0

    adj_rate = adj_repeats / (n - 1)
    capped_run = min(max_run, max_run_cap)
    stutter_index = (
        (adj_rate * 4.0)
        + (0.15 * max(0, capped_run - 2))
        + (0.04 * max(0.0, bold_per_100 - 4.0))
        + (0.10 * unclosed_bold)
        + (0.05 * min(paren_imbalance, 10))
        + (0.08 * min(bursts, 10))
        + (0.06 * max(0.0, eq_density - 4.0))
    )

    return {
        "words": n,
        "adj_repeat_rate": round(adj_rate, 3),
        "max_repeat_run": max_run,
        "bold_per_100": round(bold_per_100, 1),
        "paren_imbalance": paren_imbalance,
        "stutter_index": round(stutter_index, 2),
    }


def detect_maximal_abab_runs(tool_events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """
    v1.2 #9: Detect maximal alternating A->B->A->B[->A->B...] runs of length >= 4.
    Reports both the maximal run length and equivalent 4-step ABAB window count (length - 3)
    so chained thrashing like ABABAB is accurately weighted without double-counting sub-runs.
    """
    runs: list[dict[str, Any]] = []
    n = len(tool_events)
    i = 0
    while i <= n - 4:
        a_tool = tool_events[i]["tool"]
        b_tool = tool_events[i + 1]["tool"]
        if a_tool == b_tool:
            i += 1
            continue
        j = i + 2
        while j < n and tool_events[j]["tool"] == tool_events[j - 2]["tool"]:
            j += 1
        run_len = j - i
        if run_len >= 4:
            span = tool_events[i:j]
            exact_repeat = any(
                span[k]["args_hash"] == span[k - 2]["args_hash"]
                for k in range(2, run_len)
            )
            runs.append(
                {
                    "day": span[-1]["day"],
                    "start_msg_idx": span[0]["msg_idx"],
                    "end_msg_idx": span[-1]["msg_idx"],
                    "tools": [a_tool, b_tool],
                    "length": run_len,
                    "abab_windows": run_len - 3,
                    "pattern": " -> ".join(ev["tool"] for ev in span),
                    "exact_arg_repeat": exact_repeat,
                }
            )
            i = j - 1  # preserve last node in case a new alternating pair (BCBC) chains off it
        else:
            i += 1
    return runs


def load_constraints(path: Path | None) -> list[dict[str, Any]]:
    """
    Load optional constraint watchlist JSON:
    [{"name": "no_em_dash", "pattern": "—", "since": "2026-12-08", "role": "assistant"}]
    """
    if path is None:
        return []
    raw = json.loads(path.read_text(encoding="utf-8"))
    compiled: list[dict[str, Any]] = []
    for item in raw:
        compiled.append(
            {
                "name": item["name"],
                "regex": re.compile(item["pattern"], re.I if item.get("ignore_case") else 0),
                "since": item.get("since", "0000-00-00"),
                "role": (item.get("role") or "assistant").lower(),
            }
        )
    return compiled


# --- Main Analysis Pipeline ---

def analyze_corpus(
    session_meta: dict[str, Any],
    raw_messages: list[dict[str, Any]],
    loop_window: int = 10,
    dedupe_bucket_sec: int = 300,
    tz_offset_hours: float = -5.0,
    warmup_days: int = 3,
    baseline_window_days: int = 10,
    constraints: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    constraints = constraints or []
    tz = timezone(timedelta(hours=tz_offset_hours))

    role_counts: Counter[str] = Counter()
    user_class_counts: Counter[str] = Counter()
    deduped_counts: Counter[str] = Counter()
    tool_counts: Counter[str] = Counter()

    # Dedupe state: 5-min bucket + sliding hash window for injected; tight 2s retry window for typed
    seen_injected_buckets: set[tuple[str, int]] = set()
    recent_injected_hashes: deque[str] = deque(maxlen=12)
    seen_typed_retries: set[tuple[str, int]] = set()

    # Compaction tracking
    compactions: list[dict[str, Any]] = []
    first_ts: float | None = None
    last_ts: float | None = None
    last_compaction_ts: float | None = None
    typed_since_compaction = 0
    total_since_compaction = 0
    est_tokens_since_compaction = 0

    # Windowed assistant loop & stutter tracking
    asst_window: deque[dict[str, Any]] = deque(maxlen=loop_window)
    loop_hits: list[dict[str, Any]] = []
    stutter_hits: list[dict[str, Any]] = []
    tool_events: list[dict[str, Any]] = []

    days: dict[str, dict[str, Any]] = defaultdict(
        lambda: {
            "total_msgs": 0,
            "signal_msgs": 0,  # typed_user + assistant_msgs (excludes cron/compaction/tool floods)
            "typed_user": 0,
            "injected_user": 0,
            "compaction_events": 0,
            "assistant_msgs": 0,
            "tool_msgs": 0,
            "user_corrections": 0,
            "assistant_apologies": 0,
            "loop_hits": 0,
            "max_win_jaccard": 0.0,
            "max_win_cosine": 0.0,
            "max_stutter": 0.0,
            "max_raw_repeat_run": 0,
            "abab_runs": 0,
            "abab_windows": 0,
            "constraint_violations": Counter(),
        }
    )

    cumulative_est_tokens = 0
    compaction_count = 0

    for idx, msg in enumerate(raw_messages):
        role = (msg.get("role") or "unknown").lower()
        text = extract_text(msg.get("content"))
        reasoning = extract_reasoning(msg)
        ts = parse_timestamp(msg)
        if ts is not None:
            if first_ts is None:
                first_ts = ts
            last_ts = ts
        else:
            ts = last_ts

        day = epoch_to_day(ts, tz)
        chash = normalize_hash(text)
        est_tok = estimate_tokens(msg, text, reasoning)

        user_class: str | None = None
        if role == "user":
            user_class = classify_user_message(text)
            if user_class == "injected":
                bucket = int(ts // dedupe_bucket_sec) if ts is not None else -1
                inj_key = (chash, bucket)
                if inj_key in seen_injected_buckets or chash in recent_injected_hashes:
                    deduped_counts["injected"] += 1
                    continue
                seen_injected_buckets.add(inj_key)
                recent_injected_hashes.append(chash)
            elif user_class == "typed" and text and ts is not None:
                retry_key = (chash, int(ts // 2))
                if retry_key in seen_typed_retries:
                    deduped_counts["typed"] += 1
                    continue
                seen_typed_retries.add(retry_key)

        role_counts[role] += 1
        d = days[day]
        d["total_msgs"] += 1
        cumulative_est_tokens += est_tok
        total_since_compaction += 1
        est_tokens_since_compaction += est_tok

        if role == "user":
            assert user_class is not None
            user_class_counts[user_class] += 1

            if user_class == "compaction":
                compaction_count += 1
                d["compaction_events"] += 1
                ref_ts = last_compaction_ts if last_compaction_ts is not None else first_ts
                delta_days = ((ts - ref_ts) / 86400.0) if (ts is not None and ref_ts is not None) else None
                prev_days = compactions[-1]["delta_days"] if compactions else None
                prev_typed = compactions[-1]["typed_msgs_since_prev"] if compactions else None
                first_typed = compactions[0]["typed_msgs_since_prev"] if compactions else typed_since_compaction

                interval_collapsed = False
                if prev_days is not None and delta_days is not None and prev_days > 0:
                    if delta_days <= prev_days * 0.65:
                        interval_collapsed = True
                if prev_typed is not None and prev_typed > 0:
                    if typed_since_compaction <= prev_typed * 0.65:
                        interval_collapsed = True

                runway_ratio = (
                    round(typed_since_compaction / first_typed, 3)
                    if first_typed and first_typed > 0
                    else 1.0
                )

                compactions.append(
                    {
                        "event_num": compaction_count,
                        "msg_idx": idx,
                        "day": day,
                        "day_ord": day_to_ordinal(day),
                        "delta_days": round(delta_days, 1) if delta_days is not None else None,
                        "typed_msgs_since_prev": typed_since_compaction,
                        "total_msgs_since_prev": total_since_compaction,
                        "est_tokens_since_prev": est_tokens_since_compaction,
                        "runway_ratio_vs_first": runway_ratio,
                        "interval_collapsed": interval_collapsed,
                    }
                )
                last_compaction_ts = ts
                typed_since_compaction = 0
                total_since_compaction = 0
                est_tokens_since_compaction = 0

            elif user_class == "injected":
                d["injected_user"] += 1

            else:  # typed human speech ONLY
                d["typed_user"] += 1
                d["signal_msgs"] += 1
                typed_since_compaction += 1
                if USER_CORRECTION_RE.search(text):
                    d["user_corrections"] += 1

        elif role == "assistant":
            d["assistant_msgs"] += 1
            d["signal_msgs"] += 1
            if ASSISTANT_APOLOGY_RE.search(text):
                d["assistant_apologies"] += 1

            # Windowed loop detection (3-gram Jaccard + unigram/bigram cosine vs last N assistant turns)
            tokens = tokenize(text)
            if len(tokens) >= 15:
                shingles = shingle_set(tokens, n=3)
                feats = feature_counter(tokens)

                best_j, best_j_idx = 0.0, -1
                best_c, best_c_idx = 0.0, -1
                for prev in asst_window:
                    j = jaccard(shingles, prev["shingles"])
                    if j > best_j:
                        best_j, best_j_idx = j, prev["msg_idx"]
                    c = cosine_sim(feats, prev["feats"])
                    if c > best_c:
                        best_c, best_c_idx = c, prev["msg_idx"]

                if best_j > d["max_win_jaccard"]:
                    d["max_win_jaccard"] = best_j
                if best_c > d["max_win_cosine"]:
                    d["max_win_cosine"] = best_c

                if best_j >= 0.35 or best_c >= 0.58:
                    d["loop_hits"] += 1
                    loop_hits.append(
                        {
                            "day": day,
                            "msg_idx": idx,
                            "matched_msg_idx": best_j_idx if best_j >= 0.35 else best_c_idx,
                            "win_jaccard": round(best_j, 3),
                            "win_cosine": round(best_c, 3),
                            "preview": text.replace("\n", " ")[:95],
                        }
                    )

                asst_window.append({"msg_idx": idx, "shingles": shingles, "feats": feats})

            # Reasoning-trace stutter detection (deduped chunks, capped max_run)
            if reasoning:
                st = score_reasoning_stutter(reasoning, max_run_cap=50)
                if st["stutter_index"] > d["max_stutter"]:
                    d["max_stutter"] = st["stutter_index"]
                if st["max_repeat_run"] > d["max_raw_repeat_run"]:
                    d["max_raw_repeat_run"] = st["max_repeat_run"]
                if st["stutter_index"] >= 0.35:
                    stutter_hits.append(
                        {
                            "day": day,
                            "msg_idx": idx,
                            **st,
                            "preview": reasoning.replace("\n", " ")[:95],
                        }
                    )

            for tname, ahash in extract_tool_calls(msg):
                tool_counts[tname] += 1
                tool_events.append({"day": day, "msg_idx": idx, "tool": tname, "args_hash": ahash})

        elif role == "tool":
            d["tool_msgs"] += 1

        if constraints and (role == "assistant" or (role == "user" and user_class == "typed")):
            for c in constraints:
                if c["role"] == role and day >= c["since"]:
                    hits = len(c["regex"].findall(text))
                    if hits:
                        d["constraint_violations"][c["name"]] += hits

    # Maximal alternating ABAB tool-call runs (v1.2 #9)
    abab_runs = detect_maximal_abab_runs(tool_events)
    for run in abab_runs:
        days[run["day"]]["abab_runs"] += 1
        days[run["day"]]["abab_windows"] += run["abab_windows"]

    # --- Causal Per-Day Scoring & Banding (Live-Parity Replay) ---
    sorted_days = sorted(k for k in days.keys() if k != "unknown")
    if "unknown" in days:
        sorted_days.append("unknown")

    baseline_start = warmup_days
    baseline_end = warmup_days + baseline_window_days  # active days 4..13 (0-indexed 3..12)

    daily_report: list[dict[str, Any]] = []
    recent_corr_alert_days: deque[int] = deque(maxlen=3)
    recent_vol_alert_days: deque[int] = deque(maxlen=3)

    final_baseline_vol = 10.0
    final_baseline_frozen = False

    for i, day in enumerate(sorted_days):
        d = days[day]
        day_ord = day_to_ordinal(day)
        in_warmup = i < warmup_days

        # v1.2 #11: Frozen live baseline = active days 4..13 (provisional on days 4..12, causal)
        if i >= baseline_start:
            base_slice = sorted_days[baseline_start : min(i + 1, baseline_end)]
            base_vals = [days[k]["signal_msgs"] for k in base_slice]
            baseline_signal = max(10.0, float(statistics.median(base_vals))) if base_vals else 10.0
            baseline_frozen = (i + 1) >= baseline_end
        else:
            warm_vals = [days[k]["signal_msgs"] for k in sorted_days[: i + 1]]
            baseline_signal = max(10.0, float(statistics.median(warm_vals))) if warm_vals else 10.0
            baseline_frozen = False

        final_baseline_vol = baseline_signal
        final_baseline_frozen = baseline_frozen

        # v1.2 #8: Trailing 14-day relative stutter median + zero-median floor
        prev_stutters = [days[k]["max_stutter"] for k in sorted_days[max(0, i - 14) : i]]
        stutter_med = float(statistics.median(prev_stutters)) if prev_stutters else 0.0
        stutter_mild_thresh = max(2.5 * stutter_med, stutter_med + 0.65)
        stutter_severe_thresh = max(4.0 * stutter_med, stutter_med + 1.50)

        # v1.2 #10: Causal compaction status (trailing 7 calendar days + runway collapse)
        past_compactions = [
            c for c in compactions
            if (day_ord is not None and c["day_ord"] is not None and c["day_ord"] <= day_ord)
            or (day_ord is None and c["day"] <= day)
        ]
        if day_ord is not None:
            trailing_7d_compactions = sum(
                1 for c in past_compactions
                if c["day_ord"] is not None and 0 <= (day_ord - c["day_ord"]) <= 6
            )
        else:
            trailing_7d_compactions = d["compaction_events"]

        first_c = past_compactions[0] if past_compactions else None
        latest_c = past_compactions[-1] if past_compactions else None
        runway_ratio: float | None = None
        runway_collapsed = False
        if first_c and latest_c and latest_c["event_num"] >= 2 and first_c["typed_msgs_since_prev"] > 0:
            runway_ratio = round(latest_c["typed_msgs_since_prev"] / first_c["typed_msgs_since_prev"], 3)
            runway_collapsed = runway_ratio < 0.50

        # Rates & ratios
        typed = d["typed_user"]
        signal_msgs = d["signal_msgs"]
        vol_ratio = signal_msgs / baseline_signal
        corr_rate = (d["user_corrections"] / typed) * 100.0 if typed > 0 else 0.0
        apol_rate = (d["assistant_apologies"] / typed) * 100.0 if typed > 0 else 0.0

        corr_day_alert = 1 if (corr_rate >= 3.0 and d["user_corrections"] >= 2) else 0
        recent_corr_alert_days.append(corr_day_alert)
        sustained_corr = sum(recent_corr_alert_days) >= 2

        # v1.2 #7: 2-of-3 trailing active days volume persistence (post-warmup only)
        if not in_warmup:
            vol_day_alert = 1 if (signal_msgs >= 30 and vol_ratio >= 2.5) else 0
            recent_vol_alert_days.append(vol_day_alert)
            sustained_vol = sum(recent_vol_alert_days) >= 2
        else:
            vol_day_alert = 0
            sustained_vol = False

        score = 0.0
        reasons: list[str] = []
        stutter_is_severe = False

        if in_warmup:
            band = "GREEN"
            action = "WARMUP"
            reasons.append(f"warmup_day_{i + 1}_of_{warmup_days}")
        else:
            # 1. Trailing-7d compactions + runway collapse (recoverable)
            if trailing_7d_compactions >= 3:
                score += 4.5
                reasons.append(f"compactions_7d({trailing_7d_compactions})")
            elif trailing_7d_compactions == 2:
                score += 2.5
                reasons.append("compactions_7d(2)")
            elif trailing_7d_compactions == 1:
                score += 1.0
                reasons.append("compactions_7d(1)")

            if runway_collapsed:
                score += 1.5
                reasons.append(f"runway_collapse({runway_ratio:.2f}x)")

            # 2. Persistent signal-volume inflation (v1.1 #3 + v1.2 #7)
            if sustained_vol:
                if signal_msgs >= 40 and vol_ratio >= 4.0:
                    score += 2.5
                    reasons.append(f"vol_sustained({vol_ratio:.1f}x)")
                elif vol_day_alert:
                    score += 1.5
                    reasons.append(f"vol_sustained({vol_ratio:.1f}x)")

            # 3. Linguistic decay (typed user speech only)
            if sustained_corr:
                score += 2.5
                reasons.append(f"corr_sustained({corr_rate:.1f}/100)")
            elif corr_day_alert:
                score += 1.0
                reasons.append(f"corr_spike({corr_rate:.1f}/100)")

            if apol_rate >= 2.0 and d["assistant_apologies"] >= 2:
                score += 1.0
                reasons.append(f"apology({d['assistant_apologies']})")

            # 4. Windowed loops & maximal ABAB tool runs
            if d["loop_hits"] >= 3:
                score += 2.5
                reasons.append(f"win_loops({d['loop_hits']})")
            elif d["loop_hits"] >= 1:
                score += 1.5
                reasons.append(f"win_loop({d['loop_hits']})")

            if d["abab_windows"] >= 2:
                score += 2.0
                reasons.append(f"abab_tools({d['abab_runs']}r/{d['abab_windows']}w)")
            elif d["abab_windows"] == 1:
                score += 1.0
                reasons.append("abab_tool(1r/1w)")

            # 5. Relative reasoning stutter with zero-median floor (v1.2 #8)
            if d["max_stutter"] >= stutter_severe_thresh:
                score += 2.5
                stutter_is_severe = True
                reasons.append(f"stutter_severe({d['max_stutter']:.2f}>={stutter_severe_thresh:.2f})")
            elif d["max_stutter"] >= stutter_mild_thresh:
                score += 1.0
                reasons.append(f"stutter_rel({d['max_stutter']:.2f}>={stutter_mild_thresh:.2f})")

            # 6. Optional constraint watchlist violations
            total_cv = sum(d["constraint_violations"].values())
            if total_cv >= 10:
                score += 1.0
                reasons.append(f"constraints({total_cv})")

            # Banding (strictly advisory)
            if (
                score >= 4.5
                or trailing_7d_compactions >= 3
                or (stutter_is_severe and (d["loop_hits"] >= 1 or corr_day_alert))
            ):
                band = "RED"
                action = "PROPOSE_HANDOFF"
            elif score >= 2.5 or trailing_7d_compactions == 2:
                band = "YELLOW"
                action = "ADVISORY"
            else:
                band = "GREEN"
                action = "OK"

        daily_report.append(
            {
                "active_day_num": i + 1,
                "day": day,
                "in_warmup": in_warmup,
                "total_msgs": d["total_msgs"],
                "signal_msgs": signal_msgs,
                "typed_user": typed,
                "baseline_signal": round(baseline_signal, 1),
                "vol_ratio": round(vol_ratio, 2),
                "vol_sustained": sustained_vol,
                "compactions_total": len(past_compactions),
                "compactions_7d": trailing_7d_compactions,
                "runway_ratio": runway_ratio,
                "runway_collapsed": runway_collapsed,
                "corr_count": d["user_corrections"],
                "corr_per_100": round(corr_rate, 1),
                "apol_count": d["assistant_apologies"],
                "loop_hits": d["loop_hits"],
                "max_win_jaccard": round(d["max_win_jaccard"], 2),
                "max_win_cosine": round(d["max_win_cosine"], 2),
                "abab_runs": d["abab_runs"],
                "abab_windows": d["abab_windows"],
                "max_stutter": round(d["max_stutter"], 2),
                "max_raw_repeat_run": d["max_raw_repeat_run"],
                "stutter_med_14d": round(stutter_med, 2),
                "stutter_mild_thresh": round(stutter_mild_thresh, 2),
                "stutter_severe_thresh": round(stutter_severe_thresh, 2),
                "constraint_violations": dict(d["constraint_violations"]),
                "score": round(score, 2),
                "band": band,
                "action": action,
                "reasons": reasons,
            }
        )

    first_yellow = next((r for r in daily_report if r["band"] in ("YELLOW", "RED")), None)
    first_red = next((r for r in daily_report if r["band"] == "RED"), None)

    return {
        "schema_version": SCHEMA_VERSION,
        "advisory_only": True,
        "evaluated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "config": {
            "tz_offset_hours": tz_offset_hours,
            "loop_window": loop_window,
            "dedupe_bucket_sec": dedupe_bucket_sec,
            "warmup_days": warmup_days,
            "baseline_window_days": baseline_window_days,
        },
        "session_meta": {
            "session_id": session_meta.get("session_id") or session_meta.get("id") or "unknown",
            "input_tokens": session_meta.get("input_tokens"),
            "cache_read_tokens": session_meta.get("cache_read_tokens"),
            "api_call_count": session_meta.get("api_call_count"),
            "end_reason": session_meta.get("end_reason"),
            "raw_record_count": len(raw_messages),
            "deduped_records": dict(deduped_counts),
            "role_counts": dict(role_counts),
            "user_class_counts": dict(user_class_counts),
            "estimated_total_tokens": cumulative_est_tokens,
            "active_days": len(daily_report),
            "baseline_signal_msgs_per_day": round(final_baseline_vol, 1),
            "baseline_frozen": final_baseline_frozen,
        },
        "compactions": [
            {k: v for k, v in c.items() if k != "day_ord"} for c in compactions
        ],
        "top_tools": tool_counts.most_common(10),
        "abab_runs": abab_runs,
        "abab_total_windows": sum(r["abab_windows"] for r in abab_runs),
        "loop_hits": sorted(loop_hits, key=lambda x: max(x["win_jaccard"], x["win_cosine"]), reverse=True),
        "stutter_hits": sorted(stutter_hits, key=lambda x: x["stutter_index"], reverse=True),
        "first_yellow": first_yellow,
        "first_red": first_red,
        "daily": daily_report,
    }


def build_live_payload(rep: dict[str, Any]) -> dict[str, Any]:
    """Compact JSON payload for cron/heartbeat/live-monitoring consumption."""
    meta = rep["session_meta"]
    latest = rep["daily"][-1] if rep["daily"] else None
    compactions = rep["compactions"]
    first_c = compactions[0] if compactions else None
    latest_c = compactions[-1] if compactions else None

    if latest is None:
        return {
            "schema_version": SCHEMA_VERSION,
            "advisory_only": True,
            "session_id": meta["session_id"],
            "evaluated_at_utc": rep["evaluated_at_utc"],
            "active_days": 0,
            "band": "GREEN",
            "action": "NO_DATA",
            "score": 0.0,
            "reasons": [],
        }

    return {
        "schema_version": SCHEMA_VERSION,
        "advisory_only": True,
        "session_id": meta["session_id"],
        "evaluated_at_utc": rep["evaluated_at_utc"],
        "tz_offset_hours": rep["config"]["tz_offset_hours"],
        "active_days": meta["active_days"],
        "in_warmup": latest["in_warmup"],
        "baseline_frozen": meta["baseline_frozen"],
        "baseline_signal_msgs_per_day": meta["baseline_signal_msgs_per_day"],
        "as_of_day": latest["day"],
        "band": latest["band"],
        "action": latest["action"],
        "score": latest["score"],
        "reasons": latest["reasons"],
        "latest_day_metrics": {
            "signal_msgs": latest["signal_msgs"],
            "typed_user": latest["typed_user"],
            "vol_ratio": latest["vol_ratio"],
            "vol_sustained": latest["vol_sustained"],
            "corr_per_100": latest["corr_per_100"],
            "apol_count": latest["apol_count"],
            "loop_hits": latest["loop_hits"],
            "abab_runs": latest["abab_runs"],
            "abab_windows": latest["abab_windows"],
            "max_stutter": latest["max_stutter"],
            "stutter_med_14d": latest["stutter_med_14d"],
            "stutter_severe_thresh": latest["stutter_severe_thresh"],
            "constraint_violations": latest["constraint_violations"],
        },
        "compaction_status": {
            "total_events": len(compactions),
            "trailing_7d_events": latest["compactions_7d"],
            "first_delta_typed": first_c["typed_msgs_since_prev"] if first_c else None,
            "latest_delta_typed": latest_c["typed_msgs_since_prev"] if latest_c else None,
            "runway_ratio": latest["runway_ratio"],
            "runway_collapsed": latest["runway_collapsed"],
        },
        "milestones": {
            "first_yellow_day": rep["first_yellow"]["day"] if rep["first_yellow"] else None,
            "first_red_day": rep["first_red"]["day"] if rep["first_red"] else None,
        },
    }


# --- Pretty CLI Output ---

def print_report(rep: dict[str, Any], show_all_days: bool = False) -> None:
    meta = rep["session_meta"]
    cfg = rep["config"]
    tz_label = f"UTC{cfg['tz_offset_hours']:+.1f}".rstrip("0").rstrip(".")
    print(f"=== Context Drift Report v{SCHEMA_VERSION}: {meta['session_id']} ({tz_label}) ===")
    print(
        f"Records: {meta['raw_record_count']} raw | roles={meta['role_counts']} | "
        f"user_class={meta['user_class_counts']} | deduped={meta['deduped_records']}"
    )
    if meta["input_tokens"] is not None:
        print(
            f"Tokens (session meta): input={meta['input_tokens']:,} "
            f"cache_read={(meta['cache_read_tokens'] or 0):,} api_calls={meta['api_call_count']} "
            f"end_reason={meta['end_reason']}"
        )
    lock_state = "frozen (days 4-13)" if meta["baseline_frozen"] else "provisional"
    print(
        f"Signal baseline (typed+asst): {meta['baseline_signal_msgs_per_day']} msgs/day "
        f"[{lock_state}; warmup={cfg['warmup_days']}d]\n"
    )

    print("--- 1. Compaction Timeline (parsed from transcript markers) ---")
    if not rep["compactions"]:
        print("  None detected.")
    else:
        print(
            f"  {'#':<3} {'Date':<12} {'MsgIdx':>7} {'ΔDays':>7} {'ΔTyped':>8} "
            f"{'Runway':>7} {'EstTok':>10}  Flag"
        )
        for c in rep["compactions"]:
            flags = []
            if c["interval_collapsed"]:
                flags.append("INTERVAL_COLLAPSE")
            if c["event_num"] >= 2 and c["runway_ratio_vs_first"] < 0.50:
                flags.append("RUNWAY<50%")
            dd = f"{c['delta_days']:.1f}" if c["delta_days"] is not None else "n/a"
            print(
                f"  {c['event_num']:<3} {c['day']:<12} {c['msg_idx']:>7} {dd:>7} "
                f"{c['typed_msgs_since_prev']:>8} {c['runway_ratio_vs_first']:>6.2f}x "
                f"{c['est_tokens_since_prev']:>10,}  {', '.join(flags)}"
            )

    print("\n--- 2. Band Milestones ---")
    fy, fr = rep["first_yellow"], rep["first_red"]
    print(
        f"  First YELLOW (ADVISORY):        {fy['day']} (score={fy['score']}, {', '.join(fy['reasons'])})"
        if fy else "  First YELLOW (ADVISORY):        none"
    )
    print(
        f"  First RED    (PROPOSE_HANDOFF): {fr['day']} (score={fr['score']}, {', '.join(fr['reasons'])})"
        if fr else "  First RED    (PROPOSE_HANDOFF): none"
    )

    print("\n--- 3. Daily Timeline (YELLOW/RED days; pass --all-days for full table) ---")
    header = (
        f"  {'Date':<10} {'Sig':>4} {'Typ':>4} {'VolX':>5} {'C7d':>3} "
        f"{'Corr%':>6} {'Ap':>3} {'Lp':>3} {'ABw':>3} {'Stut':>5} {'Med14':>5} "
        f"{'Score':>5}  {'Band':<6}  Signals"
    )
    print(header)
    print("  " + "-" * (len(header) - 2))
    rows = (
        rep["daily"]
        if show_all_days
        else [r for r in rep["daily"] if r["band"] != "GREEN" or r["corr_count"] > 0]
    )
    for r in rows:
        print(
            f"  {r['day']:<10} {r['signal_msgs']:>4} {r['typed_user']:>4} {r['vol_ratio']:>4.1f}x "
            f"{r['compactions_7d']:>3} {r['corr_per_100']:>5.1f}% {r['apol_count']:>3} "
            f"{r['loop_hits']:>3} {r['abab_windows']:>3} {r['max_stutter']:>5.2f} "
            f"{r['stutter_med_14d']:>5.2f} {r['score']:>5.1f}  "
            f"{r['band']:<6}  {', '.join(r['reasons'])}"
        )

    print(
        f"\n--- 4. Maximal ABAB Tool Runs "
        f"(runs={len(rep['abab_runs'])}, total 4-step windows={rep['abab_total_windows']}) ---"
    )
    if rep["top_tools"]:
        print("  Top tools:", ", ".join(f"{name}={cnt}" for name, cnt in rep["top_tools"][:8]))
    for run in rep["abab_runs"][:10]:
        exact = " [exact-args]" if run["exact_arg_repeat"] else ""
        print(
            f"  [{run['day']} msg {run['start_msg_idx']}->{run['end_msg_idx']}] "
            f"len={run['length']} ({run['abab_windows']}w) {run['pattern']}{exact}"
        )

    print(f"\n--- 5. Top Windowed Loop Hits (total: {len(rep['loop_hits'])}) ---")
    for h in rep["loop_hits"][:8]:
        print(
            f"  [{h['day']} msg {h['msg_idx']} vs {h['matched_msg_idx']}] "
            f"jac3={h['win_jaccard']:.2f} cos={h['win_cosine']:.2f} | {h['preview']}"
        )

    print(f"\n--- 6. Top Reasoning Stutter Hits (total >= 0.35: {len(rep['stutter_hits'])}) ---")
    if not rep["stutter_hits"]:
        print("  None detected (or reasoning traces not present in export).")
    for s in rep["stutter_hits"][:8]:
        print(
            f"  [{s['day']} msg {s['msg_idx']}] idx={s['stutter_index']:.2f} "
            f"raw_run={s['max_repeat_run']} bold/100={s['bold_per_100']} | {s['preview']}"
        )

    cv_totals: Counter[str] = Counter()
    for r in rep["daily"]:
        cv_totals.update(r["constraint_violations"])
    if cv_totals:
        print("\n--- 7. Constraint Watchlist Violations ---")
        for name, total in cv_totals.most_common():
            print(f"  {name}: {total:,} total matches since activation date")


def main() -> None:
    parser = argparse.ArgumentParser(description="Context Drift Kit v1.0 — drift & degradation detector")
    parser.add_argument("corpus", type=Path, help="Path to exported JSONL/JSON session corpus")
    parser.add_argument("--mode", choices=("report", "live"), default="report", help="Output format")
    parser.add_argument("--tz-offset", type=float, default=-5.0, help="UTC offset hours for day bucketing (default -5 EST)")
    parser.add_argument("--warmup-days", type=int, default=3, help="Initial active days held at GREEN/WARMUP")
    parser.add_argument("--baseline-days", type=int, default=10, help="Frozen post-warmup baseline window length")
    parser.add_argument("--loop-window", type=int, default=10, help="Assistant turn window for loop detection")
    parser.add_argument("--dedupe-bucket", type=int, default=300, help="Seconds per injected-replay dedupe bucket")
    parser.add_argument("--constraints", type=Path, default=None, help="Optional JSON constraint watchlist")
    parser.add_argument("--all-days", action="store_true", help="Print every active day in report mode")
    parser.add_argument("--json-out", type=Path, default=None, help="Write JSON output to file")
    parser.add_argument(
        "--exit-code",
        action="store_true",
        help="Exit with band code (0=GREEN, 1=YELLOW, 2=RED) for shell/cron checks",
    )
    args = parser.parse_args()

    session_meta, raw_messages = load_corpus(args.corpus)
    constraints = load_constraints(args.constraints)
    report = analyze_corpus(
        session_meta=session_meta,
        raw_messages=raw_messages,
        loop_window=args.loop_window,
        dedupe_bucket_sec=args.dedupe_bucket,
        tz_offset_hours=args.tz_offset,
        warmup_days=args.warmup_days,
        baseline_window_days=args.baseline_days,
        constraints=constraints,
    )

    if args.mode == "live":
        live_payload = build_live_payload(report)
        serialized = json.dumps(live_payload, indent=2)
        print(serialized)
        if args.json_out:
            args.json_out.write_text(serialized + "\n", encoding="utf-8")
        latest_band = live_payload["band"]
    else:
        print_report(report, show_all_days=args.all_days)
        if args.json_out:
            args.json_out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
            print(f"\nWrote JSON report to {args.json_out}")
        latest_band = report["daily"][-1]["band"] if report["daily"] else "GREEN"

    if args.exit_code:
        sys.exit({"GREEN": 0, "YELLOW": 1, "RED": 2}.get(latest_band, 0))


if __name__ == "__main__":
    main()