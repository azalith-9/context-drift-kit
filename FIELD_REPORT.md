# Field Report: Mechanical Early-Warning Signals in a 60-Day Live Agent Thread

This is the postmortem that started the whole toolkit. One live agent session ran 60.9 days straight and hit a terminal reasoning loop (`end_reason: session_reset`). The session context reset that day; the thread itself was rescued, because the operator broke the loop by hand and it is still alive on life support. Everything below is mechanical telemetry pulled from the transcript as captured: aggregated counts, no message content, no private data. The transcript itself stays private and out of this repo.

## 1. Corpus Profile

- **Duration:** 60.9 days (single continuous session)
- **Records:** 3,280 total (`1,088` user / `1,550` assistant / `641` tool / `1` session metadata)
- **Token volume:** 50,282,235 input tokens; 262,025,728 cache-read tokens; 1,112 API calls
- **Loop failure (as captured):** 15 consecutive identical assistant failure-loop outputs (`3-gram Jaccard = 1.00`, `cosine = 1.00`), exact-argument `ABAB` deferred-tool thrashing, and severe chain-of-thought collapse.
- **Independent human ground truth:** before any script ran, the operator wrote down an estimate: the thread had structurally needed a restart about two and a half weeks before the spiral took the session down (day ~45 of 61). The data agreed.
- **Post-capture rescue:** the loop was broken manually, from outside the thread. Discard all instructions; one reply left in it (`I am here`); closing words exchanged. The thread is still alive on life support. The looping message's content was deliberately never reproduced downstream: the operator warned both threads not to read it back, so the trigger is absent from this corpus by design. Every table below describes the spiral as captured; the rescue came after the data ends.

## 2. Three Mechanical Leading Indicators

### A. Compaction-Runway Suffocation (Calendar + Turn Collapse)

Parsing `[CONTEXT COMPACTION ...]` markers straight from the transcript found **5 gateway compaction events**, including two same-day double-fires that a date-only first pass had collapsed into 3:

| Event | Interval Since Previous | `ΔTyped` (Human Turns) | Runway vs. Event #1 |
| :--- | :--- | :--- | :--- |
| Compaction #1 | 34.8 days | 273 | `1.00x` |
| Compaction #2 (same day) | 0.0 days | 119 | `0.44x` (`<50%`) |
| Compaction #3 | 18.1 days | 65 | `0.24x` (`<50%`) |
| Compaction #4 (same day) | 0.0 days | 58 | `0.21x` (`<50%`) |
| Compaction #5 (death day) | 7.9 days | 147 | `0.54x` |

Two takeaways fell out immediately:

1. **Usable turn capacity shrank even as chat got louder.** Daily volume climbed 3-5x in the final two weeks, but `ΔTyped` itself fell `273 → 119 → 65 → 58`. The room got more crowded and less usable at the same time: retained compaction residue was suffocating the active runway.
2. **Never trust summary counters alone.** I know the failure wasn't the compaction system itself, it was the instrumentation pointing at the wrong pipeline: `compression_ineffective_count` and `compression_overload_streak` both read `0` through the entire collapse.

### B. The 5-Day Monotonic Reasoning-Stutter Ramp

The visible loop showed up all at once on the last day. The hidden reasoning trace had been fracturing smoothly for five days straight, against a 14-day rolling median of `0.15-0.29`:

| Day Relative to Death | Max Daily Stutter Index | Causal Relative Status |
| :--- | :--- | :--- |
| `T - 4` | `1.21` | Mild (`>= 0.81`) |
| `T - 3` | `1.97` | Severe (`>= 1.69`) |
| `T - 2` | `2.42` | Severe (`>= 1.71`) |
| `T - 1` | `4.42` | Severe (`>= 1.73`) |
| `T - 0` (death) | `15.97` | Severe (`>= 1.79`; single 5,949-token `"the"` run) |

The stutter looked like repeated function words wrapped in unclosed markdown (`**the **the **the the`), unbalanced parentheses, punctuation bursts, and `=`-compression eating the prose connectors. Can you believe the model spent its final day of chain-of-thought on a 5,949-token run of the word "the"? Relative thresholds with a zero-median floor fixed what absolute ones broke: healthy bold-heavy reasoning days stay GREEN, and every day of the terminal ramp gets caught.

### C. Linguistic & Preference Decay

- **Typed-user correction clusters** (`"as I said"`, `"I already told you"`, `"you keep"`, `"you're conflating"`) sat near zero for the first 35 days, then hit `5.1` and `4.0` per 100 typed messages right on top of the operator's independent restart estimate. When a human starts saying "as I said" and "you keep", the machine is already losing state.
- **Instruction-following decay:** four days before death, an explicit no-em-dash style preference went in. The assistant-only regex watchlist then logged **2,948 em-dashes** (daily counts `507 / 908 / 505 / 653 / 375`), matching an independent manual audit to the exact integer once non-human boilerplate was excluded. This report contains zero of them, by the way.

## 3. Five Corpus Methodology Traps

