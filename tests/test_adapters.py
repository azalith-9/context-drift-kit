#!/usr/bin/env python3
"""
test_adapters.py — Regression suite for adapters.py (17 tests covering Hermes, OpenClaw,
Claude Code, ChatGPT, Cursor JSON, and Cursor Markdown) + end-to-end integration with
drift_detector.py and sanitize_export.py.

Location-independent: discovers sibling scripts next to this file (or via DRIFT_TOOLS_DIR).

Run:
  pytest -v test_adapters.py
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

TOOLS_DIR = Path(os.environ.get("DRIFT_TOOLS_DIR", Path(__file__).resolve().parent.parent))
ADAPTERS = TOOLS_DIR / "adapters.py"
DETECTOR = TOOLS_DIR / "drift_detector.py"
SANITIZER = TOOLS_DIR / "sanitize_export.py"

LIVE_CONTRACT_FIELDS = (
    "band",
    "action",
    "score",
    "reasons",
    "latest_day_metrics",
    "compaction_status",
    "milestones",
)


def run_cli(script: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(script), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def write_jsonl(path: Path, records: list[dict[str, Any]]) -> Path:
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    return path


# --- 1. Hermes Agent Tests ---

def test_hermes_dedupes_mirrored_reasoning_and_preserves_metadata_and_fidelity(
    tmp_path: Path,
) -> None:
    mirrored = "Inspecting **ringbuffer** state before committing changes."
    session = {
        "session_id": "20261101_100000_deadbeef",
        "source": "telegram",
        "input_tokens": 125000,
        "cache_read_tokens": 900000,
        "api_call_count": 2,
        "end_reason": "session_reset",
        "compression_ineffective_count": 0,
        "messages": [
            {"role": "user", "timestamp": "2026-11-01T15:00:00Z", "content": "[Cron delivery: pulse] ok"},
            {"role": "user", "timestamp": "2026-11-01T15:01:00Z", "content": "Check telemetry status."},
            {
                "role": "assistant",
                "timestamp": "2026-11-01T15:01:05Z",
                "content": "Running status check.",
                "reasoning": mirrored,
                "reasoning_content": mirrored,
                "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "terminal", "arguments": '{"cmd":"uptime"}'}}],
            },
            {"role": "tool", "tool_name": "terminal", "tool_call_id": "c1", "timestamp": "2026-11-01T15:01:06Z", "content": "up 10 days"},
            {"role": "user", "timestamp": "2026-11-02T15:00:00Z", "content": "[CONTEXT COMPACTION - REFERENCE ONLY] Rolling checkpoint."},
            {"role": "assistant", "timestamp": "2026-11-02T15:00:05Z", "content": "Ready to continue."},
        ],
    }
    src = tmp_path / "hermes_single.jsonl"
    src.write_text(json.dumps(session) + "\n", encoding="utf-8")

    out = tmp_path / "hermes_norm.jsonl"
    res = run_cli(ADAPTERS, str(src), "-o", str(out))
    assert res.returncode == 0, res.stderr

    norm = json.loads(out.read_text(encoding="utf-8"))
    assert norm["source_platform"] == "hermes"
    assert norm["session_id"] == "20261101_100000_deadbeef"
    assert norm["input_tokens"] == 125000
    assert norm["cache_read_tokens"] == 900000
    assert norm["end_reason"] == "session_reset"

    # Mirrored reasoning_content collapsed into a single deduped reasoning key
    asst = norm["messages"][2]
    assert asst["reasoning"] == mirrored
    assert "reasoning_content" not in asst

    # Live detector output must be byte-identical before and after normalization
    live_raw = json.loads(run_cli(DETECTOR, str(src), "--mode", "live").stdout)
    live_norm = json.loads(run_cli(DETECTOR, str(out), "--mode", "live").stdout)
    for field in LIVE_CONTRACT_FIELDS:
        assert live_norm[field] == live_raw[field], f"Hermes fidelity drift on '{field}'"


def test_hermes_multi_session_list_select_and_batch_export(tmp_path: Path) -> None:
    s1 = {
        "session_id": "20261101_090000_aaaa1111",
        "source": "telegram",
        "messages": [{"role": "user", "timestamp": "2026-11-01T14:00:00Z", "content": "Session one."}],
    }
    s2 = {
        "session_id": "20261102_090000_bbbb2222",
        "source": "cli",
        "messages": [{"role": "user", "timestamp": "2026-11-02T14:00:00Z", "content": "Session two."}],
    }
    src = write_jsonl(tmp_path / "hermes_backup.jsonl", [s1, s2])

    list_res = run_cli(ADAPTERS, str(src), "--list")
    assert list_res.returncode == 0, list_res.stderr
    catalog = json.loads(list_res.stdout)
    assert [c["id"] for c in catalog] == ["20261101_090000_aaaa1111", "20261102_090000_bbbb2222"]

    # Ambiguous -o without --session-id / --index fails exit 2
    assert run_cli(ADAPTERS, str(src), "-o", str(tmp_path / "err.jsonl")).returncode == 2

    # --session-id selects exact Hermes session
    picked = tmp_path / "picked.jsonl"
    sel_res = run_cli(ADAPTERS, str(src), "--session-id", "20261102_090000_bbbb2222", "-o", str(picked))
    assert sel_res.returncode == 0, sel_res.stderr
    assert json.loads(picked.read_text(encoding="utf-8"))["session_id"] == "20261102_090000_bbbb2222"

    # --out-dir splits all sessions + manifest.json
    batch = tmp_path / "hermes_split"
    batch_res = run_cli(ADAPTERS, str(src), "--out-dir", str(batch))
    assert batch_res.returncode == 0, batch_res.stderr
    manifest = json.loads((batch / "manifest.json").read_text(encoding="utf-8"))
    assert len(manifest) == 2
    assert (batch / "20261101_090000_aaaa1111.jsonl").exists()
    assert (batch / "20261102_090000_bbbb2222.jsonl").exists()


def test_hermes_per_message_jsonl_divert_transcript(tmp_path: Path) -> None:
    src = write_jsonl(
        tmp_path / "divert_session.jsonl",
        [
            {"role": "user", "timestamp": "2026-11-05T15:00:00Z", "content": "Run diagnostics."},
            {"role": "assistant", "timestamp": "2026-11-05T15:00:04Z", "content": "Diagnostics complete."},
        ],
    )
    out = tmp_path / "divert_norm.jsonl"
    res = run_cli(ADAPTERS, str(src), "-o", str(out))
    assert res.returncode == 0, res.stderr
    sess = json.loads(out.read_text(encoding="utf-8"))
    assert sess["source_platform"] == "hermes"
    assert [m["role"] for m in sess["messages"]] == ["user", "assistant"]


# --- 2. OpenClaw Tests ---

def test_openclaw_tree_rewrites_compactions_tool_results_and_custom_messages(
    tmp_path: Path,
) -> None:
    src = write_jsonl(
        tmp_path / "oc_main.jsonl",
        [
            {"type": "session", "id": "oc_sess_42", "cwd": "/srv/agent", "timestamp": "2026-11-01T14:00:00Z"},
            {
                "type": "message",
                "id": "e1",
                "parentId": "oc_sess_42",
                "timestamp": "2026-11-01T14:01:00Z",
                "message": {"role": "user", "content": [{"type": "text", "text": "Inspect the gateway queue."}]},
            },
            # Superseded assistant entry replaced by e2_new below — must NOT appear in output
            {
                "type": "message",
                "id": "e2_old",
                "parentId": "e1",
                "timestamp": "2026-11-01T14:01:05Z",
                "message": {"role": "assistant", "content": [{"type": "text", "text": "SUPERSEDED STALE REPLY"}]},
            },
            {
                "type": "message",
                "id": "e2_new",
                "parentId": "e1",
                "supersedesEntryId": "e2_old",
                "timestamp": "2026-11-01T14:01:07Z",
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "thinking", "thinking": "Check queue depth via exec tool."},
                        {"type": "text", "text": "Checking queue depth now."},
                        {"type": "toolCall", "id": "tc_1", "name": "exec", "arguments": {"cmd": "queue-stat"}},
                    ],
                    "usage": {"input": 2000, "output": 80, "cacheRead": 9000, "cost": {"total": 0.01}},
                },
            },
            {
                "type": "message",
                "id": "e3",
                "parentId": "e2_new",
                "timestamp": "2026-11-01T14:01:09Z",
                "message": {
                    "role": "toolResult",
                    "toolCallId": "tc_1",
                    "toolName": "exec",
                    "content": [{"type": "text", "text": "depth=3"}],
                    "details": {"uiBadge": "SECRET_RUNTIME_DETAILS_MUST_NOT_LEAK", "exitCode": 0},
                },
            },
            # Extension-only state (does not enter model context) — must be skipped
            {"type": "custom", "id": "e4", "parentId": "e3", "timestamp": "2026-11-01T14:01:10Z", "data": {"cursor": 9}},
            # Extension-injected context message — must map to [System event: custom_message]
            {
                "type": "custom_message",
                "id": "e5",
                "parentId": "e4",
                "timestamp": "2026-11-01T14:02:00Z",
                "display": False,
                "content": "Heartbeat ok.",
            },
            # Persisted compaction event — must map to [CONTEXT COMPACTION - REFERENCE ONLY]
            {
                "type": "compaction",
                "id": "e6",
                "parentId": "e5",
                "timestamp": "2026-11-05T14:00:00Z",
                "firstKeptEntryId": "e5",
                "tokensBefore": 180000,
                "summary": "Gateway queue remained stable at depth 3.",
            },
        ],
    )

    out = tmp_path / "oc_norm.jsonl"
    res = run_cli(ADAPTERS, str(src), "-o", str(out))
    assert res.returncode == 0, res.stderr

    sess = json.loads(out.read_text(encoding="utf-8"))
    assert sess["source_platform"] == "openclaw"
    assert sess["session_id"] == "oc_sess_42"
    assert sess["input_tokens"] == 2000
    assert sess["cache_read_tokens"] == 9000

    serialized = json.dumps(sess)
    assert "SUPERSEDED STALE REPLY" not in serialized
    assert "SECRET_RUNTIME_DETAILS_MUST_NOT_LEAK" not in serialized

    msgs = sess["messages"]
    assert [m["role"] for m in msgs] == ["user", "assistant", "tool", "user", "user"]
    assert msgs[1]["reasoning"] == "Check queue depth via exec tool."
    assert msgs[1]["tool_calls"][0]["function"]["name"] == "exec"
    assert msgs[2]["tool_name"] == "exec"
    assert msgs[2]["content"] == "depth=3"
    assert msgs[3]["content"].startswith("[System event: custom_message]")
    assert msgs[4]["content"].startswith("[CONTEXT COMPACTION - REFERENCE ONLY]")


def test_openclaw_archived_reset_filename_and_after_last_reset_flag(tmp_path: Path) -> None:
    # OpenClaw archives reset transcripts with .jsonl.reset.<ts>Z suffix
    src = write_jsonl(
        tmp_path / "sess99.jsonl.reset.2026-11-16T15-00-00Z",
        [
            {"type": "session", "id": "sess99", "timestamp": "2026-11-10T14:00:00Z"},
            {"type": "message", "id": "m1", "parentId": "sess99", "timestamp": "2026-11-10T14:01:00Z", "message": {"role": "user", "content": "PRE_RESET_DROPPED"}},
            {"type": "compaction", "id": "m2", "parentId": "m1", "timestamp": "2026-11-12T14:00:00Z", "summary": "OLD_COMPACTION"},
            {"type": "message", "id": "m3", "parentId": "m2", "timestamp": "2026-11-15T14:00:00Z", "message": {"role": "user", "content": "RETAINED_TAIL_MSG"}},
            {"type": "reset", "id": "m4", "parentId": "m3", "timestamp": "2026-11-16T15:00:00Z", "firstKeptEntryId": "m3"},
            {"type": "message", "id": "m5", "parentId": "m4", "timestamp": "2026-11-16T15:01:00Z", "message": {"role": "user", "content": "POST_RESET_MSG"}},
        ],
    )

    # Full history (default) keeps pre-reset and sets end_reason=session_reset
    full_out = tmp_path / "full.jsonl"
    assert run_cli(ADAPTERS, str(src), "-o", str(full_out)).returncode == 0
    full_sess = json.loads(full_out.read_text(encoding="utf-8"))
    assert full_sess["source_platform"] == "openclaw"
    assert full_sess["end_reason"] == "session_reset"
    assert len(full_sess["messages"]) == 4

    # --after-last-reset slices from firstKeptEntryId (m3) onward, dropping m1 and pre-reset compaction m2
    sliced_out = tmp_path / "sliced.jsonl"
    assert run_cli(ADAPTERS, str(src), "--after-last-reset", "-o", str(sliced_out)).returncode == 0
    sliced_sess = json.loads(sliced_out.read_text(encoding="utf-8"))
    contents = [m["content"] for m in sliced_sess["messages"]]
    assert contents == ["RETAINED_TAIL_MSG", "POST_RESET_MSG"]


def test_openclaw_end_to_end_drift_detector_and_sanitizer_round_trip(tmp_path: Path) -> None:
    """Verify OpenClaw -> adapters.py -> drift_detector.py AND sanitize_export.py byte-identical invariance."""
    stutter = "**the simplest = the most-important (the **the **the **the **the **the **the the match!!!)!)"
    entries: list[dict[str, Any]] = [
        {"type": "session", "id": "oc_e2e", "timestamp": "2026-11-01T15:00:00Z"},
        {"type": "message", "id": "d1u", "parentId": "oc_e2e", "timestamp": "2026-11-01T15:01:00Z", "message": {"role": "user", "content": "Day 1 status."}},
        {"type": "message", "id": "d1a", "parentId": "d1u", "timestamp": "2026-11-01T15:01:10Z", "message": {"role": "assistant", "content": [{"type": "text", "text": "Nominal."}]}},
        {"type": "message", "id": "d2u", "parentId": "d1a", "timestamp": "2026-11-02T15:01:00Z", "message": {"role": "user", "content": "Day 2 status."}},
        {"type": "message", "id": "d2a", "parentId": "d2u", "timestamp": "2026-11-02T15:01:10Z", "message": {"role": "assistant", "content": [{"type": "text", "text": "Nominal."}]}},
        {"type": "message", "id": "d3u", "parentId": "d2a", "timestamp": "2026-11-03T15:01:00Z", "message": {"role": "user", "content": "Day 3 status."}},
        {"type": "message", "id": "d3a", "parentId": "d3u", "timestamp": "2026-11-03T15:01:10Z", "message": {"role": "assistant", "content": [{"type": "text", "text": "Nominal."}]}},
        {"type": "custom_message", "id": "d4cm", "parentId": "d3a", "timestamp": "2026-11-04T15:00:00Z", "content": "Cron ping ok."},
        {"type": "compaction", "id": "d4cmp", "parentId": "d4cm", "timestamp": "2026-11-04T15:00:30Z", "summary": "First compaction."},
        {"type": "message", "id": "d4u", "parentId": "d4cmp", "timestamp": "2026-11-04T15:01:00Z", "message": {"role": "user", "content": "Investigate loop now."}},
    ]
    parent = "d4u"
    abab = [("exec", {"cmd": "pytest"}), ("read", {"path": "a.py"}), ("exec", {"cmd": "pytest"}), ("read", {"path": "a.py"})]
    for i, (name, args_d) in enumerate(abab):
        aid = f"d4a_{i}"
        tid = f"d4t_{i}"
        entries.append(
            {
                "type": "message",
                "id": aid,
                "parentId": parent,
                "timestamp": f"2026-11-04T15:02:{10 + i * 5:02d}Z",
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "thinking", "thinking": stutter if i == 3 else "Checking cleanly."},
                        {"type": "toolCall", "id": f"c_{i}", "name": name, "arguments": args_d},
                    ],
                },
            }
        )
        entries.append(
            {
                "type": "message",
                "id": tid,
                "parentId": aid,
                "timestamp": f"2026-11-04T15:02:{12 + i * 5:02d}Z",
                "message": {"role": "toolResult", "toolCallId": f"c_{i}", "toolName": name, "content": "fail"},
            }
        )
        parent = tid

    src = write_jsonl(tmp_path / "oc_e2e.jsonl", entries)
    norm = tmp_path / "oc_e2e_norm.jsonl"
    san = tmp_path / "oc_e2e_san.jsonl"
    assert run_cli(ADAPTERS, str(src), "-o", str(norm)).returncode == 0

    live_res = run_cli(DETECTOR, str(norm), "--mode", "live")
    assert live_res.returncode == 0, live_res.stderr
    live = json.loads(live_res.stdout)
    assert live["compaction_status"]["total_events"] == 1
    assert live["latest_day_metrics"]["abab_windows"] == 1
    assert live["latest_day_metrics"]["max_stutter"] >= 1.5
    assert live["latest_day_metrics"]["typed_user"] == 1  # custom_message classified as injected, not typed
    assert live["band"] in ("YELLOW", "RED")

    san_res = run_cli(SANITIZER, str(norm), "-o", str(san), "--keep-dates")
    assert san_res.returncode == 0, san_res.stderr
    assert "leak_audit=PASS" in san_res.stdout

    live_san = json.loads(run_cli(DETECTOR, str(san), "--mode", "live").stdout)
    for field in LIVE_CONTRACT_FIELDS:
        assert live_san[field] == live[field], f"OpenClaw sanitizer drift on '{field}'"


# --- 3. Claude Code JSONL Tests ---

def test_claude_code_splits_tool_results_merges_stream_chunks_and_coalesces_compactions(
    tmp_path: Path,
) -> None:
    src = write_jsonl(
        tmp_path / "claude_session.jsonl",
        [
            {"type": "file-history-snapshot", "sessionId": "cc_sess_01", "timestamp": "2026-11-01T10:00:00Z"},
            {
                "type": "user",
                "sessionId": "cc_sess_01",
                "timestamp": "2026-11-01T10:01:00Z",
                "message": {"role": "user", "content": "Inspect the ringbuffer config."},
            },
            {
                "type": "assistant",
                "sessionId": "cc_sess_01",
                "isSidechain": True,
                "timestamp": "2026-11-01T10:01:05Z",
                "message": {"id": "msg_side", "role": "assistant", "content": [{"type": "text", "text": "Sidechain noise"}]},
            },
            {
                "type": "assistant",
                "sessionId": "cc_sess_01",
                "timestamp": "2026-11-01T10:01:10Z",
                "message": {
                    "id": "msg_01",
                    "role": "assistant",
                    "content": [{"type": "thinking", "thinking": "Checking config file first."}],
                    "usage": {"input_tokens": 1200, "output_tokens": 50, "cache_read_input_tokens": 5000},
                },
            },
            {
                "type": "assistant",
                "sessionId": "cc_sess_01",
                "timestamp": "2026-11-01T10:01:11Z",
                "message": {
                    "id": "msg_01",
                    "role": "assistant",
                    "content": [
                        {"type": "text", "text": "Reading config.toml now."},
                        {"type": "tool_use", "id": "tu_1", "name": "Read", "input": {"file_path": "config.toml"}},
                    ],
                },
            },
            {
                "type": "user",
                "sessionId": "cc_sess_01",
                "timestamp": "2026-11-01T10:01:12Z",
                "message": {
                    "role": "user",
                    "content": [
                        {"type": "tool_result", "tool_use_id": "tu_1", "content": "buffer_size = 4096"},
                    ],
                },
            },
            {
                "type": "system",
                "subtype": "compact_boundary",
                "sessionId": "cc_sess_01",
                "timestamp": "2026-11-05T15:00:00Z",
                "content": "Conversation compacted.",
            },
            {
                "type": "user",
                "isCompactSummary": True,
                "sessionId": "cc_sess_01",
                "timestamp": "2026-11-05T15:00:02Z",
                "message": {"role": "user", "content": "Summary of prior telemetry work."},
            },
            {
                "type": "user",
                "sessionId": "cc_sess_01",
                "timestamp": "2026-11-05T15:05:00Z",
                "message": {"role": "user", "content": [{"type": "image", "source": {"type": "base64"}}]},
            },
        ],
    )

    out = tmp_path / "normalized_cc.jsonl"
    res = run_cli(ADAPTERS, str(src), "-o", str(out))
    assert res.returncode == 0, res.stderr

    sess = json.loads(out.read_text(encoding="utf-8"))
    assert sess["session_id"] == "cc_sess_01"
    assert sess["source_platform"] == "claude_code"
    assert sess["input_tokens"] == 1200
    assert sess["cache_read_tokens"] == 5000

    msgs = sess["messages"]
    assert [m["role"] for m in msgs] == ["user", "assistant", "tool", "user", "user"]
    assert msgs[1]["reasoning"] == "Checking config file first."
    assert msgs[1]["content"] == "Reading config.toml now."
    assert msgs[1]["tool_calls"][0]["function"]["name"] == "Read"
    assert msgs[2]["tool_name"] == "Read"
    assert msgs[2]["content"] == "buffer_size = 4096"
    assert msgs[3]["content"].startswith("[CONTEXT COMPACTION - REFERENCE ONLY]")
    assert "Summary of prior telemetry work." in msgs[3]["content"]
    assert msgs[4]["content"].startswith("[The user sent")


def test_claude_code_include_sidechains_flag(tmp_path: Path) -> None:
    src = write_jsonl(
        tmp_path / "cc_side.jsonl",
        [
            {
                "type": "user",
                "sessionId": "cc_side",
                "timestamp": "2026-11-01T10:00:00Z",
                "message": {"role": "user", "content": "Hello"},
            },
            {
                "type": "assistant",
                "sessionId": "cc_side",
                "isSidechain": True,
                "timestamp": "2026-11-01T10:00:05Z",
                "message": {"id": "m_side", "role": "assistant", "content": "Subagent output"},
            },
        ],
    )
    out = tmp_path / "cc_side_out.jsonl"
    res = run_cli(ADAPTERS, str(src), "--include-sidechains", "-o", str(out))
    assert res.returncode == 0, res.stderr
    sess = json.loads(out.read_text(encoding="utf-8"))
    assert len(sess["messages"]) == 2
    assert sess["messages"][1]["content"] == "Subagent output"


def test_claude_code_end_to_end_drift_detector_abab_and_stutter(tmp_path: Path) -> None:
    stutter_trace = "**the simplest = the most-important (the **the **the **the **the **the **the the match!!!)!)"
    records: list[dict[str, Any]] = [
        {"type": "user", "sessionId": "cc_e2e", "timestamp": "2026-11-01T12:00:00Z", "message": {"role": "user", "content": "Day 1 check."}},
        {"type": "assistant", "sessionId": "cc_e2e", "timestamp": "2026-11-01T12:00:10Z", "message": {"id": "d1", "role": "assistant", "content": "All nominal."}},
        {"type": "user", "sessionId": "cc_e2e", "timestamp": "2026-11-02T12:00:00Z", "message": {"role": "user", "content": "Day 2 check."}},
        {"type": "assistant", "sessionId": "cc_e2e", "timestamp": "2026-11-02T12:00:10Z", "message": {"id": "d2", "role": "assistant", "content": "All nominal."}},
        {"type": "user", "sessionId": "cc_e2e", "timestamp": "2026-11-03T12:00:00Z", "message": {"role": "user", "content": "Day 3 check."}},
        {"type": "assistant", "sessionId": "cc_e2e", "timestamp": "2026-11-03T12:00:10Z", "message": {"id": "d3", "role": "assistant", "content": "All nominal."}},
        {"type": "user", "sessionId": "cc_e2e", "timestamp": "2026-11-04T12:00:00Z", "message": {"role": "user", "content": "Run diagnostics now."}},
    ]
    abab = [("Bash", {"cmd": "pytest"}), ("Grep", {"pattern": "err"}), ("Bash", {"cmd": "pytest"}), ("Grep", {"pattern": "err"})]
    for i, (name, inp) in enumerate(abab):
        records.append(
            {
                "type": "assistant",
                "sessionId": "cc_e2e",
                "timestamp": f"2026-11-04T12:01:{10 + i * 5:02d}Z",
                "message": {
                    "id": f"m_abab_{i}",
                    "role": "assistant",
                    "content": [
                        {"type": "thinking", "thinking": stutter_trace if i == 3 else "Checking status cleanly."},
                        {"type": "tool_use", "id": f"c_{i}", "name": name, "input": inp},
                    ],
                },
            }
        )
        records.append(
            {
                "type": "user",
                "sessionId": "cc_e2e",
                "timestamp": f"2026-11-04T12:01:{12 + i * 5:02d}Z",
                "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"c_{i}", "content": "fail"}]},
            }
        )

    src = write_jsonl(tmp_path / "cc_e2e.jsonl", records)
    norm = tmp_path / "cc_e2e_norm.jsonl"
    assert run_cli(ADAPTERS, str(src), "-o", str(norm)).returncode == 0

    live_res = run_cli(DETECTOR, str(norm), "--mode", "live")
    assert live_res.returncode == 0, live_res.stderr
    live = json.loads(live_res.stdout)
    assert live["latest_day_metrics"]["abab_windows"] == 1
    assert live["latest_day_metrics"]["max_stutter"] >= 1.5
    assert live["band"] in ("YELLOW", "RED")


# --- 4. ChatGPT conversations.json Tests ---

def _make_chatgpt_conv(conv_id: str, title: str) -> dict[str, Any]:
    return {
        "id": conv_id,
        "title": title,
        "create_time": 1762000000.0,
        "current_node": "n_asst_final",
        "mapping": {
            "n_root": {"id": "n_root", "message": None, "parent": None, "children": ["n_sys"]},
            "n_sys": {
                "id": "n_sys",
                "parent": "n_root",
                "children": ["n_user"],
                "message": {
                    "author": {"role": "system"},
                    "create_time": 1762000001.0,
                    "content": {"content_type": "user_editable_context", "parts": ["Custom instructions"]},
                    "metadata": {"is_visually_hidden_from_conversation": True},
                },
            },
            "n_user": {
                "id": "n_user",
                "parent": "n_sys",
                "children": ["n_abandoned", "n_thoughts"],
                "message": {
                    "author": {"role": "user"},
                    "create_time": 1762000010.0,
                    "content": {"content_type": "text", "parts": ["Check the quarterly checksum log."]},
                },
            },
            "n_abandoned": {
                "id": "n_abandoned",
                "parent": "n_user",
                "children": [],
                "message": {
                    "author": {"role": "assistant"},
                    "create_time": 1762000015.0,
                    "content": {"content_type": "text", "parts": ["ABANDONED REGENERATION TEXT"]},
                },
            },
            "n_thoughts": {
                "id": "n_thoughts",
                "parent": "n_user",
                "children": ["n_tool_call"],
                "message": {
                    "author": {"role": "assistant"},
                    "create_time": 1762000020.0,
                    "content": {
                        "content_type": "thoughts",
                        "thoughts": [{"summary": "Inspect log", "content": "Run python over checksum log."}],
                    },
                },
            },
            "n_tool_call": {
                "id": "n_tool_call",
                "parent": "n_thoughts",
                "children": ["n_tool_out"],
                "message": {
                    "author": {"role": "assistant"},
                    "recipient": "python",
                    "create_time": 1762000025.0,
                    "content": {"content_type": "code", "text": "print(sum([1, 2, 3]))"},
                },
            },
            "n_tool_out": {
                "id": "n_tool_out",
                "parent": "n_tool_call",
                "children": ["n_asst_final"],
                "message": {
                    "author": {"role": "tool", "name": "python"},
                    "create_time": 1762000027.0,
                    "content": {"content_type": "execution_output", "text": "6"},
                },
            },
            "n_asst_final": {
                "id": "n_asst_final",
                "parent": "n_tool_out",
                "children": [],
                "message": {
                    "author": {"role": "assistant"},
                    "recipient": "all",
                    "create_time": 1762000035.0,
                    "content": {"content_type": "text", "parts": ["The checksum sum is 6."]},
                },
            },
        },
    }


def test_chatgpt_active_branch_thoughts_and_tool_calls(tmp_path: Path) -> None:
    src = tmp_path / "conversations.json"
    src.write_text(json.dumps([_make_chatgpt_conv("cgpt_01", "Checksum Audit")]), encoding="utf-8")

    out = tmp_path / "cgpt_norm.jsonl"
    res = run_cli(ADAPTERS, str(src), "-o", str(out))
    assert res.returncode == 0, res.stderr

    sess = json.loads(out.read_text(encoding="utf-8"))
    assert sess["session_id"] == "cgpt_01"
    assert sess["source_platform"] == "chatgpt"
    assert sess["title"] == "Checksum Audit"

    serialized = json.dumps(sess)
    assert "ABANDONED REGENERATION TEXT" not in serialized
    assert "Custom instructions" not in serialized

    msgs = sess["messages"]
    assert [m["role"] for m in msgs] == ["user", "assistant", "tool", "assistant"]
    assert msgs[1]["reasoning"] == "Run python over checksum log."
    assert msgs[1]["tool_calls"][0]["function"]["name"] == "python"
    assert msgs[2]["tool_name"] == "python"
    assert msgs[2]["content"] == "6"
    assert msgs[3]["content"] == "The checksum sum is 6."

    det_res = run_cli(DETECTOR, str(out), "--mode", "live")
    assert det_res.returncode == 0, det_res.stderr
    assert json.loads(det_res.stdout)["session_id"] == "cgpt_01"


def test_chatgpt_multi_conversation_list_select_and_batch_export(tmp_path: Path) -> None:
    src = tmp_path / "conversations.json"
    src.write_text(
        json.dumps([_make_chatgpt_conv("cgpt_a", "Alpha"), _make_chatgpt_conv("cgpt_b", "Beta")]),
        encoding="utf-8",
    )

    list_res = run_cli(ADAPTERS, str(src), "--list")
    assert list_res.returncode == 0, list_res.stderr
    catalog = json.loads(list_res.stdout)
    assert [c["id"] for c in catalog] == ["cgpt_a", "cgpt_b"]

    assert run_cli(ADAPTERS, str(src), "-o", str(tmp_path / "fail.jsonl")).returncode == 2

    single_out = tmp_path / "beta.jsonl"
    sel_res = run_cli(ADAPTERS, str(src), "--conversation-id", "cgpt_b", "-o", str(single_out))
    assert sel_res.returncode == 0, sel_res.stderr
    assert json.loads(single_out.read_text(encoding="utf-8"))["session_id"] == "cgpt_b"

    batch_dir = tmp_path / "batch_out"
    batch_res = run_cli(ADAPTERS, str(src), "--out-dir", str(batch_dir))
    assert batch_res.returncode == 0, batch_res.stderr
    manifest = json.loads((batch_dir / "manifest.json").read_text(encoding="utf-8"))
    assert len(manifest) == 2
    assert (batch_dir / "cgpt_a.jsonl").exists()
    assert (batch_dir / "cgpt_b.jsonl").exists()


# --- 5. Cursor JSON & Markdown Tests ---

def test_cursor_composer_json_bubbles_thinking_and_tool_former_data(tmp_path: Path) -> None:
    composer = {
        "composerId": "cur_comp_77",
        "bubbles": [
            {"type": 1, "createdAt": 1762000000000, "text": "Fix the retry loop in worker.py"},
            {
                "type": 2,
                "createdAt": 1762000010000,
                "text": "Opening worker.py to inspect the retry loop.",
                "thinking": {"text": "Check backoff bounds before modifying."},
                "toolFormerData": {
                    "toolCallId": "tc_99",
                    "name": "read_file",
                    "rawArgs": '{"target_file": "worker.py"}',
                    "result": "def retry(): pass",
                },
            },
        ],
    }
    src = tmp_path / "composer.json"
    src.write_text(json.dumps(composer), encoding="utf-8")

    out = tmp_path / "cursor_norm.jsonl"
    res = run_cli(ADAPTERS, str(src), "-o", str(out))
    assert res.returncode == 0, res.stderr

    sess = json.loads(out.read_text(encoding="utf-8"))
    assert sess["session_id"] == "cur_comp_77"
    assert sess["source_platform"] == "cursor_json"
    assert "timestamps_synthetic" not in sess

    msgs = sess["messages"]
    assert [m["role"] for m in msgs] == ["user", "assistant", "tool"]
    assert msgs[1]["reasoning"] == "Check backoff bounds before modifying."
    assert msgs[1]["tool_calls"][0]["function"]["name"] == "read_file"
    assert msgs[2]["tool_name"] == "read_file"
    assert msgs[2]["content"] == "def retry(): pass"


def test_cursor_markdown_with_timestamps_thoughts_and_tool_blocks(tmp_path: Path) -> None:
    md_text = """# Cursor Export

