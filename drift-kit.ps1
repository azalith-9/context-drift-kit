# ==============================================================================
# drift-kit.ps1 — Guided, Non-Technical Walkthrough for Context Drift Kit (v1.0)
#
# Native Windows companion to drift-kit.sh (Windows PowerShell 5.1 & PowerShell 7+).
#   - Read-only on your original chat exports
#   - Advisory only: NEVER edits, deletes, or resets a live conversation
#   - 100% local (zero internet, Python 3.10+ stdlib only)
#
# Usage:
#   powershell -ExecutionPolicy Bypass -File .\drift-kit.ps1
# ==============================================================================

$ErrorActionPreference = "Continue"

# Force UTF-8 across console + Python subprocesses (prevents cp1252 mojibake on PS 5.1)
[Console]::InputEncoding  = New-Object System.Text.UTF8Encoding($false)
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
$OutputEncoding           = New-Object System.Text.UTF8Encoding($false)
$env:PYTHONUTF8           = "1"
$env:PYTHONIOENCODING     = "utf-8"

$ScriptDir = if ($PSScriptRoot) { $PSScriptRoot } else { Split-Path -Parent $MyInvocation.MyCommand.Path }
$env:DRIFT_TOOLS_DIR = $ScriptDir
$Utf8NoBom = New-Object System.Text.UTF8Encoding($false)

# --- UI & File Helpers ---

function Write-Utf8NoBom {
    param([string]$Path, [string]$Content)
    $parent = Split-Path -Parent $Path
    if ($parent -and -not (Test-Path -LiteralPath $parent)) {
        New-Item -ItemType Directory -Force -Path $parent | Out-Null
    }
    [System.IO.File]::WriteAllText($Path, $Content, $Utf8NoBom)
}

function Show-Banner {
    Write-Host ""
    Write-Host "======================================================================" -ForegroundColor Cyan
    Write-Host "  Context Drift Kit — Guided Companion Checkup & Safe Handoff Wizard" -ForegroundColor Cyan
    Write-Host "======================================================================" -ForegroundColor Cyan
    Write-Host ""
    Write-Host "  Safety promise:" -ForegroundColor Green
    Write-Host "    - Your original chat export is NEVER edited or deleted."
    Write-Host "    - Nothing here ever resets or interrupts a live thread."
    Write-Host "    - Everything runs 100% locally on your computer (zero internet)."
    Write-Host ""
}

function Show-Section {
    param([string]$Num, [string]$Title)
    Write-Host ""
    Write-Host "----------------------------------------------------------------------" -ForegroundColor Cyan
    Write-Host "  SECTION ${Num}: ${Title}" -ForegroundColor Cyan
    Write-Host "----------------------------------------------------------------------" -ForegroundColor Cyan
    Write-Host ""
}

function Ask-YesNo {
    param([string]$Prompt, [string]$Default = "n")
    $hint = if ($Default -eq "y") { "[Y/n]" } else { "[y/N]" }
    while ($true) {
        $reply = Read-Host "  $Prompt $hint"
        if ($null -eq $reply) { $reply = "" }
        $norm = $reply.Trim().ToLowerInvariant()
        if ($norm -eq "") { $norm = $Default }
        switch ($norm) {
            "y"   { return $true }
            "yes" { return $true }
            "n"   { return $false }
            "no"  { return $false }
            default { Write-Host "  Please type y (yes) or n (no)." -ForegroundColor Yellow }
        }
    }
}

