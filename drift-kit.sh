#!/usr/bin/env bash
# ==============================================================================
# drift-kit.sh — Guided, Non-Technical Walkthrough for Context Drift Kit (v1.0)
#
# Designed for anyone running AI personas, companions, or long-running threads.
#   - Read-only on your original chat exports
#   - Advisory only: NEVER edits, deletes, or resets a live conversation
#   - Works on Linux and macOS (Bash 3.2+ compatible, Python 3.10+ stdlib only)
#
# Usage:
#   ./drift-kit.sh
# ==============================================================================

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export DRIFT_TOOLS_DIR="$SCRIPT_DIR"

# --- Terminal Styling (disabled automatically when piped or NO_COLOR is set) ---
if [[ -t 1 && -z "${NO_COLOR:-}" ]]; then
  C_BOLD=$'\033[1m'
  C_DIM=$'\033[2m'
  C_CYAN=$'\033[36m'
  C_GREEN=$'\033[32m'
  C_YELLOW=$'\033[33m'
  C_RED=$'\033[31m'
  C_RESET=$'\033[0m'
else
  C_BOLD="" C_DIM="" C_CYAN="" C_GREEN="" C_YELLOW="" C_RED="" C_RESET=""
fi

# --- UI Helpers ---

print_banner() {
  echo ""
  echo "${C_CYAN}${C_BOLD}======================================================================${C_RESET}"
  echo "${C_CYAN}${C_BOLD}  Context Drift Kit — Guided Companion Checkup & Safe Handoff Wizard${C_RESET}"
  echo "${C_CYAN}${C_BOLD}======================================================================${C_RESET}"
  echo ""
  echo "  ${C_GREEN}Safety promise:${C_RESET}"
  echo "    - Your original chat export is NEVER edited or deleted."
  echo "    - Nothing here ever resets or interrupts a live thread."
  echo "    - Everything runs 100% locally on your computer (zero internet)."
  echo ""
}

section_header() {
  local num="$1"
  local title="$2"
  echo ""
  echo "${C_CYAN}${C_BOLD}----------------------------------------------------------------------${C_RESET}"
  echo "${C_CYAN}${C_BOLD}  SECTION ${num}: ${title}${C_RESET}"
  echo "${C_CYAN}${C_BOLD}----------------------------------------------------------------------${C_RESET}"
  echo ""
}

ask_yes_no() {
  local prompt="$1"
  local default="${2:-n}"
  local hint="[y/N]"
  [[ "$default" == "y" ]] && hint="[Y/n]"

  local reply=""
  while true; do
    printf "  %s %s " "$prompt" "$hint"
    IFS= read -r reply || reply=""
    reply="$(printf '%s' "$reply" | tr '[:upper:]' '[:lower:]' | tr -d '[:space:]')"
    if [[ -z "$reply" ]]; then
      reply="$default"
    fi
    case "$reply" in
      y|yes) return 0 ;;
      n|no)  return 1 ;;
      *)     echo "  Please type y (yes) or n (no)." ;;
    esac
  done
}

# Clean up dragged-and-dropped file paths from Finder / Files / VS Code terminals
# (strips outer quotes, trailing spaces, expands ~, and unescapes '\ ' spaces).
clean_path() {
  local raw="$1"
  "$PYTHON_BIN" - "$raw" <<'PY'
import os, re, sys

s = sys.argv[1].strip()
if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
    s = s[1:-1].strip()

expanded = os.path.expanduser(s)
if os.path.exists(expanded):
    print(os.path.abspath(expanded))
    sys.exit(0)

# Terminals often escape spaces or punctuation on drag-and-drop (e.g. My\ Chat.json)
unescaped = re.sub(r'\\([ \'"()&;\[\]{}!#$@,+])', r'\1', s)
expanded_u = os.path.expanduser(unescaped)
if os.path.exists(expanded_u):
    print(os.path.abspath(expanded_u))
    sys.exit(0)

print(expanded_u)
PY
}

# ==============================================================================
# PREFLIGHT: Verify Python & Toolkit Scripts
# ==============================================================================

PYTHON_BIN=""
if command -v python3 >/dev/null 2>&1; then
  PYTHON_BIN="python3"
