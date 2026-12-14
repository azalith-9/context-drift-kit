#!/usr/bin/env python3
"""
drift_watcher.py — Out-of-band cron/heartbeat watcher for drift_detector.py + handoff_builder.py

Strictly advisory (stdlib-only, zero network, zero auto-reset):
  1. Acquires a non-blocking lockfile so overlapping cron ticks never race.
  2. Resolves either --session-file or the newest .jsonl in --sessions-dir (read-only).
  3. Short-circuits cheaply when session size/mtime and durable file hashes are unchanged.
  4. Snapshots the active JSONL safely (ignoring any half-written trailing line).
  5. Runs drift_detector.py --mode live --exit-code -> atomic drift-live.json.
  6. Runs handoff_builder.py incrementally with --drift-live -> verifies BUILT vs SKIPPED
     via handoff.state.json / HANDOFF.md digests (not exit code alone).
  7. Emits a single structured JSON summary on stdout (+ advisory-status.json on disk)
     flagging upward band transitions (GREEN->YELLOW, YELLOW->RED) for human action.

Never modifies the active session and never resets or kills a thread.

Usage:
  python3 drift_watcher.py \
    --session-file /path/to/active_session.jsonl \
    --out-dir /path/to/drift_watch \
    --kernel ./kernel_state.md \
    --case-file ./active_case.md \
    --every-n-turns 10
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:  # Windows fallback
    fcntl = None  # type: ignore[assignment]

WATCHER_VERSION = "1.0"
BAND_RANK = {"GREEN": 0, "YELLOW": 1, "RED": 2}
DURABLE_EXTENSIONS = {".md", ".markdown", ".txt", ".json"}


# --- Utilities ---

def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def utc_iso(dt: datetime | None = None) -> str:
    return (dt or utc_now()).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        s = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
        dt = datetime.fromisoformat(s)
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def sha256_file(path: Path) -> str | None:
    if not path.is_file():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


def atomic_write_text(dest: Path, content: str) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(content, encoding="utf-8")
        os.replace(tmp, dest)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def load_json_safe(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


class AdvisoryLock:
    """Non-blocking single-instance lockfile for cron/heartbeat runs."""

    def __init__(self, lock_path: Path) -> None:
        self.lock_path = lock_path
        self._fp: Any = None
        self.acquired = False

    def __enter__(self) -> "AdvisoryLock":
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        self._fp = open(self.lock_path, "a+", encoding="utf-8")
        if fcntl is None:
            self.acquired = True
            return self
        try:
            fcntl.flock(self._fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.acquired = True
        except BlockingIOError:
            self.acquired = False
        return self

    def __exit__(self, *_exc: Any) -> None:
        if self._fp is not None:
            if fcntl is not None and self.acquired:
                try:
                    fcntl.flock(self._fp.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
            self._fp.close()
            self._fp = None


# --- Session Resolution, Durable Fingerprinting & Safe Snapshotting ---

def resolve_session_file(session_file: Path | None, sessions_dir: Path | None) -> Path:
    if session_file is not None:
        if not session_file.is_file():
            raise FileNotFoundError(f"Session file not found: {session_file}")
        return session_file.resolve()

    if sessions_dir is not None:
        if not sessions_dir.is_dir():
            raise FileNotFoundError(f"Sessions directory not found: {sessions_dir}")
        candidates = [
            p for p in sessions_dir.iterdir()
            if p.is_file()
            and p.suffix.lower() == ".jsonl"
            and not p.name.startswith(".")
            and not p.name.startswith("drift-")
            and not p.name.startswith("handoff")
        ]
        if not candidates:
            raise FileNotFoundError(f"No active .jsonl session files found in: {sessions_dir}")
        candidates.sort(key=lambda p: p.stat().st_mtime_ns, reverse=True)
        return candidates[0].resolve()

    raise ValueError("Provide either --session-file or --sessions-dir.")


def fingerprint_durable_inputs(paths: list[Path]) -> dict[str, str]:
    fps: dict[str, str] = {}
    for raw_p in paths:
        rp = raw_p.resolve()
        if rp.is_dir():
            for child in sorted(rp.iterdir()):
                if child.is_file() and child.suffix.lower() in DURABLE_EXTENSIONS:
                    h = sha256_file(child)
                    if h:
                        fps[str(child.resolve())] = h
        elif rp.is_file():
            h = sha256_file(rp)
            if h:
                fps[str(rp)] = h
        else:
            raise FileNotFoundError(f"Durable state path not found: {raw_p}")
    return fps


def snapshot_active_corpus(source: Path, snapshot_path: Path) -> tuple[Path, int]:
    """
    Copy active session bytes to an isolated snapshot and drop any truncated trailing
    JSONL line caused by a concurrent mid-turn append. Never touches the source file.
    """
    raw = source.read_text(encoding="utf-8", errors="replace")
    stripped = raw.strip()
    if not stripped:
        atomic_write_text(snapshot_path, "")
        return snapshot_path, 0

    # If the entire file is a single valid JSON object/array, write verbatim
    try:
        json.loads(stripped)
        atomic_write_text(snapshot_path, stripped + "\n")
        return snapshot_path, 0
    except json.JSONDecodeError:
        pass

    # Multi-line JSONL: trim an incomplete trailing line if mid-append
    lines = [ln for ln in stripped.splitlines() if ln.strip()]
    trimmed = 0
    while lines:
        try:
            json.loads(lines[-1])
            break
        except json.JSONDecodeError:
            lines.pop()
            trimmed += 1

    atomic_write_text(snapshot_path, ("\n".join(lines) + "\n") if lines else "")
    return snapshot_path, trimmed


# --- Subprocess Wrappers ---

def run_drift_detector(
    detector: Path,
    snapshot: Path,
    *,
    tz_offset: float,
    constraints: Path | None,
) -> tuple[dict[str, Any], int]:
    cmd = [
        sys.executable,
        str(detector),
        str(snapshot),
        "--mode",
        "live",
        "--exit-code",
        "--tz-offset",
        str(tz_offset),
    ]
    if constraints is not None:
        cmd.extend(["--constraints", str(constraints)])

    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if res.returncode not in (0, 1, 2):
        raise RuntimeError(
            f"drift_detector.py failed (rc={res.returncode}): {res.stderr.strip() or res.stdout.strip()}"
        )
    try:
        payload = json.loads(res.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"drift_detector.py emitted invalid JSON: {exc}") from exc

    return payload, res.returncode


def run_handoff_builder(
    builder: Path,
    snapshot: Path,
    *,
    drift_live_path: Path,
    kernels: list[Path],
    case_files: list[Path],
    md_out: Path,
    json_out: Path,
    state_file: Path,
    tail_turns: int,
    every_n_turns: int,
    force: bool,
) -> dict[str, Any]:
    state_hash_before = sha256_file(state_file)
    md_hash_before = sha256_file(md_out)

    cmd = [
        sys.executable,
        str(builder),
        str(snapshot),
        "--drift-live",
        str(drift_live_path),
        "--md-out",
        str(md_out),
        "--json-out",
        str(json_out),
        "--state-file",
        str(state_file),
        "--tail-turns",
        str(tail_turns),
        "--every-n-turns",
        str(every_n_turns),
    ]
    for k in kernels:
        cmd.extend(["--kernel", str(k)])
    for c in case_files:
        cmd.extend(["--case-file", str(c)])
    if force:
        cmd.append("--force")

    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if res.returncode != 0:
        raise RuntimeError(
            f"handoff_builder.py failed (rc={res.returncode}): {res.stderr.strip() or res.stdout.strip()}"
        )

    state_hash_after = sha256_file(state_file)
    md_hash_after = sha256_file(md_out)
    state_obj = load_json_safe(state_file)
    stdout_line = res.stdout.strip().splitlines()[-1] if res.stdout.strip() else ""

    # Determine BUILT vs SKIPPED from disk state first (not exit code 0 alone)
    if state_hash_after != state_hash_before or md_hash_after != md_hash_before:
        action = "BUILT"
    elif stdout_line.startswith("BUILT"):
        action = "BUILT"
    elif stdout_line.startswith("SKIPPED"):
        action = "SKIPPED"
    else:
        action = "UNCHANGED"

    return {
        "status": action,
        "detail": stdout_line,
        "md_out": str(md_out),
        "json_out": str(json_out),
        "state_updated_at_utc": state_obj.get("updated_at_utc"),
        "total_signal_turns": state_obj.get("total_signal_turns"),
    }


# --- Alerting Policy (Advisory Only) ---

def evaluate_advisory_alert(
    prev_state: dict[str, Any],
    *,
    session_id: str,
    band: str,
    now: datetime,
    remind_hours: float,
) -> tuple[bool, str | None, str | None]:
    same_session = prev_state.get("session_id") == session_id
    prev_band = str(prev_state.get("band") or "GREEN") if same_session else "GREEN"

    prev_rank = BAND_RANK.get(prev_band, 0)
    cur_rank = BAND_RANK.get(band, 0)

    if cur_rank > prev_rank:
        return True, f"{prev_band}->{band}", "escalated"

    if band == "RED" and remind_hours > 0:
        last_alert_dt = parse_iso(prev_state.get("last_alert_at_utc")) if same_session else None
        if last_alert_dt is None:
            return True, f"{prev_band}->RED", "red_unacknowledged"
        elapsed_hours = (now - last_alert_dt).total_seconds() / 3600.0
        if elapsed_hours >= remind_hours:
            return True, "RED->RED", f"red_reminder({elapsed_hours:.1f}h)"

    return False, None, None


# --- Main ---

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Advisory-only cron/heartbeat watcher for drift_detector.py + handoff_builder.py"
    )
    src_group = parser.add_mutually_exclusive_group(required=True)
    src_group.add_argument("--session-file", type=Path, help="Active Hermes session JSONL/JSON file (read-only)")
    src_group.add_argument("--sessions-dir", type=Path, help="Directory to watch (picks newest .jsonl, read-only)")

    parser.add_argument("--out-dir", type=Path, required=True, help="Output directory for drift/handoff/watcher state")
    parser.add_argument("--kernel", type=Path, action="append", default=[], help="Durable kernel file/dir (repeatable)")
    parser.add_argument("--case-file", type=Path, action="append", default=[], help="Durable case file/dir (repeatable)")
    parser.add_argument("--constraints", type=Path, default=None, help="Optional drift_detector constraints JSON")
    parser.add_argument("--tz-offset", type=float, default=-5.0, help="UTC offset hours for drift day bucketing (default -5 EST)")
    parser.add_argument("--tail-turns", type=int, default=12, help="Trailing deduplicated turns passed to handoff_builder")
    parser.add_argument("--every-n-turns", type=int, default=10, help="Minimum new signal turns between handoff rebuilds")
    parser.add_argument("--remind-hours", type=float, default=12.0, help="Hours between repeated RED advisory alerts (0=once)")
    parser.add_argument("--force", action="store_true", help="Bypass mtime/size short-circuit and force handoff rebuild")
    parser.add_argument(
        "--exit-code",
        action="store_true",
        help="Exit with band code (0=GREEN, 1=YELLOW, 2=RED, 3=ERROR)",
    )
    args = parser.parse_args()

    tools_dir = Path(os.environ.get("DRIFT_TOOLS_DIR", Path(__file__).resolve().parent))
    detector = tools_dir / "drift_detector.py"
    builder = tools_dir / "handoff_builder.py"

    out_dir = args.out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    lock_path = out_dir / ".drift_watcher.lock"
    watcher_state_path = out_dir / "watcher.state.json"
    advisory_status_path = out_dir / "advisory-status.json"
    drift_live_path = out_dir / "drift-live.json"
    handoff_md_path = out_dir / "HANDOFF.md"
    handoff_json_path = out_dir / "handoff.json"
    handoff_state_path = out_dir / "handoff.state.json"
    snapshot_path = out_dir / ".snapshot.current.jsonl"

    now = utc_now()
    now_iso = utc_iso(now)

    with AdvisoryLock(lock_path) as lock:
        if not lock.acquired:
            busy_payload = {
                "watcher_version": WATCHER_VERSION,
                "advisory_only": True,
                "auto_reset_disabled": True,
                "checked_at_utc": now_iso,
                "status": "LOCKED_SKIPPED",
                "detail": "Another drift_watcher instance holds the lock.",
            }
            print(json.dumps(busy_payload, indent=2))
            return

        try:
            for tool in (detector, builder):
                if not tool.is_file():
                    raise FileNotFoundError(f"Required sibling script not found: {tool}")

            session_path = resolve_session_file(args.session_file, args.sessions_dir)
            st = session_path.stat()
            durable_fps = fingerprint_durable_inputs(args.kernel + args.case_file)
            prev_state = load_json_safe(watcher_state_path)

            # Cheap short-circuit when source file and durable inputs haven't moved
            source_unchanged = (
                prev_state.get("session_path") == str(session_path)
                and prev_state.get("source_size") == st.st_size
                and prev_state.get("source_mtime_ns") == st.st_mtime_ns
                and prev_state.get("durable_fingerprints") == durable_fps
                and drift_live_path.is_file()
                and handoff_md_path.is_file()
            )
            if source_unchanged and not args.force:
                cached_band = str(prev_state.get("band") or "GREEN")
                cached_action = str(prev_state.get("action") or "OK")
                unchanged_payload = {
                    "watcher_version": WATCHER_VERSION,
                    "advisory_only": True,
                    "auto_reset_disabled": True,
                    "checked_at_utc": now_iso,
                    "status": "UNCHANGED",
                    "session_id": prev_state.get("session_id"),
                    "session_path": str(session_path),
                    "band": cached_band,
                    "action": cached_action,
                    "alert_triggered": False,
                    "handoff_md": str(handoff_md_path),
                    "drift_live": str(drift_live_path),
                }
                print(json.dumps(unchanged_payload, indent=2))
                if args.exit_code:
                    sys.exit(BAND_RANK.get(cached_band, 0))
                return

            # Safe isolated snapshot of the active session
            try:
                snap, trimmed_lines = snapshot_active_corpus(session_path, snapshot_path)

                # Step 1: Run drift_detector.py --mode live
                drift_payload, drift_rc = run_drift_detector(
                    detector,
                    snap,
                    tz_offset=args.tz_offset,
                    constraints=args.constraints,
                )
                atomic_write_text(drift_live_path, json.dumps(drift_payload, indent=2, ensure_ascii=False) + "\n")

                # Step 2: Run handoff_builder.py incrementally with the freshly computed drift JSON
                handoff_info = run_handoff_builder(
                    builder,
                    snap,
                    drift_live_path=drift_live_path,
                    kernels=args.kernel,
                    case_files=args.case_file,
                    md_out=handoff_md_path,
                    json_out=handoff_json_path,
                    state_file=handoff_state_path,
                    tail_turns=args.tail_turns,
                    every_n_turns=args.every_n_turns,
                    force=args.force,
                )
            finally:
                if snapshot_path.exists():
                    snapshot_path.unlink(missing_ok=True)

            session_id = str(drift_payload.get("session_id") or session_path.stem)
            band = str(drift_payload.get("band") or "GREEN")
            action = str(drift_payload.get("action") or "OK")

            # Step 3: Evaluate upward band transition / RED reminder
            alert_triggered, transition, alert_reason = evaluate_advisory_alert(
                prev_state,
                session_id=session_id,
                band=band,
                now=now,
                remind_hours=args.remind_hours,
            )

            human_prompt = None
            if band == "RED":
                human_prompt = (
                    f"PROPOSE_HANDOFF for session '{session_id}': review {handoff_md_path} "
                    f"and decide whether to start a fresh thread (watcher will never auto-reset)."
                )
            elif band == "YELLOW":
                human_prompt = (
                    f"ADVISORY for session '{session_id}': early drift signals active "
                    f"({', '.join(drift_payload.get('reasons') or [])}); fresh handoff checkpoint on disk."
                )

            summary = {
                "watcher_version": WATCHER_VERSION,
                "advisory_only": True,
                "auto_reset_disabled": True,
                "checked_at_utc": now_iso,
                "status": "EVALUATED",
                "session_id": session_id,
                "session_path": str(session_path),
                "trimmed_partial_lines": trimmed_lines,
                "band": band,
                "action": action,
                "score": drift_payload.get("score"),
                "reasons": drift_payload.get("reasons") or [],
                "alert_triggered": alert_triggered,
                "transition": transition,
                "alert_reason": alert_reason,
                "human_advisory": human_prompt,
                "handoff": handoff_info,
                "artifacts": {
                    "drift_live": str(drift_live_path),
                    "handoff_md": str(handoff_md_path),
                    "handoff_json": str(handoff_json_path),
                    "advisory_status": str(advisory_status_path),
                },
            }

            new_state = {
                "watcher_version": WATCHER_VERSION,
                "updated_at_utc": now_iso,
                "session_id": session_id,
                "session_path": str(session_path),
                "source_size": st.st_size,
                "source_mtime_ns": st.st_mtime_ns,
                "durable_fingerprints": durable_fps,
                "band": band,
                "action": action,
                "last_alert_at_utc": now_iso if alert_triggered else prev_state.get("last_alert_at_utc"),
            }
            atomic_write_text(watcher_state_path, json.dumps(new_state, indent=2, ensure_ascii=False) + "\n")
            atomic_write_text(advisory_status_path, json.dumps(summary, indent=2, ensure_ascii=False) + "\n")

            print(json.dumps(summary, indent=2, ensure_ascii=False))
            if args.exit_code:
                sys.exit(drift_rc)

        except Exception as exc:
            err_payload = {
                "watcher_version": WATCHER_VERSION,
                "advisory_only": True,
                "auto_reset_disabled": True,
                "checked_at_utc": now_iso,
                "status": "ERROR",
                "error": str(exc),
            }
            print(json.dumps(err_payload, indent=2), file=sys.stderr)
            sys.exit(3)


if __name__ == "__main__":
    main()