# Clean up dragged-and-dropped file paths from File Explorer / Windows Terminal / VS Code
function Clean-UserPath {
    param([string]$Raw)
    if ($null -eq $Raw) { return "" }
    $s = $Raw.Trim()
    if ($s -match '^&\s+(.+)$') {
        $s = $Matches[1].Trim()
    }
    if ($s.Length -ge 2 -and $s.StartsWith("'") -and $s.EndsWith("'")) {
        $s = $s.Substring(1, $s.Length - 2).Replace("''", "'").Trim()
    } elseif ($s.Length -ge 2 -and $s.StartsWith('"') -and $s.EndsWith('"')) {
        $s = $s.Substring(1, $s.Length - 2).Trim()
    }
    $s = [Environment]::ExpandEnvironmentVariables($s)
    if ($s -eq "~") {
        $s = $HOME
    } elseif ($s.StartsWith("~/") -or $s.StartsWith("~\")) {
        $s = Join-Path $HOME $s.Substring(2)
    }
    if ($s -and (Test-Path -LiteralPath $s)) {
        return (Get-Item -LiteralPath $s).FullName
    }
    return $s
}

# Find a real Python 3.10+ interpreter (skips the Windows Store stub)
function Find-Python310 {
    $candidates = @(
        @{ Exe = "py";      Prefix = @("-3") },
        @{ Exe = "python";  Prefix = @() },
        @{ Exe = "python3"; Prefix = @() }
    )
    foreach ($c in $candidates) {
        if (-not (Get-Command $c.Exe -ErrorAction SilentlyContinue)) { continue }
        try {
            $verCheck = & $c.Exe @($c.Prefix) -c "import sys; print(sys.executable) if sys.version_info >= (3, 10) else sys.exit(1)" 2>$null
            if ($LASTEXITCODE -eq 0 -and $verCheck) {
                $realExe = ($verCheck | Select-Object -Last 1).Trim()
                if ($realExe -and (Test-Path -LiteralPath $realExe)) {
                    return @{ Exe = $realExe; Prefix = @() }
                }
                return $c
            }
        } catch {
            continue
        }
    }
    return $null
}

function Invoke-Py {
    param([string[]]$Arguments)
    $allArgs = @($script:PyPrefix) + @($Arguments)
    $output = & $script:PyExe @allArgs
    return @{
        ExitCode = $LASTEXITCODE
        Lines    = @($output)
        Text     = (@($output) -join "`n")
    }
}

# ==============================================================================
# PREFLIGHT: Verify Python & Toolkit Scripts
# ==============================================================================

$pyInfo = Find-Python310
if ($null -eq$pyInfo) {
    Write-Host "Python 3.10 or newer was not found on this computer." -ForegroundColor Red
    Write-Host "Install Python from https://www.python.org/downloads/ (check 'Add python.exe to PATH') and try again."
    exit 1
}
$script:PyExe    =$pyInfo.Exe
$script:PyPrefix =$pyInfo.Prefix

$DetectorScript = Join-Path$ScriptDir "drift_detector.py"
if (-not (Test-Path -LiteralPath $DetectorScript)) {
    $DetectorScript = Join-Path$ScriptDir "drift_detector_v12.py"
}
if (-not (Test-Path -LiteralPath $DetectorScript)) {
    Write-Host "Could not find drift_detector.py next to drift-kit.ps1." -ForegroundColor Red
    exit 1
}

$AdaptersScript  = Join-Path$ScriptDir "adapters.py"
$BuilderScript   = Join-Path$ScriptDir "handoff_builder.py"
$SanitizerScript = Join-Path$ScriptDir "sanitize_export.py"
$WatcherScript   = Join-Path$ScriptDir "drift_watcher.py"
$GeneratorScript = Join-Path$ScriptDir "generate_synthetic_corpus.py"

foreach ($req in @($AdaptersScript, $BuilderScript,$SanitizerScript, $WatcherScript,$GeneratorScript)) {
    if (-not (Test-Path -LiteralPath $req)) {
        Write-Host ("Missing required file: " + (Split-Path -Leaf $req)) -ForegroundColor Red
        Write-Host "Make sure drift-kit.ps1 sits in the same folder as the Python scripts."
        exit 1
    }
}

$TzOffset = [Math]::Round([System.TimeZoneInfo]::Local.GetUtcOffset([DateTime]::Now).TotalHours, 2)
$TzOffsetStr =$TzOffset.ToString([System.Globalization.CultureInfo]::InvariantCulture)

$RunStamp = Get-Date -Format "yyyyMMdd_HHmmss"
$OutDir   = Join-Path (Join-Path (Get-Location).Path "drift-kit-output") $RunStamp
New-Item -ItemType Directory -Force -Path $OutDir | Out-Null

$NormalizedJsonl = Join-Path$OutDir "normalized.jsonl"
$DriftLiveJson   = Join-Path$OutDir "drift-live.json"
$DriftReportJson = Join-Path$OutDir "drift-report.json"
$HealthReportTxt = Join-Path$OutDir "health-report.txt"
$ConstraintsJson = ""
$OriginalSource  = ""
$IsDemo          =$false

Show-Banner
Write-Host "  Detected local timezone offset: UTC${TzOffsetStr}" -ForegroundColor DarkGray
Write-Host "  This run's results will be saved in: ${OutDir}" -ForegroundColor DarkGray

# ==============================================================================
# SECTION 1: Load & Prepare Your Chat Export
# ==============================================================================

Show-Section "1" "Load Your Chat Export"

Write-Host "  Supported exports (auto-detected):"
Write-Host "    - Hermes Agent (.jsonl or /save .json)"
Write-Host "    - OpenClaw (.jsonl, .jsonl.reset.*, .jsonl.deleted.*)"
Write-Host "    - Claude Code (.jsonl)"
Write-Host "    - ChatGPT (conversations.json)"
Write-Host "    - Cursor (Composer .json or exported .md)"
Write-Host ""
Write-Host "  Tip: Drag and drop your file straight into this PowerShell window," -ForegroundColor White
Write-Host "  or type 'demo' to try a safe 60-day practice example first."
Write-Host ""

while ($true) {$rawInput = Read-Host "  Path to your chat export (or 'demo')"
    if ($null -eq$rawInput) { exit 0 }
    $rawLow =$rawInput.Trim().ToLowerInvariant()

    if ($rawLow -eq "demo") {
        $IsDemo =$true
        Write-Host ""
        Write-Host "  Generating a safe 60-day fictional practice session..."
        $demoDir = Join-Path$OutDir "demo"
        $genRes = Invoke-Py @($GeneratorScript, "--seed", "42", "--out-dir", $demoDir)
        if ($genRes.ExitCode -ne 0) {
            Write-Host "  Could not generate demo session." -ForegroundColor Red
            exit 1
        }
        $OriginalSource = Join-Path$demoDir "synthetic-labeled-death.jsonl"
        Copy-Item -LiteralPath $OriginalSource -Destination$NormalizedJsonl -Force
        $ConstraintsJson = Join-Path$demoDir "synthetic-constraints.json"
        Write-Host "  Practice session ready!" -ForegroundColor Green
        break
    }

    if ($rawLow -eq "") {
        Write-Host "  Please drag a file here, paste a path, or type 'demo'." -ForegroundColor Yellow
        continue
    }

    $cleanedPath = Clean-UserPath$rawInput
    if (-not (Test-Path -LiteralPath $cleanedPath -PathType Leaf)) {
        Write-Host "  Could not find a file at: $cleanedPath" -ForegroundColor Yellow
        Write-Host "  Try dragging the file directly into this window and pressing Enter."
        continue
    }

    $OriginalSource =$cleanedPath
    Write-Host ""
    Write-Host "  Checking export format..."

    $listOut = &$script:PyExe @($script:PyPrefix)$AdaptersScript $OriginalSource --list 2>$null
    $listRc  =$LASTEXITCODE

    if ($listRc -eq 0 -and$listOut) {
        $items = @((@($listOut) -join "`n") | ConvertFrom-Json)
        if ($items.Count -gt 1) {
            Write-Host "  Found $($items.Count) conversations in this export:" -ForegroundColor White
            Write-Host ""
            $shown = [Math]::Min($items.Count, 30)
            for ($i = 0; $i -lt $shown; $i++) {
                $it = $items[$i]
                $label = if ($it.title) { [string]$it.title } elseif ($it.id) { [string]$it.id } else { "Session $($i + 1)" }
                if ($label.Length -gt 52) { $label = $label.Substring(0, 52) }
                $extra = if ($it.create_time) { [string]$it.create_time } elseif ($it.source) { [string]$it.source } else { "" }
                $cnt   = if ($it.message_count) { "$($it.message_count) items" } elseif ($it.node_count) { "$($it.node_count) items" } else { "" }
                $meta  = (@($extra, $cnt) | Where-Object { $_ -ne "" }) -join " | "
                $numStr = "{0,2}" -f ($i + 1)
                if ($meta) { Write-Host "    ${numStr}) ${label}  (${meta})" } else { Write-Host "    ${numStr}) ${label}" }
            }
            if ($items.Count -gt 30) {
                Write-Host "    ... ($($items.Count - 30) more; you can still enter any number up to $($items.Count))"
            }
            Write-Host ""
            $pickIdx = 0
            while ($true) {
                $pickRaw = Read-Host "  Which conversation number would you like to check? [1-$($items.Count)]"
                $pickNum = 0
                if ([int]::TryParse($pickRaw.Trim(), [ref]$pickNum) -and $pickNum -ge 1 -and $pickNum -le $items.Count) {
                    $pickIdx = $pickNum - 1
                    break
                }
                Write-Host "  Please enter a number between 1 and $($items.Count)." -ForegroundColor Yellow
            }
            $convRes = Invoke-Py @($AdaptersScript, $OriginalSource, "--index", "$pickIdx", "-o", $NormalizedJsonl)
            if ($convRes.ExitCode -ne 0) {
                Write-Host "  Could not convert that conversation. Try another file." -ForegroundColor Red
                continue
            }
        } else {
            $convRes = Invoke-Py @($AdaptersScript, $OriginalSource, "-o", $NormalizedJsonl)
            if ($convRes.ExitCode -ne 0) {
                Write-Host "  Could not read that export format. Try another file." -ForegroundColor Red
                continue
            }
        }
    } else {
        $convRes = Invoke-Py @($AdaptersScript, $OriginalSource, "-o", $NormalizedJsonl)
        if ($convRes.ExitCode -ne 0) {
            Write-Host "  Could not auto-detect that file's format." -ForegroundColor Red
            Write-Host "  Make sure it is an exported chat file (.jsonl, .json, or .md)."
            continue
        }
    }

    $firstLine = [System.IO.File]::ReadLines($NormalizedJsonl, $Utf8NoBom) | Select-Object -First 1
    $normObj = $firstLine | ConvertFrom-Json
    $msgCount = @($normObj.messages).Count
    Write-Host "  Loaded successfully: platform=$($normObj.source_platform), messages=${msgCount}, session_id=$($normObj.session_id)" -ForegroundColor Green
    if ($normObj.timestamps_synthetic) {
        Write-Host "  Note: This file did not include dates/times, so spacing was estimated by message order." -ForegroundColor Yellow
    }
    break
}

# ==============================================================================
# SECTION 2: Companion Health Checkup (Drift Detector)
# ==============================================================================

Show-Section "2" "Companion Health Checkup"

Write-Host "  This step checks your thread for mechanical signs of context fatigue:"
Write-Host "  shrinking memory room, rising loops, tool thrashing, and hidden reasoning"
Write-Host "  stutter — using pure math (no AI calls)."
Write-Host ""

if (-not $IsDemo) {
    if (Ask-YesNo "Did you ask your companion to avoid a specific symbol or phrase (like em-dashes —)?" "n") {
        $rulePat = Read-Host "  Enter the exact symbol or phrase to watch for (Enter for —)"
        if ([string]::IsNullOrEmpty($rulePat)) { $rulePat = [char]0x2014 }
        $ruleSince = Read-Host "  Roughly what date did you set that rule? (YYYY-MM-DD, Enter for whole chat)"
        $ruleSince = if ($ruleSince) { $ruleSince.Trim() } else { "" }
        if ($ruleSince -eq "") { $ruleSince = "0000-00-00" }

        $ConstraintsJson = Join-Path $OutDir "constraints.json"
        $escapedPat = [regex]::Escape($rulePat)
        $rulePayload = ConvertTo-Json -InputObject @(@{
            name    = "custom_style_rule"
            pattern = $escapedPat
            since   = $ruleSince
            role    = "assistant"
        }) -Depth 3
        Write-Utf8NoBom -Path $ConstraintsJson -Content ($rulePayload + "`n")
        Write-Host "  Added style watchlist rule." -ForegroundColor Green
    }
}

Write-Host ""
Write-Host "  Running checkup..."

$detectorExtra = @("--tz-offset", $TzOffsetStr)
if ($ConstraintsJson -ne "") {
    $detectorExtra += @("--constraints", $ConstraintsJson)
}

# 1. Full human-readable report saved to disk
$repRes = Invoke-Py (@($DetectorScript,$NormalizedJsonl, "--all-days", "--json-out", $DriftReportJson) +$detectorExtra)
if ($repRes.ExitCode -ne 0) {
    Write-Host "  The full checkup report hit an unexpected error (exit code $($repRes.ExitCode))." -ForegroundColor Red
    exit $repRes.ExitCode
}
Write-Utf8NoBom -Path $HealthReportTxt -Content ($repRes.Text + "`n")

# 2. Compact live JSON (exit code 0=GREEN, 1=YELLOW, 2=RED)
$liveRes = Invoke-Py (@($DetectorScript, $NormalizedJsonl, "--mode", "live", "--exit-code") + $detectorExtra)
if ($liveRes.ExitCode -gt 2) {
    Write-Host "  The health checkup hit an unexpected error (exit code $($liveRes.ExitCode))." -ForegroundColor Red
    exit $liveRes.ExitCode
}
Write-Utf8NoBom -Path $DriftLiveJson -Content ($liveRes.Text + "`n")

function Explain-DriftReason {
    param([string]$Reason)
    if ($Reason.StartsWith("warmup_day"))      { return "Early warmup period (first 3 active days — still learning your normal pace)." }
    if ($Reason.StartsWith("compactions_7d"))  { return "Memory compression fired repeatedly in the last 7 days." }
    if ($Reason.StartsWith("runway_collapse")) { return "Usable conversation space between compressions shrank below half its starting size." }
    if ($Reason.StartsWith("vol_sustained"))   { return "Daily message volume stayed unusually high across multiple days." }
    if ($Reason.StartsWith("corr_sustained") -or $Reason.StartsWith("corr_spike")) { return "You had to remind or correct your companion more often than usual." }
    if ($Reason.StartsWith("apology"))         { return "Your companion apologized or self-corrected repeatedly." }
    if ($Reason.StartsWith("win_loop"))        { return "Replies began repeating earlier messages or restating the same plan." }
    if ($Reason.StartsWith("abab_tool"))       { return "Background tools got stuck alternating back and forth without progress." }
    if ($Reason.StartsWith("stutter_severe"))  { return "Hidden reasoning traces showed severe word-stutter or formatting collapse." }
    if ($Reason.StartsWith("stutter_rel"))     { return "Hidden reasoning traces started stuttering above this thread's normal baseline." }
    if ($Reason.StartsWith("constraints"))     { return "Your tracked style preference was repeatedly ignored." }
    return $Reason
}

$live = $liveRes.Text \vert{} ConvertFrom-Json$band = if ($live.band) { [string]$live.band } else { "GREEN" }
$bandColor = switch ($band) {
    "GREEN"  { "Green" }
    "YELLOW" { "Yellow" }
    "RED"    { "Red" }
    default  { "White" }
}
$verdict = switch ($band) {
    "GREEN"  { "STEADY — This thread looks healthy. No restart needed right now." }
    "YELLOW" { "EARLY FATIGUE — Mild drift signs are showing up. Good time to save a fresh handoff." }
    "RED"    { "HIGH STRAIN — Strong context fatigue or looping detected. Starting a fresh thread is recommended." }
    default  { $band }
}

Write-Host ""
Write-Host "  Status: $band  (score:$($live.score) \vert{} active days:$($live.active_days) \vert{} latest day:$($live.as_of_day))" -ForegroundColor $bandColor
Write-Host "  $verdict" -ForegroundColor $bandColor
Write-Host ""

$reasons = @($live.reasons) \vert{} Where-Object {$_ }
if ($reasons.Count -gt 0) {
    Write-Host "  What we noticed:" -ForegroundColor White
    foreach ($r in$reasons) {
        Write-Host ("    - " + (Explain-DriftReason $r) + "  [$r]")
    }
} else {
    Write-Host "  What we noticed: No drift warning signs triggered on the latest day."
}

if ($live.compaction_status -and $live.compaction_status.total_events -gt 0) {$cs = $live.compaction_status$rrTxt = if ($null -ne$cs.runway_ratio) { "{0:F2}x of starting space" -f [double]$cs.runway_ratio } else { "n/a" }
    Write-Host ""
    Write-Host "  Memory compressions detected: $($cs.total_events) total ($($cs.trailing_7d_events) in last 7 days \vert{} latest runway:$rrTxt)"
}

if ($live.milestones -and ($live.milestones.first_yellow_day -or $live.milestones.first_red_day)) {$fy = if ($live.milestones.first_yellow_day) {$live.milestones.first_yellow_day } else { "none" }
    $fr = if ($live.milestones.first_red_day)    {$live.milestones.first_red_day }    else { "none" }
    Write-Host "  Timeline milestones: first YELLOW = $fy \vert{} first RED =$fr"
}

Write-Host ""
Write-Host "  Full day-by-day table saved to: $HealthReportTxt" -ForegroundColor DarkGray

# ==============================================================================
# SECTION 3: Build a Safe Handoff Document (HANDOFF.md)
# ==============================================================================

Show-Section "3" "Build a Safe Handoff for a Fresh Thread"

Write-Host "  Why not ask the old thread to write its own goodbye summary?"
Write-Host "  Because a tired or looping thread can accidentally invent memories or"
Write-Host "  carry broken habits into the new chat."
Write-Host ""
Write-Host "  This tool builds HANDOFF.md safely from the outside:"
Write-Host "    - [verified]   Your persona notes/files from disk + exact checkup stats" -ForegroundColor Green
Write-Host "    - [reported]   Your own recent messages from the end of the thread" -ForegroundColor Cyan
Write-Host "    - [hypothesis] Recent companion replies (all hidden stutter stripped out)" -ForegroundColor Yellow
Write-Host ""

$HandoffBuilt =$false
$HandoffMd    = Join-Path$OutDir "HANDOFF.md"
$HandoffJson  = Join-Path$OutDir "handoff.json"
$HandoffState = Join-Path$OutDir "handoff.state.json"

if (Ask-YesNo "Build a clean HANDOFF.md now?" "y") {
    $kernelArgs = @()
    Write-Host ""
    Write-Host "  Do you have any persona sheets, character notes, or memory files (.md, .txt, .json)"
    Write-Host "  that you want carried over as [verified] ground truth?"
    Write-Host "  (Drag and drop one file or folder at a time, or just press Enter to skip.)" -ForegroundColor DarkGray
    Write-Host ""

    while ($true) {$kRaw = Read-Host "  Persona / memory file or folder (Enter when done)"
        if ($null -eq $kRaw -or$kRaw.Trim() -eq "") { break }
        $kClean = Clean-UserPath$kRaw
        if (Test-Path -LiteralPath $kClean) {
            $kernelArgs += @("--kernel", $kClean)
            Write-Host "    Added: $kClean" -ForegroundColor Green
        } else {
            Write-Host "    Not found: $kClean (skipping; try dragging again or press Enter)" -ForegroundColor Yellow
        }
    }

    Write-Host ""
    $tailRaw = Read-Host "  How many recent messages from the end of the thread should we include? [12]"
    $tailTurns = 12$parsedTail = 0
    if ($tailRaw -and [int]::TryParse($tailRaw.Trim(), [ref]$parsedTail) -and$parsedTail -ge 0) {
        $tailTurns =$parsedTail
    }

    Write-Host ""
    Write-Host "  Building HANDOFF.md..."
    $buildArgs = @($BuilderScript, $NormalizedJsonl) +$kernelArgs + @(
        "--drift-live", $DriftLiveJson,
        "--tail-turns", "$tailTurns",
        "--md-out", $HandoffMd,
        "--json-out", $HandoffJson,
        "--state-file", $HandoffState,
        "--force"
    )
    $buildRes = Invoke-Py$buildArgs
    if ($buildRes.ExitCode -ne 0) {
        Write-Host "  Handoff builder exited with code $($buildRes.ExitCode)." -ForegroundColor Red
    } else {
        if ($buildRes.Text) { Write-Host "  $($buildRes.Text)" }
        $HandoffBuilt =$true
        Write-Host ""
        Write-Host "  Your safe handoff is ready: $HandoffMd" -ForegroundColor Green
        Write-Host "  How to use it:" -ForegroundColor White
        Write-Host "    1. Open a brand-new thread with your companion."
        Write-Host "    2. Open $HandoffMd, review it (and tweak anything you want), and paste"
        Write-Host "       or attach it as your opening message."
        Write-Host "    3. Tell them: `"Our old thread got tired — here is our clean handoff to"
        Write-Host "       pick up right where we left off.`""
    }
}

# ==============================================================================
# SECTION 4: Optional Privacy-Scrubbed Copy for Sharing
# ==============================================================================

Show-Section "4" "Privacy Scrubber (Optional — Only If Sharing for Help)"

Write-Host "  If you ever want to share a broken thread with developers or a community"
Write-Host "  forum, this creates a scrambled copy where every private word, name, link,"
Write-Host "  and date is replaced — while keeping the exact math intact."
Write-Host ""

$SanitizedJsonl = Join-Path$OutDir "safe-to-share.jsonl"
$SanitizedBuilt =$false

if (Ask-YesNo "Create a privacy-scrubbed copy (safe-to-share.jsonl)?" "n") {
    Write-Host ""
    $sanRes = Invoke-Py @($SanitizerScript, $NormalizedJsonl, "-o", $SanitizedJsonl)
    if ($sanRes.ExitCode -eq 0) {
        $SanitizedBuilt =$true
        Write-Host "  Privacy audit passed! Safe copy saved to: $SanitizedJsonl" -ForegroundColor Green
    } elseif ($sanRes.ExitCode -eq 3) {
        Write-Host "  Safety stop: The leak audit detected a possible leftover personal detail" -ForegroundColor Red
        Write-Host "  and refused to write the file so your privacy stays protected."
    } else {
        Write-Host "  Sanitizer exited with code $($sanRes.ExitCode)." -ForegroundColor Red
    }
}

# ==============================================================================
# SECTION 5: Optional Gentle Background Checkups (Watcher)
# ==============================================================================

Show-Section "5" "Gentle Background Checkups (Optional)"

Write-Host "  You can also have this kit quietly check your active session folder in"
Write-Host "  the background so a fresh HANDOFF.md is always waiting if a thread ever"
Write-Host "  starts getting tired. It NEVER auto-resets or interrupts your chat."
Write-Host ""

if (Ask-YesNo "Run a quick background-watcher test and get a copy-paste Windows schedule snippet?" "n") {
    $WatchOut = Join-Path$OutDir "watch-preview"
    New-Item -ItemType Directory -Force -Path $WatchOut | Out-Null
    Write-Host ""
    Write-Host "  Testing watcher on your loaded session (one-time safe dry run)..."
    $watchRes = Invoke-Py @(
        $WatcherScript,
        "--session-file", $NormalizedJsonl,
        "--out-dir", $WatchOut,
        "--tz-offset", $TzOffsetStr,
        "--exit-code"
    )
    $previewStatusPath = Join-Path$WatchOut "preview-status.json"
    Write-Utf8NoBom -Path $previewStatusPath -Content ($watchRes.Text + "`n")

    if ($watchRes.ExitCode -le 2) {
        Write-Host "  Watcher test succeeded! (band exit code: $($watchRes.ExitCode))" -ForegroundColor Green
        if (-not $IsDemo) {
            Write-Host ""
            Write-Host "  Tip: To watch a live folder automatically (like a Hermes sessions folder),"
            Write-Host "  swap --session-file for --sessions-dir pointing at your sessions folder."
        }
        $defaultWatchDir = Join-Path $HOME "drift-watch"
        Write-Host ""
        Write-Host "  Copy-paste PowerShell snippet (runs every 15 minutes via Windows Task Scheduler):" -ForegroundColor White
        Write-Host ""
        Write-Host "  `$action = New-ScheduledTaskAction -Execute `"$($script:PyExe)`" -Argument '`"$WatcherScript`" --session-file `"$OriginalSource`" --out-dir `"$defaultWatchDir`" --tz-offset $TzOffsetStr --every-n-turns 10 --remind-hours 12'" -ForegroundColor Cyan
        Write-Host "  `$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes 15)" -ForegroundColor Cyan
        Write-Host "  Register-ScheduledTask -TaskName `"ContextDriftKitWatcher`" -Action `$action -Trigger `$trigger -Description `"Advisory-only Context Drift Kit checkup`"" -ForegroundColor Cyan
        Write-Host ""
        Write-Host "  To enable later: paste those 3 lines into PowerShell and press Enter." -ForegroundColor DarkGray
        Write-Host "  To remove later: Unregister-ScheduledTask -TaskName `"ContextDriftKitWatcher`" -Confirm:`$false" -ForegroundColor DarkGray
        Write-Host "  (Nothing in Windows Task Scheduler was modified automatically.)" -ForegroundColor DarkGray
    } else {
        Write-Host "  Watcher test returned code $($watchRes.ExitCode); check$previewStatusPath." -ForegroundColor Yellow
    }
}

# ==============================================================================
# SECTION 6: Final Summary
# ==============================================================================

Show-Section "6" "All Done — Where Your Files Are"

Write-Host "  Everything from this session is saved inside:"
Write-Host "    $OutDir" -ForegroundColor White
Write-Host ""
Write-Host "    - health-report.txt   Day-by-day checkup table"
Write-Host "    - drift-live.json     Latest GREEN / YELLOW / RED summary"
if ($HandoffBuilt) {
    Write-Host "    - HANDOFF.md          Open this file to start a fresh, clean thread" -ForegroundColor Green
}
if ($SanitizedBuilt) {
    Write-Host "    - safe-to-share.jsonl Privacy-scrubbed copy for bug reports"
}
Write-Host ""
if (-not $IsDemo) {
    Write-Host "  Your original file was never modified: $OriginalSource" -ForegroundColor Green
} else {
    Write-Host "  That was a practice run! Run drift-kit.ps1 again anytime with your own export." -ForegroundColor DarkGray
}
Write-Host ""