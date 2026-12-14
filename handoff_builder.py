#!/usr/bin/env python3
"""
handoff_builder.py — Out-of-band incremental handoff generator (stdlib-only, zero LLM)

Implements Section 7 Handoff Generator Doctrine:
  - The dying thread NEVER summarizes itself; this worker reads files from disk out-of-band.
  - Durable state is pulled strictly from read-only --kernel and --case-file inputs ([verified]).
  - Only the last N deduplicated turns of the session are included as unfinished business:
      * Typed human turns -> [reported] (cron/compaction/attachment envelopes filtered out)
      * Assistant turns   -> [hypothesis] (quarantined as unverified claims from prior thread)
  - All reasoning traces (reasoning, reasoning_content, thought, thinking, <think> blocks,
    and thinking/reasoning content blocks) are 100% stripped before output.
  - True sliding <=2.0s retry dedupe for typed speech (boundary-immune) and duplicate-loop
    collapsing for repeated assistant outputs (e.g., terminal error loops).
  - Incremental checkpointing (--state-file + --every-n-turns) with atomic file writes so
    any session can die at any moment with a fresh handoff already on disk.

Usage:
  python3 handoff_builder.py session.jsonl \
    --kernel ./kernel_state.md \
    --case-file ./active_case.md \
    --run-drift \
    --md-out ./HANDOFF.md \
    --json-out ./handoff.json \
    --state-file ./handoff.state.json \
    --every-n-turns 10
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

BUILDER_VERSION = "1.0"

# --- Classification & Stripping Patterns (aligned with drift_detector.py) ---

COMPACTION_RE = re.compile(r"\[CONTEXT COMPACTION\b", re.I)

INJECTED_RE = re.compile(
    r"^\s*(?:"
    r"\[(?:Cron delivery|System event|Heartbeat|Scheduled|Gateway|Auto-reminder|"
    r"The user sent|Audio transcript|MEDIA|OUT-OF-BAND)\b"
    r"|(?:Audio transcript|MEDIA|OUT-OF-BAND)\s*:"
    r")",
    re.I,
)

THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", re.S | re.I)
PROVENANCE_PREFIX_RE = re.compile(r"^\s*\[(?:verified|reported|hypothesis)\]\s*", re.I)

DURABLE_EXTENSIONS = {".md", ".markdown", ".txt", ".json"}


# --- Shared Utilities ---

def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    return sha256_bytes(path.read_bytes())


def norm_hash(text: str) -> str:
    return hashlib.sha256(re.sub(r"\s+", " ", text.strip()).encode("utf-8")).hexdigest()[:16]


def flatten_one_line(text: str, max_chars: int) -> str:
    """Collapse newlines/whitespace into a single line so tail text cannot forge Markdown bullets."""
    clean = re.sub(r"\s+", " ", text).strip()
    if len(clean) > max_chars:
        return clean[: max(0, max_chars - 14)].rstrip() + " ...[truncated]"
    return clean


def parse_timestamp(msg: dict[str, Any]) -> float | None:
    ts = msg.get("timestamp") or msg.get("created_at") or msg.get("ts") or msg.get("time")
    if ts is None:
        return None
    if isinstance(ts, (int, float)):
        f = float(ts)
        return f / 1000.0 if f > 1e12 else f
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


def epoch_to_iso(epoch: float | None) -> str:
    if epoch is None:
        return "unknown-ts"
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def classify_user_message(text: str) -> str:
    if COMPACTION_RE.search(text):
        return "compaction"
    if INJECTED_RE.search(text) or "[Cron delivery:" in text:
        return "injected"
    return "typed"


def atomic_write_text(dest: Path, content: str) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(content, encoding="utf-8")
        os.replace(tmp, dest)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


# --- Corpus Loading & Strict Reasoning Stripping ---

def load_corpus(path: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    raw = path.read_text(encoding="utf-8").strip()
    if not raw:
        return {}, []
    records: list[Any] = []
    try:
        parsed = json.loads(raw)
        records = parsed if isinstance(parsed, list) else [parsed]
    except json.JSONDecodeError:
        for line in raw.splitlines():
            if line.strip():
                records.append(json.loads(line))

    meta: dict[str, Any] = {}
    messages: list[dict[str, Any]] = []
    for rec in records:
        if isinstance(rec, dict) and isinstance(rec.get("messages"), list):
            if not meta:
                meta = {k: v for k, v in rec.items() if k != "messages"}
            messages.extend(m for m in rec["messages"] if isinstance(m, dict))
        elif isinstance(rec, dict) and "role" in rec:
            messages.append(rec)
    return meta, messages


def strip_reasoning_and_extract_text(msg: dict[str, Any]) -> tuple[str, int]:
    """
    Extract visible message text while strictly stripping all reasoning/thinking fields
    and inline <think> blocks. Returns (clean_visible_text, stripped_reasoning_block_count).
    """
    stripped = 0
    for rkey in ("reasoning", "reasoning_content", "thought", "thinking"):
        val = msg.get(rkey)
        if isinstance(val, str) and val.strip():
            stripped += 1
        elif isinstance(val, list) and val:
            stripped += len(val)

    content = msg.get("content")
    if content is None:
        return "", stripped

    if isinstance(content, str):
        inline_thinks = THINK_BLOCK_RE.findall(content)
        stripped += len(inline_thinks)
        clean = THINK_BLOCK_RE.sub("", content).strip()
        return clean, stripped

    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                stripped += len(THINK_BLOCK_RE.findall(block))
                c = THINK_BLOCK_RE.sub("", block).strip()
                if c:
                    parts.append(c)
            elif isinstance(block, dict):
                btype = (block.get("type") or "").lower()
                if btype in ("thinking", "reasoning"):
                    stripped += 1
                    continue
                txt = str(block.get("text") or block.get("content") or "")
                if txt:
                    stripped += len(THINK_BLOCK_RE.findall(txt))
                    c = THINK_BLOCK_RE.sub("", txt).strip()
                    if c:
                        parts.append(c)
        return "\n".join(parts).strip(), stripped

    return str(content).strip(), stripped


def extract_tool_names(msg: dict[str, Any]) -> list[str]:
    names: list[str] = []
    for tc in msg.get("tool_calls") or []:
        if isinstance(tc, dict):
            fn = tc.get("function") or {}
            name = str(fn.get("name") or tc.get("name") or "unknown")
            names.append(name)
        else:
            names.append(str(tc)[:32])
    return names


# --- Durable State Extraction (Kernel & Case Files -> [verified]) ---

def expand_durable_paths(paths: list[Path]) -> list[Path]:
    resolved: list[Path] = []
    seen: set[Path] = set()
    for p in paths:
        rp = p.resolve()
        if rp.is_dir():
            for child in sorted(rp.iterdir()):
                if child.is_file() and child.suffix.lower() in DURABLE_EXTENSIONS:
                    rc = child.resolve()
                    if rc not in seen:
                        seen.add(rc)
                        resolved.append(rc)
        elif rp.is_file():
            if rp not in seen:
                seen.add(rp)
                resolved.append(rp)
        else:
            raise FileNotFoundError(f"Durable state path does not exist: {p}")
    return resolved


def _extract_json_items(obj: Any, prefix: str = "") -> list[str]:
    items: list[str] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            key_path = f"{prefix}.{k}" if prefix else str(k)
            if isinstance(v, (dict, list)):
                items.extend(_extract_json_items(v, key_path))
            else:
                items.append(f"{key_path}: {v}")
    elif isinstance(obj, list):
        if all(not isinstance(x, (dict, list)) for x in obj):
            items.append(f"{prefix}: {', '.join(str(x) for x in obj)}")
        else:
            for idx, x in enumerate(obj):
                items.extend(_extract_json_items(x, f"{prefix}[{idx}]"))
    else:
        items.append(f"{prefix}: {obj}" if prefix else str(obj))
    return items


def parse_durable_file(path: Path, category: str, max_lines: int = 40, max_chars: int = 300) -> dict[str, Any]:
    raw_bytes = path.read_bytes()
    digest = sha256_bytes(raw_bytes)
    text = raw_bytes.decode("utf-8", errors="replace")

    extracted: list[str] = []
    truncated = False

    if path.suffix.lower() == ".json":
        parsed = json.loads(text)
        all_items = _extract_json_items(parsed)
        if len(all_items) > max_lines:
            truncated = True
        extracted = [flatten_one_line(item, max_chars) for item in all_items[:max_lines]]
    else:
        current_heading = ""
        in_code_fence = False
        for raw_line in text.splitlines():
            s = raw_line.strip()
            if s.startswith("```"):
                in_code_fence = not in_code_fence
                continue
            if in_code_fence or not s or s in ("---", "***"):
                continue
            if s.startswith("#"):
                current_heading = s.lstrip("#").strip()
                continue
            # Strip markdown bullet/number prefixes and any pre-existing provenance tag
            body = re.sub(r"^(?:[-*+]|\d+[.)])\s+", "", s)
            body = PROVENANCE_PREFIX_RE.sub("", body).strip()
            if not body:
                continue
            entry = f"{current_heading} :: {body}" if current_heading else body
            if len(extracted) >= max_lines:
                truncated = True
                break
            extracted.append(flatten_one_line(entry, max_chars))

    return {
        "category": category,
        "path": str(path),
        "name": path.name,
        "sha256_prefix": digest[:12],
        "sha256": digest,
        "item_count": len(extracted),
        "truncated": truncated,
        "items": extracted,
    }


# --- Tail Extraction & Mechanical Quarantine Audit ---

def process_session_tail(
    raw_messages: list[dict[str, Any]],
    *,
    tail_turns: int = 12,
    max_chars: int = 600,
    include_injected: bool = False,
) -> dict[str, Any]:
    """
    Walk the session chronologically to compute clean deduplicated signal turn counts,
    strip all reasoning traces, collapse repeated assistant loop outputs, and extract
    the last `tail_turns` exchanges split by provenance ([reported] vs [hypothesis]).
    """
    # Sliding <=2.0s retry tracker per typed content hash (boundary-immune)
    last_typed_ts_by_hash: dict[str, float] = {}
    seen_injected_buckets: set[tuple[str, int]] = set()

    # Recent assistant output hashes (last 15 assistant turns) for death-loop collapse
    recent_asst_entries: list[dict[str, Any]] = []

    stats = {
        "raw_records": len(raw_messages),
        "total_signal_turns": 0,
        "typed_user_turns": 0,
        "assistant_turns": 0,
        "compaction_events": 0,
        "injected_filtered": 0,
        "deduped_typed_retries": 0,
        "deduped_injected_replays": 0,
        "stripped_reasoning_blocks": 0,
        "stripped_reasoning_turns": 0,
        "collapsed_assistant_dupes": 0,
    }

    cleaned_stream: list[dict[str, Any]] = []
    last_ts: float | None = None

    for idx, msg in enumerate(raw_messages):
        role = str(msg.get("role") or "unknown").lower()
        ts = parse_timestamp(msg)
        if ts is not None:
            last_ts = ts
        else:
            ts = last_ts

        clean_text, stripped_cnt = strip_reasoning_and_extract_text(msg)
        if stripped_cnt > 0:
            stats["stripped_reasoning_blocks"] += stripped_cnt
            stats["stripped_reasoning_turns"] += 1

        if role == "user":
            uclass = classify_user_message(clean_text)
            chash = norm_hash(clean_text)

            if uclass == "compaction":
                stats["compaction_events"] += 1
                continue

            if uclass == "injected":
                bucket = int(ts // 300) if ts is not None else -1
                if (chash, bucket) in seen_injected_buckets:
                    stats["deduped_injected_replays"] += 1
                    continue
                seen_injected_buckets.add((chash, bucket))
                if not include_injected:
                    stats["injected_filtered"] += 1
                    continue
                cleaned_stream.append(
                    {
                        "msg_idx": idx,
                        "role": "user",
                        "user_class": "injected",
                        "provenance": "reported",
                        "timestamp": epoch_to_iso(ts),
                        "text": flatten_one_line(clean_text, max_chars),
                        "repeat_count": 1,
                    }
                )
                continue

            # Typed human speech: sliding <=2.0s retry dedupe
            if clean_text and ts is not None:
                prev_ts = last_typed_ts_by_hash.get(chash)
                if prev_ts is not None and abs(ts - prev_ts) <= 2.0:
                    stats["deduped_typed_retries"] += 1
                    last_typed_ts_by_hash[chash] = ts
                    continue
                last_typed_ts_by_hash[chash] = ts

            if not clean_text:
                continue

            stats["typed_user_turns"] += 1
            stats["total_signal_turns"] += 1
            cleaned_stream.append(
                {
                    "msg_idx": idx,
                    "role": "user",
                    "user_class": "typed",
                    "provenance": "reported",
                    "timestamp": epoch_to_iso(ts),
                    "text": flatten_one_line(clean_text, max_chars),
                    "repeat_count": 1,
                }
            )

        elif role == "assistant":
            tool_names = extract_tool_names(msg)
            if not clean_text and not tool_names:
                continue

            stats["assistant_turns"] += 1
            stats["total_signal_turns"] += 1

            # Collapse duplicate assistant replies within the last 15 unique assistant turns
            chash = norm_hash(clean_text) if clean_text else ""
            matched_prior = None
            if chash:
                for prev in reversed(recent_asst_entries[-15:]):
                    if prev["hash"] == chash:
                        matched_prior = prev
                        break

            if matched_prior is not None:
                matched_prior["entry"]["repeat_count"] += 1
                matched_prior["entry"]["last_timestamp"] = epoch_to_iso(ts)
                stats["collapsed_assistant_dupes"] += 1
                continue

            entry: dict[str, Any] = {
                "msg_idx": idx,
                "role": "assistant",
                "provenance": "hypothesis",
                "timestamp": epoch_to_iso(ts),
                "last_timestamp": epoch_to_iso(ts),
                "text": flatten_one_line(clean_text, max_chars) if clean_text else "",
                "tool_names": tool_names,
                "repeat_count": 1,
            }
            cleaned_stream.append(entry)
            if chash:
                recent_asst_entries.append({"hash": chash, "entry": entry})

    tail = cleaned_stream[-tail_turns:] if tail_turns > 0 else []
    user_tail = [item for item in tail if item["role"] == "user"]
    asst_tail = [item for item in tail if item["role"] == "assistant"]

    # Terminal-output guarantee: the assistant's LAST output is always unfinished
    # business, even when a run of post-loop user turns (e.g. 'try again' nudges
    # between collapsed loop replies) pushes it out of the sliding window.
    if not asst_tail and cleaned_stream:
        assistant_entries = [e for e in cleaned_stream if e["role"] == "assistant"]
        if assistant_entries:
            asst_tail = [assistant_entries[-1]]

    return {
        "stats": stats,
        "tail_count": len(tail),
        "user_tail": user_tail,
        "assistant_tail": asst_tail,
    }


# --- Optional Drift Detector Live Integration ---

def load_drift_live(
    drift_live_path: Path | None,
    run_drift: bool,
    corpus_path: Path,
    tz_offset: float,
) -> dict[str, Any] | None:
    if drift_live_path is not None:
        return json.loads(drift_live_path.read_text(encoding="utf-8"))

    if not run_drift:
        return None

    tools_dir = Path(os.environ.get("DRIFT_TOOLS_DIR", Path(__file__).resolve().parent))
    detector = tools_dir / "drift_detector.py"
    if not detector.exists():
        raise FileNotFoundError(f"--run-drift requested, but {detector} was not found.")

    res = subprocess.run(
        [sys.executable, str(detector), str(corpus_path), "--mode", "live", "--tz-offset", str(tz_offset)],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        raise RuntimeError(f"drift_detector.py failed (rc={res.returncode}): {res.stderr.strip()}")
    return json.loads(res.stdout)


# --- Markdown & JSON Rendering ---

def render_handoff_markdown(payload: dict[str, Any]) -> str:
    lines: list[str] = []
    meta = payload["source_session"]
    stats = payload["tail_audit"]["stats"]
    drift = payload.get("drift_telemetry")

    lines.append(f"# Out-of-Band Session Handoff — `{meta['session_id']}`")
    lines.append("")
    lines.append(
        "Provenance legend: `[verified]` mechanical telemetry or durable kernel/case files on disk; "
        "`[reported]` typed human statements from the tail window; "
        "`[hypothesis]` unverified assistant output from the prior thread (reasoning stripped)."
    )
    lines.append("")

    # 1. Verified Session & Drift Telemetry
    lines.append("## 1. Session & Drift Telemetry")
    lines.append(
        f"- [verified] Generated out-of-band at {payload['generated_at_utc']} by handoff_builder v{BUILDER_VERSION} "
        f"(advisory_only=True; dying thread did not author this handoff)."
    )
    lines.append(
        f"- [verified] Source corpus `{meta['corpus_name']}` (sha256:{meta['corpus_sha256_prefix']}): "
        f"{stats['raw_records']} raw records, {stats['total_signal_turns']} deduplicated signal turns "
        f"({stats['typed_user_turns']} typed user / {stats['assistant_turns']} assistant), "
        f"{stats['compaction_events']} compaction markers."
    )
    if drift:
        cs = drift.get("compaction_status") or {}
        reasons = ", ".join(drift.get("reasons") or []) or "none"
        lines.append(
            f"- [verified] Drift detector live status as of {drift.get('as_of_day')}: "
            f"band={drift.get('band')} action={drift.get('action')} score={drift.get('score')} "
            f"(reasons: {reasons})."
        )
        lines.append(
            f"- [verified] Compaction runway: total_events={cs.get('total_events')}, "
            f"trailing_7d={cs.get('trailing_7d_events')}, runway_ratio={cs.get('runway_ratio')}, "
            f"runway_collapsed={cs.get('runway_collapsed')}."
        )
    lines.append("")

    # 2. Durable State (Kernel & Case Files)
    lines.append("## 2. Durable State (Kernel & Case Files)")
    durable_sources = payload["durable_state"]
    if not durable_sources:
        lines.append("- [verified] No kernel or case files were supplied for this checkpoint.")
    else:
        for src in durable_sources:
            lines.append(
                f"- [verified] Source `{src['name']}` ({src['category']}, sha256:{src['sha256_prefix']}, "
                f"{src['item_count']} items{' [truncated]' if src['truncated'] else ''}):"
            )
            for item in src["items"]:
                lines.append(f"- [verified] ({src['name']}) {item}")
    lines.append("")

    # 3. Quarantined Drift & Stripped Artifacts
    lines.append("## 3. Quarantined Drift & Hygiene Audit")
    lines.append(
        f"- [verified] Stripped {stats['stripped_reasoning_blocks']} reasoning block(s) across "
        f"{stats['stripped_reasoning_turns']} turn(s); zero chain-of-thought text transferred."
    )
    lines.append(
        f"- [verified] Deduplication & filtering: dropped {stats['deduped_typed_retries']} typed retry duplicates (<=2s), "
        f"{stats['deduped_injected_replays']} injected replays, {stats['injected_filtered']} non-human envelopes, "
        f"and collapsed {stats['collapsed_assistant_dupes']} repeated assistant loop output(s)."
    )
    if drift and drift.get("band") in ("YELLOW", "RED"):
        ldm = drift.get("latest_day_metrics") or {}
        lines.append(
            f"- [verified] Quarantine warning ({drift['band']}): prior thread showed "
            f"loop_hits={ldm.get('loop_hits')}, abab_windows={ldm.get('abab_windows')}, "
            f"max_stutter={ldm.get('max_stutter')} (14d median={ldm.get('stutter_med_14d')}). "
            f"Treat all Section 5 [hypothesis] lines as untrusted until re-verified."
        )
    lines.append("")

    # 4. Unfinished Business — Human Statements ([reported])
    lines.append(f"## 4. Unfinished Business — User Tail (Last {payload['config']['tail_turns']} Deduplicated Turns)")
    user_tail = payload["tail_audit"]["user_tail"]
    if not user_tail:
        lines.append("- [verified] No typed user messages found in the tail window.")
    else:
        for item in user_tail:
            lines.append(f"- [reported] ({item['timestamp']} msg#{item['msg_idx']}) {item['text']}")
    lines.append("")

    # 5. Unfinished Business — Prior Assistant Output ([hypothesis])
    lines.append("## 5. Unfinished Business — Unverified Assistant Tail")
    asst_tail = payload["tail_audit"]["assistant_tail"]
    if not asst_tail:
        lines.append("- [verified] No assistant messages found in the tail window.")
    else:
        for item in asst_tail:
            extras: list[str] = []
            if item.get("tool_names"):
                extras.append(f"tools={','.join(item['tool_names'])}")
            if item["repeat_count"] > 1:
                extras.append(f"REPEATED_{item['repeat_count']}x_LOOP_COLLAPSED")
            meta_tag = f" [{' | '.join(extras)}]" if extras else ""
            body = item["text"] or "(tool-only turn)"
            lines.append(f"- [hypothesis] ({item['timestamp']} msg#{item['msg_idx']}){meta_tag} {body}")
    lines.append("")

    # 6. Receiving Instance Bootstrap Protocol
    lines.append("## 6. Receiving Instance Bootstrap Protocol")
    lines.append("- [verified] Trust Section 2 [verified] kernel/case entries as durable ground truth.")
    lines.append("- [verified] Honor Section 4 [reported] user intent, confirming any ambiguous recent updates.")
    lines.append("- [verified] Re-verify Section 5 [hypothesis] claims against disk/tools before acting; never assume unverified assistant plans succeeded.")
    lines.append("")

    return "\n".join(lines)


# --- Incremental Checkpointing ---

def should_rebuild(
    state_file: Path | None,
    md_out: Path,
    *,
    session_id: str,
    total_signal_turns: int,
    durable_fingerprints: dict[str, str],
    drift_band: str | None,
    every_n_turns: int,
    force: bool,
) -> tuple[bool, str]:
    if force:
        return True, "forced"
    if not md_out.exists():
        return True, "missing_output"
    if state_file is None or not state_file.exists():
        return True, "initial_checkpoint"
    try:
        prev = json.loads(state_file.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return True, "corrupt_state"

    if prev.get("session_id") != session_id:
        return True, "session_changed"
    if prev.get("durable_fingerprints") != durable_fingerprints:
        return True, "durable_state_changed"
    if drift_band == "RED" and prev.get("drift_band") != "RED":
        return True, "drift_escalated_to_RED"

    prev_turns = int(prev.get("total_signal_turns") or 0)
    delta = total_signal_turns - prev_turns
    if delta < 0:
        return True, "turn_count_reset"
    if delta >= every_n_turns:
        return True, f"turn_cadence_reached(delta={delta}>={every_n_turns})"

    return False, f"below_cadence(delta={delta}<{every_n_turns},durable_unchanged=True,band={drift_band})"


# --- CLI ---

def main() -> None:
    parser = argparse.ArgumentParser(description="Out-of-band incremental handoff generator (Section 7 doctrine)")
    parser.add_argument("corpus", type=Path, help="Read-only session JSONL/JSON file")
    parser.add_argument("--kernel", type=Path, action="append", default=[], help="Durable kernel state file or directory (repeatable)")
    parser.add_argument("--case-file", type=Path, action="append", default=[], help="Durable case file or directory (repeatable)")
    parser.add_argument("--drift-live", type=Path, default=None, help="Path to drift_detector.py --mode live JSON")
    parser.add_argument("--run-drift", action="store_true", help="Run sibling drift_detector.py --mode live automatically")
    parser.add_argument("--tz-offset", type=float, default=-5.0, help="UTC offset passed to --run-drift (default -5 EST)")
    parser.add_argument("--tail-turns", type=int, default=12, help="Number of trailing deduplicated turns to include")
    parser.add_argument("--max-chars", type=int, default=600, help="Max characters per tail turn snippet")
    parser.add_argument("--max-durable-lines", type=int, default=40, help="Max items extracted per kernel/case file")
    parser.add_argument("--include-injected", action="store_true", help="Include cron/system injected messages in tail")
    parser.add_argument("--md-out", type=Path, required=True, help="Output Markdown handoff path (atomic write)")
    parser.add_argument("--json-out", type=Path, default=None, help="Optional structured JSON handoff path (atomic write)")
    parser.add_argument("--state-file", type=Path, default=None, help="Optional incremental checkpoint JSON file")
    parser.add_argument("--every-n-turns", type=int, default=10, help="Minimum new signal turns between incremental rebuilds")
    parser.add_argument("--force", action="store_true", help="Force rebuild regardless of incremental checkpoint")
    args = parser.parse_args()

    meta, raw_messages = load_corpus(args.corpus)
    session_id = meta.get("session_id") or meta.get("id") or args.corpus.stem
    corpus_sha = sha256_file(args.corpus)
    generated_at_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    # 1. Tail processing: reasoning stripped, dedupe, loop collapse ([reported]/[hypothesis] split)
    tail_audit = process_session_tail(
        raw_messages,
        tail_turns=args.tail_turns,
        max_chars=args.max_chars,
        include_injected=args.include_injected,
    )

    # 2. Durable state, strictly out-of-band from disk ([verified] provenance + SHA-256)
    durable_sources: list[dict[str, Any]] = []
    durable_fingerprints: dict[str, str] = {}
    for dpath in expand_durable_paths(args.kernel):
        src = parse_durable_file(dpath, "kernel", max_lines=args.max_durable_lines, max_chars=args.max_chars)
        durable_sources.append(src)
        durable_fingerprints[str(dpath)] = src["sha256_prefix"]
    for dpath in expand_durable_paths(args.case_file):
        src = parse_durable_file(dpath, "case", max_lines=args.max_durable_lines, max_chars=args.max_chars)
        durable_sources.append(src)
        durable_fingerprints[str(dpath)] = src["sha256_prefix"]

    # 3. Drift telemetry (read pre-computed file or run sibling detector, out-of-band)
    drift = load_drift_live(args.drift_live, args.run_drift, args.corpus, args.tz_offset)

    # 4. Incremental checkpoint gate (advisory: rebuild only when warranted)
    rebuild, reason = should_rebuild(
        args.state_file,
        args.md_out,
        session_id=session_id,
        total_signal_turns=int(tail_audit["stats"].get("total_signal_turns") or 0),
        durable_fingerprints=durable_fingerprints,
        drift_band=(drift or {}).get("band"),
        every_n_turns=args.every_n_turns,
        force=args.force,
    )
    if not rebuild:
        print(f"SKIPPED ({reason}); existing handoff is current.")
        return

    # 5. Assemble payload (JSON-serializable; advisory-only invariant)
    payload: dict[str, Any] = {
        "schema_version": "1.0",
        "builder_version": BUILDER_VERSION,
        "advisory_only": True,
        "generated_at_utc": generated_at_utc,
        "source_session": {
            "session_id": session_id,
            "corpus_name": args.corpus.name,
            "corpus_sha256_prefix": corpus_sha[:16],
        },
        "config": {
            "tail_turns": args.tail_turns,
            "max_chars": args.max_chars,
            "include_injected": args.include_injected,
            "every_n_turns": args.every_n_turns,
        },
        "durable_state": durable_sources,
        "tail_audit": tail_audit,
        "drift_telemetry": drift,
    }

    # 6. Atomic writes (markdown + optional JSON + optional checkpoint state)
    atomic_write_text(args.md_out, render_handoff_markdown(payload))
    if args.json_out is not None:
        atomic_write_text(args.json_out, json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
    if args.state_file is not None:
        atomic_write_text(args.state_file, json.dumps({
            "session_id": session_id,
            "durable_fingerprints": durable_fingerprints,
            "drift_band": (drift or {}).get("band"),
            "total_signal_turns": int(tail_audit["stats"].get("total_signal_turns") or 0),
            "generated_at_utc": generated_at_utc,
            "last_rebuild_reason": reason,
        }, indent=2, ensure_ascii=False) + "\n")

    print(f"BUILT ({reason})")


if __name__ == "__main__":
    main()