elif command -v python >/dev/null 2>&1; then
  PYTHON_BIN="python"
else
  echo "${C_RED}Python 3 was not found on this computer.${C_RESET}"
  echo "Please install Python 3.10 or newer from https://www.python.org/downloads/ and try again."
  exit 1
fi

if ! "$PYTHON_BIN" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)'; then
  echo "${C_RED}Python 3.10 or newer is required.${C_RESET}"
  "$PYTHON_BIN" --version
  exit 1
fi

if [[ ! -f "$SCRIPT_DIR/drift_detector.py" ]]; then
  echo "${C_RED}Could not find drift_detector.py next to drift-kit.sh.${C_RESET}"
  exit 1
fi
DETECTOR_SCRIPT="$SCRIPT_DIR/drift_detector.py"

ADAPTERS_SCRIPT="$SCRIPT_DIR/adapters.py"
BUILDER_SCRIPT="$SCRIPT_DIR/handoff_builder.py"
SANITIZER_SCRIPT="$SCRIPT_DIR/sanitize_export.py"
WATCHER_SCRIPT="$SCRIPT_DIR/drift_watcher.py"
GENERATOR_SCRIPT="$SCRIPT_DIR/generate_synthetic_corpus.py"

for req in "$ADAPTERS_SCRIPT" "$BUILDER_SCRIPT" "$SANITIZER_SCRIPT" "$WATCHER_SCRIPT" "$GENERATOR_SCRIPT"; do
  if [[ ! -f "$req" ]]; then
    echo "${C_RED}Missing required file: $(basename "$req")${C_RESET}"
    echo "Make sure drift-kit.sh sits in the same folder as the Python scripts."
    exit 1
  fi
done

# Auto-detect local UTC offset (e.g. -5.0 for EST) so dates match the user's wall clock
TZ_OFFSET="$("$PYTHON_BIN" -c 'from datetime import datetime; off = datetime.now().astimezone().utcoffset(); print(round(off.total_seconds()/3600.0, 2) if off else 0.0)')"

RUN_STAMP="$(date +%Y%m%d_%H%M%S)"
OUT_DIR="${PWD}/drift-kit-output/${RUN_STAMP}"
mkdir -p "$OUT_DIR"

NORMALIZED_JSONL="$OUT_DIR/normalized.jsonl"
DRIFT_LIVE_JSON="$OUT_DIR/drift-live.json"
DRIFT_REPORT_JSON="$OUT_DIR/drift-report.json"
HEALTH_REPORT_TXT="$OUT_DIR/health-report.txt"
CONSTRAINTS_JSON=""
ORIGINAL_SOURCE=""
IS_DEMO=0

print_banner
echo "  ${C_DIM}Detected local timezone offset: UTC${TZ_OFFSET}${C_RESET}"
echo "  ${C_DIM}This run's results will be saved in: ${OUT_DIR}${C_RESET}"

# ==============================================================================
# SECTION 1: Load & Prepare Your Chat Export
# ==============================================================================

section_header "1" "Load Your Chat Export"

echo "  Supported exports (auto-detected):"
echo "    - Hermes Agent (.jsonl or /save .json)"
echo "    - OpenClaw (.jsonl, .jsonl.reset.*, .jsonl.deleted.*)"
echo "    - Claude Code (.jsonl)"
echo "    - ChatGPT (conversations.json)"
echo "    - Cursor (Composer .json or exported .md)"
echo ""
echo "  ${C_BOLD}Tip:${C_RESET} You can drag and drop your file right into this terminal window,"
echo "  or type ${C_CYAN}demo${C_RESET} to try a safe 60-day practice example first."
echo ""

