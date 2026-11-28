#!/usr/bin/env python3
"""
Portable zero-dependency Python 3 CLI for the Self-Improvement Memory (SIM) plugin.

Implements an append-only, problem-grouped optimizer memory (`sim.json`) and
deterministic multi-harness transcript anomaly scanner (AGY, Codex, Pi, Claude)
for Continual Recursive Self-Improvement (CRSI) of personal agent harnesses.
"""

from __future__ import annotations

import argparse
import collections
import contextlib
import datetime as dt
import hashlib
import json
import os
import re
import secrets
import shutil
import sys
import time
from pathlib import Path
from typing import Any, Iterator

PLUGIN_ROOT = Path(__file__).resolve().parent.parent

VALID_TRANSFER_CLASSES = {"interface", "domain", "model"}
VALID_OUTCOMES = {"pending", "fixed", "partial", "missed", "regressed"}
VALID_STATUSES = {"pending", "verified", "superseded", "reverted"}
VALID_HARNESSES = ("agy", "codex", "pi", "claude")

LOCK_STALE_SECONDS = 120.0
DEFAULT_THRESHOLDS: dict[str, int] = {
    "maxTurns": 20,
    "maxDurationSeconds": 900,
    "maxTotalTokens": 200000,
    "minToolErrors": 1,
    "minConsecutiveRetries": 2,
}

SUCCESS_EXIT_PATTERN = re.compile(r"(?:^|\n)Command exited with code 0\b", re.IGNORECASE)
ERROR_PATTERNS = [
    re.compile(r"Command exited with code ([1-9]\d*)", re.IGNORECASE),
    re.compile(r"Process exited with code ([1-9]\d*)", re.IGNORECASE),
    re.compile(r"Exit code:\s*([1-9]\d*)", re.IGNORECASE),
    re.compile(r"Encountered error in tool execution", re.IGNORECASE),
    re.compile(r"command not found", re.IGNORECASE),
    re.compile(r"No such file or directory", re.IGNORECASE),
    re.compile(r"Permission denied", re.IGNORECASE),
    re.compile(r"Traceback \(most recent call last\)", re.IGNORECASE),
]
CANCEL_PATTERN = re.compile(r"Tool execution was canceled", re.IGNORECASE)
TRUNCATION_PATTERN = re.compile(r"output was truncated|truncated_fields", re.IGNORECASE)
USER_REQUEST_PATTERN = re.compile(r"<USER_REQUEST>\s*([\s\S]*?)\s*</USER_REQUEST>", re.IGNORECASE)


# ---------------------------------------------------------------------------
# Time, paths, config, locking, and atomic I/O
# ---------------------------------------------------------------------------


def utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def timestamp_utc() -> str:
    return utc_now().strftime("%Y-%m-%dT%H:%M:%SZ")


def filename_timestamp_utc() -> str:
    return utc_now().strftime("%Y-%m-%dT%H%M%SZ")


def parse_iso_timestamp(raw: Any) -> dt.datetime | None:
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        if val > 1e12:
            val /= 1000.0
        try:
            return dt.datetime.fromtimestamp(val, tz=dt.timezone.utc)
        except (OSError, OverflowError, ValueError):
            return None
    s = str(raw).strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(s)
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.astimezone(dt.timezone.utc)
    except ValueError:
        return None


def parse_since(since: str | None) -> dt.datetime | None:
    if not since:
        return None
    s = since.strip()
    if not s or s.lower() == "all":
        return None
    rel_match = re.match(r"^(\d+)([dhm])$", s.lower())
    if rel_match:
        amount = int(rel_match.group(1))
        unit = rel_match.group(2)
        delta = (
            dt.timedelta(days=amount)
            if unit == "d"
            else dt.timedelta(hours=amount)
            if unit == "h"
            else dt.timedelta(minutes=amount)
        )
        return utc_now() - delta
    return parse_iso_timestamp(s)


def expand_path(raw: str | os.PathLike[str]) -> Path:
    return Path(os.path.expanduser(str(raw))).resolve()


def get_config_path() -> Path:
    if os.environ.get("SIM_CONFIG"):
        return expand_path(os.environ["SIM_CONFIG"])
    if os.name == "nt" and os.environ.get("APPDATA"):
        return Path(os.environ["APPDATA"]) / "sim" / "config.json"
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg else Path.home() / ".config"
    return base / "sim" / "config.json"


def load_config() -> dict[str, Any]:
    cfg_path = get_config_path()
    if not cfg_path.is_file():
        return {}
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def resolve_store_dir(explicit: str | None = None) -> Path:
    if explicit:
        p = expand_path(explicit)
        return p.parent if p.suffix == ".json" else p
    if os.environ.get("SIM_DIR"):
        return expand_path(os.environ["SIM_DIR"])
    cfg = load_config()
    if cfg.get("storeDir"):
        return expand_path(str(cfg["storeDir"]))
    xdg_data = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg_data) if xdg_data else Path.home() / ".local" / "share"
    return (base / "sim").resolve()


def resolve_ledger_path(explicit: str | None = None) -> Path:
    if explicit:
        p = expand_path(explicit)
        if p.suffix == ".json":
            return p
        return p / "sim.json"
    return resolve_store_dir(None) / "sim.json"


def resolve_thresholds() -> dict[str, int]:
    merged = dict(DEFAULT_THRESHOLDS)
    cfg = load_config()
    raw = cfg.get("thresholds")
    if isinstance(raw, dict):
        for k in DEFAULT_THRESHOLDS:
            if isinstance(raw.get(k), int) and raw[k] >= 0:
                merged[k] = raw[k]
    return merged


@contextlib.contextmanager
def store_lock(store_dir: Path, timeout: float = 15.0) -> Iterator[None]:
    store_dir.mkdir(parents=True, exist_ok=True)
    lock_dir = store_dir / ".sim.lock"
    owner_file = lock_dir / "owner.json"
    deadline = time.monotonic() + timeout
    acquired = False

    while not acquired:
        try:
            os.mkdir(lock_dir)
            acquired = True
            try:
                owner_file.write_text(
                    json.dumps({"pid": os.getpid(), "acquiredAt": timestamp_utc()}) + "\n",
                    encoding="utf-8",
                )
            except OSError:
                pass
        except FileExistsError:
            try:
                age = time.time() - lock_dir.stat().st_mtime
                if age > LOCK_STALE_SECONDS:
                    shutil.rmtree(lock_dir, ignore_errors=True)
                    continue
            except FileNotFoundError:
                continue
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Timed out waiting for SIM lock at {lock_dir}")
            time.sleep(0.05)

    try:
        yield
    finally:
        shutil.rmtree(lock_dir, ignore_errors=True)


def atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    content = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    try:
        tmp_path.write_text(content, encoding="utf-8")
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


# ---------------------------------------------------------------------------
# SIM Ledger Operations
# ---------------------------------------------------------------------------


def empty_ledger() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "next_id": 1,
        "aliases": {},
        "problems": [],
    }


def load_ledger(ledger_path: Path) -> dict[str, Any]:
    if not ledger_path.is_file():
        return empty_ledger()
    data = json.loads(ledger_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Invalid SIM ledger format in {ledger_path}")
    data.setdefault("schema_version", 1)
    data.setdefault("next_id", 1)
    data.setdefault("aliases", {})
    data.setdefault("problems", [])
    return data


def init_store(store: str | None = None) -> dict[str, Any]:
    ledger_path = resolve_ledger_path(store)
    created = False
    with store_lock(ledger_path.parent):
        if not ledger_path.exists():
            atomic_write_json(ledger_path, empty_ledger())
            created = True
    return {
        "storeDir": str(ledger_path.parent),
        "ledgerPath": str(ledger_path),
        "created": created,
    }


def normalize_problem_name(name: str) -> str:
    return re.sub(r"\s+", " ", (name or "").strip()).lower()


def resolve_problem_id(ledger: dict[str, Any], raw_id: str) -> str:
    aliases = ledger.get("aliases", {})
    cur = raw_id.strip().upper()
    seen: set[str] = set()
    while cur in aliases and cur not in seen:
        seen.add(cur)
        cur = str(aliases[cur]).strip().upper()
    return cur


def find_problem(ledger: dict[str, Any], raw_id: str) -> dict[str, Any] | None:
    target = resolve_problem_id(ledger, raw_id)
    for prob in ledger.get("problems", []):
        if str(prob.get("id", "")).upper() == target:
            return prob
    return None


def find_problem_by_exact_name(ledger: dict[str, Any], name: str) -> dict[str, Any] | None:
    norm = normalize_problem_name(name)
    if not norm:
        return None
    for prob in ledger.get("problems", []):
        if normalize_problem_name(str(prob.get("name", ""))) == norm:
            return prob
    return None


def record_attempt(
    *,
    store: str | None = None,
    problem_id: str = "",
    name: str = "",
    what: str,
    files: list[str] | None = None,
    predicted: list[str] | None = None,
    transfer_class: str = "interface",
    target: str = "",
    harness: str = "",
    model: str = "",
    sessions_reviewed: list[str] | None = None,
    supersedes: str = "",
) -> dict[str, Any]:
    if not what.strip():
        raise ValueError("--what is required")
    if transfer_class not in VALID_TRANSFER_CLASSES:
        raise ValueError(
            f"Invalid --transfer-class '{transfer_class}'. Expected one of: {', '.join(sorted(VALID_TRANSFER_CLASSES))}"
        )

    ledger_path = resolve_ledger_path(store)
    ts = timestamp_utc()

    with store_lock(ledger_path.parent):
        ledger = load_ledger(ledger_path)
        prob: dict[str, Any] | None = None
        created_problem = False
        matched_by = "new"

        if problem_id:
            prob = find_problem(ledger, problem_id)
            if prob is None:
                raise KeyError(f"Problem '{problem_id}' not found in {ledger_path}")
            matched_by = "id"
        else:
            if not name.strip():
                raise ValueError("Provide either --problem <P#> or --name <root-cause hypothesis>")
            prob = find_problem_by_exact_name(ledger, name)
            if prob is not None:
                matched_by = "exact-name"
            else:
                pid = f"P{int(ledger['next_id'])}"
                ledger["next_id"] = int(ledger["next_id"]) + 1
                prob = {
                    "id": pid,
                    "name": name.strip(),
                    "opened_at": ts,
                    "attempts": [],
                }
                ledger["problems"].append(prob)
                created_problem = True

        attempts = prob.setdefault("attempts", [])
        attempt_num = len(attempts) + 1
        attempt_id = f"{prob['id']}-a{attempt_num}"

        superseded_found = False
        if supersedes:
            sup_norm = supersedes.strip().upper()
            for p in ledger["problems"]:
                for att in p.get("attempts", []):
                    if str(att.get("attempt_id", "")).upper() == sup_norm:
                        att["status"] = "superseded"
                        superseded_found = True
                        break

        attempt: dict[str, Any] = {
            "attempt_id": attempt_id,
            "timestamp": ts,
            "status": "pending",
            "outcome": "pending",
            "what": what.strip(),
            "files": [f.strip() for f in (files or []) if f.strip()],
            "transfer_class": transfer_class,
            "provenance": {
                "target": target.strip(),
                "harness": harness.strip(),
                "model": model.strip(),
                "sessions_reviewed": [s.strip() for s in (sessions_reviewed or []) if s.strip()],
            },
            "predicted": [p.strip() for p in (predicted or []) if p.strip()],
            "supersedes": supersedes.strip() if supersedes else "",
            "observed": {
                "fixed": [],
                "missed": [],
                "regressed": [],
                "evidence_sessions": [],
                "verified_at": "",
                "notes": "",
            },
        }
        attempts.append(attempt)
        atomic_write_json(ledger_path, ledger)

    return {
        "ledgerPath": str(ledger_path),
        "problemId": prob["id"],
        "problemName": prob["name"],
        "attemptId": attempt_id,
        "createdProblem": created_problem,
        "matchedBy": matched_by,
        "supersededMarked": superseded_found,
    }


def verify_attempt(
    *,
    store: str | None = None,
    attempt_id: str,
    outcome: str,
    fixed: list[str] | None = None,
    missed: list[str] | None = None,
    regressed: list[str] | None = None,
    evidence_sessions: list[str] | None = None,
    notes: str = "",
    reverted: bool = False,
) -> dict[str, Any]:
    if outcome not in VALID_OUTCOMES or outcome == "pending":
        raise ValueError("Invalid --outcome. Expected one of: fixed, partial, missed, regressed")

    ledger_path = resolve_ledger_path(store)
    ts = timestamp_utc()
    target_aid = attempt_id.strip().upper()

    with store_lock(ledger_path.parent):
        ledger = load_ledger(ledger_path)
        found_prob: dict[str, Any] | None = None
        found_att: dict[str, Any] | None = None

        for prob in ledger["problems"]:
            for att in prob.get("attempts", []):
                if str(att.get("attempt_id", "")).upper() == target_aid:
                    found_prob = prob
                    found_att = att
                    break
            if found_att is not None:
                break

        if found_att is None or found_prob is None:
            raise KeyError(f"Attempt '{attempt_id}' not found in {ledger_path}")

        found_att["outcome"] = outcome
        found_att["status"] = "reverted" if reverted else "verified"
        obs = found_att.setdefault("observed", {})
        obs["fixed"] = [x.strip() for x in (fixed or []) if x.strip()]
        obs["missed"] = [x.strip() for x in (missed or []) if x.strip()]
        obs["regressed"] = [x.strip() for x in (regressed or []) if x.strip()]
        obs["evidence_sessions"] = [x.strip() for x in (evidence_sessions or []) if x.strip()]
        obs["verified_at"] = ts
        obs["notes"] = notes.strip()
        atomic_write_json(ledger_path, ledger)

    return {
        "ledgerPath": str(ledger_path),
        "problemId": found_prob["id"],
        "attemptId": found_att["attempt_id"],
        "status": found_att["status"],
        "outcome": found_att["outcome"],
        "verifiedAt": ts,
    }


def merge_problems(source_id: str, target_id: str, store: str | None = None) -> dict[str, Any]:
    ledger_path = resolve_ledger_path(store)
    with store_lock(ledger_path.parent):
        ledger = load_ledger(ledger_path)
        src_canonical = resolve_problem_id(ledger, source_id)
        dst_canonical = resolve_problem_id(ledger, target_id)
        if src_canonical == dst_canonical:
            raise ValueError(f"Source '{src_canonical}' and target '{dst_canonical}' are the same problem")

        src = find_problem(ledger, src_canonical)
        dst = find_problem(ledger, dst_canonical)
        if src is None:
            raise KeyError(f"Source problem '{source_id}' not found")
        if dst is None:
            raise KeyError(f"Target problem '{target_id}' not found")

        merged_attempts = list(dst.get("attempts", [])) + list(src.get("attempts", []))
        merged_attempts.sort(key=lambda a: str(a.get("timestamp", "")))
        dst["attempts"] = merged_attempts

        # Update aliases transitively
        aliases = ledger.setdefault("aliases", {})
        for k, v in list(aliases.items()):
            if str(v).upper() == src_canonical:
                aliases[k] = dst_canonical
        aliases[src_canonical] = dst_canonical

        ledger["problems"] = [p for p in ledger["problems"] if str(p.get("id", "")).upper() != src_canonical]
        atomic_write_json(ledger_path, ledger)

    return {
        "ledgerPath": str(ledger_path),
        "mergedFrom": src_canonical,
        "mergedInto": dst_canonical,
        "totalAttempts": len(dst["attempts"]),
        "aliases": aliases,
    }


def format_ledger_prompt(ledger: dict[str, Any], *, pending_only: bool = False, target_filter: str = "") -> str:
    problems = ledger.get("problems", [])
    aliases = ledger.get("aliases", {})
    lines = ["# Self-Improvement Memory (SIM)"]
    if aliases:
        alias_str = ", ".join(f"{k}->{v}" for k, v in sorted(aliases.items()))
        lines.append(f"Aliases: {alias_str}")
    lines.append("")

    shown = 0
    for prob in problems:
        attempts = prob.get("attempts", [])
        filtered = []
        for att in attempts:
            if pending_only and att.get("status") != "pending":
                continue
            if target_filter and str(att.get("provenance", {}).get("target", "")).lower() != target_filter.lower():
                continue
            filtered.append(att)
        if not filtered:
            continue
        shown += 1
        lines.append(f"## {prob['id']}: {prob['name']} (opened {prob.get('opened_at', '')})")
        for att in filtered:
            prov = att.get("provenance", {})
            prov_parts = [
                f"target={prov.get('target') or 'global'}",
                f"harness={prov.get('harness') or '?'}",
                f"model={prov.get('model') or '?'}",
            ]
            lines.append(
                f"- **{att['attempt_id']}** [{att.get('status')}/{att.get('outcome')}] "
                f"({att.get('transfer_class', 'interface')}; {', '.join(prov_parts)}; {att.get('timestamp', '')})"
            )
            lines.append(f"  - Edit: {att.get('what', '')}")
            if att.get("files"):
                lines.append(f"  - Files: {', '.join(att['files'])}")
            if att.get("predicted"):
                lines.append(f"  - Predicted: {'; '.join(att['predicted'])}")
            obs = att.get("observed", {})
            if obs.get("verified_at"):
                obs_bits = []
                if obs.get("fixed"):
                    obs_bits.append("fixed=" + "; ".join(obs["fixed"]))
                if obs.get("missed"):
                    obs_bits.append("missed=" + "; ".join(obs["missed"]))
                if obs.get("regressed"):
                    obs_bits.append("regressed=" + "; ".join(obs["regressed"]))
                if obs.get("notes"):
                    obs_bits.append("notes=" + obs["notes"])
                lines.append(f"  - Observed ({obs['verified_at']}): {' | '.join(obs_bits) or att.get('outcome')}")
        lines.append("")

    if shown == 0:
        lines.append("_No SIM entries match the current filter._")
    return "\n".join(lines).rstrip() + "\n"


def audit_ledger(
    *,
    store: str | None = None,
    current_model: str = "",
    current_harness: str = "",
) -> dict[str, Any]:
    ledger_path = resolve_ledger_path(store)
    ledger = load_ledger(ledger_path)

    pending: list[dict[str, Any]] = []
    model_drifted: list[dict[str, Any]] = []
    unresolved_misses: list[dict[str, Any]] = []
    by_outcome: collections.Counter[str] = collections.Counter()
    by_transfer: collections.Counter[str] = collections.Counter()
    total_attempts = 0

    for prob in ledger.get("problems", []):
        for att in prob.get("attempts", []):
            total_attempts += 1
            outcome = str(att.get("outcome", "pending"))
            status = str(att.get("status", "pending"))
            t_class = str(att.get("transfer_class", "interface"))
            by_outcome[outcome] += 1
            by_transfer[t_class] += 1

            summary = {
                "problemId": prob["id"],
                "problemName": prob["name"],
                "attemptId": att["attempt_id"],
                "status": status,
                "outcome": outcome,
                "transferClass": t_class,
                "provenance": att.get("provenance", {}),
                "what": att.get("what", ""),
                "predicted": att.get("predicted", []),
            }
            if status == "pending" or outcome == "pending":
                pending.append(summary)
            if status == "verified" and outcome in {"missed", "partial", "regressed"}:
                unresolved_misses.append(summary)
            if status in {"pending", "verified"} and t_class == "model":
                prov = att.get("provenance", {})
                p_model = str(prov.get("model", ""))
                p_harness = str(prov.get("harness", ""))
                model_mismatch = bool(current_model and p_model and p_model.lower() != current_model.lower())
                harness_mismatch = bool(current_harness and p_harness and p_harness.lower() != current_harness.lower())
                if model_mismatch or harness_mismatch:
                    model_drifted.append(
                        {
                            **summary,
                            "reason": "model-or-harness-shift",
                            "currentModel": current_model,
                            "currentHarness": current_harness,
                        }
                    )

    return {
        "ledgerPath": str(ledger_path),
        "counts": {
            "problems": len(ledger.get("problems", [])),
            "attempts": total_attempts,
            "aliases": len(ledger.get("aliases", {})),
            "byOutcome": dict(by_outcome),
            "byTransferClass": dict(by_transfer),
        },
        "pendingAttempts": pending,
        "modelDriftedAttempts": model_drifted,
        "unresolvedMisses": unresolved_misses,
    }


# ---------------------------------------------------------------------------
# Deterministic Multi-Harness Transcript Parsing & Anomaly Digest
# ---------------------------------------------------------------------------


def _compact_excerpt(text: str, limit: int = 220) -> str:
    cleaned = re.sub(r"\s+", " ", (text or "").strip())
    if len(cleaned) <= limit:
        return cleaned
    head = limit // 2
    tail = limit - head - 5
    return f"{cleaned[:head]} ... {cleaned[-tail:]}"


def _extract_text_from_blocks(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                txt = item.get("text") or item.get("content") or ""
                if isinstance(txt, str):
                    parts.append(txt)
        return "\n".join(parts)
    if isinstance(content, dict):
        return str(content.get("text") or content.get("content") or "")
    return ""


def _detect_error_reason(text: str) -> str:
    if not text:
        return ""
    if CANCEL_PATTERN.search(text):
        return "canceled"
    # If the tool output header explicitly reports exit code 0 before Command output,
    # ignore error-like strings appearing inside quoted command stdout (e.g., grep/log inspection).
    header = text.split("Command output:", 1)[0]
    if SUCCESS_EXIT_PATTERN.search(header):
        return ""
    for pat in ERROR_PATTERNS:
        m = pat.search(text)
        if m:
            return m.group(0)
    return ""


def _args_sig(name: str, args: Any) -> str:
    try:
        raw = json.dumps(args, sort_keys=True, ensure_ascii=False) if not isinstance(args, str) else args
    except TypeError:
        raw = str(args)
    digest = hashlib.sha1(raw.encode("utf-8", errors="ignore")).hexdigest()[:10]
    return f"{name}:{digest}"


def _finalize_session_record(
    *,
    harness: str,
    session_id: str,
    path: Path,
    cwd: str,
    model: str,
    prompt_preview: str,
    timestamps: list[dt.datetime],
    turns: int,
    tool_calls: int,
    tool_errors: list[dict[str, Any]],
    canceled_tools: int,
    truncations: int,
    consecutive_retries: int,
    input_tokens: int,
    cached_tokens: int,
    output_tokens: int,
    total_tokens: int,
    thresholds: dict[str, int],
) -> dict[str, Any]:
    if not total_tokens and (input_tokens or output_tokens):
        total_tokens = input_tokens + output_tokens
    start_ts = min(timestamps) if timestamps else dt.datetime.fromtimestamp(path.stat().st_mtime, tz=dt.timezone.utc)
    end_ts = max(timestamps) if timestamps else start_ts
    duration_s = max(0, int((end_ts - start_ts).total_seconds()))

    anomalies: list[str] = []
    if len(tool_errors) >= thresholds["minToolErrors"]:
        anomalies.append(f"tool_errors:{len(tool_errors)}")
    if consecutive_retries >= thresholds["minConsecutiveRetries"]:
        anomalies.append(f"retry_loops:{consecutive_retries}")
    if turns > thresholds["maxTurns"]:
        anomalies.append(f"high_turns:{turns}")
    if duration_s > thresholds["maxDurationSeconds"]:
        anomalies.append(f"long_duration:{duration_s}s")
    if total_tokens > thresholds["maxTotalTokens"]:
        anomalies.append(f"high_tokens:{total_tokens}")
    if canceled_tools > 0:
        anomalies.append(f"canceled_tools:{canceled_tools}")

    return {
        "harness": harness,
        "sessionId": session_id,
        "path": str(path),
        "timestamp": start_ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "durationSeconds": duration_s,
        "cwd": cwd,
        "model": model,
        "promptPreview": _compact_excerpt(prompt_preview, 180),
        "turns": turns,
        "toolCalls": tool_calls,
        "toolErrorCount": len(tool_errors),
        "consecutiveRetries": consecutive_retries,
        "canceledTools": canceled_tools,
        "truncations": truncations,
        "tokens": {
            "input": input_tokens,
            "cached": cached_tokens,
            "output": output_tokens,
            "total": total_tokens,
        },
        "anomalies": anomalies,
        "errorSamples": tool_errors[:8],
    }


def parse_agy_transcript(path: Path, thresholds: dict[str, int]) -> dict[str, Any]:
    session_id = path.parent.name
    if session_id == "logs" and path.parent.parent.name == ".system_generated":
        session_id = path.parent.parent.parent.name

    timestamps: list[dt.datetime] = []
    model = ""
    prompt_preview = ""
    turns = 0
    tool_calls = 0
    tool_errors: list[dict[str, Any]] = []
    canceled_tools = 0
    truncations = 0
    input_tokens = 0
    cached_tokens = 0
    output_tokens = 0

    last_tool_names: list[str] = []
    prev_sig = ""
    consecutive_retries = 0

    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            ts = parse_iso_timestamp(ev.get("created_at"))
            if ts:
                timestamps.append(ts)
            etype = str(ev.get("type", ""))

            if etype == "USER_INPUT":
                content = str(ev.get("content", ""))
                if not prompt_preview:
                    m = USER_REQUEST_PATTERN.search(content)
                    prompt_preview = m.group(1) if m else content
            elif etype == "PLANNER_RESPONSE":
                turns += 1
                if ev.get("model"):
                    model = str(ev["model"])
                input_tokens += int(ev.get("input_tokens") or 0)
                cached_tokens += int(ev.get("cache_read_tokens") or 0)
                output_tokens += int(ev.get("output_tokens") or 0)
                calls = ev.get("tool_calls") or []
                if isinstance(calls, list):
                    last_tool_names = []
                    for c in calls:
                        if not isinstance(c, dict):
                            continue
                        tool_calls += 1
                        name = str(c.get("name", "unknown"))
                        last_tool_names.append(name)
                        sig = _args_sig(name, c.get("args", {}))
                        if sig == prev_sig:
                            consecutive_retries += 1
                        prev_sig = sig
            elif etype == "GENERIC":
                content = str(ev.get("content", ""))
                if ev.get("truncated_fields") or TRUNCATION_PATTERN.search(content):
                    truncations += 1
                reason = _detect_error_reason(content)
                if reason == "canceled":
                    canceled_tools += 1
                elif reason:
                    tool_name = last_tool_names.pop(0) if last_tool_names else "tool"
                    tool_errors.append(
                        {
                            "tool": tool_name,
                            "reason": reason,
                            "excerpt": _compact_excerpt(content, 200),
                            "step": ev.get("step_index"),
                        }
                    )
                elif last_tool_names:
                    last_tool_names.pop(0)

    return _finalize_session_record(
        harness="agy",
        session_id=session_id,
        path=path,
        cwd="",
        model=model,
        prompt_preview=prompt_preview,
        timestamps=timestamps,
        turns=turns,
        tool_calls=tool_calls,
        tool_errors=tool_errors,
        canceled_tools=canceled_tools,
        truncations=truncations,
        consecutive_retries=consecutive_retries,
        input_tokens=input_tokens,
        cached_tokens=cached_tokens,
        output_tokens=output_tokens,
        total_tokens=input_tokens + output_tokens,
        thresholds=thresholds,
    )


def parse_codex_transcript(path: Path, thresholds: dict[str, int]) -> dict[str, Any]:
    session_id = path.stem
    cwd = ""
    model = ""
    prompt_preview = ""
    timestamps: list[dt.datetime] = []
    turns = 0
    tool_calls = 0
    tool_errors: list[dict[str, Any]] = []
    canceled_tools = 0
    truncations = 0
    input_tokens = 0
    cached_tokens = 0
    output_tokens = 0
    total_tokens = 0

    call_names: dict[str, str] = {}
    prev_sig = ""
    consecutive_retries = 0

    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            ts = parse_iso_timestamp(ev.get("timestamp"))
            if ts:
                timestamps.append(ts)
            etype = str(ev.get("type", ""))
            payload = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}

            if etype == "session_meta":
                session_id = str(payload.get("session_id") or payload.get("id") or session_id)
                cwd = str(payload.get("cwd") or cwd)
            elif etype == "turn_context":
                turns += 1
                cwd = str(payload.get("cwd") or cwd)
                if payload.get("model"):
                    model = str(payload["model"])
                elif isinstance(payload.get("collaboration_mode"), dict):
                    settings = payload["collaboration_mode"].get("settings")
                    if isinstance(settings, dict) and settings.get("model"):
                        model = str(settings["model"])
            elif etype == "event_msg":
                ptype = str(payload.get("type", ""))
                if ptype == "item_completed":
                    item = payload.get("item")
                    if isinstance(item, dict) and item.get("type") == "UserMessage" and not prompt_preview:
                        prompt_preview = _extract_text_from_blocks(item.get("content"))
                elif ptype == "token_count":
                    info = payload.get("info")
                    if isinstance(info, dict) and isinstance(info.get("total_token_usage"), dict):
                        tu = info["total_token_usage"]
                        input_tokens = max(input_tokens, int(tu.get("input_tokens") or 0))
                        cached_tokens = max(cached_tokens, int(tu.get("cached_input_tokens") or 0))
                        output_tokens = max(output_tokens, int(tu.get("output_tokens") or 0))
                        total_tokens = max(total_tokens, int(tu.get("total_tokens") or 0))
            elif etype == "response_item":
                ptype = str(payload.get("type", ""))
                if ptype in {"custom_tool_call", "function_call"}:
                    tool_calls += 1
                    name = str(payload.get("name", "tool"))
                    cid = str(payload.get("call_id", ""))
                    if cid:
                        call_names[cid] = name
                    sig = _args_sig(name, payload.get("input") or payload.get("arguments") or "")
                    if sig == prev_sig:
                        consecutive_retries += 1
                    prev_sig = sig
                elif ptype in {"custom_tool_call_output", "function_call_output"}:
                    cid = str(payload.get("call_id", ""))
                    tname = call_names.get(cid, "tool")
                    out_text = _extract_text_from_blocks(payload.get("output"))
                    if TRUNCATION_PATTERN.search(out_text):
                        truncations += 1
                    reason = _detect_error_reason(out_text)
                    if reason == "canceled":
                        canceled_tools += 1
                    elif reason:
                        tool_errors.append(
                            {
                                "tool": tname,
                                "reason": reason,
                                "excerpt": _compact_excerpt(out_text, 200),
                            }
                        )

    return _finalize_session_record(
        harness="codex",
        session_id=session_id,
        path=path,
        cwd=cwd,
        model=model,
        prompt_preview=prompt_preview,
        timestamps=timestamps,
        turns=turns,
        tool_calls=tool_calls,
        tool_errors=tool_errors,
        canceled_tools=canceled_tools,
        truncations=truncations,
        consecutive_retries=consecutive_retries,
        input_tokens=input_tokens,
        cached_tokens=cached_tokens,
        output_tokens=output_tokens,
        total_tokens=total_tokens,
        thresholds=thresholds,
    )


def parse_pi_transcript(path: Path, thresholds: dict[str, int]) -> dict[str, Any]:
    session_id = path.stem
    cwd = ""
    model = ""
    prompt_preview = ""
    timestamps: list[dt.datetime] = []
    turns = 0
    tool_calls = 0
    tool_errors: list[dict[str, Any]] = []
    canceled_tools = 0
    truncations = 0
    input_tokens = 0
    cached_tokens = 0
    output_tokens = 0
    total_tokens = 0

    prev_sig = ""
    consecutive_retries = 0

    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            ts = parse_iso_timestamp(ev.get("timestamp"))
            if ts:
                timestamps.append(ts)
            etype = str(ev.get("type", ""))

            if etype == "session":
                session_id = str(ev.get("id") or session_id)
                cwd = str(ev.get("cwd") or cwd)
            elif etype == "model_change":
                if ev.get("modelId"):
                    model = str(ev["modelId"])
            elif etype == "message":
                msg = ev.get("message") if isinstance(ev.get("message"), dict) else {}
                role = str(msg.get("role", ""))
                if role == "user" and not prompt_preview:
                    prompt_preview = _extract_text_from_blocks(msg.get("content"))
                elif role == "assistant":
                    turns += 1
                    if msg.get("model"):
                        model = str(msg["model"])
                    usage = msg.get("usage")
                    if isinstance(usage, dict):
                        input_tokens += int(usage.get("input") or 0) + int(usage.get("cacheWrite") or 0)
                        cached_tokens += int(usage.get("cacheRead") or 0)
                        output_tokens += int(usage.get("output") or 0)
                        total_tokens += int(usage.get("totalTokens") or 0)
                    content = msg.get("content")
                    if isinstance(content, list):
                        for blk in content:
                            if isinstance(blk, dict) and blk.get("type") == "toolCall":
                                tool_calls += 1
                                name = str(blk.get("name", "tool"))
                                sig = _args_sig(name, blk.get("arguments") or {})
                                if sig == prev_sig:
                                    consecutive_retries += 1
                                prev_sig = sig
                elif role == "toolResult":
                    tname = str(msg.get("toolName", "tool"))
                    out_text = _extract_text_from_blocks(msg.get("content"))
                    if TRUNCATION_PATTERN.search(out_text):
                        truncations += 1
                    is_err = bool(msg.get("isError"))
                    reason = "isError" if is_err else _detect_error_reason(out_text)
                    if reason == "canceled":
                        canceled_tools += 1
                    elif reason:
                        tool_errors.append(
                            {
                                "tool": tname,
                                "reason": reason,
                                "excerpt": _compact_excerpt(out_text, 200),
                            }
                        )

    return _finalize_session_record(
        harness="pi",
        session_id=session_id,
        path=path,
        cwd=cwd,
        model=model,
        prompt_preview=prompt_preview,
        timestamps=timestamps,
        turns=turns,
        tool_calls=tool_calls,
        tool_errors=tool_errors,
        canceled_tools=canceled_tools,
        truncations=truncations,
        consecutive_retries=consecutive_retries,
        input_tokens=input_tokens,
        cached_tokens=cached_tokens,
        output_tokens=output_tokens,
        total_tokens=total_tokens,
        thresholds=thresholds,
    )


def parse_claude_transcript(path: Path, thresholds: dict[str, int]) -> dict[str, Any]:
    session_id = path.stem
    cwd = ""
    model = ""
    prompt_preview = ""
    timestamps: list[dt.datetime] = []
    turns = 0
    tool_calls = 0
    tool_errors: list[dict[str, Any]] = []
    canceled_tools = 0
    truncations = 0
    input_tokens = 0
    cached_tokens = 0
    output_tokens = 0

    call_names: dict[str, str] = {}
    prev_sig = ""
    consecutive_retries = 0

    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            ts = parse_iso_timestamp(ev.get("timestamp"))
            if ts:
                timestamps.append(ts)
            if ev.get("sessionId"):
                session_id = str(ev["sessionId"])
            if ev.get("cwd"):
                cwd = str(ev["cwd"])

            msg = ev.get("message") if isinstance(ev.get("message"), dict) else {}
            role = str(msg.get("role") or ev.get("type") or "")
            content = msg.get("content")

            if role == "user":
                if not prompt_preview:
                    txt = _extract_text_from_blocks(content)
                    if txt:
                        prompt_preview = txt
                if isinstance(content, list):
                    for blk in content:
                        if isinstance(blk, dict) and blk.get("type") == "tool_result":
                            tid = str(blk.get("tool_use_id", ""))
                            tname = call_names.get(tid, "tool")
                            out_text = _extract_text_from_blocks(blk.get("content"))
                            is_err = bool(blk.get("is_error"))
                            reason = "is_error" if is_err else _detect_error_reason(out_text)
                            if reason == "canceled":
                                canceled_tools += 1
                            elif reason:
                                tool_errors.append(
                                    {
                                        "tool": tname,
                                        "reason": reason,
                                        "excerpt": _compact_excerpt(out_text, 200),
                                    }
                                )
            elif role == "assistant":
                turns += 1
                if msg.get("model"):
                    model = str(msg["model"])
                usage = msg.get("usage")
                if isinstance(usage, dict):
                    input_tokens += int(usage.get("input_tokens") or 0)
                    cached_tokens += int(usage.get("cache_read_input_tokens") or 0)
                    output_tokens += int(usage.get("output_tokens") or 0)
                if isinstance(content, list):
                    for blk in content:
                        if isinstance(blk, dict) and blk.get("type") == "tool_use":
                            tool_calls += 1
                            name = str(blk.get("name", "tool"))
                            tid = str(blk.get("id", ""))
                            if tid:
                                call_names[tid] = name
                            sig = _args_sig(name, blk.get("input") or {})
                            if sig == prev_sig:
                                consecutive_retries += 1
                            prev_sig = sig

    return _finalize_session_record(
        harness="claude",
        session_id=session_id,
        path=path,
        cwd=cwd,
        model=model,
        prompt_preview=prompt_preview,
        timestamps=timestamps,
        turns=turns,
        tool_calls=tool_calls,
        tool_errors=tool_errors,
        canceled_tools=canceled_tools,
        truncations=truncations,
        consecutive_retries=consecutive_retries,
        input_tokens=input_tokens,
        cached_tokens=cached_tokens,
        output_tokens=output_tokens,
        total_tokens=input_tokens + output_tokens,
        thresholds=thresholds,
    )


def default_log_roots() -> dict[str, Path]:
    home = Path.home()
    cfg = load_config()
    custom = cfg.get("logRoots") if isinstance(cfg.get("logRoots"), dict) else {}
    defaults = {
        "agy": home / ".gemini" / "antigravity-cli" / "brain",
        "codex": home / ".codex" / "sessions",
        "pi": home / ".pi" / "agent" / "sessions",
        "claude": home / ".claude" / "projects",
    }
    for h, val in custom.items():
        if h in defaults and val:
            defaults[h] = expand_path(str(val))
    return defaults


def discover_transcripts(
    *,
    harness: str = "all",
    log_dir: str | None = None,
    since_dt: dt.datetime | None = None,
) -> list[tuple[str, Path]]:
    roots = default_log_roots()
    selected = list(VALID_HARNESSES) if harness == "all" else [harness]
    results: list[tuple[str, Path]] = []

    for h in selected:
        root = expand_path(log_dir) if (log_dir and harness != "all") else roots.get(h)
        if not root or not root.exists():
            continue
        if h == "agy":
            candidates = list(root.glob("*/.system_generated/logs/transcript.jsonl"))
            candidates += list(root.glob("*/transcript.jsonl"))
        else:
            candidates = list(root.rglob("*.jsonl"))
        seen: set[Path] = set()
        for p in candidates:
            if not p.is_file() or p in seen:
                continue
            seen.add(p)
            if since_dt is not None:
                mtime = dt.datetime.fromtimestamp(p.stat().st_mtime, tz=dt.timezone.utc)
                if mtime < since_dt:
                    continue
            results.append((h, p))

    results.sort(key=lambda item: item[1].stat().st_mtime, reverse=True)
    return results


def _file_contains_query(path: Path, query_low: str) -> bool:
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for chunk in iter(lambda: fh.read(65536), ""):
                if query_low in chunk.lower():
                    return True
    except OSError:
        return False
    return False


def build_digest(
    *,
    harness: str = "all",
    since: str = "14d",
    query: str = "",
    cwd_filter: str = "",
    only_anomalies: bool = False,
    limit: int = 25,
    log_dir: str | None = None,
    save: bool = False,
    store: str | None = None,
) -> dict[str, Any]:
    thresholds = resolve_thresholds()
    since_dt = parse_since(since)
    query_low = query.strip().lower()
    cwd_low = cwd_filter.strip().lower()

    parsers = {
        "agy": parse_agy_transcript,
        "codex": parse_codex_transcript,
        "pi": parse_pi_transcript,
        "claude": parse_claude_transcript,
    }

    files = discover_transcripts(harness=harness, log_dir=log_dir, since_dt=since_dt)
    sessions: list[dict[str, Any]] = []
    by_harness: collections.Counter[str] = collections.Counter()
    by_model: collections.Counter[str] = collections.Counter()
    anomaly_types: collections.Counter[str] = collections.Counter()
    failing_tools: collections.Counter[str] = collections.Counter()

    for h, p in files:
        if query_low and query_low not in str(p).lower() and not _file_contains_query(p, query_low):
            continue
        rec = parsers[h](p, thresholds)
        if cwd_low and cwd_low not in rec["cwd"].lower() and cwd_low not in str(p).lower():
            continue
        if since_dt is not None:
            rec_ts = parse_iso_timestamp(rec["timestamp"])
            if rec_ts and rec_ts < since_dt:
                continue
        if only_anomalies and not rec["anomalies"]:
            continue

        by_harness[h] += 1
        by_model[rec["model"] or "unknown"] += 1
        for a in rec["anomalies"]:
            anomaly_types[a.split(":", 1)[0]] += 1
        for err in rec["errorSamples"]:
            failing_tools[str(err.get("tool", "tool"))] += 1
        sessions.append(rec)

    sessions.sort(
        key=lambda s: (len(s["anomalies"]), s["toolErrorCount"], s["timestamp"]),
        reverse=True,
    )
    total_matched = len(sessions)
    if limit > 0:
        sessions = sessions[:limit]

    digest: dict[str, Any] = {
        "generatedAt": timestamp_utc(),
        "filters": {
            "harness": harness,
            "since": since,
            "query": query,
            "cwd": cwd_filter,
            "onlyAnomalies": only_anomalies,
            "limit": limit,
        },
        "thresholds": thresholds,
        "summary": {
            "matchedSessions": total_matched,
            "returnedSessions": len(sessions),
            "anomalousSessions": sum(1 for s in sessions if s["anomalies"]),
            "byHarness": dict(by_harness),
            "byModel": dict(by_model),
            "anomalyTypes": dict(anomaly_types),
            "topFailingTools": dict(failing_tools.most_common(10)),
        },
        "sessions": sessions,
    }

    if save:
        store_dir = resolve_store_dir(store)
        out_path = store_dir / "digests" / f"{filename_timestamp_utc()}.json"
        atomic_write_json(out_path, digest)
        digest["savedPath"] = str(out_path)

    return digest


# ---------------------------------------------------------------------------
# Cross-Harness Installer (mirrors wiki.py install)
# ---------------------------------------------------------------------------


def _link_or_copy_dir(src: Path, dest: Path, mode: str, dry_run: bool) -> str:
    if dry_run:
        return f"{mode}:{dest}"
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() or dest.is_symlink():
        if dest.is_symlink() or dest.is_file():
            dest.unlink()
        else:
            shutil.rmtree(dest)
    if mode == "link":
        try:
            os.symlink(src, dest, target_is_directory=True)
            return f"linked:{dest}"
        except OSError:
            pass
    shutil.copytree(src, dest)
    return f"copied:{dest}"


def install_harness(target: str = "all", mode: str = "link", dry_run: bool = False) -> dict[str, Any]:
    home = Path.home()
    targets = ["agy", "codex", "claude", "pi"] if target == "all" else [target]
    skills_dir = PLUGIN_ROOT / "skills"
    skill_names = sorted(d.name for d in skills_dir.iterdir() if d.is_dir()) if skills_dir.is_dir() else []
    actions: list[str] = []

    for t in targets:
        if t == "agy":
            plugins_dir = home / ".gemini" / "config" / "plugins"
            outcome = _link_or_copy_dir(PLUGIN_ROOT, plugins_dir / PLUGIN_ROOT.name, mode, dry_run)
            actions.append(f"agy:{outcome}")
            continue

        harness_dirs = {
            "codex": home / ".codex" / "skills",
            "claude": home / ".claude" / "skills",
            "pi": home / ".pi" / "agent" / "skills",
        }
        dest_root = harness_dirs.get(t)
        if not dest_root:
            continue
        for skill in skill_names:
            outcome = _link_or_copy_dir(skills_dir / skill, dest_root / skill, mode, dry_run)
            actions.append(f"{t}:{outcome}")

    return {"pluginRoot": str(PLUGIN_ROOT), "target": target, "mode": mode, "dryRun": dry_run, "actions": actions}


# ---------------------------------------------------------------------------
# CLI Argument Parsing
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sim.py",
        description="Self-Improvement Memory (SIM) & Multi-Harness Transcript Digest CLI (Python 3 stdlib only).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def add_common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--store", default=None, help="SIM store directory or sim.json path (overrides SIM_DIR / config)")

    p_init = sub.add_parser("init", help="Initialize the SIM ledger (sim.json)")
    add_common(p_init)

    p_show = sub.add_parser("show", help="Display full SIM ledger (JSON or prompt-ready Markdown)")
    add_common(p_show)
    p_show.add_argument("--format", choices=["json", "prompt"], default="json")
    p_show.add_argument("--pending", action="store_true", help="Only show pending attempts")
    p_show.add_argument("--target", default="", help="Filter attempts by provenance target")

    p_rec = sub.add_parser("record", help="Append an accepted harness edit attempt to SIM")
    add_common(p_rec)
    p_rec.add_argument("--problem", default="", help="Existing problem ID (e.g., P1)")
    p_rec.add_argument("--name", default="", help="Root-cause hypothesis (exact match auto-appends)")
    p_rec.add_argument("--what", required=True, help="Concrete modification and rationale")
    p_rec.add_argument("--file", dest="files", action="append", default=[], help="Edited file path (repeatable)")
    p_rec.add_argument("--predicted", action="append", default=[], help="Pre-evaluation expected fix (repeatable)")
    p_rec.add_argument("--transfer-class", choices=sorted(VALID_TRANSFER_CLASSES), default="interface")
    p_rec.add_argument("--target", default="", help="Target scope/plugin/project (e.g., wiki, global-harness)")
    p_rec.add_argument("--harness", default="", help="Harness provenance (agy, codex, pi, claude, multi)")
    p_rec.add_argument("--model", default="", help="Policy/optimizer model provenance")
    p_rec.add_argument("--session", dest="sessions", action="append", default=[], help="Reviewed session ID (repeatable)")
    p_rec.add_argument("--supersedes", default="", help="Prior attempt ID superseded by this edit")

    p_ver = sub.add_parser("verify", help="Record post-edit observed outcomes for a SIM attempt")
    add_common(p_ver)
    p_ver.add_argument("--attempt", required=True, help="Attempt ID to verify (e.g., P1-a1)")
    p_ver.add_argument("--outcome", required=True, choices=["fixed", "partial", "missed", "regressed"])
    p_ver.add_argument("--fixed", action="append", default=[], help="Observed fixed behavior/session (repeatable)")
    p_ver.add_argument("--missed", action="append", default=[], help="Predicted fix that remained unresolved (repeatable)")
    p_ver.add_argument("--regressed", action="append", default=[], help="Observed regression (repeatable)")
    p_ver.add_argument("--session", dest="sessions", action="append", default=[], help="Evidence session ID (repeatable)")
    p_ver.add_argument("--notes", default="", help="Concise verification summary")
    p_ver.add_argument("--reverted", action="store_true", help="Mark attempt status as reverted")

    p_mrg = sub.add_parser("merge", help="Merge duplicate root-cause problems without losing attempt history")
    add_common(p_mrg)
    p_mrg.add_argument("source_id", help="Problem ID to merge from (becomes alias)")
    p_mrg.add_argument("target_id", help="Canonical problem ID to merge into")

    p_aud = sub.add_parser("audit", help="List pending verifications, unresolved misses, and model-drifted entries")
    add_common(p_aud)
    p_aud.add_argument("--current-model", default="", help="Current active model for CRSI drift checks")
    p_aud.add_argument("--current-harness", default="", help="Current active harness for CRSI drift checks")

    p_dig = sub.add_parser("digest", help="Deterministically scan multi-harness transcripts for anomalies")
    add_common(p_dig)
    p_dig.add_argument("--harness", choices=["all", *VALID_HARNESSES], default="all")
    p_dig.add_argument("--since", default="14d", help="Time window: e.g. 7d, 24h, 2026-11-01, or all")
    p_dig.add_argument("--query", default="", help="Case-insensitive substring filter (e.g. wiki)")
    p_dig.add_argument("--cwd", default="", help="Filter by working directory substring")
    p_dig.add_argument("--only-anomalies", action="store_true", help="Return only sessions with flagged anomalies")
    p_dig.add_argument("--limit", type=int, default=25, help="Maximum sessions returned")
    p_dig.add_argument("--log-dir", default=None, help="Override transcript directory (single harness mode)")
    p_dig.add_argument("--save", action="store_true", help="Persist digest JSON under <storeDir>/digests/")

    p_inst = sub.add_parser("install", help="Install/symlink SIM plugin and skills across agent harnesses")
    p_inst.add_argument("--target", choices=["all", *VALID_HARNESSES], default="all")
    p_inst.add_argument("--mode", choices=["link", "copy"], default="link")
    p_inst.add_argument("--dry-run", action="store_true")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        if args.command == "init":
            result = init_store(store=args.store)
            print(json.dumps(result, indent=2))
        elif args.command == "show":
            ledger_path = resolve_ledger_path(args.store)
            ledger = load_ledger(ledger_path)
            if args.format == "prompt":
                print(
                    format_ledger_prompt(
                        ledger,
                        pending_only=args.pending,
                        target_filter=args.target,
                    ),
                    end="",
                )
            else:
                print(json.dumps({"ledgerPath": str(ledger_path), **ledger}, indent=2))
        elif args.command == "record":
            result = record_attempt(
                store=args.store,
                problem_id=args.problem,
                name=args.name,
                what=args.what,
                files=args.files,
                predicted=args.predicted,
                transfer_class=args.transfer_class,
                target=args.target,
                harness=args.harness,
                model=args.model,
                sessions_reviewed=args.sessions,
                supersedes=args.supersedes,
            )
            print(json.dumps(result, indent=2))
        elif args.command == "verify":
            result = verify_attempt(
                store=args.store,
                attempt_id=args.attempt,
                outcome=args.outcome,
                fixed=args.fixed,
                missed=args.missed,
                regressed=args.regressed,
                evidence_sessions=args.sessions,
                notes=args.notes,
                reverted=args.reverted,
            )
            print(json.dumps(result, indent=2))
        elif args.command == "merge":
            result = merge_problems(args.source_id, args.target_id, store=args.store)
            print(json.dumps(result, indent=2))
        elif args.command == "audit":
            result = audit_ledger(
                store=args.store,
                current_model=args.current_model,
                current_harness=args.current_harness,
            )
            print(json.dumps(result, indent=2))
        elif args.command == "digest":
            result = build_digest(
                harness=args.harness,
                since=args.since,
                query=args.query,
                cwd_filter=args.cwd,
                only_anomalies=args.only_anomalies,
                limit=args.limit,
                log_dir=args.log_dir,
                save=args.save,
                store=args.store,
            )
            print(json.dumps(result, indent=2))
        elif args.command == "install":
            result = install_harness(target=args.target, mode=args.mode, dry_run=args.dry_run)
            print(json.dumps(result, indent=2))
        else:
            parser.error(f"Unknown command: {args.command}")
            return 2
    except Exception as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
