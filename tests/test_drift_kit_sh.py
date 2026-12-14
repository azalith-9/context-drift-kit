#!/usr/bin/env python3
"""
test_drift_kit_sh.py — Smoke & regression suite for drift-kit.sh (4 tests).

Verifies:
  1. Full 6-section interactive walkthrough in `demo` mode (health checkup, quoted
     drag-and-drop kernel file, HANDOFF.md, privacy scrub, watcher dry run)
  2. Drag-and-drop single-quoted path with spaces + ChatGPT multi-conversation picker
     + custom style rule + skip-optional-sections path
  3. Graceful retry on missing file + backslash-escaped space path (Cursor Markdown)
     + empty KERNEL_ARGS path + synthetic-timestamp notice
  4. Bash syntax check (`bash -n`) and static safety guardrails (zero live crontab
     mutation, zero auto-reset)

Location-independent: discovers drift-kit.sh via DRIFT_TOOLS_DIR, sibling dir, or repo root.

Run:
  pytest -v tests/test_drift_kit_sh.py
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

BASH_BIN = shutil.which("bash")


def resolve_tools_dir() -> Path:
    env_dir = os.environ.get("DRIFT_TOOLS_DIR")
    if env_dir:
        return Path(env_dir).resolve()
    here = Path(__file__).resolve().parent
    if (here / "drift-kit.sh").is_file():
        return here
    return here.parent


TOOLS_DIR = resolve_tools_dir()
WIZARD = TOOLS_DIR / "drift-kit.sh"


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def run_wizard(stdin_lines: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    assert BASH_BIN is not None
    assert WIZARD.is_file(), f"Missing wizard script: {WIZARD}"
    env = os.environ.copy()
    env["NO_COLOR"] = "1"
    env["DRIFT_TOOLS_DIR"] = str(TOOLS_DIR)
    return subprocess.run(
        [BASH_BIN, str(WIZARD)],
        input="\n".join(stdin_lines) + "\n",
        cwd=str(cwd),
        capture_output=True,
        text=True,
        env=env,
        timeout=90,
        check=False,
    )


def single_run_dir(cwd: Path) -> Path:
    root = cwd / "drift-kit-output"
    assert root.is_dir(), f"Expected output root at {root}"
    dirs = [p for p in root.iterdir() if p.is_dir()]
    assert len(dirs) == 1, f"Expected 1 timestamped output dir, found {len(dirs)}: {dirs}"
    return dirs[0]


def make_chatgpt_conv(conv_id: str, title: str, reply_text: str) -> dict[str, Any]:
    return {
        "id": conv_id,
        "title": title,
        "create_time": 1762000000.0,
        "current_node": "n_asst",
        "mapping": {
            "n_root": {"id": "n_root", "message": None, "parent": None, "children": ["n_user"]},
            "n_user": {
                "id": "n_user",
                "parent": "n_root",
                "children": ["n_asst"],
                "message": {
                    "author": {"role": "user"},
                    "create_time": 1762000010.0,
                    "content": {"content_type": "text", "parts": ["Checking in on our notes."]},
                },
            },
            "n_asst": {
                "id": "n_asst",
                "parent": "n_user",
                "children": [],
                "message": {
                    "author": {"role": "assistant"},
                    "recipient": "all",
                    "create_time": 1762000025.0,
                    "content": {"content_type": "text", "parts": [reply_text]},
                },
            },
        },
    }


# --- 1. Full 6-Section Demo Mode Walkthrough ---

@pytest.mark.skipif(BASH_BIN is None, reason="bash not available on this platform")
def test_wizard_demo_mode_full_six_section_walkthrough(tmp_path: Path) -> None:
    kernel_dir = tmp_path / "My Persona Notes"
    kernel_dir.mkdir()
    kernel_file = kernel_dir / "persona core.md"
    kernel_file.write_text(
        "# Core Voice\n- Stay grounded and verify facts against disk.\n",
        encoding="utf-8",
    )
    kernel_sha_before = sha256_file(kernel_file)

    stdin_lines = [
        "demo",                # Section 1: safe 60-day demo corpus
        "y",                   # Section 3: build HANDOFF.md
        f"'{kernel_file}'",    # Section 3: quoted drag-and-drop path with spaces
        "",                    # Section 3: finish adding persona files
        "10",                  # Section 3: custom tail turn count
        "y",                   # Section 4: create privacy-scrubbed copy
        "y",                   # Section 5: watcher dry run + copy-paste schedule line
    ]
    res = run_wizard(stdin_lines, cwd=tmp_path)
    assert res.returncode == 0, f"Wizard failed:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"

    out_dir = single_run_dir(tmp_path)

    # Plain-English status card & crontab copy-paste hint printed
    assert "SECTION 1: Load Your Chat Export" in res.stdout
    assert "SECTION 6: All Done" in res.stdout
    assert "HIGH STRAIN" in res.stdout
    assert "Nothing on your system schedule was modified automatically" in res.stdout

    # Core Section 2 artifacts
    assert (out_dir / "health-report.txt").is_file()
    assert (out_dir / "drift-report.json").is_file()
    live_data = json.loads((out_dir / "drift-live.json").read_text(encoding="utf-8"))
    assert live_data["band"] == "RED"
    assert live_data["advisory_only"] is True

    # Section 3 handoff artifacts: durable kernel included, stutter stripped, death loop collapsed
    handoff_md = (out_dir / "HANDOFF.md").read_text(encoding="utf-8")
    assert "Stay grounded and verify facts against disk." in handoff_md
    assert "**the **the" not in handoff_md
    assert "REPEATED_12x_LOOP_COLLAPSED" in handoff_md
    assert (out_dir / "handoff.json").is_file()
    assert sha256_file(kernel_file) == kernel_sha_before

    # Section 4 privacy scrub output
    san_path = out_dir / "safe-to-share.jsonl"
    assert san_path.is_file()
    assert "Privacy audit passed!" in res.stdout
    assert json.loads(san_path.read_text(encoding="utf-8"))["sanitized"] is True

    # Section 5 watcher dry-run preview
    preview_status = out_dir / "watch-preview" / "preview-status.json"
    assert preview_status.is_file()
    watch_obj = json.loads(preview_status.read_text(encoding="utf-8"))
    assert watch_obj["advisory_only"] is True
    assert watch_obj["auto_reset_disabled"] is True
    assert watch_obj["band"] == "RED"


# --- 2. Drag-and-Drop Quoted Path, ChatGPT Picker & Custom Style Rule ---

@pytest.mark.skipif(BASH_BIN is None, reason="bash not available on this platform")
def test_wizard_drag_and_drop_quoted_chatgpt_picker_and_custom_style_rule(tmp_path: Path) -> None:
    export_dir = tmp_path / "My Chat Exports"
    export_dir.mkdir()
    src_json = export_dir / "conversations backup.json"
    src_json.write_text(
        json.dumps(
            [
                make_chatgpt_conv("cgpt_first", "First Thread", "Plain reply."),
                make_chatgpt_conv("cgpt_second", "Companion Thread", "Here is a reply — with — em-dashes."),
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    src_sha_before = sha256_file(src_json)

    stdin_lines = [
        f"'{src_json}'",   # Section 1: single-quoted drag-and-drop path with spaces
        "2",               # Section 1: pick conversation #2
        "y",               # Section 2: add custom style watchlist rule
        "—",               # Section 2: symbol to watch
        "2026-11-01",      # Section 2: activation date
        "n",               # Section 3: skip HANDOFF.md
        "n",               # Section 4: skip sanitizer
        "n",               # Section 5: skip watcher
    ]
    res = run_wizard(stdin_lines, cwd=tmp_path)
    assert res.returncode == 0, f"Wizard failed:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"

    out_dir = single_run_dir(tmp_path)
    assert sha256_file(src_json) == src_sha_before

    norm = json.loads((out_dir / "normalized.jsonl").read_text(encoding="utf-8"))
    assert norm["session_id"] == "cgpt_second"
    assert norm["source_platform"] == "chatgpt"

    constraints = json.loads((out_dir / "constraints.json").read_text(encoding="utf-8"))
    assert constraints[0]["pattern"] == "—"
    assert constraints[0]["since"] == "2026-11-01"

    # Skipped sections must not emit optional files
    assert not (out_dir / "HANDOFF.md").exists()
    assert not (out_dir / "safe-to-share.jsonl").exists()
    assert not (out_dir / "watch-preview").exists()


# --- 3. Missing-File Retry, Escaped-Space Path & Empty Kernel Args ---

@pytest.mark.skipif(BASH_BIN is None, reason="bash not available on this platform")
def test_wizard_handles_escaped_space_path_retry_and_empty_kernel_args(tmp_path: Path) -> None:
    export_dir = tmp_path / "Cursor Logs"
    export_dir.mkdir()
    md_src = export_dir / "companion chat.md"
    md_src.write_text(
        "**User**\n\nHow are you holding up today?\n\n---\n\n**Cursor**\n\nDoing well and tracking all tasks cleanly.\n",
        encoding="utf-8",
    )
    src_sha_before = sha256_file(md_src)

    # Escape spaces as macOS/Linux terminals do on drag-and-drop
    escaped_md = str(md_src).replace(" ", r"\ ")
    missing_path = str(tmp_path / "does_not_exist.jsonl")

    stdin_lines = [
        missing_path,  # Section 1: missing file -> should prompt gracefully and retry
        escaped_md,    # Section 1: backslash-escaped space path -> succeeds
        "n",           # Section 2: no custom style rule
        "y",           # Section 3: build HANDOFF.md with ZERO kernel files (tests empty array safety)
        "",            # Section 3: press Enter immediately (no persona files)
        "",            # Section 3: accept default 12 tail turns
        "n",           # Section 4: skip sanitizer
        "n",           # Section 5: skip watcher
    ]
    res = run_wizard(stdin_lines, cwd=tmp_path)
    assert res.returncode == 0, f"Wizard failed:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"

    assert "Could not find a file at:" in res.stdout
    assert "did not include dates/times" in res.stdout
    assert sha256_file(md_src) == src_sha_before

    out_dir = single_run_dir(tmp_path)
    assert (out_dir / "HANDOFF.md").is_file()
    assert "No kernel or case files were supplied" in (out_dir / "HANDOFF.md").read_text(encoding="utf-8")


# --- 4. Bash Syntax & Advisory Guardrails ---

@pytest.mark.skipif(BASH_BIN is None, reason="bash not available on this platform")
def test_wizard_bash_syntax_and_no_system_mutation_guardrails() -> None:
    assert WIZARD.is_file(), f"Missing wizard script: {WIZARD}"

    syn = subprocess.run([BASH_BIN, "-n", str(WIZARD)], capture_output=True, text=True, check=False)
    assert syn.returncode == 0, f"bash -n syntax error:\n{syn.stderr}"

    script_text = WIZARD.read_text(encoding="utf-8")
    # Never invoke crontab for write/edit; only allowed inside printed instructional text
    non_comment_non_echo = [
        ln for ln in script_text.splitlines()
        if ln.strip() and not ln.strip().startswith("#") and not ln.strip().startswith("echo ")
    ]
    code_body = "\n".join(non_comment_non_echo)
    assert not re.search(r"\bcrontab\b", code_body), "drift-kit.sh must never execute crontab directly"
    assert not re.search(r"\b(curl|wget)\b", code_body), "drift-kit.sh must remain 100% offline"