while true; do
  printf "  Path to your chat export (or 'demo'): "
  IFS= read -r RAW_INPUT || exit 0
  RAW_INPUT_LOW="$(printf '%s' "$RAW_INPUT" | tr '[:upper:]' '[:lower:]' | tr -d '[:space:]')"

  if [[ "$RAW_INPUT_LOW" == "demo" ]]; then
    IS_DEMO=1
    echo ""
    echo "  Generating a safe 60-day fictional practice session..."
    "$PYTHON_BIN" "$GENERATOR_SCRIPT" --seed 42 --out-dir "$OUT_DIR/demo" >/dev/null
    ORIGINAL_SOURCE="$OUT_DIR/demo/synthetic-labeled-death.jsonl"
    cp "$ORIGINAL_SOURCE" "$NORMALIZED_JSONL"
    CONSTRAINTS_JSON="$OUT_DIR/demo/synthetic-constraints.json"
    echo "  ${C_GREEN}Practice session ready!${C_RESET}"
    break
  fi

  if [[ -z "$RAW_INPUT_LOW" ]]; then
    echo "  Please drag a file here, paste a path, or type 'demo'."
    continue
  fi

  CLEANED_PATH="$(clean_path "$RAW_INPUT")"
  if [[ ! -f "$CLEANED_PATH" ]]; then
    echo "  ${C_YELLOW}Could not find a file at:${C_RESET} $CLEANED_PATH"
    echo "  Try dragging the file directly into this window and pressing Enter."
    continue
  fi

  ORIGINAL_SOURCE="$CLEANED_PATH"
  echo ""
  echo "  Checking export format..."

  # Check if this is a multi-session export (e.g., ChatGPT conversations.json or Hermes backup)
  LIST_JSON="$OUT_DIR/.session-list.json"
  list_rc=0
  "$PYTHON_BIN" "$ADAPTERS_SCRIPT" "$ORIGINAL_SOURCE" --list >"$LIST_JSON" 2>/dev/null || list_rc=$?

  if [[ "$list_rc" -eq 0 ]]; then
    SESSION_COUNT="$("$PYTHON_BIN" -c 'import json, sys; print(len(json.load(open(sys.argv[1], encoding="utf-8"))))' "$LIST_JSON")"
    if [[ "$SESSION_COUNT" -gt 1 ]]; then
      echo "  Found ${C_BOLD}${SESSION_COUNT}${C_RESET} conversations in this export:"
      echo ""
      "$PYTHON_BIN" - "$LIST_JSON" <<'PY'
import json, sys
items = json.load(open(sys.argv[1], encoding="utf-8"))
for i, it in enumerate(items[:30], 1):
    label = it.get("title") or it.get("id") or f"Session {i}"
    extra = it.get("create_time") or it.get("source") or ""
    cnt = it.get("message_count") or it.get("node_count") or ""
    meta = " | ".join(str(x) for x in (extra, f"{cnt} items" if cnt else "") if x)
    print(f"    {i:>2}) {label[:52]}  ({meta})" if meta else f"    {i:>2}) {label[:52]}")
if len(items) > 30:
    print(f"    ... ({len(items) - 30} more; you can still enter any number up to {len(items)})")
PY
      echo ""
      PICK_IDX=""
      while true; do
        printf "  Which conversation number would you like to check? [1-%s]: " "$SESSION_COUNT"
        IFS= read -r PICK_NUM || exit 0
        PICK_NUM="$(printf '%s' "$PICK_NUM" | tr -d '[:space:]')"
        if [[ "$PICK_NUM" =~ ^[0-9]+$ ]] && [[ "$PICK_NUM" -ge 1 ]] && [[ "$PICK_NUM" -le "$SESSION_COUNT" ]]; then
          PICK_IDX="$((PICK_NUM - 1))"
          break
        fi
        echo "  Please enter a number between 1 and ${SESSION_COUNT}."
      done

      if ! "$PYTHON_BIN" "$ADAPTERS_SCRIPT" "$ORIGINAL_SOURCE" --index "$PICK_IDX" -o "$NORMALIZED_JSONL"; then
        echo "  ${C_RED}Could not convert that conversation. Try another file.${C_RESET}"
        continue
      fi
    else
      if ! "$PYTHON_BIN" "$ADAPTERS_SCRIPT" "$ORIGINAL_SOURCE" -o "$NORMALIZED_JSONL"; then
        echo "  ${C_RED}Could not read that export format. Try another file.${C_RESET}"
        continue
      fi
    fi
  else
    if ! "$PYTHON_BIN" "$ADAPTERS_SCRIPT" "$ORIGINAL_SOURCE" -o "$NORMALIZED_JSONL"; then
      echo "  ${C_RED}Could not auto-detect that file's format.${C_RESET}"
      echo "  Make sure it is an exported chat file (.jsonl, .json, or .md)."
      continue
    fi
  fi
  rm -f "$LIST_JSON"

  "$PYTHON_BIN" - "$NORMALIZED_JSONL" <<'PY'
