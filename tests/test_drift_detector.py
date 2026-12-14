#!/usr/bin/env python3
"""
test_drift_detector.py — RC1 regression suite for drift_detector.py,
generate_synthetic_corpus.py, and sanitize_export.py.

Location-independent: discovers sibling scripts next to this file (or via DRIFT_TOOLS_DIR).
All artifacts are generated inside pytest's temporary directories.

Run:
  pytest -v test_drift_detector.py
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

TOOLS_DIR = Path(os.environ.get("DRIFT_TOOLS_DIR", Path(__file__).resolve().parent.parent))
DETECTOR = TOOLS_DIR / "drift_detector.py"
GENERATOR = TOOLS_DIR / "generate_synthetic_corpus.py"
SANITIZER = TOOLS_DIR / "sanitize_export.py"

EST = timezone(timedelta(hours=-5))

LIVE_CONTRACT_FIELDS = (
    "band",
    "action",
    "score",
    "reasons",
    "latest_day_metrics",
    "compaction_status",
    "milestones",
)


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def run_cli(script: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(script), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def load_module(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# --- Session Fixtures ---

@pytest.fixture(scope="session")
def rc1_artifacts(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    """Generate seed-42 synthetic corpus once and run report, live, and sanitized sweeps."""
    for script in (DETECTOR, GENERATOR, SANITIZER):
        assert script.exists(), f"Missing required script: {script}"

    work = tmp_path_factory.mktemp("rc1_regression")
    syn_dir = work / "synthetic"

    gen_res = run_cli(GENERATOR, "--seed", "42", "--out-dir", str(syn_dir))
    assert gen_res.returncode == 0, f"Generator failed:\n{gen_res.stderr}"

    corpus_path = syn_dir / "synthetic-labeled-death.jsonl"
    gt_path = syn_dir / "synthetic-ground-truth.json"
    constraints_path = syn_dir / "synthetic-constraints.json"
    report_path = work / "synthetic-report.json"
    sanitized_path = work / "synthetic-sanitized.jsonl"

    corpus_hash_before = sha256_file(corpus_path)

    rep_res = run_cli(
        DETECTOR,
        str(corpus_path),
        "--all-days",
        "--constraints",
        str(constraints_path),
        "--json-out",
        str(report_path),
    )
    assert rep_res.returncode == 0, f"Report sweep failed:\n{rep_res.stderr}"

    live_res = run_cli(DETECTOR, str(corpus_path), "--mode", "live", "--exit-code")
    corpus_hash_after = sha256_file(corpus_path)

    san_res = run_cli(
        SANITIZER,
        str(corpus_path),
        "-o",
        str(sanitized_path),
        "--keep-dates",
    )
    assert san_res.returncode == 0, f"Sanitizer failed:\n{san_res.stderr}"

    san_live_res = run_cli(DETECTOR, str(sanitized_path), "--mode", "live", "--exit-code")

    return {
        "work": work,
        "corpus_path": corpus_path,
        "gt_path": gt_path,
        "constraints_path": constraints_path,
        "sanitized_path": sanitized_path,
        "corpus_hash_before": corpus_hash_before,
        "corpus_hash_after": corpus_hash_after,
        "gt": json.loads(gt_path.read_text(encoding="utf-8")),
        "report": json.loads(report_path.read_text(encoding="utf-8")),
        "live_proc": live_res,
        "live": json.loads(live_res.stdout),
        "san_proc": san_res,
        "san_live_proc": san_live_res,
        "san_live": json.loads(san_live_res.stdout),
    }


# --- 1. Determinism & Safety Guardrails ---

def test_generator_is_deterministic_for_seed_42(
    rc1_artifacts: dict[str, Any], tmp_path: Path
) -> None:
    out_dir = tmp_path / "repeat_seed42"
    res = run_cli(GENERATOR, "--seed", "42", "--out-dir", str(out_dir))
    assert res.returncode == 0, res.stderr
    assert sha256_file(out_dir / "synthetic-labeled-death.jsonl") == rc1_artifacts["corpus_hash_before"]
    assert (out_dir / "synthetic-ground-truth.json").read_text(encoding="utf-8") == (
        rc1_artifacts["gt_path"].read_text(encoding="utf-8")
    )


def test_advisory_only_and_corpus_read_only(rc1_artifacts: dict[str, Any]) -> None:
    assert rc1_artifacts["corpus_hash_before"] == rc1_artifacts["corpus_hash_after"]
    assert rc1_artifacts["report"]["advisory_only"] is True
    assert rc1_artifacts["live"]["advisory_only"] is True


# --- 2. Ground-Truth Signal & Band Verification ---

def test_warmup_and_healthy_days_stay_green(rc1_artifacts: dict[str, Any]) -> None:
    exp = rc1_artifacts["gt"]["expected"]
    by_day = {row["day"]: row for row in rc1_artifacts["report"]["daily"]}

    for day in exp["warmup_days"]:
        row = by_day[day]
        assert row["in_warmup"] is True
        assert row["band"] == "GREEN"
        assert row["action"] == "WARMUP"

    for day in exp["healthy_must_stay_green"]:
        row = by_day[day]
        assert row["band"] == "GREEN", f"Healthy day {day} fired {row['band']}: {row['reasons']}"


def test_compaction_count_and_runway_collapse(rc1_artifacts: dict[str, Any]) -> None:
    rep = rc1_artifacts["report"]
    exp = rc1_artifacts["gt"]["expected"]
    compactions = rep["compactions"]

    assert len(compactions) == exp["compaction_count"]
    # Compaction #2 (same-day double-fire) must collapse ΔTyped below 50% of compaction #1
    assert compactions[1]["interval_collapsed"] is True
    assert compactions[1]["runway_ratio_vs_first"] < 0.50


def test_milestones_match_ground_truth_ranges(rc1_artifacts: dict[str, Any]) -> None:
    rep = rc1_artifacts["report"]
    exp = rc1_artifacts["gt"]["expected"]

    fy = rep["first_yellow"]
    fr = rep["first_red"]
    assert fy is not None and fy["day"] in exp["first_yellow_day_range"]
    assert fr is not None and fr["day"] in exp["first_red_day_range"]


def test_deduplication_and_role_hygiene(rc1_artifacts: dict[str, Any]) -> None:
    meta = rc1_artifacts["report"]["session_meta"]
    exp = rc1_artifacts["gt"]["expected"]

    assert meta["user_class_counts"]["compaction"] == exp["compaction_count"]
    assert meta["deduped_records"].get("injected", 0) == exp["injected_cron_replays"]
    # At least the even-second <=2s typed retries are caught (fixed 2s bucket note in v1.2)
    assert meta["deduped_records"].get("typed", 0) >= 3
    # Legitimate 75s-apart repeats on day 10 must survive deduping
    by_day = {row["day"]: row for row in rc1_artifacts["report"]["daily"]}
    assert by_day["2026-01-10"]["typed_user"] >= 12


def test_maximal_abab_tool_runs(rc1_artifacts: dict[str, Any]) -> None:
    rep = rc1_artifacts["report"]
    exp = rc1_artifacts["gt"]["expected"]

    assert rep["abab_total_windows"] >= exp["abab_total_windows_min"]
    # Chained length-6 ABABAB run on day 52 must be grouped into one maximal run (3 windows)
    assert any(r["length"] == 6 and r["abab_windows"] == 3 for r in rep["abab_runs"])


def test_five_day_monotonic_stutter_ramp_and_terminal_death_loop(
    rc1_artifacts: dict[str, Any],
) -> None:
    rep = rc1_artifacts["report"]
    exp = rc1_artifacts["gt"]["expected"]
    by_day = {row["day"]: row for row in rep["daily"]}

    ramp_days = exp["stutter_ramp_days"]
    scores = [by_day[d]["max_stutter"] for d in ramp_days]
    assert scores == sorted(scores) and len(set(scores)) == len(scores), (
        f"Expected strictly increasing stutter ramp, got {scores}"
    )

    # All 5 design days must exceed their causal 14-day relative mild threshold
    for d in ramp_days:
        row = by_day[d]
        assert row["max_stutter"] >= row["stutter_mild_thresh"], (
            f"Ramp day {d} failed relative threshold: {row['max_stutter']} < {row['stutter_mild_thresh']}"
        )

    terminal = by_day[exp["terminal_day"]]
    assert terminal["band"] == "RED"
    assert terminal["action"] == "PROPOSE_HANDOFF"
    assert terminal["max_raw_repeat_run"] == 600
    assert terminal["loop_hits"] >= 11


def test_constraint_watchlist_exact_count(rc1_artifacts: dict[str, Any]) -> None:
    exp = rc1_artifacts["gt"]["expected"]
    total_em = sum(
        row["constraint_violations"].get("no_em_dash", 0)
        for row in rc1_artifacts["report"]["daily"]
    )
    assert total_em == exp["em_dash_expected_count"]


# --- 3. Live Mode Contract & Exit Codes (0 / 1 / 2) ---

def test_live_mode_red_contract_and_exit_code(rc1_artifacts: dict[str, Any]) -> None:
    proc = rc1_artifacts["live_proc"]
    live = rc1_artifacts["live"]
    exp = rc1_artifacts["gt"]["expected"]

    assert proc.returncode == exp["terminal_exit_code"] == 2
    assert proc.stderr == ""
    assert live["band"] == exp["terminal_live_band"] == "RED"
    assert live["action"] == "PROPOSE_HANDOFF"
    for key in LIVE_CONTRACT_FIELDS:
        assert key in live


def test_live_mode_green_and_yellow_exit_codes(
    rc1_artifacts: dict[str, Any], tmp_path: Path
) -> None:
    """Slice causal prefixes of the synthetic corpus to verify GREEN (0) and YELLOW (1) exit codes."""
    raw_session = json.loads(rc1_artifacts["corpus_path"].read_text(encoding="utf-8"))
    msgs = raw_session["messages"]

    def slice_through(est_cutoff_day: str, out_name: str) -> Path:
        kept = []
        for m in msgs:
            dt = datetime.fromisoformat(m["timestamp"].replace("Z", "+00:00")).astimezone(EST)
            if dt.strftime("%Y-%m-%d") <= est_cutoff_day:
                kept.append(m)
        p = tmp_path / out_name
        p.write_text(json.dumps({"session_id": out_name, "messages": kept}) + "\n", encoding="utf-8")
        return p

    # Healthy prefix through day 15 -> GREEN (exit 0)
    green_path = slice_through("2026-01-15", "prefix-green.jsonl")
    green_res = run_cli(DETECTOR, str(green_path), "--mode", "live", "--exit-code")
    assert green_res.returncode == 0
    assert green_res.stderr == ""
    assert json.loads(green_res.stdout)["band"] == "GREEN"

    # First YELLOW prefix -> YELLOW (exit 1)
    yellow_day = rc1_artifacts["report"]["first_yellow"]["day"]
    yellow_path = slice_through(yellow_day, "prefix-yellow.jsonl")
    yellow_res = run_cli(DETECTOR, str(yellow_path), "--mode", "live", "--exit-code")
    assert yellow_res.returncode == 1
    assert yellow_res.stderr == ""
    assert json.loads(yellow_res.stdout)["band"] == "YELLOW"


# --- 4. Privacy Sanitizer Fidelity & Leak-Audit Enforcement ---

def test_sanitizer_preserves_all_seven_live_contract_fields_byte_identically(
    rc1_artifacts: dict[str, Any],
) -> None:
    assert "leak_audit=PASS" in rc1_artifacts["san_proc"].stdout
    assert rc1_artifacts["san_live_proc"].returncode == rc1_artifacts["live_proc"].returncode == 2
    assert rc1_artifacts["san_live_proc"].stderr == ""

    syn_live = rc1_artifacts["live"]
    san_live = rc1_artifacts["san_live"]

    for field in LIVE_CONTRACT_FIELDS:
        assert san_live[field] == syn_live[field], f"Fidelity drift on field '{field}'"

    diff_keys = {k for k in syn_live.keys() | san_live.keys() if syn_live.get(k) != san_live.get(k)}
    assert diff_keys <= {"session_id", "evaluated_at_utc"}
    assert san_live["session_id"] != syn_live["session_id"]


def test_sanitizer_scrubs_pii_and_shifts_dates(tmp_path: Path) -> None:
    pii_tokens = [
        "alice.secret@example.org",
        "https://private.internal.example/vault/42",
        "/home/exampleuser/private/notes.txt",
        r"C:\Users\ExampleUser\Documents\secret.docx",
        "192.168.44.19",
        "555-867-5309",
        "123-45-6789",
        "SuperSecretProjectCodename",
    ]
    raw = {
        "session_id": "real_private_id_999",
        "messages": [
            {
                "role": "user",
                "timestamp": "2026-11-15T14:00:00Z",
                "content": "Contact " + " | ".join(pii_tokens),
            },
            {
                "role": "assistant",
                "timestamp": "2026-11-15T14:01:00Z",
                "content": "Acknowledged SuperSecretProjectCodename at /home/exampleuser/private/notes.txt",
                "reasoning": "Checking alice.secret@example.org and 192.168.44.19",
            },
        ],
    }
    in_path = tmp_path / "pii-input.jsonl"
    out_path = tmp_path / "pii-sanitized.jsonl"
    in_path.write_text(json.dumps(raw) + "\n", encoding="utf-8")

    res = run_cli(SANITIZER, str(in_path), "-o", str(out_path))
    assert res.returncode == 0, res.stderr
    assert "leak_audit=PASS" in res.stdout

    serialized = out_path.read_text(encoding="utf-8")
    for token in pii_tokens + ["real_private_id_999", "2026-11-15"]:
        assert token not in serialized, f"Leaked sensitive token: {token}"

    parsed = json.loads(serialized)
    assert parsed["sanitized"] is True
    assert parsed["dates_shifted"] is True
    assert parsed["messages"][0]["timestamp"].startswith("2026-01-01")


def test_sanitizer_leak_audit_detects_all_pii_classes_and_hard_fails_exit_3(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    san_mod = load_module(SANITIZER, "sanitize_export_under_test")

    sample_leaks = (
        "email=user@domain.com url=https://example.com/x "
        "path=/home/user/file.txt win=C:\\Users\\Me\\a.txt "
        "ip=10.0.0.42 phone=313-555-0199 ssn=999-00-1234"
    )
    found_types = {item["type"] for item in san_mod.audit_leaks(sample_leaks)}
    assert found_types == {"email", "url", "unixpath", "winpath", "ipv4", "phone", "ssn"}

    # Verify CLI refuses to write output and exits 3 if audit_leaks reports any residual hit
    in_path = tmp_path / "tiny.jsonl"
    out_path = tmp_path / "must-not-exist.jsonl"
    in_path.write_text(
        json.dumps({"session_id": "t", "messages": [{"role": "user", "timestamp": "2026-01-01T12:00:00Z", "content": "hello"}]}) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(san_mod, "audit_leaks", lambda _s: [{"type": "email", "match": "leak@test.com"}])
    monkeypatch.setattr(sys, "argv", ["sanitize_export.py", str(in_path), "-o", str(out_path)])

    with pytest.raises(SystemExit) as exc_info:
        san_mod.main()

    assert exc_info.value.code == 3
    assert not out_path.exists()