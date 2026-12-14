#!/usr/bin/env python3
"""
test_drift_watcher.py — Regression suite for drift_watcher.py (8 tests).

Verifies:
  1. Initial EVALUATED + BUILT pass followed by instant UNCHANGED short-circuit
  2. Incremental BUILT vs SKIPPED detection via disk state + durable kernel edit trigger
  3. --sessions-dir selects newest active .jsonl and ignores hidden/output files
  4. Safe snapshot trims a half-written trailing JSONL line without touching the source file
  5. Causal GREEN -> YELLOW -> RED alert transitions, repeat suppression, and RED cooldown reminders
  6. Non-blocking lockfile prevents overlapping cron ticks (LOCKED_SKIPPED)
  7. Missing-file errors emit structured JSON on stderr and exit 3
  8. Full synthetic RED run preserves source SHA-256, strips stutter, collapses loops, and stays advisory-only

Location-independent: discovers sibling scripts next to this file (or via DRIFT_TOOLS_DIR).

Run:
  pytest -v test_drift_watcher.py
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None  # type: ignore[assignment]

TOOLS_DIR = Path(os.environ.get("DRIFT_TOOLS_DIR", Path(__file__).resolve().parent.parent))
WATCHER = TOOLS_DIR / "drift_watcher.py"
DETECTOR = TOOLS_DIR / "drift_detector.py"
BUILDER = TOOLS_DIR / "handoff_builder.py"
GENERATOR = TOOLS_DIR / "generate_synthetic_corpus.py"

EST = timezone(timedelta(hours=-5))


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def run_cli(script: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["DRIFT_TOOLS_DIR"] = str(TOOLS_DIR)
    return subprocess.run(
        [sys.executable, str(script), *args],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def write_session(path: Path, session_id: str, messages: list[dict[str, Any]]) -> Path:
    path.write_text(
        json.dumps({"session_id": session_id, "messages": messages}, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return path


def make_pairs(n_pairs: int, start_iso_prefix: str = "2026-12-12T10") -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for i in range(n_pairs):
        out.append({"role": "user", "timestamp": f"{start_iso_prefix}:{i:02d}:00Z", "content": f"User update {i}"})
        out.append({"role": "assistant", "timestamp": f"{start_iso_prefix}:{i:02d}:10Z", "content": f"Assistant reply {i}"})
    return out


# --- 1. Initial Build & Unchanged Short-Circuit ---

def test_watcher_initial_build_and_unchanged_short_circuit(tmp_path: Path) -> None:
    session = write_session(tmp_path / "active.jsonl", "sess_watch_01", make_pairs(3))
    out_dir = tmp_path / "watch_out"
    before_sha = sha256_file(session)

    # Tick 1: evaluates GREEN, builds HANDOFF.md, no escalation alert
    r1 = run_cli(
        WATCHER, "--session-file", str(session), "--out-dir", str(out_dir), "--exit-code"
    )
    assert r1.returncode == 0, r1.stderr
    assert r1.stderr == ""
    p1 = json.loads(r1.stdout)
    assert p1["status"] == "EVALUATED"
    assert p1["band"] == "GREEN"
    assert p1["alert_triggered"] is False
    assert p1["advisory_only"] is True
    assert p1["auto_reset_disabled"] is True
    assert p1["handoff"]["status"] == "BUILT"
    assert (out_dir / "drift-live.json").is_file()
    assert (out_dir / "HANDOFF.md").is_file()
    assert (out_dir / "advisory-status.json").is_file()
    assert not list(out_dir.glob(".snapshot.*.jsonl"))
    assert not list(out_dir.glob("*.tmp"))

    handoff_sha_after_r1 = sha256_file(out_dir / "HANDOFF.md")

    # Tick 2: identical source file -> instant UNCHANGED short-circuit
    r2 = run_cli(
        WATCHER, "--session-file", str(session), "--out-dir", str(out_dir), "--exit-code"
    )
    assert r2.returncode == 0, r2.stderr
    p2 = json.loads(r2.stdout)
    assert p2["status"] == "UNCHANGED"
    assert p2["band"] == "GREEN"
    assert p2["alert_triggered"] is False
    assert sha256_file(out_dir / "HANDOFF.md") == handoff_sha_after_r1
    assert sha256_file(session) == before_sha


# --- 2. Incremental BUILT vs SKIPPED & Durable Kernel Trigger ---

def test_watcher_incremental_built_vs_skipped_and_durable_kernel_trigger(tmp_path: Path) -> None:
    kernel = tmp_path / "kernel.md"
    kernel.write_text("# Core\n- Rule v1\n", encoding="utf-8")
    session = tmp_path / "active.jsonl"
    out_dir = tmp_path / "watch_inc"

    # Tick 1: 6 signal turns -> initial BUILT
    write_session(session, "sess_inc_w", make_pairs(3))
    r1 = run_cli(
        WATCHER, "--session-file", str(session), "--out-dir", str(out_dir),
        "--kernel", str(kernel), "--every-n-turns", "6",
    )
    assert r1.returncode == 0, r1.stderr
    assert json.loads(r1.stdout)["handoff"]["status"] == "BUILT"
    md_sha_1 = sha256_file(out_dir / "HANDOFF.md")

    # Tick 2: +2 turns (file changed so watcher evaluates, but delta=2 < 6 -> SKIPPED)
    write_session(session, "sess_inc_w", make_pairs(4))
    r2 = run_cli(
        WATCHER, "--session-file", str(session), "--out-dir", str(out_dir),
        "--kernel", str(kernel), "--every-n-turns", "6",
    )
    assert r2.returncode == 0, r2.stderr
    p2 = json.loads(r2.stdout)
    assert p2["status"] == "EVALUATED"
    assert p2["handoff"]["status"] == "SKIPPED"
    assert sha256_file(out_dir / "HANDOFF.md") == md_sha_1

    # Tick 3: edit durable kernel file (session unchanged) -> watcher evaluates & rebuilds immediately
    kernel.write_text("# Core\n- Rule v1\n- Rule v2 durable update\n", encoding="utf-8")
    r3 = run_cli(
        WATCHER, "--session-file", str(session), "--out-dir", str(out_dir),
        "--kernel", str(kernel), "--every-n-turns", "6",
    )
    assert r3.returncode == 0, r3.stderr
    p3 = json.loads(r3.stdout)
    assert p3["status"] == "EVALUATED"
    assert p3["handoff"]["status"] == "BUILT"
    assert "Rule v2 durable update" in (out_dir / "HANDOFF.md").read_text(encoding="utf-8")

    # Tick 4: +6 turns -> turn cadence reached -> BUILT
    write_session(session, "sess_inc_w", make_pairs(7))
    r4 = run_cli(
        WATCHER, "--session-file", str(session), "--out-dir", str(out_dir),
        "--kernel", str(kernel), "--every-n-turns", "6",
    )
    assert r4.returncode == 0, r4.stderr
    assert json.loads(r4.stdout)["handoff"]["status"] == "BUILT"


# --- 3. --sessions-dir Newest Active File Resolution ---

def test_watcher_sessions_dir_picks_newest_active_jsonl(tmp_path: Path) -> None:
    sess_dir = tmp_path / "sessions"
    sess_dir.mkdir()

    older = write_session(sess_dir / "20261101_old.jsonl", "sess_old", make_pairs(2))
    newer = write_session(sess_dir / "20261213_new.jsonl", "sess_new", make_pairs(2))
    # Ignored files with even newer mtimes
    hidden = write_session(sess_dir / ".hidden.jsonl", "sess_hidden", make_pairs(1))
    drift_ign = write_session(sess_dir / "drift-cache.jsonl", "sess_drift", make_pairs(1))
    handoff_ign = write_session(sess_dir / "handoff-temp.jsonl", "sess_handoff", make_pairs(1))

    now_ts = datetime.now(timezone.utc).timestamp()
    os.utime(older, (now_ts - 300, now_ts - 300))
    os.utime(newer, (now_ts - 60, now_ts - 60))
    os.utime(hidden, (now_ts, now_ts))
    os.utime(drift_ign, (now_ts, now_ts))
    os.utime(handoff_ign, (now_ts, now_ts))

    out_dir = tmp_path / "watch_dir_out"
    res = run_cli(WATCHER, "--sessions-dir", str(sess_dir), "--out-dir", str(out_dir))
    assert res.returncode == 0, res.stderr
    payload = json.loads(res.stdout)
    assert payload["session_id"] == "sess_new"
    assert Path(payload["session_path"]).resolve() == newer.resolve()


# --- 4. Safe Snapshot Trims Mid-Write Partial JSONL Line ---

def test_watcher_snapshot_trims_partial_mid_write_jsonl_line(tmp_path: Path) -> None:
    partial_file = tmp_path / "live_divert.jsonl"
    valid_lines = [
        json.dumps({"role": "user", "timestamp": "2026-12-13T12:00:00Z", "content": "Start diagnostics."}),
        json.dumps({"role": "assistant", "timestamp": "2026-12-13T12:00:05Z", "content": "Diagnostics running."}),
    ]
    truncated_tail = '{"role": "user", "timestamp": "2026-12-13T12:00:10Z", "content": "half written line'
    partial_file.write_text("\n".join(valid_lines + [truncated_tail]), encoding="utf-8")
    before_sha = sha256_file(partial_file)

    out_dir = tmp_path / "watch_partial"
    res = run_cli(WATCHER, "--session-file", str(partial_file), "--out-dir", str(out_dir))
    assert res.returncode == 0, res.stderr
    payload = json.loads(res.stdout)

    assert payload["status"] == "EVALUATED"
    assert payload["trimmed_partial_lines"] == 1
    assert sha256_file(partial_file) == before_sha
    assert not list(out_dir.glob(".snapshot.*.jsonl"))


# --- 5. Causal GREEN -> YELLOW -> RED Transitions & Cooldown Reminders ---

def test_watcher_green_to_yellow_to_red_transitions_and_cooldown_reminders(tmp_path: Path) -> None:
    syn_dir = tmp_path / "syn"
    assert run_cli(GENERATOR, "--seed", "42", "--out-dir", str(syn_dir)).returncode == 0
    syn_corpus = syn_dir / "synthetic-labeled-death.jsonl"

    # Discover exact first YELLOW day from drift_detector.py report
    rep_path = tmp_path / "syn_rep.json"
    assert run_cli(DETECTOR, str(syn_corpus), "--json-out", str(rep_path)).returncode == 0
    first_yellow_day = json.loads(rep_path.read_text(encoding="utf-8"))["first_yellow"]["day"]

    all_msgs = json.loads(syn_corpus.read_text(encoding="utf-8"))["messages"]
    active = tmp_path / "growing_session.jsonl"
    out_dir = tmp_path / "watch_transitions"

    def write_prefix(est_cutoff_day: str) -> None:
        kept = []
        for m in all_msgs:
            dt = datetime.fromisoformat(m["timestamp"].replace("Z", "+00:00")).astimezone(EST)
            if dt.strftime("%Y-%m-%d") <= est_cutoff_day:
                kept.append(m)
        write_session(active, "watch_transition_seed42", kept)

    # Step A: Healthy prefix (day 15) -> GREEN, no alert, exit 0
    write_prefix("2026-01-15")
    r_green = run_cli(WATCHER, "--session-file", str(active), "--out-dir", str(out_dir), "--exit-code")
    assert r_green.returncode == 0, r_green.stderr
    p_green = json.loads(r_green.stdout)
    assert p_green["band"] == "GREEN"
    assert p_green["alert_triggered"] is False

    # Step B: Advance to first YELLOW day -> GREEN->YELLOW escalation alert, exit 1
    write_prefix(first_yellow_day)
    r_yel = run_cli(WATCHER, "--session-file", str(active), "--out-dir", str(out_dir), "--exit-code")
    assert r_yel.returncode == 1, r_yel.stderr
    p_yel = json.loads(r_yel.stdout)
    assert p_yel["band"] == "YELLOW"
    assert p_yel["alert_triggered"] is True
    assert p_yel["transition"] == "GREEN->YELLOW"
    assert p_yel["alert_reason"] == "escalated"
    assert "ADVISORY" in (p_yel["human_advisory"] or "")

    # Step C: Re-evaluate same YELLOW state (--force) -> no repeat alert spam
    r_yel2 = run_cli(WATCHER, "--session-file", str(active), "--out-dir", str(out_dir), "--force", "--exit-code")
    assert r_yel2.returncode == 1, r_yel2.stderr
    p_yel2 = json.loads(r_yel2.stdout)
    assert p_yel2["band"] == "YELLOW"
    assert p_yel2["alert_triggered"] is False

    # Step D: Advance to full terminal corpus -> YELLOW->RED escalation alert, exit 2
    write_prefix("2026-03-01")
    r_red = run_cli(WATCHER, "--session-file", str(active), "--out-dir", str(out_dir), "--exit-code")
    assert r_red.returncode == 2, r_red.stderr
    p_red = json.loads(r_red.stdout)
    assert p_red["band"] == "RED"
    assert p_red["alert_triggered"] is True
    assert p_red["transition"] == "YELLOW->RED"
    assert p_red["handoff"]["status"] == "BUILT"
    assert "PROPOSE_HANDOFF" in (p_red["human_advisory"] or "")

    # Step E: Still RED within 12h cooldown (--force) -> alert suppressed
    r_red_cool = run_cli(
        WATCHER, "--session-file", str(active), "--out-dir", str(out_dir),
        "--remind-hours", "12", "--force", "--exit-code",
    )
    assert r_red_cool.returncode == 2, r_red_cool.stderr
    assert json.loads(r_red_cool.stdout)["alert_triggered"] is False

    # Step F: Backdate last_alert_at_utc by 13h -> RED reminder fires
    state_path = out_dir / "watcher.state.json"
    st_obj = json.loads(state_path.read_text(encoding="utf-8"))
    old_ts = (datetime.now(timezone.utc) - timedelta(hours=13)).strftime("%Y-%m-%dT%H:%M:%SZ")
    st_obj["last_alert_at_utc"] = old_ts
    state_path.write_text(json.dumps(st_obj, indent=2), encoding="utf-8")

    r_red_rem = run_cli(
        WATCHER, "--session-file", str(active), "--out-dir", str(out_dir),
        "--remind-hours", "12", "--force", "--exit-code",
    )
    assert r_red_rem.returncode == 2, r_red_rem.stderr
    p_rem = json.loads(r_red_rem.stdout)
    assert p_rem["alert_triggered"] is True
    assert p_rem["transition"] == "RED->RED"
    assert (p_rem["alert_reason"] or "").startswith("red_reminder(")

    # Step G: Backdate again, but with --remind-hours 0 -> reminder disabled
    st_obj = json.loads(state_path.read_text(encoding="utf-8"))
    st_obj["last_alert_at_utc"] = old_ts
    state_path.write_text(json.dumps(st_obj, indent=2), encoding="utf-8")

    r_no_rem = run_cli(
        WATCHER, "--session-file", str(active), "--out-dir", str(out_dir),
        "--remind-hours", "0", "--force", "--exit-code",
    )
    assert r_no_rem.returncode == 2, r_no_rem.stderr
    assert json.loads(r_no_rem.stdout)["alert_triggered"] is False


# --- 6. Lockfile Prevents Overlapping Cron Ticks ---

@pytest.mark.skipif(fcntl is None, reason="fcntl flock not available on this platform")
def test_watcher_lockfile_prevents_overlapping_runs(tmp_path: Path) -> None:
    session = write_session(tmp_path / "active.jsonl", "sess_lock", make_pairs(2))
    out_dir = tmp_path / "watch_lock"
    out_dir.mkdir(parents=True, exist_ok=True)
    lock_file = out_dir / ".drift_watcher.lock"

    with open(lock_file, "a+", encoding="utf-8") as fp:
        fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            res = run_cli(WATCHER, "--session-file", str(session), "--out-dir", str(out_dir))
            assert res.returncode == 0, res.stderr
            payload = json.loads(res.stdout)
            assert payload["status"] == "LOCKED_SKIPPED"
            assert payload["advisory_only"] is True
            assert payload["auto_reset_disabled"] is True
        finally:
            fcntl.flock(fp.fileno(), fcntl.LOCK_UN)


# --- 7. Error Handling Returns Exit 3 + Structured JSON Stderr ---

def test_watcher_error_returns_exit_3_and_json_stderr(tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist.jsonl"
    out_dir = tmp_path / "watch_err"
    res = run_cli(
        WATCHER, "--session-file", str(missing), "--out-dir", str(out_dir), "--exit-code"
    )
    assert res.returncode == 3
    err = json.loads(res.stderr)
    assert err["status"] == "ERROR"
    assert err["advisory_only"] is True
    assert err["auto_reset_disabled"] is True


# --- 8. Full Synthetic RED Run Guardrails & Handoff Hygiene ---

def test_watcher_never_modifies_source_and_enforces_advisory_flags(tmp_path: Path) -> None:
    syn_dir = tmp_path / "syn"
    assert run_cli(GENERATOR, "--seed", "42", "--out-dir", str(syn_dir)).returncode == 0
    syn_corpus = syn_dir / "synthetic-labeled-death.jsonl"
    syn_constraints = syn_dir / "synthetic-constraints.json"
    before_sha = sha256_file(syn_corpus)

    out_dir = tmp_path / "watch_full_red"
    res = run_cli(
        WATCHER,
        "--session-file", str(syn_corpus),
        "--out-dir", str(out_dir),
        "--constraints", str(syn_constraints),
        "--exit-code",
    )
    assert res.returncode == 2, res.stderr
    assert sha256_file(syn_corpus) == before_sha

    stdout_obj = json.loads(res.stdout)
    disk_status = json.loads((out_dir / "advisory-status.json").read_text(encoding="utf-8"))
    assert stdout_obj == disk_status
    assert disk_status["advisory_only"] is True
    assert disk_status["auto_reset_disabled"] is True
    assert disk_status["band"] == "RED"
    assert disk_status["transition"] == "GREEN->RED"

    handoff_md = (out_dir / "HANDOFF.md").read_text(encoding="utf-8")
    assert "**the **the" not in handoff_md
    assert "REPEATED_12x_LOOP_COLLAPSED" in handoff_md