import json, sys
s = json.loads(open(sys.argv[1], encoding="utf-8").read().splitlines()[0])
print(f"  Loaded successfully: platform={s.get('source_platform', 'unknown')}, "
      f"messages={len(s.get('messages', []))}, session_id={s.get('session_id', 'unknown')}")
if s.get("timestamps_synthetic"):
    print("  Note: This file did not include dates/times, so spacing was estimated by message order.")
PY
  break
done

# ==============================================================================
# SECTION 2: Companion Health Checkup (Drift Detector)
# ==============================================================================

section_header "2" "Companion Health Checkup"

echo "  This step checks your thread for mechanical signs of context fatigue:"
echo "  shrinking memory room, rising loops, tool thrashing, and hidden reasoning"
echo "  stutter — using pure math (no AI calls)."
echo ""

if [[ "$IS_DEMO" -eq 0 ]]; then
  if ask_yes_no "Did you ask your companion to avoid a specific symbol or phrase (like em-dashes —)?" "n"; then
    printf "  Enter the exact symbol or phrase to watch for (default: —): "
    IFS= read -r RULE_PAT || RULE_PAT=""
    [[ -z "$RULE_PAT" ]] && RULE_PAT="—"

    printf "  Roughly what date did you set that rule? (YYYY-MM-DD, Enter for whole chat): "
    IFS= read -r RULE_SINCE || RULE_SINCE=""
    RULE_SINCE="$(printf '%s' "$RULE_SINCE" | tr -d '[:space:]')"
    [[ -z "$RULE_SINCE" ]] && RULE_SINCE="0000-00-00"

    CONSTRAINTS_JSON="$OUT_DIR/constraints.json"
    "$PYTHON_BIN" - "$CONSTRAINTS_JSON" "$RULE_PAT" "$RULE_SINCE" <<'PY'
import json, re, sys
out_path, pat, since = sys.argv[1], sys.argv[2], sys.argv[3]
entry = [{"name": "custom_style_rule", "pattern": re.escape(pat), "since": since, "role": "assistant"}]
with open(out_path, "w", encoding="utf-8") as f:
    json.dump(entry, f, indent=2, ensure_ascii=False)
PY
    echo "  ${C_GREEN}Added style watchlist rule.${C_RESET}"
  fi
fi

echo ""
echo "  Running checkup..."

DETECTOR_ARGS=(--tz-offset "$TZ_OFFSET")
if [[ -n "$CONSTRAINTS_JSON" ]]; then
  DETECTOR_ARGS+=(--constraints "$CONSTRAINTS_JSON")
fi

# 1. Full human-readable report saved to disk
"$PYTHON_BIN" "$DETECTOR_SCRIPT" "$NORMALIZED_JSONL" \
  --all-days \
  ${DETECTOR_ARGS[@]+"${DETECTOR_ARGS[@]}"} \
  --json-out "$DRIFT_REPORT_JSON" >"$HEALTH_REPORT_TXT"

# 2. Compact live JSON (capture exit code 0/1/2 safely under set -e)
live_rc=0
"$PYTHON_BIN" "$DETECTOR_SCRIPT" "$NORMALIZED_JSONL" \
  --mode live \
  --exit-code \
  ${DETECTOR_ARGS[@]+"${DETECTOR_ARGS[@]}"} >"$DRIFT_LIVE_JSON" || live_rc=$?

if [[ "$live_rc" -gt 2 ]]; then
  echo "  ${C_RED}The health checkup hit an unexpected error (exit code ${live_rc}).${C_RESET}"
  exit "$live_rc"
fi

# Render a plain-English Checkup Card from drift-live.json
"$PYTHON_BIN" - "$DRIFT_LIVE_JSON" "$C_GREEN" "$C_YELLOW" "$C_RED" "$C_BOLD" "$C_RESET" <<'PY'
import json, sys

data = json.load(open(sys.argv[1], encoding="utf-8"))
c_green, c_yellow, c_red, c_bold, c_reset = sys.argv[2:7]