_**User (2026-11-10 09:00:00)**_

Audit the compaction parser.

---

_**Agent (2026-11-10 09:00:25)**_

<details>
<summary>Thought for 3s</summary>
I should inspect drift_detector.py first.
</details>

<details>
<summary>Tool use: **read_file**</summary>
path: drift_detector.py
</details>

Checked the compaction regex; all five markers parse cleanly.
"""
    src = tmp_path / "cursor_chat.md"
    src.write_text(md_text, encoding="utf-8")

    out = tmp_path / "cursor_md_norm.jsonl"
    res = run_cli(ADAPTERS, str(src), "-o", str(out))
    assert res.returncode == 0, res.stderr

    sess = json.loads(out.read_text(encoding="utf-8"))
    assert sess["source_platform"] == "cursor_md"
    assert "timestamps_synthetic" not in sess
    assert len(sess["messages"]) == 2
    assert sess["messages"][0]["timestamp"] == "2026-11-10T09:00:00Z"
    assert sess["messages"][1]["reasoning"] == "I should inspect drift_detector.py first."
    assert sess["messages"][1]["tool_calls"][0]["function"]["name"] == "read_file"
    assert sess["messages"][1]["content"] == "Checked the compaction regex; all five markers parse cleanly."


def test_cursor_markdown_without_timestamps_sets_synthetic_flag(tmp_path: Path) -> None:
    md_text = """**User**

