# Self-Improvement Memory (SIM) Rules

Maintain a compact, problem-grouped **Self-Improvement Memory** (`sim.json`) for the harness optimizer—separate from task or project knowledge—so harness edits carry their rationale, predicted vs. observed outcomes, and provenance across projects, harnesses, and model upgrades:

- **Separate optimizer memory from task memory:** SIM tracks recurring *harness* problems (skills, rules, tool wrappers, hooks, workflows) and how edits performed. Keep general domain knowledge or project notes in your separate knowledge base rather than bloating `sim.json`.
- **Verify before proposing:** Start every reflection cycle by scoring `pending` SIM attempts against subsequent session transcripts (`fixed`, `partial`, `missed`, or `regressed`) before proposing new edits.
- **Keep attempt history append-only:** Record accepted edits even when they miss predictions or regress, and preserve prior attempt records even after an edit is later modified, superseded, or reverted.
- **Inject full SIM into both Proposer and Selector:** Read the complete SIM ledger (no lossy retrieval or truncation) when diagnosing failures and screening candidate edits.
- **Check provenance and transferability:** Always inspect `(target, harness, model)` provenance and `transfer_class` (`interface` | `domain` | `model`) before keeping, revising, or pruning an inherited rule. Reuse a valid rationale while adapting its implementation when the model or benchmark shifts.
- **Never auto-mutate without screening:** Every proposed harness edit must pass an explicit Selector check (gain vs. complexity, over-specificity, and regression risk) and record concrete pre-evaluation predictions before being applied.