band = data.get("band", "GREEN")
score = data.get("score", 0)
as_of = data.get("as_of_day", "unknown")
active_days = data.get("active_days", 0)
reasons = data.get("reasons") or []
cs = data.get("compaction_status") or {}
ms = data.get("milestones") or {}

def explain_reason(r: str) -> str:
    if r.startswith("warmup_day"):
        return "Early warmup period (first 3 active days — still learning your normal pace)."
    if r.startswith("compactions_7d"):
        return "Memory compression fired repeatedly in the last 7 days."
    if r.startswith("runway_collapse"):
        return "Usable conversation space between compressions shrank below half its starting size."
    if r.startswith("vol_sustained"):
        return "Daily message volume stayed unusually high across multiple days."
    if r.startswith("corr_sustained") or r.startswith("corr_spike"):
        return "You had to remind or correct your companion more often than usual."
    if r.startswith("apology"):
        return "Your companion apologized or self-corrected repeatedly."
    if r.startswith("win_loop"):
        return "Replies began repeating earlier messages or restating the same plan."
    if r.startswith("abab_tool"):
        return "Background tools got stuck alternating back and forth without progress."
    if r.startswith("stutter_severe"):
        return "Hidden reasoning traces showed severe word-stutter or formatting collapse."
    if r.startswith("stutter_rel"):
        return "Hidden reasoning traces started stuttering above this thread's normal baseline."
    if r.startswith("constraints"):
        return "Your tracked style preference was repeatedly ignored."
    return r

color = {"GREEN": c_green, "YELLOW": c_yellow, "RED": c_red}.get(band, "")
verdict = {
    "GREEN":  "STEADY — This thread looks healthy. No restart needed right now.",
    "YELLOW": "EARLY FATIGUE — Mild drift signs are showing up. Good time to save a fresh handoff.",
    "RED":    "HIGH STRAIN — Strong context fatigue or looping detected. Starting a fresh thread is recommended.",
}.get(band, band)

print("")
print(f"  {c_bold}Status:{c_reset} {color}{c_bold}{band}{c_reset}  (score: {score} | active days: {active_days} | latest day: {as_of})")
print(f"  {color}{verdict}{c_reset}")
print("")

if reasons:
    print(f"  {c_bold}What we noticed:{c_reset}")
    for r in reasons:
        print(f"    - {explain_reason(r)}  [{r}]")
else:
    print("  What we noticed: No drift warning signs triggered on the latest day.")

if cs.get("total_events", 0) > 0:
    rr = cs.get("runway_ratio")
    rr_txt = f"{rr:.2f}x of starting space" if isinstance(rr, (int, float)) else "n/a"
    print("")
    print(f"  {c_bold}Memory compressions detected:{c_reset} {cs['total_events']} total "
          f"({cs.get('trailing_7d_events', 0)} in last 7 days | latest runway: {rr_txt})")

if ms.get("first_yellow_day") or ms.get("first_red_day"):
    print(f"  {c_bold}Timeline milestones:{c_reset} "
          f"first YELLOW = {ms.get('first_yellow_day') or 'none'} | "
          f"first RED = {ms.get('first_red_day') or 'none'}")
PY

echo ""
echo "  ${C_DIM}Full day-by-day table saved to: ${HEALTH_REPORT_TXT}${C_RESET}"

# ==============================================================================
# SECTION 3: Build a Safe Handoff Document (HANDOFF.md)
# ==============================================================================

section_header "3" "Build a Safe Handoff for a Fresh Thread"

echo "  Why not ask the old thread to write its own goodbye summary?"
echo "  Because a tired or looping thread can accidentally invent memories or"
echo "  carry broken habits into the new chat."
echo ""
echo "  This tool builds ${C_BOLD}HANDOFF.md${C_RESET} safely from the outside:"
echo "    - ${C_GREEN}[verified]${C_RESET}   Your persona notes/files from disk + exact checkup stats"
echo "    - ${C_CYAN}[reported]${C_RESET}   Your own recent messages from the end of the thread"
echo "    - ${C_YELLOW}[hypothesis]${C_RESET} Recent companion replies (all hidden stutter stripped out)"
echo ""

