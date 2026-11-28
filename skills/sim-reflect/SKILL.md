---
name: sim-reflect
description: "Run a Continual Recursive Self-Improvement (CRSI) reflection cycle over multi-harness session transcripts using Self-Improvement Memory (SIM): verifies pending predictions first, digests tool/token/turn anomalies, proposes bounded harness edits conditioned on full SIM history, screens via Selector criteria, and records accepted edits with pre-evaluation predictions."
---

# SIM Reflect (Continual Harness Self-Improvement)

Improve your agent harness (skills, rules, scripts, wrappers, hooks, or a specific plugin such as `wiki`) using a structured **Self-Improvement Memory (SIM)** instead of ad-hoc log tweaks.

> **CLI path:** Invoke `python3 <plugin-root>/scripts/sim.py`, where `<plugin-root>` is `../..` relative to this `SKILL.md` file's resolved directory (`../../scripts/sim.py`).

## Golden Rules

- **Verify before proposing:** Always score `pending` SIM attempts against newer transcripts before proposing new edits.
- **Read the full SIM ledger:** Inject the complete SIM record (`sim.py show --format prompt`) without truncation when diagnosing and screening.
- **Append-only optimizer memory:** Never delete prior attempts, even when an edit missed its prediction, regressed, or was later superseded/reverted.
- **Check provenance before touching inherited edits:** Inspect `(target, harness, model)` and `transfer_class` (`interface` | `domain` | `model`) before reverting or revising an existing mechanism.
- **Keep SIM distinct from task/project knowledge:** Store *harness problem → edit → prediction → outcome* evidence in SIM. If a reflection uncovers generalizable domain knowledge, you may optionally note it in your separate knowledge base (no hard coupling required).

## Procedure

### 1. Initialize & Load Full SIM Context
Ensure the SIM store exists, print the full prompt-ready ledger, and audit pending / model-drifted entries:
```bash
python3 <plugin-root>/scripts/sim.py init
python3 <plugin-root>/scripts/sim.py show --format prompt
python3 <plugin-root>/scripts/sim.py audit \
  --current-harness "<agy|codex|pi|claude>" \
  --current-model "<active-model-if-known>"
```

### 2. Beat 1 — Verify Pending Predictions First
If `audit` reports any `pendingAttempts`:
1. Scan recent transcripts across harnesses since the earliest pending attempt:
   ```bash
   python3 <plugin-root>/scripts/sim.py digest --since 14d --query "<optional-target-e.g.-wiki>"
   ```
   *(Do **not** pass `--only-anomalies` during verification—clean sessions are positive evidence that a failure stopped occurring.)*
2. Inspect targeted excerpts of relevant transcripts to check whether each `predicted` fix held, missed, or regressed.
3. Score every verifiable attempt immediately:
   ```bash
   python3 <plugin-root>/scripts/sim.py verify \
     --attempt <P#-aN> \
     --outcome fixed|partial|missed|regressed \
     --fixed "<observed resolved behavior>" \
     --missed "<remaining failure, if any>" \
     --regressed "<side effect, if any>" \
     --session "<evidence-session-id>" \
     --notes "<concise factual summary>"
   ```
   (Leave an attempt `pending` if no relevant sessions have occurred since the edit.)

### 3. Beat 2 — Digest Anomalies Across Harnesses
Pool recent transcripts across all available harnesses (`--harness all`, supporting unified multi-model synthesis), optionally scoped to a plugin or repository via `--query` or `--cwd`:
```bash
python3 <plugin-root>/scripts/sim.py digest \
  --harness all --since 14d --only-anomalies \
  --query "<optional-target>" --save
```
- Review the anomaly summary (`tool_errors`, `retry_loops`, `high_turns`, `long_duration`, `high_tokens`, `canceled_tools`, `topFailingTools`).
- Read **only** targeted slices of the highest-impact failing transcripts (avoid dumping whole raw logs into context).
- Also review any `modelDriftedAttempts` flagged by `audit`—model-specific workarounds from a previous model/harness often cause negative transfer and should be re-tested or pruned.

### 4. Beat 3 — Proposer Pass (Conditioned on Full SIM)
For each recurring failure pattern (prioritize high-frequency or high-cost issues; keep each reflection round focused on **1–3 bounded edits**):
1. **Follow SIM usage rules:**
   - Treat existing entries as falsifiable prior experience; check `(target, harness, model)` provenance.
   - Map to an existing `P#` when an existing root cause explains the failure (or merge duplicate root causes via `sim.py merge <src> <dst>`).
   - Reuse a valid rationale while revising the implementation when the benchmark, plugin, or model changed.
   - Revisit a previously `missed` direction only when new evidence explains why a different implementation will succeed.
   - Open a new root-cause hypothesis only when existing diagnoses do not explain the failure.
2. **Classify transferability (`--transfer-class`):**
   - `interface`: tool/CLI wrappers, output truncation, exit-code/process handling, verification hooks, error contracts (**highest ROI**, transfers across models & repos).
   - `domain`: plugin/project-specific workflows, checklists, or completion criteria (keep scoped to that plugin/repo).
   - `model`: output schema clamps, parser repairs, verbosity/step-budget nudges (**tag with exact model provenance** so future model switches reassess/prune them).
3. **Write falsifiable pre-evaluation predictions (`--predicted`):** State concrete failure signatures or metrics expected to drop in future sessions *before* applying the edit.

### 5. Beat 4 — Selector Screening & Approval
Act as a skeptical **Selector** (or delegate screening to a separate subagent pass with full SIM context), evaluating each proposed edit on four axes:
1. **Expected gain:** Does it address a verified recurring failure rather than a one-off fluke?
2. **Complexity:** Is this the minimal surgical change?
3. **Over-specificity:** Would it overfit one repo/model or conflict with inherited rules in SIM?
4. **Regression risk:** Could it cause deadlocks, silent failures, or bloat prompts/tokens?

Present the shortlisted edit plan (root cause `P#`, files, diff summary, `transfer_class`, selector rationale, and pre-evaluation `predicted` checks) to the user for approval unless they already asked you to apply directly.

### 6. Beat 5 — Apply, Verify Locally, & Record in SIM
For each accepted edit:
1. Apply the surgical change and run the target's existing test/lint suite (e.g., `python3 -m unittest ...`) so no broken code or syntax slips in.
2. Append the accepted attempt to SIM (never record rejected candidates; use `--supersedes <old-attempt-id>` if replacing an earlier attempt):
   ```bash
   python3 <plugin-root>/scripts/sim.py record \
     --problem <existing-P#> \
     --what "<concrete edit + rationale>" \
     --file "<edited-file-path>" \
     --predicted "<concrete expected outcome>" \
     --transfer-class interface|domain|model \
     --target "<e.g. wiki or global-harness>" \
     --harness "<agy|codex|pi|claude|multi>" \
     --model "<model-id>" \
     --session "<reviewed-session-id>"
   ```
   *(For a brand-new root cause, pass `--name "<concise reusable root-cause hypothesis>"` instead of `--problem`.)*
3. **Report concisely:** Summarize verified prior attempts, accepted edits with their `attemptId`, local test results, and what future sessions will confirm the new predictions.
