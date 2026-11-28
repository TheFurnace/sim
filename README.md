# sim — Self-Improvement Memory & Continual Harness Reflection Plugin

A standalone, harness-agnostic plugin implementing **Self-Improvement Memory (SIM)** and **Continual Recursive Self-Improvement (CRSI)** (Yu et al., `arXiv:2611.18856v1`) for personal multi-harness setups (`agy`, `codex`, `pi`, `claude`).

Instead of ad-hoc log reviews that tweak prompts and forget *why* an edit existed, `sim` maintains an append-only, problem-grouped ledger (`sim.json`) for the **harness optimizer**:

- **Problem-grouped, append-only ledger:** Groups harness edits under recurring root-cause hypotheses (`P1`, `P2`, ...), storing modification rationale, `transfer_class` (`interface` | `domain` | `model`), provenance (`target`, `harness`, `model`), pre-edit `predicted` outcomes, and post-edit `observed` outcomes (`fixed`, `missed`, `regressed`).
- **Two-beat reflection loop (`Verify → Propose`):** Every cycle first verifies pending predictions against subsequent session transcripts before diagnosing new anomalies.
- **Proposer–Selector split with full SIM context:** Both diagnosis/proposal and screening read the complete SIM ledger (via `sim.py show --format prompt`) without truncation or retrieval.
- **Deterministic multi-harness log digest:** `scripts/sim.py digest` parses real JSONL transcripts from **AGY**, **Codex**, **Pi**, and **Claude Code**—flagging tool failures, repeated retry loops, long turns/durations, and token spikes—so the LLM only inspects compact anomaly digests and targeted excerpts.
- **Zero hard coupling to other plugins:** `sim` has no code dependency on `wiki` or any other plugin. They naturally work together: `sim` can target `wiki` (or any plugin/repo) via `--query` / `--target`, and generalizable lessons discovered during reflection can optionally be captured in your wiki.

## Layout

```text
~/dev/sim/
├── plugin.json
├── README.md
├── rules/
│   └── AGENTS.md                  # SIM optimizer-memory contract
├── scripts/
│   ├── sim.py                     # Zero-dependency Python 3 stdlib CLI
│   └── test_sim.py                # Stdlib unittest suite
└── skills/
    ├── sim-reflect/SKILL.md       # Full two-beat Verify -> Diagnose -> Propose -> Select -> Record cycle
    └── sim-verify/SKILL.md        # Lightweight check-in to score pending predictions & audit provenance
```

## Quick Start

### 1. Initialize SIM Ledger
```bash
python3 scripts/sim.py init
```
By default, state lives in `~/.local/share/sim/sim.json` (configurable via `$SIM_DIR` or `~/.config/sim/config.json`).

### 2. Install Across Harnesses
```bash
python3 scripts/sim.py install --target all --mode link
# Or target one harness: agy | codex | claude | pi
```

### 3. Scan Recent Transcripts (Example: Focusing on `wiki`)
```bash
python3 scripts/sim.py digest --since 14d --query wiki
```

### 4. Inspect Full SIM & Audit Pending / Model-Drifted Entries
```bash
python3 scripts/sim.py show --format prompt
python3 scripts/sim.py audit --current-model gemini-4-neon-high
```

## Configuration (Optional)

Create `~/.config/sim/config.json`:
```json
{
  "storeDir": "~/.local/share/sim",
  "thresholds": {
    "maxTurns": 20,
    "maxDurationSeconds": 900,
    "maxTotalTokens": 200000,
    "minToolErrors": 1,
    "minConsecutiveRetries": 2
  }
}
```

## Running Tests

```bash
python3 -m unittest discover -s scripts -v
```