HANDOFF_BUILT=0
HANDOFF_MD="$OUT_DIR/HANDOFF.md"
HANDOFF_JSON="$OUT_DIR/handoff.json"
HANDOFF_STATE="$OUT_DIR/handoff.state.json"

DEFAULT_HANDOFF="y"
if ask_yes_no "Build a clean HANDOFF.md now?" "$DEFAULT_HANDOFF"; then
  KERNEL_ARGS=()
  echo ""
  echo "  Do you have any persona sheets, character notes, or memory files (.md, .txt, .json)"
  echo "  that you want carried over as ${C_GREEN}[verified]${C_RESET} ground truth?"
  echo "  ${C_DIM}(Drag and drop one file or folder at a time, or just press Enter to skip.)${C_RESET}"
  echo ""

  while true; do
    printf "  Persona / memory file or folder (Enter when done): "
    IFS= read -r K_RAW || break
    if [[ -z "$(printf '%s' "$K_RAW" | tr -d '[:space:]')" ]]; then
      break
    fi
    K_CLEAN="$(clean_path "$K_RAW")"
    if [[ -e "$K_CLEAN" ]]; then
      KERNEL_ARGS+=(--kernel "$K_CLEAN")
      echo "    ${C_GREEN}Added:${C_RESET} $K_CLEAN"
    else
      echo "    ${C_YELLOW}Not found:${C_RESET} $K_CLEAN (skipping; try dragging again or press Enter)"
    fi
  done

  echo ""
  printf "  How many recent messages from the end of the thread should we include? [12]: "
  IFS= read -r TAIL_TURNS || TAIL_TURNS=""
  TAIL_TURNS="$(printf '%s' "$TAIL_TURNS" | tr -d '[:space:]')"
  if ! [[ "$TAIL_TURNS" =~ ^[0-9]+$ ]]; then
    TAIL_TURNS="12"
  fi

  echo ""
  echo "  Building HANDOFF.md..."
  "$PYTHON_BIN" "$BUILDER_SCRIPT" "$NORMALIZED_JSONL" \
    ${KERNEL_ARGS[@]+"${KERNEL_ARGS[@]}"} \
    --drift-live "$DRIFT_LIVE_JSON" \
    --tail-turns "$TAIL_TURNS" \
    --md-out "$HANDOFF_MD" \
    --json-out "$HANDOFF_JSON" \
    --state-file "$HANDOFF_STATE" \
    --force

  HANDOFF_BUILT=1
  echo ""
  echo "  ${C_GREEN}${C_BOLD}Your safe handoff is ready:${C_RESET} ${HANDOFF_MD}"
  echo "  ${C_BOLD}How to use it:${C_RESET}"
  echo "    1. Open a brand-new thread with your companion."
  echo "    2. Open ${HANDOFF_MD}, review it (and tweak anything you want), and paste"
  echo "       or attach it as your opening message."
  echo "    3. Tell them: \"Our old thread got tired — here is our clean handoff to"
  echo "       pick up right where we left off.\""
fi

# ==============================================================================
# SECTION 4: Optional Privacy-Scrubbed Copy for Sharing
# ==============================================================================

section_header "4" "Privacy Scrubber (Optional — Only If Sharing for Help)"

echo "  If you ever want to share a broken thread with developers or a community"
echo "  forum, this creates a scrambled copy where every private word, name, link,"
echo "  and date is replaced — while keeping the exact math intact."
echo ""

SANITIZED_JSONL="$OUT_DIR/safe-to-share.jsonl"
SANITIZED_BUILT=0

if ask_yes_no "Create a privacy-scrubbed copy (safe-to-share.jsonl)?" "n"; then
  echo ""
  san_rc=0
  "$PYTHON_BIN" "$SANITIZER_SCRIPT" "$NORMALIZED_JSONL" -o "$SANITIZED_JSONL" || san_rc=$?
  if [[ "$san_rc" -eq 0 ]]; then
    SANITIZED_BUILT=1
    echo "  ${C_GREEN}Privacy audit passed!${C_RESET} Safe copy saved to: ${SANITIZED_JSONL}"
  elif [[ "$san_rc" -eq 3 ]]; then
    echo "  ${C_RED}Safety stop:${C_RESET} The leak audit detected a possible leftover personal detail"
    echo "  and refused to write the file so your privacy stays protected."
  else
    echo "  ${C_RED}Sanitizer exited with code ${san_rc}.${C_RESET}"
  fi
