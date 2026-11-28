---
name: sim-verify
description: "Lightweight SIM check-in: score pending Self-Improvement Memory predictions against recent multi-harness transcripts and flag model-drifted workarounds without proposing new harness edits."
---

# SIM Verify (Score Pending Predictions & Audit Drift)

Close the feedback loop between harness edits and real session outcomes without running a full edit/proposal round.

> **CLI path:** Invoke `python3 <plugin-root>/scripts/sim.py`, where `<plugin-root>` is `../..` relative to this `SKILL.md` file's resolved directory (`../../scripts/sim.py`).

## Procedure

1. **Audit pending attempts and model/harness drift:**
   ```bash
   python3 <plugin-root>/scripts/sim.py audit \
     --current-harness "<agy|codex|pi|claude>" \
     --current-model "<active-model-if-known>"
   python3 <plugin-root>/scripts/sim.py show --format prompt --pending
   ```

2. **Digest recent sessions (including clean runs):**
   ```bash
   python3 <plugin-root>/scripts/sim.py digest --since 14d --query "<optional-target>"
   ```
   - Inspect both anomalous and clean sessions occurring *after* each pending attempt's timestamp.
   - Open targeted transcript excerpts only when needed to confirm whether a predicted failure class vanished, persisted, or caused a regression.

3. **Score verifiable attempts in SIM:**
   ```bash
   python3 <plugin-root>/scripts/sim.py verify \
     --attempt <P#-aN> \
     --outcome fixed|partial|missed|regressed \
     --fixed "<observed resolved behavior>" \
     --missed "<remaining failure, if any>" \
     --regressed "<side effect, if any>" \
     --session "<evidence-session-id>" \
     --notes "<factual summary>"
   ```
   - If an attempt had no relevant follow-up sessions yet, leave it `pending` and state why.
   - If an edit was rolled back, include `--reverted` (its history stays preserved in SIM).

4. **Report concisely:**
   - Table or bullet list of scored attempts (`attemptId`, `outcome`, evidence session IDs).
   - Any remaining `pending` attempts and any `modelDriftedAttempts` worth revisiting during the next `sim-reflect`.
