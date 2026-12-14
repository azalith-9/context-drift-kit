#!/usr/bin/env python3
"""
adapters.py — Stdlib-only common-schema converters for drift_detector.py

Converts external agent/chat exports into the minimal single-line JSONL session schema:
  {"session_id": ..., "source_platform": ..., "messages": [{"role", "timestamp", "content", ...}]}

Supported formats (--format):
  - auto (default)
  - hermes      : hermes sessions export JSONL (single or multi-session), /save JSON, or divert JSONL
  - openclaw    : ~/.openclaw/agents/<agentId>/sessions/<id>.jsonl (incl. .reset.*Z / .deleted.*Z)
  - claude_code : ~/.claude/projects/<proj>/<session>.jsonl
  - chatgpt     : OpenAI conversations.json (single conversation or multi-conversation array)
  - cursor_json : Cursor Composer bubbles JSON or structured JSON chat export
  - cursor_md   : Cursor / SpecStory Markdown chat export (.md)

Usage:
  python3 adapters.py session.jsonl -o normalized.jsonl
  python3 adapters.py hermes-backup.jsonl --list
  python3 adapters.py hermes-backup.jsonl --session-id 20261001_120000_a1b2c3d4 -o single.jsonl
  python3 adapters.py hermes-backup.jsonl --out-dir ./hermes_sessions/
  python3 adapters.py openclaw.jsonl.reset.2026-11-16T12-00-00Z -o normalized.jsonl
  python3 adapters.py conversations.json --conversation-id <id> -o normalized.jsonl
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ADAPTER_VERSION = "1.0"

# --- Shared Utilities ---

def parse_ts_to_epoch(val: Any) -> float | None:
    if val is None:
        return None
    if isinstance(val, (int, float)):
        f = float(val)
        return f / 1000.0 if f > 1e12 else f
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        try:
            num = float(s)
            return num / 1000.0 if num > 1e12 else num
        except ValueError:
            pass
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        if re.match(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}", s):
            s = s.replace(" ", "T", 1)
        try:
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            return None
    return None


def epoch_to_iso(epoch: float | None) -> str | None:
    if epoch is None:
        return None
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def safe_filename_stem(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", raw.strip()).strip("._-")
    return cleaned[:80] or "session"


def norm_hash(text: str) -> str:
    return hashlib.sha256(re.sub(r"\s+", " ", text.strip()).encode("utf-8")).hexdigest()[:16]


def make_tool_call(call_id: str, name: str, args: Any) -> dict[str, Any]:
    if isinstance(args, str):
        args_str = args
    else:
        args_str = json.dumps(args if args is not None else {}, sort_keys=True, ensure_ascii=False, default=str)
    return {
        "id": call_id,
        "type": "function",
        "function": {
            "name": name or "unknown",
            "arguments": args_str,
        },
    }


def stringify_tool_result(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, str):
        return val
    if isinstance(val, list):
        parts: list[str] = []
        for item in val:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                parts.append(str(item.get("text") or item.get("content") or json.dumps(item, ensure_ascii=False)))
            else:
                parts.append(str(item))
        return "\n".join(parts)
    return json.dumps(val, ensure_ascii=False, default=str)


def build_session_envelope(
    session_id: str,
    platform: str,
    messages: list[dict[str, Any]],
    *,
    input_tokens: int | None = None,
    cache_read_tokens: int | None = None,
    api_call_count: int | None = None,
    extra_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    api_calls = (
        api_call_count
        if api_call_count is not None
        else sum(1 for m in messages if m.get("role") == "assistant")
    )
    env: dict[str, Any] = {
        "session_id": session_id,
        "source_platform": platform,
        "adapter_version": ADAPTER_VERSION,
        "api_call_count": api_calls,
    }
    if input_tokens is not None:
        env["input_tokens"] = input_tokens
    if cache_read_tokens is not None:
        env["cache_read_tokens"] = cache_read_tokens
    if extra_meta:
        env.update(extra_meta)
    env["messages"] = messages
    return env


# --- 1. Hermes Agent Adapter ---

HERMES_META_KEYS = (
    "end_reason",
    "compression_ineffective_count",
    "compression_overload_streak",
    "source",
    "profile",
    "title",
)

THINK_TAG_RE = re.compile(r"<think>(.*?)</think>", re.S | re.I)


def load_hermes_raw(path: Path) -> list[tuple[dict[str, Any], list[dict[str, Any]]]]:
    """
    Load Hermes exports in all supported layouts:
      - Multi-session JSONL (`hermes sessions export backup.jsonl`)
      - Single-session JSONL / `/save` JSON (`{"session_id": ..., "messages": [...]}`)
      - Raw JSON array of sessions or raw JSON array of messages
      - Per-message divert JSONL (`sessions/<id>.jsonl`)
    """
    raw = path.read_text(encoding="utf-8").strip()
    if not raw:
        return []

    records: list[Any] = []
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, list):
            if parsed and all(isinstance(x, dict) and isinstance(x.get("messages"), list) for x in parsed):
                records = parsed
            else:
                # Raw array of messages from /save
                return [({"session_id": path.stem}, [x for x in parsed if isinstance(x, dict)])]
        elif isinstance(parsed, dict):
            records = [parsed]
    except json.JSONDecodeError:
        for line in raw.splitlines():
            if line.strip():
                records.append(json.loads(line))

    sessions: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
    loose_messages: list[dict[str, Any]] = []

    for rec in records:
        if not isinstance(rec, dict):
            continue
        if isinstance(rec.get("messages"), list):
            meta = {k: v for k, v in rec.items() if k != "messages"}
            msgs = [m for m in rec["messages"] if isinstance(m, dict)]
            sessions.append((meta, msgs))
        elif "role" in rec:
            loose_messages.append(rec)

    if loose_messages:
        sessions.append(({"session_id": path.stem}, loose_messages))

    return sessions


def _normalize_hermes_message(msg: dict[str, Any], tool_seq: list[int]) -> dict[str, Any] | None:
    role = str(msg.get("role") or "").lower()
    if not role:
        return None

    iso = epoch_to_iso(parse_ts_to_epoch(msg.get("timestamp") or msg.get("created_at") or msg.get("ts") or msg.get("time")))

    # Collect & deduplicate mirrored reasoning fields (reasoning / reasoning_content / <think>)
    raw_reasoning: list[str] = []
    for rkey in ("reasoning_content", "reasoning", "thought", "thinking"):
        val = msg.get(rkey)
        if isinstance(val, str) and val.strip():
            raw_reasoning.append(val.strip())
        elif isinstance(val, list):
            for item in val:
                if isinstance(item, str) and item.strip():
                    raw_reasoning.append(item.strip())
                elif isinstance(item, dict):
                    t = item.get("thinking") or item.get("text") or item.get("content") or ""
                    if t:
                        raw_reasoning.append(str(t).strip())

    raw_content = msg.get("content")
    text_parts: list[str] = []
    if isinstance(raw_content, str):
        for th in THINK_TAG_RE.findall(raw_content):
            if th.strip():
                raw_reasoning.append(th.strip())
        cleaned = THINK_TAG_RE.sub("", raw_content).strip()
        if cleaned:
            text_parts.append(cleaned)
    elif isinstance(raw_content, list):
        for block in raw_content:
            if isinstance(block, str):
                for th in THINK_TAG_RE.findall(block):
                    if th.strip():
                        raw_reasoning.append(th.strip())
                cleaned = THINK_TAG_RE.sub("", block).strip()
                if cleaned:
                    text_parts.append(cleaned)
            elif isinstance(block, dict):
                btype = (block.get("type") or "").lower()
                if btype in ("thinking", "reasoning"):
                    t = block.get("thinking") or block.get("text") or block.get("content") or ""
                    if t:
                        raw_reasoning.append(str(t).strip())
                else:
                    t = str(block.get("text") or block.get("content") or "")
                    if t:
                        for th in THINK_TAG_RE.findall(t):
                            if th.strip():
                                raw_reasoning.append(th.strip())
                        cleaned = THINK_TAG_RE.sub("", t).strip()
                        if cleaned:
                            text_parts.append(cleaned)
    elif raw_content is not None:
        text_parts.append(str(raw_content).strip())

    deduped_reasoning: list[str] = []
    seen_r: set[str] = set()
    for chunk in raw_reasoning:
        h = norm_hash(chunk)
        if h not in seen_r:
            seen_r.add(h)
            deduped_reasoning.append(chunk)

    out: dict[str, Any] = {"role": role, "content": "\n".join(text_parts)}
    if iso:
        out["timestamp"] = iso
    if deduped_reasoning:
        out["reasoning"] = "\n".join(deduped_reasoning)

    if role == "assistant" and msg.get("tool_calls"):
        tcs: list[dict[str, Any]] = []
        for tc in msg["tool_calls"]:
            tool_seq[0] += 1
            if isinstance(tc, dict):
                fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                cid = str(tc.get("id") or f"call_{tool_seq[0]:04d}")
                name = str(fn.get("name") or tc.get("name") or "unknown")
                args = fn.get("arguments") if "arguments" in fn else tc.get("arguments") or tc.get("input") or {}
                tcs.append(make_tool_call(cid, name, args))
            else:
                tcs.append(make_tool_call(f"call_{tool_seq[0]:04d}", str(tc)[:40], {}))
        if tcs:
            out["tool_calls"] = tcs

    if role == "tool":
        if msg.get("tool_name") or msg.get("name"):
            out["tool_name"] = str(msg.get("tool_name") or msg.get("name"))
        if msg.get("tool_call_id"):
            out["tool_call_id"] = str(msg["tool_call_id"])

    if isinstance(msg.get("usage"), dict):
        clean_usage = {
            k: v for k, v in msg["usage"].items()
            if k in ("input_tokens", "output_tokens", "total_tokens", "prompt_tokens", "completion_tokens")
            and isinstance(v, int)
        }
        if clean_usage:
            out["usage"] = clean_usage

    return out


def convert_hermes(
    path: Path,
    *,
    session_id: str | None = None,
    index: int | None = None,
) -> list[dict[str, Any]]:
    raw_sessions = load_hermes_raw(path)
    if session_id is not None:
        matched = [
            (m, msgs) for m, msgs in raw_sessions
            if str(m.get("session_id") or m.get("id") or "") == session_id
        ]
        if not matched:
            raise ValueError(f"Hermes session ID '{session_id}' not found in {path}.")
        raw_sessions = matched
    elif index is not None:
        if index < 0 or index >= len(raw_sessions):
            raise ValueError(f"--index {index} out of range (0..{len(raw_sessions) - 1}).")
        raw_sessions = [raw_sessions[index]]

    envelopes: list[dict[str, Any]] = []
    for idx, (meta, raw_msgs) in enumerate(raw_sessions):
        sid = str(meta.get("session_id") or meta.get("id") or f"{path.stem}_{idx}")
        tool_seq = [0]
        messages: list[dict[str, Any]] = []
        for m in raw_msgs:
            nm = _normalize_hermes_message(m, tool_seq)
            if nm is not None:
                messages.append(nm)

        extra = {k: meta[k] for k in HERMES_META_KEYS if k in meta and meta[k] is not None}
        envelopes.append(
            build_session_envelope(
                session_id=sid,
                platform="hermes",
                messages=messages,
                input_tokens=meta.get("input_tokens") if isinstance(meta.get("input_tokens"), int) else None,
                cache_read_tokens=meta.get("cache_read_tokens") if isinstance(meta.get("cache_read_tokens"), int) else None,
                api_call_count=meta.get("api_call_count") if isinstance(meta.get("api_call_count"), int) else None,
                extra_meta=extra or None,
            )
        )

    return envelopes


# --- 2. OpenClaw JSONL Adapter ---

def _openclaw_session_id_from_path(path: Path) -> str:
    name = path.name
    if ".jsonl" in name:
        return name.split(".jsonl", 1)[0]
    return path.stem


def _resolve_openclaw_entries(
    entries: list[dict[str, Any]],
    *,
    after_last_reset: bool = False,
) -> list[dict[str, Any]]:
    """
    Resolve OpenClaw's append-only id/parentId tree and supersedesEntryId rewrites.
    - Drops superseded entries replaced by transcript rewrites.
    - Walks active parentId lineage when id/parentId metadata is present.
    - When after_last_reset=True, retains only messages from the latest reset's
      firstKeptEntryId onward (excluding pre-reset compaction summaries).
    """
    non_session = [e for e in entries if e.get("type") != "session"]
    if not non_session:
        return []

    superseded_ids = {
        str(e["supersedesEntryId"])
        for e in non_session
        if e.get("supersedesEntryId")
    }

    has_tree = any(e.get("id") and e.get("parentId") for e in non_session)
    if has_tree:
        by_id: dict[str, dict[str, Any]] = {}
        pos_by_id: dict[str, int] = {}
        for idx, e in enumerate(non_session):
            eid = e.get("id")
            if eid is not None:
                sid = str(eid)
                by_id[sid] = e
                pos_by_id[sid] = idx

        def walk_from(end_idx: int) -> list[dict[str, Any]]:
            # Pick last non-superseded entry with an id at or before end_idx
            leaf: dict[str, Any] | None = None
            for k in range(end_idx, -1, -1):
                cand = non_session[k]
                cid = cand.get("id")
                if cid is not None and str(cid) not in superseded_ids:
                    leaf = cand
                    break
            if leaf is None:
                return []

            chain: list[dict[str, Any]] = []
            visited: set[str] = set()
            cur: dict[str, Any] | None = leaf
            while cur is not None:
                cid = str(cur["id"])
                if cid in visited:
                    break
                visited.add(cid)
                chain.append(cur)
                pid = cur.get("parentId")
                cur = by_id.get(str(pid)) if pid is not None else None
            chain.reverse()

            # If a reset started a disconnected root (parentId=None) and full history is requested,
            # prepend the prior active segment ending before that reset.
            if not after_last_reset and chain:
                first_node = chain[0]
                if first_node.get("type") == "reset" and first_node.get("parentId") is None:
                    first_pos = pos_by_id.get(str(first_node["id"]), 0)
                    if first_pos > 0:
                        prefix = walk_from(first_pos - 1)
                        return prefix + chain
            return chain

        active = [
            e for e in walk_from(len(non_session) - 1)
            if str(e.get("id") or "") not in superseded_ids
        ]
    else:
        active = [
            e for e in non_session
            if str(e.get("id") or "") not in superseded_ids
        ]

    if after_last_reset:
        reset_indices = [i for i, e in enumerate(active) if e.get("type") == "reset"]
        if reset_indices:
            r_idx = reset_indices[-1]
            reset_entry = active[r_idx]
            first_kept = reset_entry.get("firstKeptEntryId")
            if first_kept is not None:
                kept_idx = next(
                    (i for i, e in enumerate(active[:r_idx]) if str(e.get("id") or "") == str(first_kept)),
                    None,
                )
                if kept_idx is not None:
                    retained = [
                        e for e in active[kept_idx:r_idx]
                        if e.get("type") not in ("compaction", "reset")
                    ]
                    return retained + active[r_idx + 1 :]
            return active[r_idx + 1 :]

    return active


def _extract_openclaw_usage(usage: Any) -> tuple[dict[str, int] | None, int, int]:
    if not isinstance(usage, dict):
        return None, 0, 0
    in_tok = int(usage.get("input") or usage.get("input_tokens") or usage.get("prompt_tokens") or 0)
    out_tok = int(usage.get("output") or usage.get("output_tokens") or usage.get("completion_tokens") or 0)
    cache_read = int(usage.get("cacheRead") or usage.get("cache_read_tokens") or usage.get("cache_read_input_tokens") or 0)
    cache_write = int(usage.get("cacheWrite") or usage.get("cache_creation_input_tokens") or 0)
    total = int(usage.get("totalTokens") or usage.get("total_tokens") or (in_tok + out_tok + cache_read + cache_write))
    if not (in_tok or out_tok or cache_read or total):
        return None, 0, 0
    return (
        {
            "input_tokens": in_tok,
            "output_tokens": out_tok,
            "total_tokens": total,
        },
        in_tok,
        cache_read,
    )


def convert_openclaw(
    path: Path,
    *,
    after_last_reset: bool = False,
) -> list[dict[str, Any]]:
    raw_lines = [ln.strip() for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    entries = [json.loads(ln) for ln in raw_lines]

    session_header = next((e for e in entries if isinstance(e, dict) and e.get("type") == "session"), {})
    session_id = str(session_header.get("id") or _openclaw_session_id_from_path(path))

    active_entries = _resolve_openclaw_entries(entries, after_last_reset=after_last_reset)

    messages: list[dict[str, Any]] = []
    tool_id_to_name: dict[str, str] = {}
    tool_seq = 0
    total_input_tokens = 0
    total_cache_read_tokens = 0
    last_epoch = parse_ts_to_epoch(session_header.get("timestamp"))

    for entry in active_entries:
        etype = str(entry.get("type") or "").lower()
        if etype in ("session", "custom", "reset"):
            continue

        epoch = parse_ts_to_epoch(entry.get("timestamp") or entry.get("created_at"))
        if epoch is not None:
            last_epoch = epoch
        else:
            epoch = last_epoch
        iso = epoch_to_iso(epoch)

        if etype == "compaction":
            summary = str(entry.get("summary") or entry.get("content") or "OpenClaw compaction boundary.").strip()
            rec: dict[str, Any] = {
                "role": "user",
                "content": f"[CONTEXT COMPACTION - REFERENCE ONLY] {summary}",
            }
            if iso:
                rec["timestamp"] = iso
            messages.append(rec)
            continue

        if etype == "branch_summary":
            summary = str(entry.get("summary") or entry.get("content") or "").strip()
            if summary:
                rec = {"role": "user", "content": f"[System event: branch_summary] {summary}"}
                if iso:
                    rec["timestamp"] = iso
                messages.append(rec)
            continue

        if etype == "custom_message":
            raw_c = entry.get("content")
            if raw_c is None and isinstance(entry.get("message"), dict):
                raw_c = entry["message"].get("content")
            text = stringify_tool_result(raw_c).strip()
            if text:
                rec = {"role": "user", "content": f"[System event: custom_message] {text}"}
                if iso:
                    rec["timestamp"] = iso
                messages.append(rec)
            continue

        if etype != "message":
            continue

        msg = entry.get("message") if isinstance(entry.get("message"), dict) else entry
        role_raw = str(msg.get("role") or "")
        role_low = role_raw.lower()
        content = msg.get("content")
        msg_epoch = parse_ts_to_epoch(msg.get("timestamp")) or epoch
        if msg_epoch is not None:
            last_epoch = msg_epoch
        msg_iso = epoch_to_iso(msg_epoch)

        if role_low == "user":
            text_parts: list[str] = []
            attachments = 0
            if isinstance(content, str):
                if content.strip():
                    text_parts.append(content.strip())
            elif isinstance(content, list):
                for block in content:
                    if isinstance(block, str) and block.strip():
                        text_parts.append(block.strip())
                    elif isinstance(block, dict):
                        btype = (block.get("type") or "").lower()
                        if btype == "text":
                            t = str(block.get("text") or "").strip()
                            if t:
                                text_parts.append(t)
                        elif btype in ("image", "audio", "file", "media", "document"):
                            attachments += 1
            body = "\n".join(text_parts)
            if not body and attachments > 0:
                body = f"[The user sent {attachments} attachment(s)]"
            if body:
                out_u: dict[str, Any] = {"role": "user", "content": body}
                if msg_iso:
                    out_u["timestamp"] = msg_iso
                messages.append(out_u)

        elif role_low == "assistant":
            text_parts = []
            thinking_parts: list[str] = []
            tool_calls: list[dict[str, Any]] = []

            if isinstance(content, str):
                for th in THINK_TAG_RE.findall(content):
                    if th.strip():
                        thinking_parts.append(th.strip())
                cleaned = THINK_TAG_RE.sub("", content).strip()
                if cleaned:
                    text_parts.append(cleaned)
            elif isinstance(content, list):
                for block in content:
                    if isinstance(block, str) and block.strip():
                        text_parts.append(block.strip())
                    elif isinstance(block, dict):
                        btype = (block.get("type") or "").lower()
                        if btype == "text":
                            t = str(block.get("text") or "").strip()
                            if t:
                                text_parts.append(t)
                        elif btype in ("thinking", "reasoning"):
                            th = str(block.get("thinking") or block.get("text") or "").strip()
                            if th:
                                thinking_parts.append(th)
                        elif btype in ("toolcall", "tool_call", "tool_use"):
                            tool_seq += 1
                            cid = str(block.get("id") or f"call_{tool_seq:04d}")
                            tname = str(block.get("name") or "unknown")
                            targs = (
                                block.get("arguments")
                                if "arguments" in block
                                else block.get("input") or block.get("args") or {}
                            )
                            tool_id_to_name[cid] = tname
                            tool_calls.append(make_tool_call(cid, tname, targs))

            clean_usage, in_tok, cache_read = _extract_openclaw_usage(msg.get("usage"))
            total_input_tokens += in_tok
            total_cache_read_tokens += cache_read

            if not text_parts and not thinking_parts and not tool_calls:
                continue
            out_a: dict[str, Any] = {"role": "assistant", "content": "\n".join(text_parts)}
            if msg_iso:
                out_a["timestamp"] = msg_iso
            if thinking_parts:
                out_a["reasoning"] = "\n".join(thinking_parts)
            if tool_calls:
                out_a["tool_calls"] = tool_calls
            if clean_usage:
                out_a["usage"] = clean_usage
            messages.append(out_a)

        elif role_low in ("toolresult", "tool_result", "tool"):
            # OpenClaw runtime rule: use model-visible `content` only; strip UI/plugin `details`
            cid = str(msg.get("toolCallId") or msg.get("tool_call_id") or "")
            tname = str(msg.get("toolName") or msg.get("tool_name") or tool_id_to_name.get(cid, "tool"))
            out_t: dict[str, Any] = {
                "role": "tool",
                "tool_name": tname,
                "content": stringify_tool_result(content),
            }
            if cid:
                out_t["tool_call_id"] = cid
            if msg_iso:
                out_t["timestamp"] = msg_iso
            messages.append(out_t)

    extra_meta: dict[str, Any] = {}
    if session_header.get("parentSession"):
        extra_meta["parent_session"] = str(session_header["parentSession"])
    if ".jsonl.reset." in path.name:
        extra_meta["end_reason"] = "session_reset"
    elif ".jsonl.deleted." in path.name:
        extra_meta["end_reason"] = "session_deleted"

    return [
        build_session_envelope(
            session_id=session_id,
            platform="openclaw",
            messages=messages,
            input_tokens=total_input_tokens or None,
            cache_read_tokens=total_cache_read_tokens or None,
            extra_meta=extra_meta or None,
        )
    ]


# --- 3. Claude Code JSONL Adapter ---

CLAUDE_SKIP_TYPES = {
    "progress",
    "file-history-snapshot",
    "queue-operation",
    "pr-link",
}


def convert_claude_code(
    path: Path,
    *,
    include_sidechains: bool = False,
) -> list[dict[str, Any]]:
    raw_lines = [line.strip() for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    records = [json.loads(line) for line in raw_lines]

    session_id = path.stem
    messages: list[dict[str, Any]] = []
    tool_id_to_name: dict[str, str] = {}

    last_asst_msg_id: str | None = None
    last_compaction_epoch: float | None = None

    total_input_tokens = 0
    total_cache_read_tokens = 0
    seen_usage_msg_ids: set[str] = set()

    def emit_compaction(epoch: float | None, summary_text: str) -> None:
        nonlocal last_compaction_epoch, last_asst_msg_id
        if (
            messages
            and messages[-1].get("role") == "user"
            and messages[-1].get("content", "").startswith("[CONTEXT COMPACTION")
            and (
                epoch is None
                or last_compaction_epoch is None
                or abs(epoch - last_compaction_epoch) <= 60.0
            )
        ):
            if summary_text and summary_text not in messages[-1]["content"]:
                messages[-1]["content"] = (messages[-1]["content"] + " " + summary_text).strip()
            return

        last_asst_msg_id = None
        last_compaction_epoch = epoch
        body = summary_text.strip() or "Claude Code context compaction boundary."
        rec: dict[str, Any] = {
            "role": "user",
            "content": f"[CONTEXT COMPACTION - REFERENCE ONLY] {body}",
        }
        iso = epoch_to_iso(epoch)
        if iso:
            rec["timestamp"] = iso
        messages.append(rec)

    for rec in records:
        if not isinstance(rec, dict):
            continue
        if rec.get("sessionId") and session_id == path.stem:
            session_id = str(rec["sessionId"])

        if not include_sidechains and rec.get("isSidechain") is True:
            continue

        rtype = (rec.get("type") or "").lower()
        if rtype in CLAUDE_SKIP_TYPES:
            continue

        epoch = parse_ts_to_epoch(rec.get("timestamp") or rec.get("created_at"))
        iso = epoch_to_iso(epoch)

        if rtype == "summary":
            emit_compaction(epoch, str(rec.get("summary") or rec.get("content") or ""))
            continue
        if rtype == "system" and (rec.get("subtype") or "").lower() == "compact_boundary":
            emit_compaction(epoch, str(rec.get("content") or ""))
            continue
        if rec.get("isCompactSummary") is True:
            msg_obj = rec.get("message") if isinstance(rec.get("message"), dict) else {}
            raw_c = msg_obj.get("content") if msg_obj else rec.get("content")
            emit_compaction(epoch, stringify_tool_result(raw_c))
            continue

        if rtype not in ("user", "assistant"):
            continue

        msg_obj = rec.get("message") if isinstance(rec.get("message"), dict) else rec
        role = (msg_obj.get("role") or rtype).lower()
        content = msg_obj.get("content")

        if role == "user":
            last_asst_msg_id = None
            if isinstance(content, str):
                text = content.strip()
                if text:
                    out: dict[str, Any] = {"role": "user", "content": text}
                    if iso:
                        out["timestamp"] = iso
                    messages.append(out)
            elif isinstance(content, list):
                text_parts: list[str] = []
                attachment_count = 0
                tool_results: list[dict[str, Any]] = []

                for block in content:
                    if isinstance(block, str):
                        if block.strip():
                            text_parts.append(block.strip())
                        continue
                    if not isinstance(block, dict):
                        continue
                    btype = (block.get("type") or "").lower()
                    if btype == "tool_result":
                        tid = str(block.get("tool_use_id") or "")
                        trec: dict[str, Any] = {
                            "role": "tool",
                            "tool_name": tool_id_to_name.get(tid, "tool"),
                            "tool_call_id": tid,
                            "content": stringify_tool_result(block.get("content")),
                        }
                        if iso:
                            trec["timestamp"] = iso
                        tool_results.append(trec)
                    elif btype == "text":
                        t = str(block.get("text") or "").strip()
                        if t:
                            text_parts.append(t)
                    elif btype in ("image", "document"):
                        attachment_count += 1

                messages.extend(tool_results)

                if text_parts:
                    out = {"role": "user", "content": "\n".join(text_parts)}
                    if iso:
                        out["timestamp"] = iso
                    messages.append(out)
                elif attachment_count > 0 and not tool_results:
                    out = {
                        "role": "user",
                        "content": f"[The user sent {attachment_count} attachment(s)]",
                    }
                    if iso:
                        out["timestamp"] = iso
                    messages.append(out)

        elif role == "assistant":
            msg_id = str(msg_obj.get("id") or "")
            text_parts = []
            thinking_parts: list[str] = []
            tool_calls: list[dict[str, Any]] = []

            if isinstance(content, str):
                if content.strip():
                    text_parts.append(content.strip())
            elif isinstance(content, list):
                for block in content:
                    if isinstance(block, str):
                        if block.strip():
                            text_parts.append(block.strip())
                        continue
                    if not isinstance(block, dict):
                        continue
                    btype = (block.get("type") or "").lower()
                    if btype == "text":
                        t = str(block.get("text") or "").strip()
                        if t:
                            text_parts.append(t)
                    elif btype in ("thinking", "reasoning"):
                        th = str(block.get("thinking") or block.get("text") or "").strip()
                        if th:
                            thinking_parts.append(th)
                    elif btype == "tool_use":
                        tid = str(block.get("id") or f"call_{len(tool_id_to_name) + 1}")
                        tname = str(block.get("name") or "unknown")
                        tool_id_to_name[tid] = tname
                        tool_calls.append(make_tool_call(tid, tname, block.get("input")))

            usage_obj = msg_obj.get("usage")
            clean_usage: dict[str, int] | None = None
            if isinstance(usage_obj, dict):
                in_tok = int(usage_obj.get("input_tokens") or 0)
                out_tok = int(usage_obj.get("output_tokens") or 0)
                cache_read = int(usage_obj.get("cache_read_input_tokens") or 0)
                cache_create = int(usage_obj.get("cache_creation_input_tokens") or 0)
                if in_tok or out_tok or cache_read or cache_create:
                    clean_usage = {
                        "input_tokens": in_tok,
                        "output_tokens": out_tok,
                        "total_tokens": in_tok + out_tok + cache_read + cache_create,
                    }
                    dedupe_key = msg_id or f"idx_{len(messages)}"
                    if dedupe_key not in seen_usage_msg_ids:
                        seen_usage_msg_ids.add(dedupe_key)
                        total_input_tokens += in_tok
                        total_cache_read_tokens += cache_read

            if (
                msg_id
                and msg_id == last_asst_msg_id
                and messages
                and messages[-1].get("role") == "assistant"
            ):
                prev = messages[-1]
                if text_parts:
                    joined = "\n".join(text_parts)
                    prev["content"] = (prev["content"] + "\n" + joined).strip() if prev["content"] else joined
                if thinking_parts:
                    joined_th = "\n".join(thinking_parts)
                    prev["reasoning"] = (
                        (prev["reasoning"] + "\n" + joined_th).strip()
                        if prev.get("reasoning")
                        else joined_th
                    )
                if tool_calls:
                    prev.setdefault("tool_calls", []).extend(tool_calls)
                if clean_usage:
                    prev["usage"] = clean_usage
                if iso:
                    prev["timestamp"] = iso
            else:
                if not text_parts and not thinking_parts and not tool_calls:
                    continue
                out_asst: dict[str, Any] = {
                    "role": "assistant",
                    "content": "\n".join(text_parts),
                }
                if iso:
                    out_asst["timestamp"] = iso
                if thinking_parts:
                    out_asst["reasoning"] = "\n".join(thinking_parts)
                if tool_calls:
                    out_asst["tool_calls"] = tool_calls
                if clean_usage:
                    out_asst["usage"] = clean_usage
                messages.append(out_asst)
                last_asst_msg_id = msg_id or None

    return [
        build_session_envelope(
            session_id=session_id,
            platform="claude_code",
            messages=messages,
            input_tokens=total_input_tokens or None,
            cache_read_tokens=total_cache_read_tokens or None,
        )
    ]


# --- 4. ChatGPT conversations.json Adapter ---

def _chatgpt_walk_active_branch(conv: dict[str, Any]) -> list[dict[str, Any]]:
    mapping = conv.get("mapping")
    if not isinstance(mapping, dict) or not mapping:
        return []

    node_id = conv.get("current_node")
    if not node_id or node_id not in mapping:
        best_id = None
        best_score = (-1.0, -1)
        for nid, node in mapping.items():
            if not isinstance(node, dict):
                continue
            children = node.get("children") or []
            msg = node.get("message") if isinstance(node.get("message"), dict) else {}
            ct = parse_ts_to_epoch(msg.get("create_time")) or 0.0
            score = (ct, 1 if not children else 0)
            if score > best_score:
                best_score = score
                best_id = nid
        node_id = best_id

    chain: list[dict[str, Any]] = []
    visited: set[str] = set()
    while node_id and node_id in mapping and node_id not in visited:
        visited.add(node_id)
        node = mapping[node_id]
        if isinstance(node, dict):
            chain.append(node)
            node_id = node.get("parent")
        else:
            break
    chain.reverse()
    return chain


def _chatgpt_extract_parts(content_obj: dict[str, Any]) -> tuple[str, int]:
    parts = content_obj.get("parts")
    if not isinstance(parts, list):
        txt = content_obj.get("text")
        return (str(txt).strip() if txt else "", 0)

    texts: list[str] = []
    attachments = 0
    for p in parts:
        if isinstance(p, str):
            if p.strip():
                texts.append(p.strip())
        elif isinstance(p, dict):
            if p.get("text"):
                texts.append(str(p["text"]).strip())
            else:
                attachments += 1
    return ("\n".join(texts), attachments)


def _convert_single_chatgpt_conversation(conv: dict[str, Any]) -> dict[str, Any]:
    conv_id = str(conv.get("conversation_id") or conv.get("id") or "chatgpt_session")
    title = str(conv.get("title") or "")
    fallback_epoch = parse_ts_to_epoch(conv.get("create_time"))
    last_epoch = fallback_epoch

    nodes = _chatgpt_walk_active_branch(conv)
    messages: list[dict[str, Any]] = []
    pending_thoughts: list[str] = []
    tool_seq = 0

    for node in nodes:
        msg = node.get("message")
        if not isinstance(msg, dict):
            continue

        author = msg.get("author") if isinstance(msg.get("author"), dict) else {}
        role = (author.get("role") or "").lower()
        author_name = str(author.get("name") or "")
        metadata = msg.get("metadata") if isinstance(msg.get("metadata"), dict) else {}
        content_obj = msg.get("content") if isinstance(msg.get("content"), dict) else {}
        ctype = (content_obj.get("content_type") or "text").lower()
        recipient = str(msg.get("recipient") or "all")

        epoch = parse_ts_to_epoch(msg.get("create_time")) or last_epoch
        if epoch is not None:
            last_epoch = epoch
        iso = epoch_to_iso(epoch)

        if ctype in ("user_editable_context", "reasoning_recap", "model_editable_context"):
            continue
        if role == "system" and metadata.get("is_visually_hidden_from_conversation"):
            continue

        if ctype == "thoughts":
            for th in content_obj.get("thoughts") or []:
                if isinstance(th, dict):
                    body = str(th.get("content") or th.get("summary") or "").strip()
                    if body:
                        pending_thoughts.append(body)
                elif isinstance(th, str) and th.strip():
                    pending_thoughts.append(th.strip())
            continue

        if role == "user":
            if metadata.get("is_visually_hidden_from_conversation"):
                continue
            text, att = _chatgpt_extract_parts(content_obj)
            if not text and att > 0:
                text = f"[The user sent {att} attachment(s)]"
            if not text:
                continue
            out_u: dict[str, Any] = {"role": "user", "content": text}
            if iso:
                out_u["timestamp"] = iso
            messages.append(out_u)

        elif role == "assistant":
            text, _ = _chatgpt_extract_parts(content_obj)
            is_tool_call = recipient not in ("", "all") or ctype == "code"

            if is_tool_call:
                tool_seq += 1
                tool_name = recipient if recipient not in ("", "all") else "python"
                payload = content_obj.get("text") or text
                tc = make_tool_call(f"call_{tool_seq:04d}", tool_name, {"payload": payload})
                out_a: dict[str, Any] = {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [tc],
                }
                if pending_thoughts:
                    out_a["reasoning"] = "\n".join(pending_thoughts)
                    pending_thoughts = []
                if iso:
                    out_a["timestamp"] = iso
                messages.append(out_a)
            else:
                if not text and not pending_thoughts:
                    continue
                out_a = {"role": "assistant", "content": text}
                if pending_thoughts:
                    out_a["reasoning"] = "\n".join(pending_thoughts)
                    pending_thoughts = []
                if iso:
                    out_a["timestamp"] = iso
                messages.append(out_a)

        elif role == "tool" or ctype == "execution_output":
            text = str(content_obj.get("text") or "").strip()
            if not text:
                text, _ = _chatgpt_extract_parts(content_obj)
            out_t: dict[str, Any] = {
                "role": "tool",
                "tool_name": author_name or "tool",
                "content": text,
            }
            if iso:
                out_t["timestamp"] = iso
            messages.append(out_t)

    if pending_thoughts:
        out_flush: dict[str, Any] = {
            "role": "assistant",
            "content": "",
            "reasoning": "\n".join(pending_thoughts),
        }
        iso = epoch_to_iso(last_epoch)
        if iso:
            out_flush["timestamp"] = iso
        messages.append(out_flush)

    return build_session_envelope(
        session_id=conv_id,
        platform="chatgpt",
        messages=messages,
        extra_meta={"title": title} if title else None,
    )


def load_chatgpt_raw(path: Path) -> list[dict[str, Any]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, list):
        return [c for c in data if isinstance(c, dict) and "mapping" in c]
    if isinstance(data, dict) and "mapping" in data:
        return [data]
    raise ValueError(f"{path} does not look like a ChatGPT conversations.json export (missing 'mapping').")


def convert_chatgpt(
    path: Path,
    *,
    conversation_id: str | None = None,
    index: int | None = None,
) -> list[dict[str, Any]]:
    convs = load_chatgpt_raw(path)
    if conversation_id is not None:
        matched = [
            c for c in convs
            if str(c.get("conversation_id") or c.get("id") or "") == conversation_id
        ]
        if not matched:
            raise ValueError(f"Conversation ID '{conversation_id}' not found in {path}.")
        convs = matched
    elif index is not None:
        if index < 0 or index >= len(convs):
            raise ValueError(f"--index {index} out of range (0..{len(convs) - 1}).")
        convs = [convs[index]]

    return [_convert_single_chatgpt_conversation(c) for c in convs]


# --- 5. Cursor JSON / Composer Adapter ---

def _extract_cursor_thinking(item: dict[str, Any]) -> str:
    parts: list[str] = []
    for key in ("thinking", "reasoning", "reasoning_content", "thought"):
        val = item.get(key)
        if isinstance(val, str) and val.strip():
            parts.append(val.strip())
        elif isinstance(val, dict):
            t = val.get("text") or val.get("content") or ""
            if t:
                parts.append(str(t).strip())
    for key in ("thinkingBlocks", "reasoningBlocks"):
        blocks = item.get(key)
        if isinstance(blocks, list):
            for b in blocks:
                if isinstance(b, str) and b.strip():
                    parts.append(b.strip())
                elif isinstance(b, dict):
                    t = b.get("text") or b.get("thinking") or b.get("content") or ""
                    if t:
                        parts.append(str(t).strip())
    return "\n".join(parts).strip()


def convert_cursor_json(
    path: Path,
    *,
    fallback_start: str = "2026-01-01T12:00:00Z",
    step_seconds: int = 60,
) -> list[dict[str, Any]]:
    data = json.loads(path.read_text(encoding="utf-8"))

    session_id = path.stem
    raw_items: list[dict[str, Any]] = []

    if isinstance(data, dict):
        session_id = str(data.get("composerId") or data.get("session_id") or data.get("id") or path.stem)
        for list_key in ("bubbles", "conversation", "messages", "turns"):
            if isinstance(data.get(list_key), list):
                raw_items = [x for x in data[list_key] if isinstance(x, dict)]
                break
        if not raw_items and isinstance(data.get("tabs"), list):
            for tab in data["tabs"]:
                if isinstance(tab, dict) and isinstance(tab.get("bubbles"), list):
                    raw_items.extend(x for x in tab["bubbles"] if isinstance(x, dict))
    elif isinstance(data, list):
        raw_items = [x for x in data if isinstance(x, dict)]

    base_epoch = parse_ts_to_epoch(fallback_start) or 1767268800.0
    any_real_ts = any(
        parse_ts_to_epoch(it.get("timestamp") or it.get("createdAt") or it.get("created_at") or it.get("time")) is not None
        for it in raw_items
    )

    messages: list[dict[str, Any]] = []
    tool_seq = 0
    last_epoch = base_epoch

    for i, item in enumerate(raw_items):
        raw_role = item.get("role") or item.get("sender")
        if raw_role is not None:
            rlow = str(raw_role).lower()
            if rlow in ("user", "human"):
                role = "user"
            elif rlow in ("assistant", "ai", "cursor", "agent", "model"):
                role = "assistant"
            elif rlow == "tool":
                role = "tool"
            else:
                role = rlow
        else:
            btype = item.get("type")
            if btype in (1, "user"):
                role = "user"
            elif btype in (2, "assistant", "ai"):
                role = "assistant"
            else:
                continue

        ts = parse_ts_to_epoch(
            item.get("timestamp") or item.get("createdAt") or item.get("created_at") or item.get("time")
        )
        if ts is not None:
            last_epoch = ts
        else:
            ts = last_epoch + step_seconds if any_real_ts else base_epoch + i * step_seconds
            last_epoch = ts
        iso = epoch_to_iso(ts)

        raw_text = item.get("text") if item.get("text") is not None else item.get("content")
        text = stringify_tool_result(raw_text).strip() if not isinstance(raw_text, str) else raw_text.strip()
        reasoning = _extract_cursor_thinking(item)

        tool_calls: list[dict[str, Any]] = []
        deferred_tool_results: list[dict[str, Any]] = []

        tfd = item.get("toolFormerData")
        if isinstance(tfd, dict) and tfd.get("name"):
            tool_seq += 1
            cid = str(tfd.get("toolCallId") or f"call_{tool_seq:04d}")
            tname = str(tfd["name"])
            targs = tfd.get("rawArgs") if tfd.get("rawArgs") is not None else tfd.get("params")
            tool_calls.append(make_tool_call(cid, tname, targs))
            if tfd.get("result") is not None:
                deferred_tool_results.append(
                    {
                        "role": "tool",
                        "tool_name": tname,
                        "tool_call_id": cid,
                        "timestamp": epoch_to_iso(ts + 1.0),
                        "content": stringify_tool_result(tfd.get("result")),
                    }
                )

        for tc in item.get("tool_calls") or item.get("toolCalls") or []:
            if isinstance(tc, dict):
                tool_seq += 1
                fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                cid = str(tc.get("id") or f"call_{tool_seq:04d}")
                tname = str(fn.get("name") or tc.get("name") or "unknown")
                targs = fn.get("arguments") if "arguments" in fn else tc.get("arguments") or tc.get("args") or tc.get("input")
                tool_calls.append(make_tool_call(cid, tname, targs))

        if role == "user":
            if not text:
                continue
            messages.append({"role": "user", "timestamp": iso, "content": text})
        elif role == "assistant":
            if not text and not reasoning and not tool_calls:
                continue
            out_a: dict[str, Any] = {"role": "assistant", "timestamp": iso, "content": text}
            if reasoning:
                out_a["reasoning"] = reasoning
            if tool_calls:
                out_a["tool_calls"] = tool_calls
            messages.append(out_a)
            messages.extend(deferred_tool_results)
        elif role == "tool":
            messages.append(
                {
                    "role": "tool",
                    "tool_name": str(item.get("tool_name") or item.get("name") or "tool"),
                    "timestamp": iso,
                    "content": text,
                }
            )

    extra = {"timestamps_synthetic": True} if not any_real_ts else None
    return [build_session_envelope(session_id=session_id, platform="cursor_json", messages=messages, extra_meta=extra)]


# --- 6. Cursor Markdown Export Adapter ---

MD_TURN_HEADER_RE = re.compile(
    r"^(?:#{1,4}\s+|_?\*\*)\s*(User|Human|Cursor|Assistant|Agent)\b([^\n]*?)(?:\*\*_?)?\s*$",
    re.I,
)
MD_TS_EXTRACT_RE = re.compile(
    r"(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:?\d{2})?)"
)
DETAILS_THOUGHT_RE = re.compile(
    r"<details>\s*<summary>\s*(?:Thought|Thinking|Reasoning)[^<]*</summary>(.*?)</details>",
    re.S | re.I,
)
DETAILS_TOOL_RE = re.compile(
    r"<details>\s*<summary>\s*(?:Tool(?:\s+use|\s+call)?|Called)\s*:\s*\*{0,2}([A-Za-z0-9_.:-]+)\*{0,2}[^<]*</summary>(.*?)</details>",
    re.S | re.I,
)


def convert_cursor_markdown(
    path: Path,
    *,
    fallback_start: str = "2026-01-01T12:00:00Z",
    step_seconds: int = 60,
) -> list[dict[str, Any]]:
    lines = path.read_text(encoding="utf-8").splitlines()
    raw_turns: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = None

    for line in lines:
        m = MD_TURN_HEADER_RE.match(line.strip())
        if m:
            if cur is not None:
                raw_turns.append(cur)
            raw_role = m.group(1).lower()
            role = "user" if raw_role in ("user", "human") else "assistant"
            header_tail = m.group(2) or ""
            ts_match = MD_TS_EXTRACT_RE.search(header_tail)
            epoch = parse_ts_to_epoch(ts_match.group(1)) if ts_match else None
            cur = {"role": role, "epoch": epoch, "lines": []}
        elif cur is not None:
            cur["lines"].append(line)

    if cur is not None:
        raw_turns.append(cur)

    base_epoch = parse_ts_to_epoch(fallback_start) or 1767268800.0
    any_real_ts = any(t["epoch"] is not None for t in raw_turns)
    last_epoch = base_epoch

    messages: list[dict[str, Any]] = []
    tool_seq = 0

    for i, turn in enumerate(raw_turns):
        body_lines = list(turn["lines"])
        while body_lines and body_lines[-1].strip() in ("", "---", "***"):
            body_lines.pop()
        while body_lines and body_lines[0].strip() in ("", "---", "***"):
            body_lines.pop(0)
        body = "\n".join(body_lines).strip()

        epoch = turn["epoch"]
        if epoch is not None:
            last_epoch = epoch
        else:
            epoch = last_epoch + step_seconds if any_real_ts else base_epoch + i * step_seconds
            last_epoch = epoch
        iso = epoch_to_iso(epoch)

        if turn["role"] == "user":
            if body:
                messages.append({"role": "user", "timestamp": iso, "content": body})
            continue

        reasoning_parts: list[str] = []
        for th in THINK_TAG_RE.findall(body):
            if th.strip():
                reasoning_parts.append(th.strip())
        body = THINK_TAG_RE.sub("", body)

        for th in DETAILS_THOUGHT_RE.findall(body):
            if th.strip():
                reasoning_parts.append(th.strip())
        body = DETAILS_THOUGHT_RE.sub("", body)

        tool_calls: list[dict[str, Any]] = []
        for tname, tdetails in DETAILS_TOOL_RE.findall(body):
            tool_seq += 1
            sig_body = re.sub(r"\s+", " ", tdetails.strip())[:400]
            tool_calls.append(make_tool_call(f"call_{tool_seq:04d}", tname, {"details": sig_body}))
        body = DETAILS_TOOL_RE.sub("", body).strip()

        if not body and not reasoning_parts and not tool_calls:
            continue
        out_a: dict[str, Any] = {"role": "assistant", "timestamp": iso, "content": body}
        if reasoning_parts:
            out_a["reasoning"] = "\n".join(reasoning_parts)
        if tool_calls:
            out_a["tool_calls"] = tool_calls
        messages.append(out_a)

    extra = {"timestamps_synthetic": True} if not any_real_ts else None
    return [build_session_envelope(session_id=path.stem, platform="cursor_md", messages=messages, extra_meta=extra)]


# --- Auto-Detection ---

HERMES_ENVELOPE_SIGNALS = {
    "session_id",
    "input_tokens",
    "cache_read_tokens",
    "api_call_count",
    "end_reason",
    "compression_ineffective_count",
    "compression_overload_streak",
    "source",
    "profile",
}

OPENCLAW_ENTRY_TYPES = {
    "session",
    "message",
    "custom_message",
    "custom",
    "compaction",
    "reset",
    "branch_summary",
}


def _looks_like_hermes_dict(obj: dict[str, Any]) -> bool:
    if not isinstance(obj.get("messages"), list):
        return False
    if any(k in obj for k in HERMES_ENVELOPE_SIGNALS):
        return True
    for m in obj["messages"][:20]:
        if isinstance(m, dict) and ("reasoning_content" in m or "tool_name" in m):
            return True
    return False


def detect_format(path: Path) -> str:
    suffix = path.suffix.lower()
    raw = path.read_text(encoding="utf-8").strip()
    if not raw:
        raise ValueError(f"Empty input file: {path}")

    if suffix in (".md", ".markdown"):
        return "cursor_md"

    # Single JSON object/array (ChatGPT, single-line Hermes JSONL/JSON, Cursor JSON, or 1-line OpenClaw)
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            if "mapping" in parsed:
                return "chatgpt"
            if parsed.get("type") in OPENCLAW_ENTRY_TYPES and ("id" in parsed or "message" in parsed):
                return "openclaw"
            if any(k in parsed for k in ("bubbles", "composerId", "tabs", "conversation")):
                return "cursor_json"
            if _looks_like_hermes_dict(parsed):
                return "hermes"
            if isinstance(parsed.get("messages"), list):
                return "cursor_json"
        elif isinstance(parsed, list) and parsed:
            first = parsed[0]
            if isinstance(first, dict) and "mapping" in first:
                return "chatgpt"
            if isinstance(first, dict) and isinstance(first.get("messages"), list):
                return "hermes"
            if isinstance(first, dict) and any(k in first for k in ("reasoning_content", "tool_name", "tool_calls")):
                return "hermes"
            if isinstance(first, dict) and any(k in first for k in ("role", "type", "text", "content")):
                return "cursor_json"
    except json.JSONDecodeError:
        pass

    # Multi-line JSONL: inspect up to first 10 lines
    sample_objs: list[dict[str, Any]] = []
    for ln in raw.splitlines():
        s = ln.strip()
        if not s:
            continue
        if not s.startswith("{"):
            break
        try:
            obj = json.loads(s)
            if isinstance(obj, dict):
                sample_objs.append(obj)
        except json.JSONDecodeError:
            break
        if len(sample_objs) >= 10:
            break

    if sample_objs:
        # 1. OpenClaw JSONL (append-only event stream: type="session"/"message"/"compaction"/etc.)
        if any(
            o.get("type") in OPENCLAW_ENTRY_TYPES
            or "parentId" in o
            or "supersedesEntryId" in o
            or (isinstance(o.get("message"), dict) and o["message"].get("role") == "toolResult")
            for o in sample_objs
        ):
            return "openclaw"

        # 2. Claude Code JSONL (type="user"/"assistant"/"system"/"summary"/"progress"/"file-history-snapshot")
        if any(
            "parentUuid" in o
            or "sessionId" in o
            or o.get("type") in ("user", "assistant", "system", "summary", "progress", "file-history-snapshot", "queue-operation", "pr-link")
            for o in sample_objs
        ):
            return "claude_code"

        # 3. Multi-session Hermes JSONL or per-message Hermes divert JSONL
        if any(isinstance(o.get("messages"), list) for o in sample_objs):
            return "hermes"
        if all("role" in o for o in sample_objs):
            return "hermes"

    if any(MD_TURN_HEADER_RE.match(ln.strip()) for ln in raw.splitlines()[:40]):
        return "cursor_md"

    raise ValueError(f"Could not auto-detect export format for {path}; pass --format explicitly.")


# --- CLI ---

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Convert Hermes, OpenClaw, Claude Code, ChatGPT, and Cursor exports for drift_detector.py"
    )
    parser.add_argument("input", type=Path, help="Input export file (.jsonl, .jsonl.reset.*, .json, or .md)")
    parser.add_argument(
        "--format",
        choices=("auto", "hermes", "openclaw", "claude_code", "chatgpt", "cursor_json", "cursor_md"),
        default="auto",
        help="Input export format (default: auto)",
    )
    parser.add_argument("-o", "--output", type=Path, default=None, help="Output single-session JSONL path")
    parser.add_argument("--out-dir", type=Path, default=None, help="Output directory for multi-session exports (Hermes / ChatGPT)")
    parser.add_argument("--list", action="store_true", help="List sessions in a Hermes or ChatGPT export and exit")
    parser.add_argument(
        "--conversation-id",
        "--session-id",
        dest="conversation_id",
        type=str,
        default=None,
        help="Select a specific session/conversation ID (Hermes or ChatGPT)",
    )
    parser.add_argument("--index", type=int, default=None, help="Select a specific session by 0-based index (Hermes or ChatGPT)")
    parser.add_argument("--include-sidechains", action="store_true", help="Include Claude Code sidechain records")
    parser.add_argument(
        "--after-last-reset",
        action="store_true",
        help="OpenClaw only: retain only the latest reset window (from firstKeptEntryId onward)",
    )
    parser.add_argument("--fallback-start", type=str, default="2026-01-01T12:00:00Z", help="Anchor ISO time when source lacks timestamps")
    parser.add_argument("--step-seconds", type=int, default=60, help="Seconds between turns when timestamps are synthetic")
    args = parser.parse_args()

    fmt = detect_format(args.input) if args.format == "auto" else args.format

    if args.list:
        if fmt == "chatgpt":
            convs = load_chatgpt_raw(args.input)
            summary = [
                {
                    "index": idx,
                    "id": str(c.get("conversation_id") or c.get("id") or ""),
                    "title": str(c.get("title") or ""),
                    "create_time": epoch_to_iso(parse_ts_to_epoch(c.get("create_time"))),
                    "node_count": len(c.get("mapping") or {}),
                }
                for idx, c in enumerate(convs)
            ]
            print(json.dumps(summary, indent=2, ensure_ascii=False))
            return
        if fmt == "hermes":
            raw_sessions = load_hermes_raw(args.input)
            summary = [
                {
                    "index": idx,
                    "id": str(meta.get("session_id") or meta.get("id") or f"{args.input.stem}_{idx}"),
                    "source": str(meta.get("source") or ""),
                    "message_count": len(msgs),
                    "end_reason": meta.get("end_reason"),
                }
                for idx, (meta, msgs) in enumerate(raw_sessions)
            ]
            print(json.dumps(summary, indent=2, ensure_ascii=False))
            return
        print(f"--list is only supported for Hermes and ChatGPT exports (detected: {fmt}).", file=sys.stderr)
        sys.exit(2)

    if fmt == "hermes":
        sessions = convert_hermes(args.input, session_id=args.conversation_id, index=args.index)
    elif fmt == "openclaw":
        sessions = convert_openclaw(args.input, after_last_reset=args.after_last_reset)
    elif fmt == "claude_code":
        sessions = convert_claude_code(args.input, include_sidechains=args.include_sidechains)
    elif fmt == "chatgpt":
        sessions = convert_chatgpt(args.input, conversation_id=args.conversation_id, index=args.index)
    elif fmt == "cursor_json":
        sessions = convert_cursor_json(args.input, fallback_start=args.fallback_start, step_seconds=args.step_seconds)
    elif fmt == "cursor_md":
        sessions = convert_cursor_markdown(args.input, fallback_start=args.fallback_start, step_seconds=args.step_seconds)
    else:
        raise ValueError(f"Unsupported format: {fmt}")

    if args.out_dir is not None:
        args.out_dir.mkdir(parents=True, exist_ok=True)
        manifest = []
        used_names: set[str] = set()
        for idx, sess in enumerate(sessions):
            stem = safe_filename_stem(sess["session_id"])
            if stem in used_names:
                stem = f"{stem}_{idx}"
            used_names.add(stem)
            out_path = args.out_dir / f"{stem}.jsonl"
            out_path.write_text(json.dumps(sess, ensure_ascii=False) + "\n", encoding="utf-8")
            manifest.append(
                {
                    "session_id": sess["session_id"],
                    "file": out_path.name,
                    "messages": len(sess["messages"]),
                    "title": sess.get("title", ""),
                }
            )
        (args.out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"Converted {len(sessions)} session(s) ({fmt}) -> {args.out_dir}")
        return

    if args.output is None:
        print("Specify either -o/--output for a single session or --out-dir for batch export.", file=sys.stderr)
        sys.exit(2)

    if len(sessions) != 1:
        print(
            f"Input contains {len(sessions)} sessions; use --out-dir for batch export, "
            f"--list to inspect, or --session-id / --conversation-id / --index to pick one.",
            file=sys.stderr,
        )
        sys.exit(2)

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(sessions[0], ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"Converted 1 session ({fmt}, {len(sessions[0]['messages'])} messages) -> {args.output}")


if __name__ == "__main__":
    main()