Summarize the failing test.

---

**Cursor**

<think>Checking stack trace.</think>
The assertion failed on line 42.
"""
    src = tmp_path / "plain_cursor.md"
    src.write_text(md_text, encoding="utf-8")

    out = tmp_path / "plain_norm.jsonl"
    res = run_cli(
        ADAPTERS,
        str(src),
        "-o",
        str(out),
        "--fallback-start",
        "2026-02-01T10:00:00Z",
        "--step-seconds",
        "30",
    )
    assert res.returncode == 0, res.stderr

    sess = json.loads(out.read_text(encoding="utf-8"))
    assert sess["timestamps_synthetic"] is True
    assert sess["messages"][0]["timestamp"] == "2026-02-01T10:00:00Z"
    assert sess["messages"][1]["timestamp"] == "2026-02-01T10:00:30Z"
    assert sess["messages"][1]["reasoning"] == "Checking stack trace."
    assert sess["messages"][1]["content"] == "The assertion failed on line 42."


# --- 6. Auto-Detection & Full Sanitizer + Detector Round-Trip ---

def test_auto_detect_distinguishes_all_six_formats(tmp_path: Path) -> None:
    hm = tmp_path / "h.jsonl"
    hm.write_text(
        json.dumps({"session_id": "20261101_000000_abcd1234", "messages": [{"role": "user", "content": "hi"}]}) + "\n",
        encoding="utf-8",
    )
    oc = write_jsonl(
        tmp_path / "o.jsonl",
        [
            {"type": "session", "id": "oc_1", "timestamp": "2026-11-01T00:00:00Z"},
            {"type": "message", "id": "m1", "parentId": "oc_1", "timestamp": "2026-11-01T00:00:01Z", "message": {"role": "user", "content": "hi"}},
        ],
    )
    cc = write_jsonl(
        tmp_path / "a.jsonl",
        [{"type": "user", "sessionId": "s1", "timestamp": "2026-11-01T00:00:00Z", "message": {"role": "user", "content": "hi"}}],
    )
    cg = tmp_path / "b.json"
    cg.write_text(json.dumps(_make_chatgpt_conv("s2", "T")), encoding="utf-8")
    cj = tmp_path / "c.json"
    cj.write_text(json.dumps({"composerId": "s3", "bubbles": [{"type": 1, "text": "hi"}]}), encoding="utf-8")
    cm = tmp_path / "d.md"
    cm.write_text("**User**\n\nhi\n\n**Cursor**\n\nhello\n", encoding="utf-8")

    expected = [
        (hm, "hermes"),
        (oc, "openclaw"),
        (cc, "claude_code"),
        (cg, "chatgpt"),
        (cj, "cursor_json"),
        (cm, "cursor_md"),
    ]
    for src_path, platform in expected:
        out_path = tmp_path / f"{platform}.jsonl"
        res = run_cli(ADAPTERS, str(src_path), "-o", str(out_path))
        assert res.returncode == 0, f"Auto-detect failed on {platform}: {res.stderr}"
        assert json.loads(out_path.read_text(encoding="utf-8"))["source_platform"] == platform


def test_adapter_to_sanitizer_to_detector_round_trip_invariance(tmp_path: Path) -> None:
    src = tmp_path / "conv.json"
    src.write_text(json.dumps([_make_chatgpt_conv("cgpt_rt", "RoundTrip")]), encoding="utf-8")

    norm = tmp_path / "norm.jsonl"
    san = tmp_path / "san.jsonl"
    assert run_cli(ADAPTERS, str(src), "-o", str(norm)).returncode == 0
    san_res = run_cli(SANITIZER, str(norm), "-o", str(san), "--keep-dates")
    assert san_res.returncode == 0, san_res.stderr
    assert "leak_audit=PASS" in san_res.stdout

    live_a = json.loads(run_cli(DETECTOR, str(norm), "--mode", "live").stdout)
    live_b = json.loads(run_cli(DETECTOR, str(san), "--mode", "live").stdout)

    for key in LIVE_CONTRACT_FIELDS:
        assert live_a[key] == live_b[key], f"Mismatch on '{key}'"


def test_cursor_generic_messages_json_fallback(tmp_path: Path) -> None:
    generic = {
        "id": "cur_generic_01",
        "messages": [
            {"role": "human", "timestamp": "2026-11-12T10:00:00Z", "content": "Check tests."},
            {"role": "ai", "timestamp": "2026-11-12T10:00:10Z", "content": "All 17 adapter tests pass."},
        ],
    }
    src = tmp_path / "generic.json"
    src.write_text(json.dumps(generic), encoding="utf-8")

    out = tmp_path / "generic_norm.jsonl"
    res = run_cli(ADAPTERS, str(src), "-o", str(out))
    assert res.returncode == 0, res.stderr

    sess = json.loads(out.read_text(encoding="utf-8"))
    assert sess["session_id"] == "cur_generic_01"
    assert [m["role"] for m in sess["messages"]] == ["user", "assistant"]