fi

# ==============================================================================
# SECTION 5: Optional Gentle Background Checkups (Watcher)
# ==============================================================================

section_header "5" "Gentle Background Checkups (Optional)"

echo "  You can also have this kit quietly check your active session folder in"
echo "  the background so a fresh HANDOFF.md is always waiting if a thread ever"
echo "  starts getting tired. It NEVER auto-resets or interrupts your chat."
echo ""

if ask_yes_no "Run a quick background-watcher test and get a copy-paste schedule line?" "n"; then
  WATCH_OUT="$OUT_DIR/watch-preview"
  mkdir -p "$WATCH_OUT"
  echo ""
  echo "  Testing watcher on your loaded session (one-time safe dry run)..."
  watch_rc=0
  "$PYTHON_BIN" "$WATCHER_SCRIPT" \
    --session-file "$NORMALIZED_JSONL" \
    --out-dir "$WATCH_OUT" \
    --tz-offset "$TZ_OFFSET" \
    --exit-code >"$WATCH_OUT/preview-status.json" || watch_rc=$?

  if [[ "$watch_rc" -le 2 ]]; then
    echo "  ${C_GREEN}Watcher test succeeded!${C_RESET} (band exit code: ${watch_rc})"
    echo ""
    WATCH_TARGET="$ORIGINAL_SOURCE"
    WATCH_FLAG="--session-file"
    if [[ "$IS_DEMO" -eq 0 ]]; then
      echo "  To watch a live folder automatically (like your Hermes sessions folder),"
      echo "  you can point it at the folder with --sessions-dir instead of one file."
    fi
    echo ""
    echo "  ${C_BOLD}Copy-paste schedule line (runs every 15 minutes on Linux/macOS):${C_RESET}"
    echo ""
    echo "  ${C_CYAN}*/15 * * * * DRIFT_TOOLS_DIR=\"${SCRIPT_DIR}\" $(command -v "$PYTHON_BIN") \"${WATCHER_SCRIPT}\" ${WATCH_FLAG} \"${WATCH_TARGET}\" --out-dir \"${HOME}/drift-watch\" --tz-offset ${TZ_OFFSET} --every-n-turns 10 --remind-hours 12 > \"${HOME}/drift-watch/last-check.json\" 2>> \"${HOME}/drift-watch/watcher.log\"${C_RESET}"
    echo ""
    echo "  ${C_DIM}To enable it later: run 'crontab -e', paste that line at the bottom, and save.${C_RESET}"
    echo "  ${C_DIM}(Nothing on your system schedule was modified automatically.)${C_RESET}"
  else
    echo "  ${C_YELLOW}Watcher test returned code ${watch_rc}; check ${WATCH_OUT}/preview-status.json.${C_RESET}"
  fi
fi

# ==============================================================================
# SECTION 6: Final Summary
# ==============================================================================

section_header "6" "All Done — Where Your Files Are"

echo "  Everything from this session is saved inside:"
echo "    ${C_BOLD}${OUT_DIR}${C_RESET}"
echo ""
echo "    - ${C_BOLD}health-report.txt${C_RESET}   Day-by-day checkup table"
echo "    - ${C_BOLD}drift-live.json${C_RESET}     Latest GREEN / YELLOW / RED summary"
if [[ "$HANDOFF_BUILT" -eq 1 ]]; then
  echo "    - ${C_GREEN}${C_BOLD}HANDOFF.md${C_RESET}          Open this file to start a fresh, clean thread"
fi
if [[ "$SANITIZED_BUILT" -eq 1 ]]; then
  echo "    - ${C_BOLD}safe-to-share.jsonl${C_RESET} Privacy-scrubbed copy for bug reports"
fi
echo ""
if [[ "$IS_DEMO" -eq 0 ]]; then
  echo "  ${C_GREEN}Your original file was never modified:${C_RESET} ${ORIGINAL_SOURCE}"
else
  echo "  ${C_DIM}That was a practice run! Run ./drift-kit.sh again anytime with your own export.${C_RESET}"
fi
echo ""