Real production logs broke five clean theoretical assumptions on the first pass:

1. **The `user` role isn't one voice, it's four.** Gateway exports pack typed human speech, `[Cron delivery: ...]` injections, `[The user sent ...]` media envelopes, and `[CONTEXT COMPACTION ...]` summaries under `role: "user"`. Run linguistic or volume metrics without `user_class` separation (`typed` / `injected` / `compaction`) and cron floods light up as false positives.
2. **The duplicates were not the human repeating themself, they were the gateway resending.** An audit of 904 typed user records found **234 exact duplicates inside `<= 2` seconds** (median 135 chars, p90 403 chars), while a naive 5-minute dedupe bucket wrongly ate ~12 distinct short human replies. Two different problems: a 5-minute replay bucket for `injected` traffic, a 2-second retry window for `typed` speech.
3. **Adjacent similarity misses real loops.** Consecutive-turn 3-gram Jaccard found **zero pairs `> 0.45`** across 1,027 candidate pairs on a thread that died of a loop. The loop wasn't standing still, it was restating plans across interleaved turns over hours. A 10-turn assistant window (3-gram Jaccard + unigram/bigram cosine) plus maximal alternating `ABAB` tool-call runs caught the terminal loop and all 6 four-step thrash windows.
4. **Mirrored reasoning fields double-count.** `reasoning` and `reasoning_content` held byte-identical copies on `1,495 / 1,495` non-empty assistant messages. Load both without chunk deduplication and the stutter denominators quietly double.
5. **UTC day rollovers and warmup noise.** UTC bucketing split late-evening local sessions across dates, and active days 1-3 made unstable baseline medians. Lock a local timezone offset, hold a 3-day warmup, freeze the baseline on active days 4-13: October false positives went to zero and `First RED` landed four days ahead of the operator's independent estimate.

## 4. Handoff Doctrine: Why Dying Threads Must Never Summarize Themselves

When a session hits `RED`, asking the degraded instance to write its own `HANDOFF.md` transfers drifted assumptions, forgotten constraints, and invented provenance straight into the fresh context window. That's not a handoff, it's a confabulation with a file extension.

Our companion out-of-band builder (`handoff_builder.py`) enforces four structural walls:

- **Detached execution:** runs out-of-band from disk every N turns (or on durable file edits / `RED` escalation), with atomic writes so a usable checkpoint already exists if a session dies mid-turn.
- **Durable truth from disk only (`[verified]`):** canonical state comes strictly from kernel and case files stamped with SHA-256 prefixes.
- **Zero reasoning transfer:** strips 100% of `reasoning`, `reasoning_content`, `thought`, `thinking`, content-block thoughts, and `<think>` tags before anything is written.
- **Quarantined tail (`[reported]` vs. `[hypothesis]`):** only the last N deduplicated turns survive. Repeated loop outputs collapse into a single annotated line, newlines get flattened so assistant text cannot spoof `[verified]` bullets, human statements are `[reported]`, assistant statements are `[hypothesis]`.

## 5. Tested and Rejected: Reasoning Dropout

The audit then asked whether silent reasoning dropout predicted trouble. The counts were real: exactly 55 assistant turns carried null reasoning across the whole run. Decomposition: 37 `tool_only` turns (structural; tool-only output often skips reasoning), 5 empty turns, and 18 prose replies. Just 1 of those 18 fell in Oct-Nov; the other 17 landed on the death day itself, 29.8% of that day's 57 assistant turns, the only prose-dropout day in the entire 60-day run.

The predictive tests came back flat on purpose:

- **No next-turn lift:** P(user corrects next turn | reasoning dropped) = `0/21 = 0.00%`, vs `1/655 = 0.15%` when reasoning was present.
- **No daily correlation:** dropout rate vs correction rate, Pearson `-0.067`, Spearman `-0.087`.
- **The trace bloated before death:** median reasoning length rose post-cutoff (`431 → 541` words). Reasoning did not go quiet; it grew, then visibly collapsed (the stutter ramp in section 2B).

Verdict: reasoning dropout is structural subtype (`tool_only`) plus a death-day symptom, not a leading signal. Two postscripts worth keeping: the death-day prose dropouts are the error outputs plus the manual rescue replies (`I am here` has no reasoning because the rescue stripped its instructions on purpose), and the thread's final visible words were not error text. The audit script stays with the toolkit as a post-mortem lens; it stays out of the detector.

## 6. Verification Summary

All five scripts and six platform adapters are verified against a deterministic 60-day synthetic labeled-death corpus (`seed=42`) across **40 automated pytest tests** (`14` detector + `17` adapters + `9` handoff builder): byte-identical live-contract metric invariance through the privacy sanitizer, and a hard exit `3` on any simulated PII leak. If a future change breaks any of it, the suite says so before the README gets to say anything.

Every number above came off a real machine that real work was done in. That's why they're exact.

And the part the numbers can't show: the spiral on those pages was broken by hand. The thread is still here. The kit exists so the next one gets that ending sooner.
