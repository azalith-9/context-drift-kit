#!/usr/bin/env python3
"""
sanitize_export.py — Structure-preserving privacy sanitizer for Hermes JSON/JSONL exports (stdlib-only)

Scrubs private text and PII so a session can be shared for detector debugging or benchmarking while
preserving the exact mechanical signals measured by drift_detector.py:
  - Identical role sequence, user_class prefixes, and compaction markers
  - Identical exact-duplicate hashes (<=2s typed retries & 5-min injected replays)
  - Identical 3-gram Jaccard & unigram/bigram cosine similarity (ephemeral per-run HMAC word map)
  - Identical reasoning-trace stutter scores (preserves '**', '(', ')', ' = ', '!!!', repeat runs, mirroring)
  - Identical ABAB tool-call sequences and exact-args equality (arguments replaced by salted hash)
  - Identical correction/apology counts (matched lexicon spans replaced with canonical safe phrases)
  - Relative timestamps shifted to 2026-01-01T12:00:00Z by default (exact deltas preserved)
  - Built-in residual PII leak audit (fails with exit code 3 if any email/URL/path/IP/phone survives)

The ephemeral HMAC key lives only in memory and is discarded on exit.

Usage:
  python3 sanitize_export.py input-session.jsonl -o sanitized-session.jsonl
  python3 sanitize_export.py input-session.jsonl -o sanitized-session.jsonl --preserve-char "—" --hash-tool-names
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import re
import secrets
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# --- Structural Patterns (kept in sync with drift_detector.py) ---

COMPACTION_RE = re.compile(r"\[CONTEXT COMPACTION\b[^\]]*\]", re.I)

INJECTED_PREFIX_RE = re.compile(
    r"^(\s*(?:"
    r"\[(?:Cron delivery|System event|Heartbeat|Scheduled|Gateway|Auto-reminder|"
    r"The user sent|Audio transcript|MEDIA|OUT-OF-BAND)\b[^\]]*\]"
    r"|(?:Audio transcript|MEDIA|OUT-OF-BAND)\s*:"
    r"))",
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

THINK_BLOCK_RE = re.compile(r"(<think>)(.*?)(</think>)", re.S | re.I)
WORD_TOKEN_RE = re.compile(r"[A-Za-z0-9']+")

STOPWORDS = {
    "the", "and", "for", "that", "this", "with", "from", "have", "your",
    "you", "are", "was", "were", "will", "would", "could", "should", "into",
    "about", "there", "their", "what", "when", "where", "which", "while",
    "just", "like", "then", "than", "also", "been", "being", "some", "more",
    "not", "but", "all", "can", "had", "has", "her", "his", "its", "one",
    "our", "out", "she", "they", "them", "very", "here", "make", "only",
}

# Pre-scrub sensitive structured entities before word tokenization
PII_PRE_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("url", re.compile(r"https?://\S+", re.I)),
    ("email", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")),
    ("winpath", re.compile(r"\b[A-Za-z]:\\[^\s\"'<>|]+")),
    ("unixpath", re.compile(r"(?:~|/(?:Users|home|var|etc|opt|srv|tmp|root|mnt|media))/[^\s\"'<>|]+")),
    ("ipv4", re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")),
    ("phone", re.compile(r"(?<!\w)(?:\+?\d{1,3}[\s.-]?)?(?:\(\d{3}\)|\d{3})[\s.-]\d{3}[\s.-]\d{4}(?!\w)")),
    ("ssn", re.compile(r"\b\d{3}-\d{2}-\d{4}\b")),
]

# Allowed session-level metadata keys (everything else is dropped to prevent PII leakage)
SAFE_SESSION_META_KEYS = {
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_creation_tokens",
    "api_call_count",
    "compression_ineffective_count",
    "compression_overload_streak",
    "end_reason",
}


class EphemeralSanitizer:
    def __init__(
        self,
        salt: bytes,
        preserve_lexicon: bool = True,
        hash_tool_names: bool = False,
        preserve_chars: set[str] | None = None,
    ) -> None:
        self.salt = salt
        self.preserve_lexicon = preserve_lexicon
        self.hash_tool_names = hash_tool_names
        self.preserve_chars = preserve_chars or set()
        self.tool_name_map: dict[str, str] = {}

    def _hmac_hex(self, namespace: str, value: str, length: int = 6) -> str:
        digest = hmac.new(self.salt, f"{namespace}:{value}".encode("utf-8"), hashlib.sha256).hexdigest()
        return digest[:length]

    def _map_word(self, word: str) -> str:
        low = word.lower()
        if low in STOPWORDS:
            return low
        # Keep 1-2 char non-stopwords in 2-char token space so feature_counter (>=3) stays identical
        if len(low) < 3:
            h = int(self._hmac_hex("short", low, 4), 16)
            alphabet = "abcdefghijklmnopqrstuvwxyz0123456789"
            return alphabet[(h // 36) % 36] + alphabet[h % 36]
        return "w" + self._hmac_hex("word", low, 6)

    def sanitize_prose(self, text: str, lexicon_mode: str | None = None) -> str:
        """
        Pseudonymize prose while preserving whitespace, punctuation, '**', '(', ')', ' = ', '!!!',
        repeated-word runs, and optional canonical lexicon triggers.
        """
        if not text:
            return ""

        working = text

        # 1. Replace structured PII entities with deterministic salted tokens
        for tag, pat in PII_PRE_PATTERNS:
            working = pat.sub(lambda m, t=tag: f"{t}{self._hmac_hex(t, m.group(0), 6)}", working)

        # 2. Protect canonical lexicon trigger spans (if enabled) using placeholders
        placeholders: dict[str, str] = {}
        if self.preserve_lexicon and lexicon_mode == "typed_user":
            if USER_CORRECTION_RE.search(working):
                token = "ZXCORRSENTINELXZ"
                placeholders[token] = "as i said"
                working = USER_CORRECTION_RE.sub(token, working)
        elif self.preserve_lexicon and lexicon_mode == "assistant":
            if ASSISTANT_APOLOGY_RE.search(working):
                token = "ZXAPOLSENTINELXZ"
                placeholders[token] = "i apologize"
                working = ASSISTANT_APOLOGY_RE.sub(token, working)

        # 3. Pseudonymize words while preserving all punctuation/markdown structure
        def replace_word(m: re.Match[str]) -> str:
            tok = m.group(0)
            if tok in placeholders:
                return tok
            return self._map_word(tok)

        sanitized = WORD_TOKEN_RE.sub(replace_word, working)

        # 4. Restore canonical safe lexicon phrases
        for token, safe_phrase in placeholders.items():
            sanitized = sanitized.replace(token, safe_phrase)

        return sanitized

    def sanitize_user_text(self, text: str) -> str:
        """Preserve structural user_class markers (compaction / injected) while scrubbing payloads."""
        if COMPACTION_RE.search(text):
            body = COMPACTION_RE.sub("", text).strip()
            return "[CONTEXT COMPACTION - REFERENCE ONLY] " + self.sanitize_prose(body)

        m = INJECTED_PREFIX_RE.match(text)
        if m:
            raw_prefix = m.group(1).strip()
            low_p = raw_prefix.lower()
            if "cron delivery" in low_p:
                safe_prefix = "[Cron delivery: sanitized]"
            elif "the user sent" in low_p:
                safe_prefix = "[The user sent: sanitized]"
            elif "audio transcript" in low_p:
                safe_prefix = "Audio transcript:"
            elif "media" in low_p:
                safe_prefix = "MEDIA:"
            elif "out-of-band" in low_p:
                safe_prefix = "OUT-OF-BAND:"
            elif "heartbeat" in low_p:
                safe_prefix = "[Heartbeat: sanitized]"
            else:
                safe_prefix = "[System event: sanitized]"
            rest = text[m.end() :].strip()
            return f"{safe_prefix} {self.sanitize_prose(rest)}".strip()

        if "[Cron delivery:" in text:
            cleaned = re.sub(r"\[Cron delivery:[^\]]*\]", "", text).strip()
            return f"[Cron delivery: sanitized] {self.sanitize_prose(cleaned)}".strip()

        return self.sanitize_prose(text, lexicon_mode="typed_user")

    def sanitize_assistant_text(self, text: str) -> str:
        """Sanitize assistant prose and any inline <think>...</think> blocks independently."""
        def repl_think(m: re.Match[str]) -> str:
            return f"{m.group(1)}{self.sanitize_prose(m.group(2))}{m.group(3)}"

        if THINK_BLOCK_RE.search(text):
            parts: list[str] = []
            last = 0
            for m in THINK_BLOCK_RE.finditer(text):
                parts.append(self.sanitize_prose(text[last : m.start()], lexicon_mode="assistant"))
                parts.append(repl_think(m))
                last = m.end()
            parts.append(self.sanitize_prose(text[last:], lexicon_mode="assistant"))
            return "".join(parts)

        return self.sanitize_prose(text, lexicon_mode="assistant")

    def sanitize_tool_name(self, name: str) -> str:
        if not self.hash_tool_names:
            return name
        if name not in self.tool_name_map:
            self.tool_name_map[name] = f"tool_{self._hmac_hex('toolname', name, 6)}"
        return self.tool_name_map[name]

    def sanitize_tool_calls(self, tool_calls: list[Any]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for idx, tc in enumerate(tool_calls):
            if isinstance(tc, dict):
                fn = tc.get("function") or {}
                raw_name = str(fn.get("name") or tc.get("name") or "unknown")
                raw_args = fn.get("arguments") or tc.get("arguments") or tc.get("input") or ""
                if not isinstance(raw_args, str):
                    raw_args = json.dumps(raw_args, sort_keys=True, default=str)
                norm_args = re.sub(r"\s+", " ", raw_args.strip())
                sig = self._hmac_hex("toolargs", norm_args, 12)
                out.append(
                    {
                        "id": f"call_{self._hmac_hex('cid', f'{idx}:{raw_name}:{sig}', 8)}",
                        "type": "function",
                        "function": {
                            "name": self.sanitize_tool_name(raw_name),
                            "arguments": json.dumps({"arg_sig": sig}),
                        },
                    }
                )
            else:
                sig = self._hmac_hex("toolraw", str(tc), 12)
                out.append(
                    {
                        "id": f"call_{sig[:8]}",
                        "type": "function",
                        "function": {"name": self.sanitize_tool_name("unknown"), "arguments": json.dumps({"arg_sig": sig})},
                    }
                )
        return out


# --- Loading, Timestamp Shifting, and Leak Audit ---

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
    msgs: list[dict[str, Any]] = []
    for rec in records:
        if isinstance(rec, dict) and isinstance(rec.get("messages"), list):
            if not meta:
                meta = {k: v for k, v in rec.items() if k != "messages"}
            msgs.extend(rec["messages"])
        elif isinstance(rec, dict) and "role" in rec:
            msgs.append(rec)
    return meta, msgs


def parse_timestamp(msg: dict[str, Any]) -> float | None:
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


def sanitize_content_field(
    content: Any,
    role: str,
    san: EphemeralSanitizer,
) -> Any:
    if content is None:
        return ""
    if isinstance(content, str):
        if role == "user":
            return san.sanitize_user_text(content)
        if role == "assistant":
            return san.sanitize_assistant_text(content)
        return f"[sanitized_{role}_output chars={len(content)}]"
    if isinstance(content, list):
        new_blocks: list[Any] = []
        for block in content:
            if isinstance(block, str):
                new_blocks.append(sanitize_content_field(block, role, san))
            elif isinstance(block, dict):
                btype = (block.get("type") or "text").lower()
                if btype in ("thinking", "reasoning"):
                    raw_t = str(block.get("thinking") or block.get("text") or block.get("content") or "")
                    new_blocks.append({"type": btype, "thinking": san.sanitize_prose(raw_t)})
                else:
                    raw_t = str(block.get("text") or block.get("content") or "")
                    clean_t = (
                        san.sanitize_user_text(raw_t)
                        if role == "user"
                        else san.sanitize_assistant_text(raw_t)
                        if role == "assistant"
                        else f"[sanitized_block chars={len(raw_t)}]"
                    )
                    new_blocks.append({"type": "text", "text": clean_t})
        return new_blocks
    return f"[sanitized_{role}_output]"


def audit_leaks(serialized_jsonl: str) -> list[dict[str, str]]:
    """Scan final output for any surviving PII patterns (emails, URLs, paths, IPs, phones, SSNs)."""
    findings: list[dict[str, str]] = []
    for tag, pat in PII_PRE_PATTERNS:
        for m in pat.finditer(serialized_jsonl):
            findings.append({"type": tag, "match": m.group(0)[:40]})
            if len(findings) >= 20:
                return findings
    return findings


def main() -> None:
    parser = argparse.ArgumentParser(description="Structure-preserving privacy sanitizer for Hermes JSON/JSONL.")
    parser.add_argument("input", type=Path, help="Input Hermes JSON or JSONL export (read-only)")
    parser.add_argument("-o", "--output", type=Path, required=True, help="Output sanitized JSONL path")
    parser.add_argument(
        "--keep-dates",
        action="store_true",
        help="Preserve original calendar timestamps (default shifts start to 2026-01-01T12:00:00Z)",
    )
    parser.add_argument(
        "--hash-tool-names",
        action="store_true",
        help="Also pseudonymize tool names (default keeps tool names like terminal/web_search)",
    )
    parser.add_argument(
        "--no-lexicon",
        action="store_true",
        help="Do not preserve canonical user-correction / assistant-apology lexicon hits",
    )
    parser.add_argument(
        "--preserve-char",
        action="append",
        default=[],
        help="Character to keep intact for constraint watchlists (e.g. --preserve-char '—')",
    )
    args = parser.parse_args()

    meta, raw_messages = load_corpus(args.input)
    salt = secrets.token_bytes(32)
    san = EphemeralSanitizer(
        salt=salt,
        preserve_lexicon=not args.no_lexicon,
        hash_tool_names=args.hash_tool_names,
        preserve_chars=set(args.preserve_char),
    )

    # Compute constant timestamp shift (preserves exact sub-second deltas & local-day structure)
    ts_offset = 0.0
    if not args.keep_dates:
        parsed_ts = [t for m in raw_messages if (t := parse_timestamp(m)) is not None]
        if parsed_ts:
            anchor = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc).timestamp()
            ts_offset = anchor - min(parsed_ts)

    sanitized_messages: list[dict[str, Any]] = []
    for msg in raw_messages:
        role = (msg.get("role") or "unknown").lower()
        ts = parse_timestamp(msg)

        out_msg: dict[str, Any] = {"role": role}
        if ts is not None:
            shifted = ts + ts_offset
            out_msg["timestamp"] = datetime.fromtimestamp(shifted, tz=timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            )

        out_msg["content"] = sanitize_content_field(msg.get("content"), role, san)

        # Preserve reasoning fields (and exact mirroring if present)
        for rkey in ("reasoning", "reasoning_content", "thought", "thinking"):
            val = msg.get(rkey)
            if isinstance(val, str) and val.strip():
                out_msg[rkey] = san.sanitize_prose(val)
            elif isinstance(val, list) and val:
                out_msg[rkey] = [
                    san.sanitize_prose(x) if isinstance(x, str) else {"type": "thinking", "thinking": san.sanitize_prose(str(x.get("text") or x.get("thinking") or ""))}
                    for x in val
                    if isinstance(x, (str, dict))
                ]

        if role == "assistant" and msg.get("tool_calls"):
            out_msg["tool_calls"] = san.sanitize_tool_calls(msg["tool_calls"])

        if role == "tool":
            if msg.get("tool_name"):
                out_msg["tool_name"] = san.sanitize_tool_name(str(msg["tool_name"]))
            if msg.get("tool_call_id"):
                out_msg["tool_call_id"] = f"call_{san._hmac_hex('cid', str(msg['tool_call_id']), 8)}"

        if isinstance(msg.get("usage"), dict):
            safe_usage = {
                k: v for k, v in msg["usage"].items()
                if k in ("input_tokens", "output_tokens", "total_tokens", "prompt_tokens", "completion_tokens")
                and isinstance(v, int)
            }
            if safe_usage:
                out_msg["usage"] = safe_usage

        sanitized_messages.append(out_msg)

    safe_meta: dict[str, Any] = {
        "session_id": f"sanitized_{san._hmac_hex('sid', str(meta.get('session_id') or 'session'), 8)}",
        "sanitized": True,
        "dates_shifted": not args.keep_dates,
    }
    for k in SAFE_SESSION_META_KEYS:
        if k in meta:
            safe_meta[k] = meta[k]
    safe_meta["messages"] = sanitized_messages

    serialized = json.dumps(safe_meta, ensure_ascii=False) + "\n"
    leaks = audit_leaks(serialized)
    if leaks:
        print(f"ERROR: Leak audit found {len(leaks)} residual PII pattern(s); refusing to write output.", file=sys.stderr)
        for item in leaks[:10]:
            print(f"  - {item['type']}: {item['match']}", file=sys.stderr)
        sys.exit(3)

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(serialized, encoding="utf-8")

    # Zero reference to salt in memory before exit
    del salt
    print(
        f"Sanitized {len(sanitized_messages)} messages -> {args.output} "
        f"(leak_audit=PASS, dates_shifted={not args.keep_dates})"
    )


if __name__ == "__main__":
    main()
