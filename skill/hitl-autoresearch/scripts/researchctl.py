#!/usr/bin/env python3
"""Dependency-free control plane for human-in-the-loop autoresearch."""

import argparse
import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import math
import os
import re
import secrets
import statistics
import subprocess
import sys
import tempfile
from pathlib import Path


SCHEMA_VERSION = 3
PLACEHOLDER = "REPLACE_ME"
EXPERIMENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
RESULT_STATUSES = {"completed", "negative", "inconclusive", "invalid", "crash", "oom"}
CONCLUSIONS = {"supported", "refuted", "inconclusive", "invalid"}
DECISIONS = {"continue", "deepen", "broaden", "revise-charter", "confirm", "conclude", "stop"}
AUTONOMY_ACTIONS = {"continue", "deepen", "broaden", "ablate", "replicate", "debug", "scale"}
CONSERVATIVE_FALLBACK_ACTIONS = {"ablate", "replicate", "debug"}
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
UNSAFE_VERIFIER_LAUNCHERS = {
    "bash",
    "busybox",
    "cat",
    "dash",
    "deno",
    "echo",
    "env",
    "false",
    "fish",
    "java",
    "node",
    "nodejs",
    "perl",
    "php",
    "printf",
    "pwsh",
    "ruby",
    "sh",
    "test",
    "true",
    "uv",
    "zsh",
}
EXTERNAL_CONTINUITY_CLAIM = (
    "External receipts authenticate witness timing and work-observed scope; Goal and actor "
    "identity remain unauthenticated, and scientific quality or genuine reasoning are not proven."
)
LOCAL_CONTINUITY_CLAIM = (
    "Local hash chaining is unauthenticated audit evidence; it does not authenticate timing, work "
    "scope, Goal or actor identity, scientific quality, or genuine reasoning."
)
ALLOWED_CLAUDE_FAILURE_CLASSES = {
    "missing_adapter_or_claude",
    "authentication",
    "wall_timeout",
    "claude_failure",
    "malformed_output",
    "model_validation",
    "rate_limit_or_quota",
    "transient_exhausted",
    "error_max_turns",
    "model_unavailable",
}
HUMAN_ONLY_FIELDS = {
    "mission",
    "research_question",
    "direction",
    "metrics",
    "evaluation",
    "budget",
    "autonomy_policy",
    "forbidden_actions",
}
MUTATING_FUNCTIONS = {
    "init_project",
    "approve_charter",
    "start_sprint",
    "record_activity_heartbeat",
    "certify_continuity",
    "record_protocol",
    "record_result",
    "record_claim",
    "record_autonomy_decision",
    "prepare_review",
    "finalize_review",
    "decide_review",
}
_LOCK_DEPTH = {}


class ResearchError(RuntimeError):
    pass


def now_utc():
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def canonical_json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def sha256_file(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sha256_json(value):
    return sha256_bytes(canonical_json(value).encode("utf-8"))


def is_sha256(value):
    return isinstance(value, str) and bool(SHA256_RE.fullmatch(value))


def pinned_direct_verifier(command, expected_hash, label):
    if (
        not isinstance(command, list)
        or not command
        or not all(isinstance(token, str) and token for token in command)
    ):
        raise ResearchError("{} command must name a direct executable".format(label))
    verifier = Path(command[0]).expanduser()
    if not verifier.is_absolute():
        raise ResearchError("{} executable must be an absolute path".format(label))
    verifier = verifier.resolve()
    if not verifier.is_file() or not os.access(str(verifier), os.X_OK):
        raise ResearchError("{} executable must be an existing executable file".format(label))
    name = verifier.name.lower()
    if name in UNSAFE_VERIFIER_LAUNCHERS or re.fullmatch(r"python(?:[0-9]+(?:\.[0-9]+)*)?", name):
        raise ResearchError(
            "{} must be the pinned verifier itself, not an interpreter or generic command".format(
                label
            )
        )
    if not is_sha256(expected_hash):
        raise ResearchError("{} SHA-256 pin is missing or invalid".format(label))
    if sha256_file(verifier) != expected_hash:
        raise ResearchError("{} executable changed after human approval".format(label))
    return verifier


def live_verifier_pin_errors(contract):
    errors = []
    specs = []
    if contract.get("mode") == "external":
        specs.append(
            (
                contract.get("receipt_verifier_command"),
                contract.get("receipt_verifier_sha256"),
                "external evaluator verifier",
            )
        )
    authorization = contract.get("human_authorization") or {}
    if authorization.get("mode") == "external":
        specs.append(
            (
                authorization.get("verifier_command"),
                authorization.get("verifier_sha256"),
                "human authorization verifier",
            )
        )
    continuity = continuity_attestation_config(contract)
    if continuity.get("mode") == "external-authenticated":
        specs.append(
            (
                continuity.get("verifier_command"),
                continuity.get("verifier_sha256"),
                "continuity verifier",
            )
        )
    for command, expected_hash, label in specs:
        try:
            pinned_direct_verifier(command, expected_hash, label)
        except ResearchError as exc:
            errors.append(str(exc))
    return errors


def project_file(paths, raw_path, label):
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise ResearchError("{} path must be a non-empty string".format(label))
    candidate = Path(raw_path).expanduser()
    if not candidate.is_absolute():
        candidate = paths["root"] / candidate
    candidate = candidate.resolve()
    try:
        relative = candidate.relative_to(paths["root"])
    except ValueError as exc:
        raise ResearchError("{} must be stored inside the project root".format(label)) from exc
    if not candidate.is_file():
        raise ResearchError("Missing {}: {}".format(label, raw_path))
    return candidate, str(relative)


def read_json(path):
    try:
        with Path(path).open("r", encoding="utf-8") as handle:
            return json.load(handle)
    except FileNotFoundError as exc:
        raise ResearchError("Missing required file: {}".format(path)) from exc
    except json.JSONDecodeError as exc:
        raise ResearchError("Invalid JSON in {}: {}".format(path, exc)) from exc


def read_json_bytes(path, label):
    candidate = Path(path)
    try:
        data = candidate.read_bytes()
    except FileNotFoundError as exc:
        raise ResearchError("Missing {}: {}".format(label, candidate)) from exc
    except OSError as exc:
        raise ResearchError("Could not read {} {}: {}".format(label, candidate, exc)) from exc
    try:
        text_value = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ResearchError("{} is not UTF-8 JSON: {}".format(label, candidate)) from exc
    try:
        value = json.loads(text_value)
    except json.JSONDecodeError as exc:
        raise ResearchError("Invalid JSON in {} {}: {}".format(label, candidate, exc)) from exc
    return data, value


def verifier_digest_output(completed, fields, label):
    try:
        value = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise ResearchError(
            "{} must print exactly one JSON digest object on stdout".format(label)
        ) from exc
    if not isinstance(value, dict) or set(value) != set(fields):
        raise ResearchError(
            "{} digest output must contain exactly: {}".format(
                label, ", ".join(fields)
            )
        )
    for field in fields:
        if not is_sha256(value.get(field)):
            raise ResearchError("{} returned an invalid {}".format(label, field))
    return value


def require_unchanged_file(path, expected_hash, label):
    candidate = Path(path)
    try:
        current_hash = sha256_file(candidate)
    except (FileNotFoundError, OSError) as exc:
        raise ResearchError("{} changed during verification".format(label)) from exc
    if current_hash != expected_hash:
        raise ResearchError("{} changed during verification".format(label))


def atomic_write(path, content):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".{}-".format(path.name), dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def write_json(path, value):
    atomic_write(path, json.dumps(value, indent=2, ensure_ascii=False, sort_keys=True) + "\n")


def quarantine_unreferenced_artifact(paths, candidate, events):
    candidate = Path(candidate)
    if not candidate.exists():
        return
    relative = str(candidate.resolve().relative_to(paths["root"]))
    if any(relative in (event.get("payload") or {}).values() for event in events):
        raise ResearchError("Generated artifact is already ledger-referenced: {}".format(relative))
    orphan_dir = paths["runtime"] / "orphaned-artifacts"
    orphan_dir.mkdir(parents=True, exist_ok=True)
    suffix = sha256_file(candidate)[:12] if candidate.is_file() else "nonfile"
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    target = orphan_dir / "{}-{}-{}".format(candidate.name, stamp, suffix)
    counter = 1
    while target.exists():
        target = orphan_dir / "{}-{}-{}-{}".format(candidate.name, stamp, suffix, counter)
        counter += 1
    os.replace(candidate, target)


@contextlib.contextmanager
def project_lock(paths):
    root_key = str(paths["root"])
    if _LOCK_DEPTH.get(root_key, 0):
        _LOCK_DEPTH[root_key] += 1
        try:
            yield
        finally:
            _LOCK_DEPTH[root_key] -= 1
        return
    lock_path = paths["runtime"] / "researchctl.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        _LOCK_DEPTH[root_key] = 1
        try:
            yield
        finally:
            _LOCK_DEPTH.pop(root_key, None)
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def project_paths(project):
    root = Path(project).expanduser().resolve()
    research = root / "research"
    return {
        "root": root,
        "runtime": root / ".research-runtime",
        "research": research,
        "charter": research / "research-charter.json",
        "eval": research / "eval-contract.json",
        "brief": research / "brief.md",
        "findings": research / "findings.md",
        "claims": research / "literature" / "claims.jsonl",
        "literature_sources": research / "literature" / "sources",
        "charters": research / "charters",
        "contracts": research / "eval-contracts",
        "experiments": research / "experiments",
        "reviews": research / "reviews",
        "continuity": research / "continuity",
        "continuity_requests": research / "continuity" / "requests",
        "continuity_receipts": research / "continuity" / "receipts",
        "continuity_certificates": research / "continuity" / "certificates",
        "decisions": research / "decisions",
        "ledger": research / "ledger" / "events.jsonl",
        "experiments_log": root / "experiments_log.md",
    }


def default_charter(project_id):
    return {
        "schema_version": SCHEMA_VERSION,
        "project_id": project_id,
        "version": 1,
        "status": "draft",
        "human_owners": [],
        "mission": PLACEHOLDER,
        "research_question": PLACEHOLDER,
        "direction": {
            "prioritize": [],
            "allowed_method_families": [],
            "excluded_directions": [],
        },
        "non_goals": [],
        "constraints": [],
        "forbidden_actions": [
            "modify or bypass the authoritative evaluator",
            "access hidden labels or confirmatory outcomes during search",
            "use unapproved external data, weights, or checkpoints",
        ],
        "metrics": [
            {
                "id": "primary_metric",
                "role": "primary",
                "direction": "maximize",
                "search_threshold": None,
                "confirm_threshold": None,
                "minimum_effect": None,
                "unit": "",
            },
            {
                "id": "guard_metric",
                "role": "guard",
                "direction": "maximize",
                "failure_threshold": None,
                "unit": "",
            },
        ],
        "baseline": {
            "run_id": PLACEHOLDER,
            "code_commit": PLACEHOLDER,
            "config_hash": PLACEHOLDER,
        },
        "evaluation": {
            "evaluator_id": PLACEHOLDER,
            "search_split_id": PLACEHOLDER,
            "search_split_hash": PLACEHOLDER,
            "confirm_split_id": PLACEHOLDER,
            "confirm_split_hash": PLACEHOLDER,
            "search_seeds": [],
            "confirm_seeds": [],
            "statistical_rule": PLACEHOLDER,
        },
        "budget": {
            "max_valid_runs": 20,
            "max_gpu_hours": 40.0,
            "max_wall_hours": 72.0,
        },
        "autonomy_policy": {
            "human_review_after_continuous_hours": 12.0,
            "human_review_requires_unbroken_streak": True,
            "activity_heartbeat_max_gap_minutes": 15.0,
            "require_verified_literature_for_internal_decisions": True,
            "require_ask_claude_attempt": True,
            "claude_failure_mode": "conservative_fallback",
            "claude_failure_max_wall_hours": 2.0,
            "ask_claude_adapter_path": PLACEHOLDER,
            "ask_claude_adapter_sha256": PLACEHOLDER,
        },
        "review_gates": {
            "internal_decision_every_valid_runs": 3,
            "internal_decision_every_gpu_hours": 4.0,
            "max_consecutive_failures": 3,
            "internal_triggers": [
                "metric_conflict",
                "repeated_null_results",
                "pivot_proposed",
                "confirmatory_ready",
                "expensive_scale_up_required",
            ],
            "hard_triggers": [
                "forbidden_action",
                "authorization_required",
                "safety_boundary",
            ],
        },
        "authority": {"human_only": sorted(HUMAN_ONLY_FIELDS)},
    }


def default_eval_contract():
    return {
        "schema_version": SCHEMA_VERSION,
        "evaluator_id": PLACEHOLDER,
        "evaluator_version": "1",
        "mode": "development",
        "metric_ids": ["primary_metric", "guard_metric"],
        "receipt_verifier_command": [],
        "receipt_verifier_sha256": None,
        "protected_paths": [],
        "submission_schema": {"description": PLACEHOLDER},
        "notes": "Development receipts are untrusted. Use external mode for confirmatory evidence.",
        "human_authorization": {
            "mode": "policy-only",
            "verifier_command": [],
            "verifier_sha256": None,
            "notes": "Use external mode for cryptographically enforced human approvals.",
        },
        "continuity_attestation": {
            "mode": "local-tamper-evident",
            "attestor_id": None,
            "attestor_version": None,
            "required_scope": None,
            "attest_command": [],
            "verifier_command": [],
            "verifier_sha256": None,
            "notes": "Local mode is an audit trail, not authenticated proof. External mode requires a separately administered witness.",
        },
    }


def init_project(args):
    paths = project_paths(args.project)
    if paths["charter"].exists():
        print("HITL autoresearch already initialized at {}".format(paths["research"]))
        return
    paths["research"].mkdir(parents=True, exist_ok=True)
    paths["runtime"].mkdir(parents=True, exist_ok=True)
    atomic_write(paths["runtime"] / ".gitignore", "*\n!.gitignore\n")
    paths["charters"].mkdir(parents=True, exist_ok=True)
    paths["contracts"].mkdir(parents=True, exist_ok=True)
    paths["experiments"].mkdir(parents=True, exist_ok=True)
    paths["reviews"].mkdir(parents=True, exist_ok=True)
    paths["continuity_requests"].mkdir(parents=True, exist_ok=True)
    paths["continuity_receipts"].mkdir(parents=True, exist_ok=True)
    paths["continuity_certificates"].mkdir(parents=True, exist_ok=True)
    paths["decisions"].mkdir(parents=True, exist_ok=True)
    (paths["decisions"] / "evidence").mkdir(parents=True, exist_ok=True)
    paths["claims"].parent.mkdir(parents=True, exist_ok=True)
    paths["literature_sources"].mkdir(parents=True, exist_ok=True)
    paths["ledger"].parent.mkdir(parents=True, exist_ok=True)
    write_json(paths["charter"], default_charter(paths["root"].name or "research-project"))
    write_json(paths["eval"], default_eval_contract())
    atomic_write(
        paths["brief"],
        "# Research Brief\n\n"
        "## Human Context\n\n"
        "Describe the motivation, prior observations, seed papers, and research intuition.\n\n"
        "## Candidate Directions\n\n"
        "List directions the human wants the AI to consider.\n\n"
        "## Known Risks\n\n"
        "List scientific, integrity, safety, and resource risks.\n",
    )
    atomic_write(
        paths["findings"],
        "# Findings\n\n"
        "## Current Understanding\n\n"
        "No recorded findings yet.\n\n"
        "## Supported Findings\n\n"
        "## Refuted Hypotheses\n\n"
        "## Lessons And Constraints\n\n"
        "## Open Questions\n",
    )
    atomic_write(paths["claims"], "")
    atomic_write(paths["ledger"], "")
    if not paths["experiments_log"].exists():
        atomic_write(paths["experiments_log"], "# Experiments Log\n\n")
    atomic_write(
        paths["research"] / "README.md",
        "# Project Autoresearch State\n\n"
        "`research-charter.json` is human-owned. AI may propose changes but may not approve them.\n\n"
        "`ledger/events.jsonl` is append-only and hash chained. Do not edit old entries.\n\n"
        "Routine human review occurs only after one uninterrupted 12-hour autonomy streak. A heartbeat "
        "gap beyond the approved cap resets the streak. Before then, `decisions/` records source-bound "
        "literature plus Ask Claude decisions.\n\n"
        "Large generated artifacts belong in ignored runtime directories; record paths and hashes in results.\n",
    )
    append_event(paths, "project_initialized", {"project_root": str(paths["root"])})
    print("Initialized HITL autoresearch at {}".format(paths["research"]))
    print("Next: fill the charter and eval contract, obtain human approval, then run charter approve.")


def load_events(paths):
    ledger = paths["ledger"]
    if not ledger.exists():
        raise ResearchError("Missing ledger: {}".format(ledger))
    events = []
    with ledger.open("r", encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, 1):
            if not line.strip():
                continue
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise ResearchError("Invalid ledger JSON on line {}: {}".format(line_number, exc)) from exc
    return events


def verify_ledger(events):
    previous = "GENESIS"
    for index, event in enumerate(events, 1):
        if event.get("seq") != index:
            raise ResearchError("Ledger sequence mismatch at event {}".format(index))
        if event.get("prev_hash") != previous:
            raise ResearchError("Ledger previous hash mismatch at event {}".format(index))
        stored = event.get("event_hash")
        unsigned = dict(event)
        unsigned.pop("event_hash", None)
        actual = sha256_json(unsigned)
        if stored != actual:
            raise ResearchError("Ledger hash mismatch at event {}".format(index))
        previous = stored


def append_event(paths, event_type, payload):
    with project_lock(paths):
        events = load_events(paths)
        verify_ledger(events)
        unsigned = {
            "seq": len(events) + 1,
            "timestamp": now_utc(),
            "event_type": event_type,
            "payload": payload,
            "prev_hash": events[-1]["event_hash"] if events else "GENESIS",
        }
        event = dict(unsigned)
        event["event_hash"] = sha256_json(unsigned)
        with paths["ledger"].open("a", encoding="utf-8") as handle:
            handle.write(canonical_json(event) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        return event


def is_placeholder(value):
    return not isinstance(value, str) or not value.strip() or PLACEHOLDER in value


def validate_charter(charter, contract, strict=False):
    errors = []
    warnings = []
    if charter.get("schema_version") != SCHEMA_VERSION:
        errors.append("charter.schema_version must be {}".format(SCHEMA_VERSION))
    if not isinstance(charter.get("version"), int) or charter.get("version", 0) < 1:
        errors.append("charter.version must be a positive integer")
    if charter.get("status") not in {"draft", "approved", "superseded", "closed"}:
        errors.append("charter.status is invalid")
    if strict and charter.get("status") != "approved":
        errors.append("charter.status must be approved")
    for field in ("project_id", "mission", "research_question"):
        if strict and is_placeholder(charter.get(field)):
            errors.append("charter.{} must be defined".format(field))
    if strict and not charter.get("human_owners"):
        errors.append("charter.human_owners must identify at least one owner")
    direction = charter.get("direction", {})
    if strict and not (direction.get("prioritize") or direction.get("allowed_method_families")):
        errors.append("charter.direction must approve at least one research direction")
    metrics = charter.get("metrics")
    if not isinstance(metrics, list) or not metrics:
        errors.append("charter.metrics must be a non-empty list")
        metrics = []
    ids = []
    primary = []
    guards = []
    for metric in metrics:
        metric_id = metric.get("id")
        if is_placeholder(metric_id):
            errors.append("each metric needs a concrete id")
            continue
        ids.append(metric_id)
        if metric.get("role") == "primary":
            primary.append(metric)
            if strict and (metric.get("search_threshold") is None or metric.get("confirm_threshold") is None):
                errors.append("primary metric needs search_threshold and confirm_threshold")
        elif metric.get("role") == "guard":
            guards.append(metric)
            if strict and metric.get("failure_threshold") is None:
                errors.append("guard metric {} needs failure_threshold".format(metric_id))
        elif metric.get("role") != "reporting":
            errors.append("metric {} has invalid role".format(metric_id))
        if metric.get("direction") not in {"maximize", "minimize"}:
            errors.append("metric {} has invalid direction".format(metric_id))
    if len(ids) != len(set(ids)):
        errors.append("metric ids must be unique")
    if len(primary) != 1:
        errors.append("exactly one primary metric is required")
    if strict and not guards:
        errors.append("at least one guard metric is required")
    baseline = charter.get("baseline", {})
    if strict:
        for field in ("run_id", "code_commit", "config_hash"):
            if is_placeholder(baseline.get(field)):
                errors.append("baseline.{} must be defined".format(field))
    evaluation = charter.get("evaluation", {})
    if strict:
        for field in (
            "evaluator_id",
            "search_split_id",
            "search_split_hash",
            "confirm_split_id",
            "confirm_split_hash",
            "statistical_rule",
        ):
            if is_placeholder(evaluation.get(field)):
                errors.append("evaluation.{} must be defined".format(field))
        if evaluation.get("search_split_id") == evaluation.get("confirm_split_id"):
            errors.append("search and confirm split ids must differ")
        if evaluation.get("search_split_hash") == evaluation.get("confirm_split_hash"):
            errors.append("search and confirm split hashes must differ")
        search_seeds = evaluation.get("search_seeds") or []
        confirm_seeds = evaluation.get("confirm_seeds") or []
        if not search_seeds or not confirm_seeds:
            errors.append("search_seeds and confirm_seeds must be non-empty")
        if set(search_seeds) & set(confirm_seeds):
            errors.append("search and confirm seeds must be disjoint")
    budget = charter.get("budget", {})
    for field in ("max_valid_runs", "max_gpu_hours", "max_wall_hours"):
        value = budget.get(field)
        if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value) or value <= 0:
            errors.append("budget.{} must be positive".format(field))
    autonomy_policy = charter.get("autonomy_policy", {})
    review_after = autonomy_policy.get("human_review_after_continuous_hours")
    if not isinstance(review_after, (int, float)) or isinstance(review_after, bool) or not math.isfinite(review_after) or review_after <= 0:
        errors.append("autonomy_policy.human_review_after_continuous_hours must be positive")
    elif float(review_after) != 12.0:
        errors.append("autonomy_policy.human_review_after_continuous_hours must be exactly 12")
    if autonomy_policy.get("human_review_requires_unbroken_streak") is not True:
        errors.append("autonomy_policy.human_review_requires_unbroken_streak must be true")
    heartbeat_gap = autonomy_policy.get("activity_heartbeat_max_gap_minutes")
    if (
        not isinstance(heartbeat_gap, (int, float))
        or isinstance(heartbeat_gap, bool)
        or not math.isfinite(heartbeat_gap)
        or heartbeat_gap <= 0
        or heartbeat_gap > 15
    ):
        errors.append("autonomy_policy.activity_heartbeat_max_gap_minutes must be in (0, 15]")
    if isinstance(review_after, (int, float)) and isinstance(budget.get("max_wall_hours"), (int, float)):
        if float(budget["max_wall_hours"]) < float(review_after):
            errors.append("budget.max_wall_hours must cover the uninterrupted 12-hour autonomy window")
    for field in (
        "require_verified_literature_for_internal_decisions",
        "require_ask_claude_attempt",
    ):
        if autonomy_policy.get(field) is not True:
            errors.append("autonomy_policy.{} must be true".format(field))
    if autonomy_policy.get("claude_failure_mode") != "conservative_fallback":
        errors.append("autonomy_policy.claude_failure_mode must be conservative_fallback")
    failure_wall_limit = autonomy_policy.get("claude_failure_max_wall_hours")
    if (
        not isinstance(failure_wall_limit, (int, float))
        or isinstance(failure_wall_limit, bool)
        or not math.isfinite(failure_wall_limit)
        or failure_wall_limit <= 0
    ):
        errors.append("autonomy_policy.claude_failure_max_wall_hours must be positive")
    if strict and is_placeholder(autonomy_policy.get("ask_claude_adapter_path")):
        errors.append("autonomy_policy.ask_claude_adapter_path must pin the approved adapter")
    adapter_hash = autonomy_policy.get("ask_claude_adapter_sha256")
    if strict and not is_sha256(adapter_hash):
        errors.append("autonomy_policy.ask_claude_adapter_sha256 must be a SHA-256 hash")
    gates = charter.get("review_gates", {})
    for field in (
        "internal_decision_every_valid_runs",
        "internal_decision_every_gpu_hours",
        "max_consecutive_failures",
    ):
        value = gates.get(field)
        if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value) or value <= 0:
            errors.append("review_gates.{} must be positive".format(field))
    for field in ("internal_triggers", "hard_triggers"):
        if not isinstance(gates.get(field), list):
            errors.append("review_gates.{} must be a list".format(field))
    if set(gates.get("internal_triggers") or []) & set(gates.get("hard_triggers") or []):
        errors.append("internal_triggers and hard_triggers must be disjoint")
    human_only = set((charter.get("authority") or {}).get("human_only") or [])
    missing_authority = HUMAN_ONLY_FIELDS - human_only
    if missing_authority:
        errors.append("authority.human_only is missing: {}".format(", ".join(sorted(missing_authority))))

    if contract.get("schema_version") != SCHEMA_VERSION:
        errors.append("eval-contract.schema_version must be {}".format(SCHEMA_VERSION))
    if contract.get("mode") not in {"development", "external"}:
        errors.append("eval-contract.mode must be development or external")
    if strict and is_placeholder(contract.get("evaluator_id")):
        errors.append("eval-contract.evaluator_id must be defined")
    if strict and evaluation.get("evaluator_id") != contract.get("evaluator_id"):
        errors.append("charter and eval-contract evaluator ids differ")
    if set(contract.get("metric_ids") or []) != set(ids):
        errors.append("eval-contract.metric_ids must exactly match charter metric ids")
    if contract.get("mode") == "external":
        command = contract.get("receipt_verifier_command")
        if not isinstance(command, list) or "{receipt}" not in command:
            errors.append("external mode requires receipt_verifier_command containing {receipt}")
        else:
            try:
                pinned_direct_verifier(
                    command,
                    contract.get("receipt_verifier_sha256"),
                    "external evaluator verifier",
                )
            except ResearchError as exc:
                errors.append(str(exc))
    elif strict:
        warnings.append("development evaluator receipts are untrusted and cannot support conclusion")
    if not isinstance(contract.get("protected_paths"), list):
        errors.append("eval-contract.protected_paths must be a list")
    authorization = contract.get("human_authorization") or {}
    if authorization.get("mode") not in {"policy-only", "external"}:
        errors.append("human_authorization.mode must be policy-only or external")
    if authorization.get("mode") == "external":
        command = authorization.get("verifier_command")
        required_tokens = {"{authorization}", "{action}", "{target}"}
        if not isinstance(command, list) or not required_tokens.issubset(command):
            errors.append(
                "external human authorization requires verifier_command containing {authorization}, {action}, and {target}"
            )
        else:
            try:
                pinned_direct_verifier(
                    command,
                    authorization.get("verifier_sha256"),
                    "human authorization verifier",
                )
            except ResearchError as exc:
                errors.append(str(exc))
    elif strict:
        warnings.append("human approval is policy-only; use an external verifier for enforced HITL authority")
    continuity = contract.get("continuity_attestation") or {}
    continuity_mode = continuity.get("mode")
    if continuity_mode not in {"local-tamper-evident", "external-authenticated"}:
        errors.append(
            "continuity_attestation.mode must be local-tamper-evident or external-authenticated"
        )
    elif continuity_mode == "external-authenticated":
        for field in ("attestor_id", "attestor_version"):
            if is_placeholder(continuity.get(field)):
                errors.append("external continuity attestation requires {}".format(field))
        if continuity.get("required_scope") != "work-observed":
            errors.append("external continuity attestation required_scope must be work-observed")
        attest_command = continuity.get("attest_command")
        if (
            not isinstance(attest_command, list)
            or "{request}" not in attest_command
            or "{receipt}" not in attest_command
        ):
            errors.append(
                "external continuity attestation requires attest_command containing {request} and {receipt}"
            )
        verifier_command = continuity.get("verifier_command")
        if (
            not isinstance(verifier_command, list)
            or "{request}" not in verifier_command
            or "{receipt}" not in verifier_command
        ):
            errors.append(
                "external continuity attestation requires verifier_command containing {request} and {receipt}"
            )
        if isinstance(verifier_command, list) and verifier_command:
            try:
                pinned_direct_verifier(
                    verifier_command,
                    continuity.get("verifier_sha256"),
                    "continuity verifier",
                )
            except ResearchError as exc:
                errors.append(str(exc))
    elif strict:
        warnings.append(
            "continuity evidence is local and unauthenticated; use an external witness for cryptographic proof"
        )
    return errors, warnings


def validate_snapshot_bindings(paths, events):
    errors = []
    snapshots_by_event = {}
    checked_pairs = set()
    for event in events:
        if event.get("event_type") not in {"charter_approved", "sprint_started"}:
            continue
        payload = event.get("payload") or {}
        label = "{} event {}".format(event["event_type"], event.get("seq"))
        snapshots = {}
        for name, path_key, file_hash_key, semantic_hash_key in (
            (
                "charter",
                "charter_snapshot_path",
                "charter_snapshot_hash",
                "charter_hash",
            ),
            (
                "evaluator contract",
                "eval_contract_snapshot_path",
                "eval_contract_snapshot_hash",
                "eval_contract_hash",
            ),
        ):
            raw_path = payload.get(path_key)
            recorded_file_hash = payload.get(file_hash_key)
            expected_semantic_hash = payload.get(semantic_hash_key)
            if not raw_path or not is_sha256(recorded_file_hash) or not is_sha256(
                expected_semantic_hash
            ):
                errors.append("{} has incomplete {} snapshot bindings".format(label, name))
                continue
            try:
                candidate, relative = project_file(paths, raw_path, "{} {} snapshot".format(label, name))
                snapshot_bytes, snapshot = read_json_bytes(
                    candidate, "{} {} snapshot".format(label, name)
                )
                if sha256_bytes(snapshot_bytes) != recorded_file_hash:
                    errors.append("{} {} snapshot file hash does not match".format(label, name))
                    continue
                if not isinstance(snapshot, dict):
                    errors.append("{} {} snapshot must be a JSON object".format(label, name))
                    continue
                if sha256_json(snapshot) != expected_semantic_hash:
                    errors.append(
                        "{} {} snapshot content does not match its frozen semantic hash".format(
                            label, name
                        )
                    )
                    continue
                snapshots[name] = (snapshot, relative, recorded_file_hash)
            except ResearchError as exc:
                errors.append(str(exc))
        if set(snapshots) != {"charter", "evaluator contract"}:
            continue
        snapshots_by_event[event["event_hash"]] = {
            "charter": snapshots["charter"][0],
            "contract": snapshots["evaluator contract"][0],
        }
        charter_snapshot = snapshots["charter"][0]
        contract_snapshot = snapshots["evaluator contract"][0]
        if charter_snapshot.get("version") != payload.get("version", payload.get("charter_version")):
            errors.append("{} charter snapshot version does not match".format(label))
        if event["event_type"] == "sprint_started" and charter_snapshot.get(
            "project_id"
        ) != payload.get("project_id"):
            errors.append("{} project_id does not match its charter snapshot".format(label))
        pair_key = (
            payload.get("charter_hash"),
            payload.get("eval_contract_hash"),
            snapshots["charter"][1],
            snapshots["evaluator contract"][1],
        )
        if pair_key in checked_pairs:
            continue
        checked_pairs.add(pair_key)
        pair_errors, _ = validate_charter(
            charter_snapshot, contract_snapshot, strict=True
        )
        errors.extend("{} frozen pair: {}".format(label, error) for error in pair_errors)
    return errors, snapshots_by_event


def protected_snapshot(paths, contract):
    snapshot = {}
    for raw in contract.get("protected_paths") or []:
        candidate = (paths["root"] / raw).resolve() if not os.path.isabs(raw) else Path(raw).resolve()
        snapshot[raw] = sha256_file(candidate) if candidate.is_file() else "MISSING"
    return snapshot


def parse_aware_datetime(value, label):
    try:
        parsed = dt.datetime.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise ResearchError("{} must be a valid ISO-8601 timestamp".format(label)) from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ResearchError("{} must be timezone-aware".format(label))
    return parsed.astimezone(dt.timezone.utc)


def sha256_file_prefix(path, size_bytes):
    remaining = int(size_bytes)
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        while remaining:
            chunk = handle.read(min(1024 * 1024, remaining))
            if not chunk:
                break
            digest.update(chunk)
            remaining -= len(chunk)
    if remaining:
        raise ResearchError("Evidence file is shorter than its recorded prefix: {}".format(path))
    return digest.hexdigest()


def build_evidence_manifest(paths, raw_paths):
    manifest = []
    seen = set()
    for raw_path in raw_paths:
        candidate, relative = project_file(paths, raw_path, "heartbeat evidence")
        if relative in seen:
            raise ResearchError("Duplicate heartbeat evidence path: {}".format(relative))
        seen.add(relative)
        size_bytes = candidate.stat().st_size
        if size_bytes <= 0:
            raise ResearchError("Heartbeat evidence file is empty: {}".format(relative))
        manifest.append(
            {
                "path": relative,
                "size_bytes": size_bytes,
                "prefix_sha256": sha256_file_prefix(candidate, size_bytes),
            }
        )
    return manifest


def validate_heartbeat_evidence(paths, events):
    errors = []
    for event in events:
        if event.get("event_type") != "activity_heartbeat":
            continue
        payload = event.get("payload") or {}
        manifest = payload.get("evidence_manifest")
        if not isinstance(manifest, list) or not manifest:
            errors.append("activity heartbeat {} has no hashed evidence manifest".format(event.get("seq")))
            continue
        evidence_paths = payload.get("evidence") or []
        if evidence_paths != [item.get("path") for item in manifest]:
            errors.append("activity heartbeat {} evidence paths do not match its manifest".format(event.get("seq")))
        for item in manifest:
            raw_path = item.get("path")
            size_bytes = item.get("size_bytes")
            prefix_hash = item.get("prefix_sha256")
            if (
                not isinstance(raw_path, str)
                or not isinstance(size_bytes, int)
                or isinstance(size_bytes, bool)
                or size_bytes <= 0
                or not is_sha256(prefix_hash)
            ):
                errors.append("activity heartbeat {} has an invalid evidence manifest item".format(event.get("seq")))
                continue
            try:
                candidate, _ = project_file(paths, raw_path, "recorded heartbeat evidence")
                if candidate.stat().st_size < size_bytes:
                    errors.append("recorded heartbeat evidence was truncated: {}".format(raw_path))
                elif sha256_file_prefix(candidate, size_bytes) != prefix_hash:
                    errors.append("recorded heartbeat evidence prefix changed: {}".format(raw_path))
            except ResearchError as exc:
                errors.append(str(exc))
    return errors


def continuity_attestation_config(contract):
    return contract.get("continuity_attestation") or {"mode": "local-tamper-evident"}


def verifier_command(paths, contract, request_path, receipt_path):
    config = continuity_attestation_config(contract)
    command = config.get("verifier_command") or []
    if not command:
        raise ResearchError("External continuity verifier command is not configured")
    verifier = pinned_direct_verifier(
        command, config.get("verifier_sha256"), "continuity verifier"
    )
    command = [str(verifier)] + list(command[1:])
    substitutions = {"{request}": str(request_path), "{receipt}": str(receipt_path)}
    return [substitutions.get(token, token) for token in command]


def verify_external_attestation(paths, contract, request_path, receipt_path):
    request_bytes, request = read_json_bytes(request_path, "continuity request")
    receipt_bytes, receipt = read_json_bytes(receipt_path, "continuity receipt")
    request_hash = sha256_bytes(request_bytes)
    receipt_hash = sha256_bytes(receipt_bytes)
    try:
        completed = subprocess.run(
            verifier_command(paths, contract, request_path, receipt_path),
            cwd=str(paths["root"]),
            capture_output=True,
            text=True,
            timeout=120,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ResearchError("Continuity verifier could not run: {}".format(exc)) from exc
    if completed.returncode != 0:
        raise ResearchError(
            "Continuity attestation verification failed: {}".format(
                completed.stderr.strip() or completed.stdout.strip() or "verifier returned nonzero"
            )
        )
    verified_hashes = verifier_digest_output(
        completed,
        ("request_sha256", "receipt_sha256"),
        "continuity verifier",
    )
    if verified_hashes["request_sha256"] != request_hash:
        raise ResearchError("Continuity verifier examined different request bytes")
    if verified_hashes["receipt_sha256"] != receipt_hash:
        raise ResearchError("Continuity verifier examined different receipt bytes")
    require_unchanged_file(request_path, request_hash, "Continuity request")
    require_unchanged_file(receipt_path, receipt_hash, "Continuity receipt")
    config = continuity_attestation_config(contract)
    request_fields = {
        "schema_version",
        "type",
        "nonce",
        "phase",
        "project_id",
        "sprint_id",
        "goal_id",
        "sequence",
        "charter_hash",
        "eval_contract_hash",
        "pre_ledger_head_hash",
        "previous_receipt_sha256",
        "kind",
        "note",
        "evidence_manifest",
        "created_at",
    }
    if set(request) != request_fields:
        raise ResearchError("Continuity request fields do not match the canonical schema")
    if request.get("schema_version") != 1 or request.get("type") != "continuity-attestation-request":
        raise ResearchError("Continuity request type or schema version is invalid")
    if not isinstance(request.get("nonce"), str) or len(request["nonce"]) < 16:
        raise ResearchError("Continuity request nonce is invalid")
    if request.get("phase") not in {"start", "heartbeat"}:
        raise ResearchError("Continuity request phase is invalid")
    if not isinstance(request.get("project_id"), str) or not request["project_id"].strip():
        raise ResearchError("Continuity request project_id is invalid")
    if not isinstance(request.get("sprint_id"), str) or not re.fullmatch(
        r"S[0-9]{3,}", request["sprint_id"]
    ):
        raise ResearchError("Continuity request sprint_id is invalid")
    if request.get("goal_id") is not None and (
        not isinstance(request["goal_id"], str) or not request["goal_id"].strip()
    ):
        raise ResearchError("Continuity request goal_id is invalid")
    if (
        not isinstance(request.get("sequence"), int)
        or isinstance(request.get("sequence"), bool)
        or request["sequence"] < 0
    ):
        raise ResearchError("Continuity request sequence is invalid")
    for field in ("charter_hash", "eval_contract_hash"):
        if not is_sha256(request.get(field)):
            raise ResearchError("Continuity request {} is invalid".format(field))
    if request.get("pre_ledger_head_hash") != "GENESIS" and not is_sha256(
        request.get("pre_ledger_head_hash")
    ):
        raise ResearchError("Continuity request pre_ledger_head_hash is invalid")
    if request.get("previous_receipt_sha256") is not None and not is_sha256(
        request.get("previous_receipt_sha256")
    ):
        raise ResearchError("Continuity request previous_receipt_sha256 is invalid")
    if not isinstance(request.get("evidence_manifest"), list):
        raise ResearchError("Continuity request evidence_manifest is invalid")
    for item in request["evidence_manifest"]:
        if (
            not isinstance(item, dict)
            or set(item) != {"path", "size_bytes", "prefix_sha256"}
            or not isinstance(item.get("path"), str)
            or not item["path"].strip()
            or not isinstance(item.get("size_bytes"), int)
            or isinstance(item.get("size_bytes"), bool)
            or item["size_bytes"] <= 0
            or not is_sha256(item.get("prefix_sha256"))
        ):
            raise ResearchError("Continuity request evidence_manifest item is invalid")
    if not isinstance(request.get("note"), str) or len(request["note"].strip()) < 20:
        raise ResearchError("Continuity request note is invalid")
    if request["phase"] == "start":
        if (
            request["sequence"] != 0
            or request.get("previous_receipt_sha256") is not None
            or request.get("kind") != "system"
            or request["evidence_manifest"] != []
        ):
            raise ResearchError("Continuity start request has invalid phase-specific fields")
    elif (
        request["sequence"] < 1
        or not is_sha256(request.get("previous_receipt_sha256"))
        or request.get("kind") not in {
            "research",
            "literature",
            "experiment",
            "analysis",
            "monitoring",
        }
        or not request["evidence_manifest"]
    ):
        raise ResearchError("Continuity heartbeat request has invalid phase-specific fields")
    receipt_fields = {
        "schema_version",
        "type",
        "attestation_id",
        "attestor_id",
        "attestor_version",
        "scope",
        "project_id",
        "sprint_id",
        "goal_id",
        "phase",
        "sequence",
        "charter_hash",
        "eval_contract_hash",
        "request_sha256",
        "previous_receipt_sha256",
        "evidence_manifest_sha256",
        "observed_at",
        "external_record_id",
        "signature",
    }
    if set(receipt) != receipt_fields:
        raise ResearchError("Continuity receipt fields do not match the canonical schema")
    required = (
        "schema_version",
        "type",
        "attestation_id",
        "attestor_id",
        "attestor_version",
        "scope",
        "project_id",
        "sprint_id",
        "phase",
        "sequence",
        "charter_hash",
        "eval_contract_hash",
        "request_sha256",
        "evidence_manifest_sha256",
        "observed_at",
        "external_record_id",
        "signature",
    )
    missing = [field for field in required if receipt.get(field) in (None, "", [], {})]
    if missing:
        raise ResearchError("Continuity receipt missing required fields: {}".format(", ".join(missing)))
    if receipt["schema_version"] != 1 or receipt["type"] != "continuity-attestation":
        raise ResearchError("Continuity receipt type or schema version is invalid")
    for field in (
        "attestation_id",
        "attestor_id",
        "attestor_version",
        "scope",
        "project_id",
        "sprint_id",
        "phase",
        "external_record_id",
        "signature",
    ):
        if not isinstance(receipt.get(field), str) or not receipt[field].strip():
            raise ResearchError("Continuity receipt {} is invalid".format(field))
    if receipt.get("goal_id") is not None and (
        not isinstance(receipt["goal_id"], str) or not receipt["goal_id"].strip()
    ):
        raise ResearchError("Continuity receipt goal_id is invalid")
    if (
        not isinstance(receipt.get("sequence"), int)
        or isinstance(receipt.get("sequence"), bool)
        or receipt["sequence"] < 0
    ):
        raise ResearchError("Continuity receipt sequence is invalid")
    for field in (
        "charter_hash",
        "eval_contract_hash",
        "request_sha256",
        "evidence_manifest_sha256",
    ):
        if not is_sha256(receipt.get(field)):
            raise ResearchError("Continuity receipt {} is invalid".format(field))
    if receipt.get("previous_receipt_sha256") is not None and not is_sha256(
        receipt.get("previous_receipt_sha256")
    ):
        raise ResearchError("Continuity receipt previous_receipt_sha256 is invalid")
    exact_bindings = {
        "attestor_id": config.get("attestor_id"),
        "attestor_version": config.get("attestor_version"),
        "scope": config.get("required_scope"),
        "project_id": request.get("project_id"),
        "sprint_id": request.get("sprint_id"),
        "goal_id": request.get("goal_id"),
        "phase": request.get("phase"),
        "sequence": request.get("sequence"),
        "charter_hash": request.get("charter_hash"),
        "eval_contract_hash": request.get("eval_contract_hash"),
        "previous_receipt_sha256": request.get("previous_receipt_sha256"),
        "evidence_manifest_sha256": sha256_json(request.get("evidence_manifest") or []),
    }
    for field, expected in exact_bindings.items():
        if receipt.get(field) != expected:
            raise ResearchError("Continuity receipt is bound to a different {}".format(field))
    if receipt["request_sha256"] != request_hash:
        raise ResearchError("Continuity receipt request hash does not match")
    observed = parse_aware_datetime(receipt["observed_at"], "continuity receipt observed_at")
    requested = parse_aware_datetime(request.get("created_at"), "continuity request created_at")
    if observed < requested - dt.timedelta(minutes=5):
        raise ResearchError("Continuity receipt observed_at predates its request")
    if observed > requested + dt.timedelta(minutes=5):
        raise ResearchError("Continuity receipt observed_at is too far after its request")
    if observed > dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=5):
        raise ResearchError("Continuity receipt observed_at is in the future")
    return request, receipt, {
        "request_sha256": request_hash,
        "receipt_sha256": receipt_hash,
    }


def issue_external_attestation(
    paths,
    state,
    sprint_id,
    goal_id,
    phase,
    sequence,
    kind,
    note,
    evidence_manifest,
    previous_receipt_sha256,
):
    config = continuity_attestation_config(state["contract"])
    if config.get("mode") != "external-authenticated":
        return None
    stem = "{}-{:06d}-{}".format(sprint_id, sequence, phase)
    request_path = paths["continuity_requests"] / "{}.json".format(stem)
    receipt_path = paths["continuity_receipts"] / "{}.json".format(stem)
    quarantine_unreferenced_artifact(paths, request_path, state["events"])
    quarantine_unreferenced_artifact(paths, receipt_path, state["events"])
    request = {
        "schema_version": 1,
        "type": "continuity-attestation-request",
        "nonce": secrets.token_hex(16),
        "phase": phase,
        "project_id": state["charter"]["project_id"],
        "sprint_id": sprint_id,
        "goal_id": goal_id,
        "sequence": sequence,
        "charter_hash": state["charter_hash"],
        "eval_contract_hash": state["eval_contract_hash"],
        "pre_ledger_head_hash": state["events"][-1]["event_hash"] if state["events"] else "GENESIS",
        "previous_receipt_sha256": previous_receipt_sha256,
        "kind": kind,
        "note": note,
        "evidence_manifest": evidence_manifest,
        "created_at": now_utc(),
    }
    write_json(request_path, request)
    substitutions = {"{request}": str(request_path), "{receipt}": str(receipt_path)}
    command = [substitutions.get(token, token) for token in config.get("attest_command") or []]
    try:
        completed = subprocess.run(
            command,
            cwd=str(paths["root"]),
            capture_output=True,
            text=True,
            timeout=120,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        request_path.unlink(missing_ok=True)
        receipt_path.unlink(missing_ok=True)
        raise ResearchError("External continuity attestor could not run: {}".format(exc)) from exc
    if completed.returncode != 0 or not receipt_path.is_file():
        request_path.unlink(missing_ok=True)
        receipt_path.unlink(missing_ok=True)
        raise ResearchError(
            "External continuity attestor failed: {}".format(
                completed.stderr.strip() or completed.stdout.strip() or "no receipt produced"
            )
        )
    try:
        _, receipt, verified_hashes = verify_external_attestation(
            paths, state["contract"], request_path, receipt_path
        )
    except Exception:
        request_path.unlink(missing_ok=True)
        receipt_path.unlink(missing_ok=True)
        raise
    return {
        "continuity_request_path": str(request_path.relative_to(paths["root"])),
        "continuity_request_hash": verified_hashes["request_sha256"],
        "continuity_receipt_path": str(receipt_path.relative_to(paths["root"])),
        "continuity_receipt_hash": verified_hashes["receipt_sha256"],
        "continuity_observed_at": receipt["observed_at"],
        "continuity_sequence": receipt["sequence"],
        "continuity_attestation_id": receipt["attestation_id"],
        "continuity_external_record_id": receipt["external_record_id"],
    }


def validate_continuity_attestations(paths, contract, events, snapshots_by_event):
    errors = []
    chains = {}
    sprint_contracts = {}
    seen_receipts = set()
    seen_ids = set()
    for event in events:
        if event.get("event_type") not in {"sprint_started", "activity_heartbeat"}:
            continue
        payload = event.get("payload") or {}
        sprint_id = payload.get("sprint_id")
        if event["event_type"] == "sprint_started":
            if sprint_id in sprint_contracts:
                errors.append(
                    "Continuity ledger contains more than one start for sprint {}".format(
                        sprint_id
                    )
                )
                continue
            pair = snapshots_by_event.get(event.get("event_hash"))
            if not pair:
                errors.append("Continuity sprint start lacks a validated frozen snapshot pair")
                continue
            sprint_contracts[sprint_id] = pair["contract"]
        sprint_contract = sprint_contracts.get(sprint_id)
        if sprint_contract is None:
            errors.append("Continuity heartbeat has no preceding sprint start")
            continue
        config = continuity_attestation_config(sprint_contract)
        if config.get("mode") != "external-authenticated":
            if payload.get("continuity_receipt_path") or payload.get("continuity_request_path"):
                errors.append("Local continuity event unexpectedly claims an external receipt")
            continue
        request_raw = payload.get("continuity_request_path")
        receipt_raw = payload.get("continuity_receipt_path")
        if not request_raw or not receipt_raw:
            errors.append("{} {} lacks an external continuity receipt".format(event["event_type"], event.get("seq")))
            continue
        request_path = paths["root"] / request_raw
        receipt_path = paths["root"] / receipt_raw
        try:
            request, receipt, verified_hashes = verify_external_attestation(
                paths, sprint_contract, request_path, receipt_path
            )
            previous = chains.get(sprint_id)
            if event["event_type"] == "activity_heartbeat" and previous is None:
                raise ResearchError("Continuity heartbeat has no authenticated start receipt")
            expected_sequence = (
                0
                if event["event_type"] == "sprint_started"
                else previous["sequence"] + 1
            )
            expected_phase = "start" if event["event_type"] == "sprint_started" else "heartbeat"
            expected_previous = None if expected_sequence == 0 else previous.get("receipt_hash")
            if request.get("sequence") != expected_sequence or request.get("phase") != expected_phase:
                raise ResearchError("Continuity attestation sequence or phase is out of order")
            if request.get("previous_receipt_sha256") != expected_previous:
                raise ResearchError("Continuity attestation predecessor does not match")
            if request.get("pre_ledger_head_hash") != event.get("prev_hash"):
                raise ResearchError("Continuity attestation is bound to a different ledger head")
            expected_bindings = {
                "sprint_id": sprint_id,
                "goal_id": payload.get("goal_id") if expected_sequence == 0 else previous["goal_id"],
                "charter_hash": payload.get("charter_hash") if expected_sequence == 0 else previous["charter_hash"],
                "eval_contract_hash": payload.get("eval_contract_hash") if expected_sequence == 0 else previous["eval_contract_hash"],
                "project_id": payload.get("project_id") if expected_sequence == 0 else previous["project_id"],
                "kind": payload.get("continuity_kind") if expected_sequence == 0 else payload.get("kind"),
                "note": payload.get("continuity_note") if expected_sequence == 0 else payload.get("note"),
                "evidence_manifest": (
                    payload.get("continuity_evidence_manifest")
                    if expected_sequence == 0
                    else payload.get("evidence_manifest")
                ),
            }
            for field, expected in expected_bindings.items():
                if request.get(field) != expected:
                    raise ResearchError(
                        "Continuity request does not match event {}".format(field)
                    )
            receipt_hash = verified_hashes["receipt_sha256"]
            if receipt_hash in seen_receipts or receipt.get("attestation_id") in seen_ids:
                raise ResearchError("Continuity attestation receipt was replayed")
            observed = parse_aware_datetime(receipt["observed_at"], "continuity receipt observed_at")
            if previous and observed <= previous["observed"]:
                raise ResearchError("Continuity attestation observed_at is not strictly increasing")
            if payload.get("continuity_observed_at") != receipt["observed_at"]:
                raise ResearchError("Ledger continuity timestamp differs from the receipt")
            payload_bindings = {
                "continuity_request_hash": verified_hashes["request_sha256"],
                "continuity_receipt_hash": receipt_hash,
                "continuity_sequence": receipt["sequence"],
                "continuity_attestation_id": receipt["attestation_id"],
                "continuity_external_record_id": receipt["external_record_id"],
            }
            for field, expected in payload_bindings.items():
                if payload.get(field) != expected:
                    raise ResearchError("Ledger {} differs from the continuity receipt".format(field))
            seen_receipts.add(receipt_hash)
            seen_ids.add(receipt.get("attestation_id"))
            chains[sprint_id] = {
                "sequence": expected_sequence,
                "receipt_hash": receipt_hash,
                "observed": observed,
                "project_id": request["project_id"],
                "goal_id": request.get("goal_id"),
                "charter_hash": request["charter_hash"],
                "eval_contract_hash": request["eval_contract_hash"],
            }
        except ResearchError as exc:
            errors.append(str(exc))
    return errors


def derive_state(paths):
    charter = read_json(paths["charter"])
    contract = read_json(paths["eval"])
    events = load_events(paths)
    verify_ledger(events)
    snapshot_errors, snapshots_by_event = validate_snapshot_bindings(paths, events)
    integrity_errors = (
        live_verifier_pin_errors(contract)
        + validate_recorded_files(paths, events)
        + validate_recorded_claims(paths, events)
        + validate_heartbeat_evidence(paths, events)
        + snapshot_errors
    )
    if integrity_errors:
        raise ResearchError("Recorded evidence integrity failure:\n- " + "\n- ".join(integrity_errors))
    continuity_errors = validate_continuity_attestations(
        paths, contract, events, snapshots_by_event
    )
    if continuity_errors:
        raise ResearchError(
            "Recorded evidence integrity failure:\n- " + "\n- ".join(continuity_errors)
        )
    approved = None
    active_sprint = None
    active_sprint_event_hash = None
    pending_review = None
    campaign_closed = None
    next_lane = "exploratory"
    for event in events:
        kind = event["event_type"]
        payload = event["payload"]
        if kind == "charter_approved":
            approved = payload
            campaign_closed = None
        elif kind == "sprint_started":
            active_sprint = payload
            active_sprint_event_hash = event["event_hash"]
            pending_review = None
        elif kind == "review_prepared":
            pending_review = dict(payload)
            pending_review["finalized"] = False
        elif kind == "review_finalized" and pending_review and payload.get("review_id") == pending_review.get("review_id"):
            pending_review["finalized"] = True
            pending_review["file_hash"] = payload.get("file_hash")
        elif kind == "review_decided":
            pending_review = None
            active_sprint = None
            active_sprint_event_hash = None
            decision = payload.get("decision")
            next_lane = "confirmatory" if decision == "confirm" else "exploratory"
            if decision in {"conclude", "stop"}:
                campaign_closed = decision
            if decision == "revise-charter":
                approved = None
    sprint_charter = charter
    sprint_contract = contract
    if active_sprint:
        pair = snapshots_by_event.get(active_sprint_event_hash)
        if not pair:
            raise ResearchError("Active sprint lacks a validated frozen snapshot pair")
        sprint_charter = pair["charter"]
        sprint_contract = pair["contract"]
    charter_hash = sha256_json(charter)
    contract_hash = sha256_json(contract)
    status = "needs_charter_approval"
    next_action = "human_approve_charter"
    if campaign_closed:
        status = "closed"
        next_action = "none"
    elif approved is None:
        status = "needs_charter_approval"
        next_action = "human_approve_charter"
    elif approved.get("charter_hash") != charter_hash:
        status = "charter_changed"
        next_action = "human_review_charter_change"
    elif approved.get("eval_contract_hash") != contract_hash:
        status = "eval_contract_changed"
        next_action = "human_review_eval_contract_change"
    elif active_sprint:
        if active_sprint.get("charter_hash") != charter_hash:
            status = "charter_changed"
            next_action = "prepare_review"
        elif active_sprint.get("eval_contract_hash") != contract_hash:
            status = "eval_contract_changed"
            next_action = "prepare_review"
        else:
            current_protected = protected_snapshot(paths, contract)
            if current_protected != active_sprint.get("protected_paths", {}):
                status = "integrity_alert"
                next_action = "prepare_review"
            elif pending_review:
                status = "human_review" if pending_review.get("finalized") else "review_draft"
                next_action = "human_decide" if pending_review.get("finalized") else "fill_and_finalize_review"
            else:
                status = "sprint_active"
                next_action = "run_inner_loop"
    else:
        status = "ready_for_sprint"
        next_action = "start_{}_sprint".format(next_lane)
    state = {
        "charter": charter,
        "contract": contract,
        "sprint_charter": sprint_charter,
        "sprint_contract": sprint_contract,
        "snapshot_pairs": snapshots_by_event,
        "events": events,
        "approved": approved,
        "active_sprint": active_sprint,
        "pending_review": pending_review,
        "campaign_closed": campaign_closed,
        "charter_hash": charter_hash,
        "eval_contract_hash": contract_hash,
        "status": status,
        "next_action": next_action,
        "next_lane": next_lane,
    }
    certificate_errors = validate_all_continuity_certificates(paths, state)
    if certificate_errors:
        raise ResearchError(
            "Recorded continuity certificate integrity failure:\n- "
            + "\n- ".join(certificate_errors)
        )
    return state


def events_for_sprint(state):
    sprint = state.get("active_sprint")
    if not sprint:
        return []
    sprint_id = sprint["sprint_id"]
    return [event for event in state["events"] if event.get("payload", {}).get("sprint_id") == sprint_id]


def state_for_sprint(paths, state, sprint_id):
    starts = [
        event
        for event in state["events"]
        if event.get("event_type") == "sprint_started"
        and (event.get("payload") or {}).get("sprint_id") == sprint_id
    ]
    if not starts:
        raise ResearchError("Unknown sprint {}".format(sprint_id))
    if len(starts) != 1:
        raise ResearchError("Sprint {} must have exactly one start event".format(sprint_id))
    start_event = starts[0]
    sprint = start_event.get("payload") or {}
    pair = (state.get("snapshot_pairs") or {}).get(start_event.get("event_hash"))
    if not pair:
        raise ResearchError("Sprint {} lacks a validated frozen snapshot pair".format(sprint_id))
    replay = dict(state)
    replay["active_sprint"] = sprint
    replay["pending_review"] = None
    replay["sprint_charter"] = pair["charter"]
    replay["sprint_contract"] = pair["contract"]
    return replay


def metric_mean(metric):
    values = metric.get("values") or []
    numeric = [float(value) for value in values if isinstance(value, (int, float))]
    return statistics.mean(numeric) if numeric else None


def sprint_elapsed_hours(state):
    if not state.get("active_sprint"):
        return 0.0
    started = dt.datetime.fromisoformat(state["active_sprint"]["started_at"])
    return max(0.0, (dt.datetime.now(dt.timezone.utc) - started).total_seconds() / 3600.0)


def freeze_streak_segment(segment):
    frozen = dict(segment)
    for field in (
        "event_hashes",
        "heartbeat_event_hashes",
        "evidence_manifest_hashes",
        "attestation_receipt_hashes",
        "external_record_ids",
    ):
        frozen[field] = list(segment[field])
    return frozen


def new_streak_segment(sprint_id, index, point):
    payload = point["event"].get("payload") or {}
    is_heartbeat = point["event"]["event_type"] == "activity_heartbeat"
    manifest = payload.get("evidence_manifest") or []
    receipt_hash = payload.get("continuity_receipt_hash")
    external_record_id = payload.get("continuity_external_record_id")
    return {
        "streak_id": "{}-T{:03d}".format(sprint_id, index),
        "started_at": point["timestamp"],
        "ended_at": point["timestamp"],
        "start_event_hash": point["event"]["event_hash"],
        "end_event_hash": point["event"]["event_hash"],
        "credited_seconds": 0.0,
        "accepted_intervals": 0,
        "max_accepted_gap_seconds": 0.0,
        "event_hashes": [point["event"]["event_hash"]],
        "heartbeat_event_hashes": [point["event"]["event_hash"]] if is_heartbeat else [],
        "evidence_manifest_hashes": [sha256_json(manifest)] if manifest else [],
        "attestation_receipt_hashes": [receipt_hash] if receipt_hash else [],
        "external_record_ids": [external_record_id] if external_record_id else [],
    }


def continuity_points(state):
    if not state.get("active_sprint"):
        return []
    mode = continuity_attestation_config(state.get("sprint_contract") or state["contract"]).get("mode")
    points = []
    for event in events_for_sprint(state):
        if event["event_type"] not in {"sprint_started", "activity_heartbeat"}:
            continue
        payload = event.get("payload") or {}
        raw_timestamp = (
            payload.get("continuity_observed_at")
            if mode == "external-authenticated"
            else event.get("timestamp")
        )
        observed = parse_aware_datetime(raw_timestamp, "continuity event timestamp")
        points.append(
            {
                "event": event,
                "observed": observed,
                "timestamp": observed.isoformat(),
            }
        )
    return points


def heartbeat_accounting(state, now=None, check_liveness=True):
    empty = {
        "proof_mode": continuity_attestation_config(state.get("contract") or {}).get(
            "mode", "local-tamper-evident"
        ),
        "timing_authenticated": False,
        "work_scope_attested": False,
        "goal_identity_authenticated": False,
        "required_continuous_seconds": 0.0,
        "heartbeat_gap_cap_seconds": 0.0,
        "total_credited_seconds": 0.0,
        "credited_seconds": 0.0,
        "current_streak_seconds": 0.0,
        "current_streak_live": False,
        "longest_streak_seconds": 0.0,
        "accepted_intervals": 0,
        "dropped_intervals": 0,
        "streak_break_count": 0,
        "segments": [],
        "breaks": [],
        "latest_break": None,
        "current_segment": None,
        "qualifying_segment": None,
        "last_heartbeat_at": None,
        "seconds_since_last_heartbeat": None,
        "rows": [],
    }
    if not state.get("active_sprint"):
        return empty
    policy = (state.get("sprint_charter") or state["charter"])["autonomy_policy"]
    max_gap_seconds = float(policy["activity_heartbeat_max_gap_minutes"]) * 60.0
    required_seconds = float(policy["human_review_after_continuous_hours"]) * 3600.0
    mode = continuity_attestation_config(state.get("sprint_contract") or state["contract"]).get("mode")
    points = continuity_points(state)
    empty.update(
        {
            "proof_mode": mode,
            "timing_authenticated": mode == "external-authenticated",
            "work_scope_attested": mode == "external-authenticated",
            "goal_identity_authenticated": False,
            "required_continuous_seconds": required_seconds,
            "heartbeat_gap_cap_seconds": max_gap_seconds,
        }
    )
    if not points:
        return empty
    first = points[0]
    sprint_id = state["active_sprint"]["sprint_id"]
    segment_index = 1
    segment = new_streak_segment(sprint_id, segment_index, first)
    segments = []
    breaks = []
    rows = [
        {
            "timestamp": first["timestamp"],
            "kind": "start",
            "gap_seconds": 0.0,
            "credited_seconds": 0.0,
            "status": "streak_anchor",
            "streak_id": segment["streak_id"],
            "evidence": [],
        }
    ]
    previous = first
    total_credited = 0.0
    accepted = 0
    max_accepted_gap = 0.0
    qualifying = None
    for point in points[1:]:
        event = point["event"]
        payload = event.get("payload") or {}
        gap = (point["observed"] - previous["observed"]).total_seconds()
        if gap < 0.0:
            raise ResearchError(
                "Continuity event timestamps are non-monotonic at ledger event {}".format(event["seq"])
            )
        if gap <= max_gap_seconds:
            total_credited += gap
            accepted += 1
            max_accepted_gap = max(max_accepted_gap, gap)
            segment["credited_seconds"] += gap
            segment["accepted_intervals"] += 1
            segment["max_accepted_gap_seconds"] = max(segment["max_accepted_gap_seconds"], gap)
            segment["ended_at"] = point["timestamp"]
            segment["end_event_hash"] = event["event_hash"]
            segment["event_hashes"].append(event["event_hash"])
            segment["heartbeat_event_hashes"].append(event["event_hash"])
            manifest = payload.get("evidence_manifest") or []
            if manifest:
                segment["evidence_manifest_hashes"].append(sha256_json(manifest))
            if payload.get("continuity_receipt_hash"):
                segment["attestation_receipt_hashes"].append(payload["continuity_receipt_hash"])
            if payload.get("continuity_external_record_id"):
                segment["external_record_ids"].append(payload["continuity_external_record_id"])
            row_status = "credited"
            if qualifying is None and segment["credited_seconds"] >= required_seconds:
                qualifying = freeze_streak_segment(segment)
        else:
            segments.append(freeze_streak_segment(segment))
            breaks.append(
                {
                    "break_id": "{}-B{:03d}".format(sprint_id, len(breaks) + 1),
                    "previous_streak_id": segment["streak_id"],
                    "previous_event_hash": previous["event"]["event_hash"],
                    "previous_at": previous["timestamp"],
                    "resume_event_hash": event["event_hash"],
                    "resumed_at": point["timestamp"],
                    "gap_seconds": gap,
                    "cap_seconds": max_gap_seconds,
                    "previous_streak_seconds": segment["credited_seconds"],
                    "reason": "heartbeat_gap_exceeded",
                }
            )
            segment_index += 1
            segment = new_streak_segment(sprint_id, segment_index, point)
            row_status = "break_reset"
        rows.append(
            {
                "timestamp": point["timestamp"],
                "kind": payload.get("kind"),
                "gap_seconds": gap,
                "credited_seconds": gap if row_status == "credited" else 0.0,
                "status": row_status,
                "streak_id": segment["streak_id"],
                "evidence": payload.get("evidence") or [],
            }
        )
        previous = point
    segments.append(freeze_streak_segment(segment))
    current_live = True
    observed_now = now or dt.datetime.now(dt.timezone.utc)
    if observed_now.tzinfo is None or observed_now.utcoffset() is None:
        raise ResearchError("Continuity liveness clock must be timezone-aware")
    observed_now = observed_now.astimezone(dt.timezone.utc)
    since_last = (observed_now - previous["observed"]).total_seconds()
    if since_last < -300.0:
        raise ResearchError("Latest continuity timestamp is more than five minutes in the future")
    open_break = None
    if check_liveness and since_last > max_gap_seconds:
        current_live = False
        open_break = {
            "break_id": "{}-B{:03d}".format(sprint_id, len(breaks) + 1),
            "previous_streak_id": segment["streak_id"],
            "previous_event_hash": previous["event"]["event_hash"],
            "previous_at": previous["timestamp"],
            "resume_event_hash": None,
            "resumed_at": None,
            "gap_seconds": since_last,
            "cap_seconds": max_gap_seconds,
            "previous_streak_seconds": segment["credited_seconds"],
            "reason": "open_heartbeat_gap_exceeded",
        }
        rows.append(
            {
                "timestamp": observed_now.isoformat(),
                "kind": "liveness",
                "gap_seconds": since_last,
                "credited_seconds": 0.0,
                "status": "open_gap_reset",
                "streak_id": None,
                "evidence": [],
            }
        )
    all_breaks = breaks + ([open_break] if open_break else [])
    longest = max((item["credited_seconds"] for item in segments), default=0.0)
    return {
        "proof_mode": mode,
        "timing_authenticated": mode == "external-authenticated",
        "work_scope_attested": mode == "external-authenticated",
        "goal_identity_authenticated": False,
        "required_continuous_seconds": required_seconds,
        "heartbeat_gap_cap_seconds": max_gap_seconds,
        "total_credited_seconds": total_credited,
        "credited_seconds": segment["credited_seconds"] if current_live else 0.0,
        "current_streak_seconds": segment["credited_seconds"] if current_live else 0.0,
        "current_streak_live": current_live,
        "longest_streak_seconds": longest,
        "accepted_intervals": accepted,
        "dropped_intervals": len(all_breaks),
        "max_accepted_gap_seconds": max_accepted_gap,
        "streak_break_count": len(all_breaks),
        "segments": segments,
        "breaks": all_breaks,
        "latest_break": all_breaks[-1] if all_breaks else None,
        "current_segment": freeze_streak_segment(segment) if current_live else None,
        "qualifying_segment": qualifying,
        "last_heartbeat_at": previous["timestamp"],
        "seconds_since_last_heartbeat": max(0.0, since_last),
        "rows": rows,
    }


def current_continuity_certificate_event(state):
    if not state.get("active_sprint"):
        return None
    sprint_id = state["active_sprint"]["sprint_id"]
    certificates = [
        event
        for event in state["events"]
        if event["event_type"] == "continuity_certificate_recorded"
        and event.get("payload", {}).get("sprint_id") == sprint_id
    ]
    return certificates[-1] if certificates else None


def validate_current_continuity_certificate(paths, state):
    event = current_continuity_certificate_event(state)
    if not event:
        return []
    errors = []
    sprint_id = state["active_sprint"]["sprint_id"]
    certificate_events = [
        item
        for item in state["events"]
        if item["event_type"] == "continuity_certificate_recorded"
        and item.get("payload", {}).get("sprint_id") == sprint_id
    ]
    if len(certificate_events) != 1:
        errors.append("active sprint must have exactly one continuity certificate event")
    payload = event.get("payload") or {}
    raw_path = payload.get("continuity_certificate_path")
    if not raw_path:
        return ["continuity certificate ledger event has no file path"]
    try:
        certificate = read_json(paths["root"] / raw_path)
        accounting = heartbeat_accounting(state, check_liveness=False)
        segment = accounting.get("qualifying_segment")
        if not segment:
            errors.append("continuity certificate has no qualifying uninterrupted streak")
            return errors
        expected = {
            "schema_version": SCHEMA_VERSION,
            "certificate_version": 1,
            "certificate_id": payload.get("certificate_id"),
            "project_id": (state.get("sprint_charter") or state["charter"]).get("project_id"),
            "sprint_id": state["active_sprint"]["sprint_id"],
            "goal_id": state["active_sprint"].get("goal_id"),
            "charter_hash": state["active_sprint"]["charter_hash"],
            "eval_contract_hash": state["active_sprint"]["eval_contract_hash"],
            "proof_mode": accounting["proof_mode"],
            "timing_authenticated": accounting["timing_authenticated"],
            "work_scope_attested": accounting["work_scope_attested"],
            "goal_identity_authenticated": accounting["goal_identity_authenticated"],
            "attestation_scope": continuity_attestation_config(
                state.get("sprint_contract") or state["contract"]
            ).get("required_scope"),
            "required_continuous_seconds": accounting["required_continuous_seconds"],
            "heartbeat_gap_cap_seconds": accounting["heartbeat_gap_cap_seconds"],
            "ledger_head_before_certificate": event["prev_hash"],
        }
        for field, value in expected.items():
            if certificate.get(field) != value:
                errors.append("continuity certificate {} binding does not match".format(field))
        recorded_segment = certificate.get("qualifying_streak") or {}
        for field in (
            "streak_id",
            "started_at",
            "ended_at",
            "start_event_hash",
            "end_event_hash",
            "credited_seconds",
            "accepted_intervals",
            "max_accepted_gap_seconds",
            "event_hashes",
            "heartbeat_event_hashes",
            "evidence_manifest_hashes",
            "attestation_receipt_hashes",
            "external_record_ids",
        ):
            if recorded_segment.get(field) != segment.get(field):
                errors.append("continuity certificate qualifying_streak.{} does not match".format(field))
        if certificate.get("breaks_inside_qualifying_streak") != []:
            errors.append("continuity certificate must assert zero breaks inside its qualifying streak")
        qualifying_start = parse_aware_datetime(segment["started_at"], "qualifying streak start")
        prior_breaks = [
            item
            for item in accounting["breaks"]
            if item.get("resumed_at")
            and parse_aware_datetime(item["resumed_at"], "continuity break resume")
            <= qualifying_start
        ]
        if certificate.get("prior_break_count") != len(prior_breaks):
            errors.append("continuity certificate prior_break_count does not match")
        if certificate.get("prior_breaks") != prior_breaks:
            errors.append("continuity certificate prior_breaks do not match")
        expected_claim_boundary = (
            EXTERNAL_CONTINUITY_CLAIM
            if accounting["timing_authenticated"]
            else LOCAL_CONTINUITY_CLAIM
        )
        if certificate.get("claim_boundary") != expected_claim_boundary:
            errors.append("continuity certificate claim_boundary does not match its proof mode")
        created_at = parse_aware_datetime(
            certificate.get("created_at"), "continuity certificate created_at"
        )
        qualifying_end = parse_aware_datetime(segment["ended_at"], "qualifying streak end")
        event_time = parse_aware_datetime(event["timestamp"], "continuity certificate event time")
        if created_at < qualifying_end or created_at > event_time:
            errors.append("continuity certificate created_at is outside its valid recording window")
        expected_payload = {
            "sprint_id": sprint_id,
            "certificate_id": certificate["certificate_id"],
            "proof_mode": accounting["proof_mode"],
            "timing_authenticated": accounting["timing_authenticated"],
            "work_scope_attested": accounting["work_scope_attested"],
            "goal_identity_authenticated": accounting["goal_identity_authenticated"],
            "qualifying_streak_id": segment["streak_id"],
            "qualifying_started_at": segment["started_at"],
            "qualifying_ended_at": segment["ended_at"],
            "qualifying_credited_seconds": segment["credited_seconds"],
            "continuity_certificate_path": raw_path,
            "continuity_certificate_hash": sha256_file(paths["root"] / raw_path),
        }
        for field, value in expected_payload.items():
            if payload.get(field) != value:
                errors.append("continuity certificate event {} does not match".format(field))
        if accounting["proof_mode"] == "external-authenticated":
            if len(segment["attestation_receipt_hashes"]) != len(segment["event_hashes"]):
                errors.append("external continuity certificate is missing witness receipts")
            if certificate.get("timing_authenticated") is not True or certificate.get(
                "work_scope_attested"
            ) is not True:
                errors.append("external continuity certificate lacks explicit witness capabilities")
        elif certificate.get("timing_authenticated") is not False or certificate.get(
            "work_scope_attested"
        ) is not False:
            errors.append("local continuity audit certificate must be unauthenticated")
    except ResearchError as exc:
        errors.append(str(exc))
    return errors


def validate_all_continuity_certificates(paths, state):
    certificate_sprint_ids = []
    for event in state["events"]:
        if event.get("event_type") != "continuity_certificate_recorded":
            continue
        sprint_id = (event.get("payload") or {}).get("sprint_id")
        if not sprint_id:
            return ["continuity certificate event has no sprint_id"]
        certificate_sprint_ids.append(sprint_id)
    errors = []
    for sprint_id in sorted(set(certificate_sprint_ids)):
        try:
            replay = state_for_sprint(paths, state, sprint_id)
            sprint_errors = validate_current_continuity_certificate(paths, replay)
            errors.extend("{}: {}".format(sprint_id, error) for error in sprint_errors)
        except ResearchError as exc:
            errors.append("{}: {}".format(sprint_id, exc))
    return errors


def create_continuity_certificate(paths, state):
    existing = current_continuity_certificate_event(state)
    if existing:
        return existing
    accounting = heartbeat_accounting(state, check_liveness=False)
    segment = accounting.get("qualifying_segment")
    if not segment:
        raise ResearchError("No single uninterrupted 12-hour streak is ready for certification")
    certificate_id = next_id(
        state["events"], "continuity_certificate_recorded", "certificate_id", "K"
    )
    target = paths["continuity_certificates"] / "{}.json".format(certificate_id)
    quarantine_unreferenced_artifact(paths, target, state["events"])
    qualifying_start = parse_aware_datetime(segment["started_at"], "qualifying streak start")
    prior_breaks = []
    for item in accounting["breaks"]:
        resumed_at = item.get("resumed_at")
        if resumed_at and parse_aware_datetime(resumed_at, "continuity break resume") <= qualifying_start:
            prior_breaks.append(item)
    certificate = {
        "schema_version": SCHEMA_VERSION,
        "certificate_version": 1,
        "certificate_id": certificate_id,
        "project_id": (state.get("sprint_charter") or state["charter"])["project_id"],
        "sprint_id": state["active_sprint"]["sprint_id"],
        "goal_id": state["active_sprint"].get("goal_id"),
        "charter_hash": state["active_sprint"]["charter_hash"],
        "eval_contract_hash": state["active_sprint"]["eval_contract_hash"],
        "proof_mode": accounting["proof_mode"],
        "timing_authenticated": accounting["timing_authenticated"],
        "work_scope_attested": accounting["work_scope_attested"],
        "goal_identity_authenticated": accounting["goal_identity_authenticated"],
        "attestation_scope": continuity_attestation_config(
            state.get("sprint_contract") or state["contract"]
        ).get("required_scope"),
        "required_continuous_seconds": accounting["required_continuous_seconds"],
        "heartbeat_gap_cap_seconds": accounting["heartbeat_gap_cap_seconds"],
        "qualifying_streak": segment,
        "breaks_inside_qualifying_streak": [],
        "prior_break_count": len(prior_breaks),
        "prior_breaks": prior_breaks,
        "ledger_head_before_certificate": state["events"][-1]["event_hash"],
        "created_at": now_utc(),
        "claim_boundary": (
            EXTERNAL_CONTINUITY_CLAIM
            if accounting["timing_authenticated"]
            else LOCAL_CONTINUITY_CLAIM
        ),
    }
    write_json(target, certificate)
    try:
        event = append_event(
            paths,
            "continuity_certificate_recorded",
            {
                "sprint_id": state["active_sprint"]["sprint_id"],
                "certificate_id": certificate_id,
                "proof_mode": accounting["proof_mode"],
                "timing_authenticated": accounting["timing_authenticated"],
                "work_scope_attested": accounting["work_scope_attested"],
                "goal_identity_authenticated": accounting["goal_identity_authenticated"],
                "qualifying_streak_id": segment["streak_id"],
                "qualifying_started_at": segment["started_at"],
                "qualifying_ended_at": segment["ended_at"],
                "qualifying_credited_seconds": segment["credited_seconds"],
                "continuity_certificate_path": str(target.relative_to(paths["root"])),
                "continuity_certificate_hash": sha256_file(target),
            },
        )
    except Exception:
        target.unlink(missing_ok=True)
        raise
    return event


def certify_continuity(args):
    paths = project_paths(args.project)
    state = ensure_active_sprint(paths)
    existing = current_continuity_certificate_event(state)
    if existing:
        print("Continuity certificate {} already exists".format(existing["payload"]["certificate_id"]))
        return
    event = create_continuity_certificate(paths, state)
    print(
        "Recorded {} continuity certificate {}".format(
            event["payload"]["proof_mode"], event["payload"]["certificate_id"]
        )
    )


def sprint_result_events(state, after_seq=0):
    return [
        event
        for event in events_for_sprint(state)
        if event["event_type"] == "result_recorded" and event["seq"] > after_seq
    ]


def latest_autonomy_decision(state):
    decisions = [
        event
        for event in events_for_sprint(state)
        if event["event_type"] == "autonomy_decision_recorded"
    ]
    return decisions[-1] if decisions else None


def human_review_reasons(paths, state):
    if state["status"] in {"charter_changed", "eval_contract_changed", "integrity_alert"}:
        return [state["status"]]
    if state["status"] != "sprint_active":
        return []
    charter = state.get("sprint_charter") or state["charter"]
    result_events = sprint_result_events(state)
    results = [event["payload"] for event in result_events]
    valid = [result for result in results if result.get("status") in {"completed", "negative", "inconclusive"}]
    reasons = []
    gates = charter["review_gates"]
    budget = charter["budget"]
    certificate = current_continuity_certificate_event(state)
    if certificate:
        reasons.append("uninterrupted_window_elapsed")
    if len(valid) >= int(budget["max_valid_runs"]):
        reasons.append("valid_run_budget_exhausted")
    gpu_hours = sum(float((result.get("cost") or {}).get("gpu_hours", 0.0)) for result in results)
    if gpu_hours >= float(budget["max_gpu_hours"]):
        reasons.append("gpu_budget_exhausted")
    if sprint_elapsed_hours(state) >= float(budget["max_wall_hours"]):
        reasons.append("wall_time_budget_exhausted")
    hard_triggers = set(gates.get("hard_triggers") or [])
    for result in results:
        for trigger in result.get("triggers") or []:
            if trigger in hard_triggers and trigger not in reasons:
                reasons.append(trigger)
    return sorted(set(reasons))


def internal_decision_reasons(paths, state, ignore_human_boundary=False):
    if state["status"] != "sprint_active" or (
        not ignore_human_boundary and human_review_reasons(paths, state)
    ):
        return []
    charter = state.get("sprint_charter") or state["charter"]
    gates = charter["review_gates"]
    last_decision = latest_autonomy_decision(state)
    after_seq = last_decision["seq"] if last_decision else 0
    recent_events = sprint_result_events(state, after_seq=after_seq)
    results = [event["payload"] for event in recent_events]
    valid = [result for result in results if result.get("status") in {"completed", "negative", "inconclusive"}]
    reasons = []
    if (
        last_decision
        and last_decision["payload"].get("consultation_status") == "failed"
        and any(
            result.get("decision_id") == last_decision["payload"].get("decision_id")
            for result in results
        )
    ):
        reasons.append("fallback_result_ready")
    if len(valid) >= int(gates["internal_decision_every_valid_runs"]):
        reasons.append("evidence_batch_ready")
    gpu_hours = sum(float((result.get("cost") or {}).get("gpu_hours", 0.0)) for result in results)
    if gpu_hours >= float(gates["internal_decision_every_gpu_hours"]):
        reasons.append("internal_gpu_checkpoint")
    internal_triggers = set(gates.get("internal_triggers") or [])
    for result in results:
        for trigger in result.get("triggers") or []:
            if trigger in internal_triggers:
                reasons.append(trigger)
    consecutive_failures = 0
    for result in reversed(results):
        if result.get("status") in {"invalid", "crash", "oom"}:
            consecutive_failures += 1
        else:
            break
    if consecutive_failures >= int(gates["max_consecutive_failures"]):
        reasons.append("repeated_failure")
    primary = next(metric for metric in charter["metrics"] if metric["role"] == "primary")
    threshold_key = "confirm_threshold" if state["active_sprint"]["lane"] == "confirmatory" else "search_threshold"
    threshold = primary.get(threshold_key)
    for result in valid:
        metric = (result.get("metrics") or {}).get(primary["id"])
        mean = metric_mean(metric or {})
        if mean is not None and threshold is not None:
            hit = mean >= threshold if primary["direction"] == "maximize" else mean <= threshold
            if hit:
                reasons.append("primary_threshold_reached")
                break
    guards = [metric for metric in charter["metrics"] if metric["role"] == "guard"]
    for result in valid:
        for guard in guards:
            mean = metric_mean((result.get("metrics") or {}).get(guard["id"], {}))
            threshold = guard.get("failure_threshold")
            if mean is None or threshold is None:
                continue
            violated = mean < threshold if guard["direction"] == "maximize" else mean > threshold
            if violated:
                reasons.append("guard_metric_violation")
    return sorted(set(reasons))


def autonomy_decision_context_hash(state, reasons):
    last_decision = latest_autonomy_decision(state)
    after_seq = last_decision["seq"] if last_decision else 0
    recent = sprint_result_events(state, after_seq=after_seq)
    return sha256_json(
        {
            "sprint_id": state["active_sprint"]["sprint_id"],
            "charter_hash": state["charter_hash"],
            "eval_contract_hash": state["eval_contract_hash"],
            "after_seq": after_seq,
            "reasons": sorted(set(reasons)),
            "result_event_hashes": [event["event_hash"] for event in recent],
        }
    )


def validate_recorded_files(paths, events):
    errors = []
    for event in events:
        payload = event.get("payload", {})
        for path_key, hash_key in (
            ("charter_snapshot_path", "charter_snapshot_hash"),
            ("eval_contract_snapshot_path", "eval_contract_snapshot_hash"),
            ("protocol_path", "protocol_hash"),
            ("result_path", "result_hash"),
            ("receipt_path", "receipt_hash"),
            ("review_path", "file_hash"),
            ("analysis_path", "analysis_hash"),
            ("decision_path", "decision_hash"),
            ("claude_receipt_path", "claude_receipt_hash"),
            ("source_snapshot_path", "source_snapshot_hash"),
            ("continuity_request_path", "continuity_request_hash"),
            ("continuity_receipt_path", "continuity_receipt_hash"),
            ("continuity_certificate_path", "continuity_certificate_hash"),
        ):
            raw_path = payload.get(path_key)
            expected = payload.get(hash_key)
            if not raw_path or not expected:
                continue
            candidate = Path(raw_path)
            if not candidate.is_absolute():
                candidate = paths["root"] / candidate
            if not candidate.is_file():
                errors.append("recorded file is missing: {}".format(raw_path))
            elif sha256_file(candidate) != expected:
                errors.append("recorded file changed after append: {}".format(raw_path))
        for artifact in payload.get("artifacts") or []:
            if not artifact.get("sha256"):
                continue
            candidate = Path(artifact["path"])
            if not candidate.is_absolute():
                candidate = paths["root"] / candidate
            if not candidate.is_file():
                errors.append("recorded artifact is missing: {}".format(artifact["path"]))
            elif sha256_file(candidate) != artifact["sha256"]:
                errors.append("recorded artifact changed after append: {}".format(artifact["path"]))
    return errors


def validate_recorded_claims(paths, events):
    errors = []
    claims = []
    with paths["claims"].open("r", encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, 1):
            if not line.strip():
                continue
            try:
                claims.append(json.loads(line))
            except json.JSONDecodeError as exc:
                errors.append("invalid claim JSON on line {}: {}".format(line_number, exc))
    expected = {
        event["payload"].get("claim_id"): event["payload"].get("claim_hash")
        for event in events
        if event["event_type"] == "claim_recorded"
    }
    actual = {}
    for claim in claims:
        claim_id = claim.get("claim_id")
        if not claim_id:
            errors.append("claim record is missing claim_id")
            continue
        if claim_id in actual:
            errors.append("duplicate claim_id in claims file: {}".format(claim_id))
            continue
        actual[claim_id] = sha256_json(claim)
    for claim_id, claim_hash in expected.items():
        if claim_id not in actual:
            errors.append("recorded claim is missing: {}".format(claim_id))
        elif actual[claim_id] != claim_hash:
            errors.append("recorded claim changed after append: {}".format(claim_id))
    for claim_id in actual:
        if claim_id not in expected:
            errors.append("claim has no ledger event: {}".format(claim_id))
    return errors


def validate_project(args):
    paths = project_paths(args.project)
    charter = read_json(paths["charter"])
    contract = read_json(paths["eval"])
    errors, warnings = validate_charter(charter, contract, strict=args.strict)
    if charter.get("status") == "approved" and not errors:
        try:
            configured_claude_adapter(paths, charter)
        except ResearchError as exc:
            errors.append(str(exc))
    events = load_events(paths)
    try:
        verify_ledger(events)
    except ResearchError as exc:
        errors.append(str(exc))
    errors.extend(validate_recorded_files(paths, events))
    errors.extend(validate_recorded_claims(paths, events))
    if events:
        try:
            state = derive_state(paths)
            if state["active_sprint"]:
                human_reasons = human_review_reasons(paths, state)
                internal_reasons = internal_decision_reasons(paths, state)
                if human_reasons:
                    warnings.append("active human review triggers: {}".format(", ".join(human_reasons)))
                if internal_reasons:
                    warnings.append("active autonomous decision triggers: {}".format(", ".join(internal_reasons)))
        except ResearchError as exc:
            errors.append(str(exc))
    for warning in warnings:
        print("WARNING: {}".format(warning))
    if errors:
        for error in errors:
            print("ERROR: {}".format(error), file=sys.stderr)
        raise ResearchError("Validation failed with {} error(s)".format(len(errors)))
    print("Validation passed{}".format(" (strict)" if args.strict else ""))


def verify_human_authorization(paths, state, authorization_path, action, target):
    authorization_contract = (
        state.get("sprint_contract") if state.get("active_sprint") else state["contract"]
    ) or state["contract"]
    policy = authorization_contract.get("human_authorization") or {"mode": "policy-only"}
    if policy.get("mode") == "policy-only":
        print("WARNING: human authorization is policy-only; the CLI cannot authenticate the actor")
        return None
    if not authorization_path:
        raise ResearchError("This project requires an external human authorization artifact")
    candidate = Path(authorization_path).expanduser().resolve()
    if not candidate.is_file():
        raise ResearchError("Missing human authorization artifact: {}".format(candidate))
    try:
        authorization_bytes = candidate.read_bytes()
    except OSError as exc:
        raise ResearchError(
            "Could not read human authorization artifact {}: {}".format(candidate, exc)
        ) from exc
    authorization_hash = sha256_bytes(authorization_bytes)
    substitutions = {
        "{authorization}": str(candidate),
        "{action}": action,
        "{target}": target,
    }
    template = policy["verifier_command"]
    verifier = pinned_direct_verifier(
        template, policy.get("verifier_sha256"), "human authorization verifier"
    )
    command = [str(verifier)] + [
        substitutions.get(token, token) for token in template[1:]
    ]
    try:
        completed = subprocess.run(
            command,
            cwd=str(paths["root"]),
            capture_output=True,
            text=True,
            timeout=120,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ResearchError("Human authorization verifier could not run: {}".format(exc)) from exc
    if completed.returncode != 0:
        raise ResearchError(
            "Human authorization verification failed: {}".format(
                completed.stderr.strip() or completed.stdout.strip()
            )
        )
    verified_hashes = verifier_digest_output(
        completed, ("authorization_sha256",), "human authorization verifier"
    )
    if verified_hashes["authorization_sha256"] != authorization_hash:
        raise ResearchError("Human authorization verifier examined different artifact bytes")
    require_unchanged_file(candidate, authorization_hash, "Human authorization artifact")
    return {"path": str(candidate), "sha256": authorization_hash, "mode": "external"}


def configured_claude_adapter(paths, charter):
    policy = charter.get("autonomy_policy") or {}
    raw_path = policy.get("ask_claude_adapter_path")
    expected_hash = policy.get("ask_claude_adapter_sha256")
    if is_placeholder(raw_path) or not is_sha256(expected_hash):
        raise ResearchError("The human-approved charter must pin an Ask Claude adapter path and SHA-256")
    adapter = Path(raw_path).expanduser()
    if not adapter.is_absolute():
        adapter = paths["root"] / adapter
    adapter = adapter.resolve()
    if not adapter.is_file():
        raise ResearchError("Human-approved Ask Claude adapter is missing: {}".format(raw_path))
    if sha256_file(adapter) != expected_hash:
        raise ResearchError("Human-approved Ask Claude adapter hash does not match the live file")
    return adapter, expected_hash


def approve_charter(args):
    paths = project_paths(args.project)
    state = derive_state(paths)
    errors, warnings = validate_charter(state["charter"], state["contract"], strict=True)
    if errors:
        raise ResearchError("Cannot approve charter:\n- " + "\n- ".join(errors))
    if state["active_sprint"] or state["pending_review"]:
        raise ResearchError("Cannot approve a charter during an active sprint or pending review")
    configured_claude_adapter(paths, state["charter"])
    previous = [event for event in state["events"] if event["event_type"] == "charter_approved"]
    same_charter = previous and previous[-1]["payload"].get("charter_hash") == state["charter_hash"]
    same_contract = previous and previous[-1]["payload"].get("eval_contract_hash") == state["eval_contract_hash"]
    if same_charter and same_contract:
        print("Charter already approved with hash {}".format(state["charter_hash"]))
        return
    if previous and not same_charter and state["charter"]["version"] <= previous[-1]["payload"].get("version", 0):
        raise ResearchError("A revised charter must increment its version")
    authorization = verify_human_authorization(
        paths,
        state,
        args.authorization,
        "charter_approve",
        "{}:{}".format(state["charter_hash"], state["eval_contract_hash"]),
    )
    snapshot = paths["charters"] / "v{:03d}-{}.json".format(
        state["charter"]["version"], state["charter_hash"][:12]
    )
    if snapshot.exists():
        if read_json(snapshot) != state["charter"]:
            raise ResearchError("Existing charter snapshot does not match the charter being approved")
    else:
        write_json(snapshot, state["charter"])
    contract_snapshot = paths["contracts"] / "v{:03d}-{}.json".format(
        state["charter"]["version"], state["eval_contract_hash"][:12]
    )
    if contract_snapshot.exists():
        if read_json(contract_snapshot) != state["contract"]:
            raise ResearchError("Existing evaluator contract snapshot does not match the contract being approved")
    else:
        write_json(contract_snapshot, state["contract"])
    append_event(
        paths,
        "charter_approved",
        {
            "charter_hash": state["charter_hash"],
            "charter_snapshot_path": str(snapshot.relative_to(paths["root"])),
            "charter_snapshot_hash": sha256_file(snapshot),
            "eval_contract_hash": state["eval_contract_hash"],
            "eval_contract_snapshot_path": str(contract_snapshot.relative_to(paths["root"])),
            "eval_contract_snapshot_hash": sha256_file(contract_snapshot),
            "version": state["charter"]["version"],
            "note": args.note,
            "actor": "human",
            "authorization": authorization,
        },
    )
    for warning in warnings:
        print("WARNING: {}".format(warning))
    print("Approved charter v{} ({})".format(state["charter"]["version"], state["charter_hash"]))


def next_id(events, event_type, payload_key, prefix):
    count = sum(1 for event in events if event["event_type"] == event_type)
    return "{}{:03d}".format(prefix, count + 1)


def start_sprint(args):
    paths = project_paths(args.project)
    state = derive_state(paths)
    if state["status"] != "ready_for_sprint":
        raise ResearchError("Cannot start sprint while status is {}".format(state["status"]))
    if args.lane != state["next_lane"]:
        raise ResearchError("Expected next lane {}, not {}".format(state["next_lane"], args.lane))
    if args.lane == "confirmatory" and state["contract"].get("mode") != "external":
        raise ResearchError("Confirmatory sprints require an external evaluator")
    configured_claude_adapter(paths, state["charter"])
    sprint_id = next_id(state["events"], "sprint_started", "sprint_id", "S")
    start_note = "Uninterrupted autonomy streak started after charter and evaluator validation."
    attestation = issue_external_attestation(
        paths,
        state,
        sprint_id,
        args.goal_id,
        "start",
        0,
        "system",
        start_note,
        [],
        None,
    )
    payload = {
        "sprint_id": sprint_id,
        "project_id": state["charter"]["project_id"],
        "lane": args.lane,
        "charter_hash": state["charter_hash"],
        "charter_version": state["charter"]["version"],
        "charter_snapshot_path": state["approved"].get("charter_snapshot_path"),
        "charter_snapshot_hash": state["approved"].get("charter_snapshot_hash"),
        "eval_contract_hash": state["eval_contract_hash"],
        "eval_contract_snapshot_path": state["approved"].get("eval_contract_snapshot_path"),
        "eval_contract_snapshot_hash": state["approved"].get("eval_contract_snapshot_hash"),
        "started_at": now_utc(),
        "goal_id": args.goal_id,
        "protected_paths": protected_snapshot(paths, state["contract"]),
        "continuity_mode": continuity_attestation_config(state["contract"])["mode"],
        "continuity_kind": "system",
        "continuity_note": start_note,
        "continuity_evidence_manifest": [],
    }
    if attestation:
        payload.update(attestation)
    if "MISSING" in payload["protected_paths"].values():
        raise ResearchError("A protected evaluator path is missing")
    try:
        append_event(paths, "sprint_started", payload)
    except Exception:
        if attestation:
            (paths["root"] / attestation["continuity_request_path"]).unlink(missing_ok=True)
            (paths["root"] / attestation["continuity_receipt_path"]).unlink(missing_ok=True)
        raise
    print(
        "Started {} sprint {} with {} continuity evidence".format(
            args.lane, sprint_id, payload["continuity_mode"]
        )
    )


def ensure_active_sprint(paths):
    state = derive_state(paths)
    if not state["active_sprint"]:
        raise ResearchError("No active sprint")
    if state["status"] not in {"sprint_active", "integrity_alert", "charter_changed", "eval_contract_changed"}:
        raise ResearchError("Sprint is not accepting records while status is {}".format(state["status"]))
    return state


def ensure_new_protocol_allowed(paths):
    state = ensure_active_sprint(paths)
    if state["status"] != "sprint_active":
        raise ResearchError("New protocols blocked by {}".format(state["status"]))
    human_reasons = human_review_reasons(paths, state)
    if human_reasons:
        raise ResearchError("Human review required before new protocols: {}".format(", ".join(human_reasons)))
    if heartbeat_accounting(state).get("qualifying_segment"):
        raise ResearchError("Continuity certificate must be recorded before any new protocol")
    internal_reasons = internal_decision_reasons(paths, state)
    if internal_reasons:
        raise ResearchError(
            "Literature + Ask Claude decision required before new protocols: {}".format(
                ", ".join(internal_reasons)
            )
        )
    return state


def record_activity_heartbeat(args):
    paths = project_paths(args.project)
    state = ensure_active_sprint(paths)
    human_reasons = human_review_reasons(paths, state)
    if human_reasons:
        raise ResearchError("Cannot extend active runtime across a human boundary: {}".format(", ".join(human_reasons)))
    expected_goal_id = state["active_sprint"].get("goal_id")
    if expected_goal_id and args.goal_id != expected_goal_id:
        raise ResearchError("Activity heartbeat must repeat the active sprint Goal ID")
    if not expected_goal_id and args.goal_id:
        raise ResearchError("Activity heartbeat supplied a Goal ID for an unbound sprint")
    if not isinstance(args.note, str) or len(args.note.strip()) < 20:
        raise ResearchError("Activity heartbeat note must describe concrete ongoing work")
    if not args.evidence or not all(isinstance(item, str) and item.strip() for item in args.evidence):
        raise ResearchError("Activity heartbeat requires at least one concrete evidence reference")
    manifest = build_evidence_manifest(paths, args.evidence)
    sprint_events = events_for_sprint(state)
    prior_attested = [
        event
        for event in sprint_events
        if event["event_type"] in {"sprint_started", "activity_heartbeat"}
        and event.get("payload", {}).get("continuity_receipt_hash")
    ]
    previous_receipt_hash = (
        prior_attested[-1]["payload"]["continuity_receipt_hash"] if prior_attested else None
    )
    sequence = (
        int(prior_attested[-1]["payload"]["continuity_sequence"]) + 1
        if prior_attested
        else 1
    )
    attestation = issue_external_attestation(
        paths,
        state,
        state["active_sprint"]["sprint_id"],
        state["active_sprint"].get("goal_id"),
        "heartbeat",
        sequence,
        args.kind,
        args.note.strip(),
        manifest,
        previous_receipt_hash,
    )
    payload = {
        "sprint_id": state["active_sprint"]["sprint_id"],
        "kind": args.kind,
        "note": args.note.strip(),
        "evidence": [item["path"] for item in manifest],
        "evidence_manifest": manifest,
    }
    if attestation:
        payload.update(attestation)
    try:
        append_event(paths, "activity_heartbeat", payload)
    except Exception:
        if attestation:
            (paths["root"] / attestation["continuity_request_path"]).unlink(missing_ok=True)
            (paths["root"] / attestation["continuity_receipt_path"]).unlink(missing_ok=True)
        raise
    refreshed = derive_state(paths)
    accounting = heartbeat_accounting(refreshed)
    certificate = None
    if accounting.get("qualifying_segment") and not current_continuity_certificate_event(refreshed):
        certificate = create_continuity_certificate(paths, refreshed)
        refreshed = derive_state(paths)
        accounting = heartbeat_accounting(refreshed)
    message = (
        "Recorded activity heartbeat; continuous_streak_hours={:.4f}; diagnostic_total_credited_hours={:.4f}; breaks={}".format(
            accounting["current_streak_seconds"] / 3600.0,
            accounting["total_credited_seconds"] / 3600.0,
            accounting["streak_break_count"],
        )
    )
    if certificate:
        message += "; certificate={}".format(certificate["payload"]["certificate_id"])
    print(message)


def require_fields(value, fields, label):
    missing = [field for field in fields if value.get(field) in (None, "", [], {})]
    if missing:
        raise ResearchError("{} missing required fields: {}".format(label, ", ".join(missing)))


def sprint_protocol_events(state):
    return [
        event for event in events_for_sprint(state) if event["event_type"] == "protocol_recorded"
    ]


def pending_protocol_events(state):
    result_ids = {
        event["payload"].get("experiment_id") for event in sprint_result_events(state)
    }
    return [
        event
        for event in sprint_protocol_events(state)
        if event["payload"].get("experiment_id") not in result_ids
    ]


def recorded_protocol_budget(paths, event):
    budget = event["payload"].get("budget")
    if isinstance(budget, dict):
        return budget
    return read_json(paths["root"] / event["payload"]["protocol_path"]).get("budget") or {}


def record_protocol(args):
    paths = project_paths(args.project)
    state = ensure_new_protocol_allowed(paths)
    protocol = read_json(args.file)
    require_fields(
        protocol,
        [
            "experiment_id",
            "hypothesis_id",
            "lane",
            "hypothesis",
            "mechanism",
            "prediction",
            "falsifier",
            "single_change",
            "baseline_run_id",
            "code_commit",
            "config_hash",
            "data_hash",
            "evaluator_id",
            "seeds",
            "command",
            "abort_rules",
            "budget",
        ],
        "protocol",
    )
    experiment_id = protocol["experiment_id"]
    if not EXPERIMENT_ID_RE.match(experiment_id):
        raise ResearchError("Invalid experiment_id: {}".format(experiment_id))
    if protocol["lane"] != state["active_sprint"]["lane"]:
        raise ResearchError("Protocol lane does not match active sprint")
    if protocol["evaluator_id"] != state["contract"]["evaluator_id"]:
        raise ResearchError("Protocol evaluator_id does not match eval contract")
    if protocol["baseline_run_id"] != state["charter"]["baseline"]["run_id"]:
        raise ResearchError("Protocol baseline_run_id does not match charter")
    if not isinstance(protocol["budget"], dict):
        raise ResearchError("Protocol budget must be an object")
    missing_budget = [name for name in ("gpu_hours", "wall_hours") if name not in protocol["budget"]]
    if missing_budget:
        raise ResearchError("Protocol budget must declare: {}".format(", ".join(missing_budget)))
    for budget_name, budget_value in protocol["budget"].items():
        if not isinstance(budget_value, (int, float)) or isinstance(budget_value, bool) or not math.isfinite(budget_value) or budget_value < 0:
            raise ResearchError("Protocol budget {} must be a finite non-negative number".format(budget_name))
    prior_results = [event["payload"] for event in sprint_result_events(state)]
    pending_protocols = pending_protocol_events(state)
    spent_gpu = sum(float((result.get("cost") or {}).get("gpu_hours", 0.0)) for result in prior_results)
    reserved_gpu = sum(
        float(recorded_protocol_budget(paths, event).get("gpu_hours", 0.0))
        for event in pending_protocols
    )
    if spent_gpu + reserved_gpu + float(protocol["budget"]["gpu_hours"]) > float(
        state["charter"]["budget"]["max_gpu_hours"]
    ):
        raise ResearchError("Protocol would exceed the approved GPU-hour budget")
    reserved_wall = sum(
        float(recorded_protocol_budget(paths, event).get("wall_hours", 0.0))
        for event in pending_protocols
    )
    projected_wall = sprint_elapsed_hours(state) + reserved_wall + float(protocol["budget"]["wall_hours"])
    if projected_wall > float(state["charter"]["budget"]["max_wall_hours"]):
        raise ResearchError("Protocol would exceed the approved wall-time budget")
    valid_count = sum(
        result.get("status") in {"completed", "negative", "inconclusive"}
        for result in prior_results
    )
    if valid_count + len(pending_protocols) + 1 > int(state["charter"]["budget"]["max_valid_runs"]):
        raise ResearchError("Protocol would overcommit the approved valid-run budget")
    latest_decision = latest_autonomy_decision(state)
    missing_bindings = [name for name in ("decision_id", "decision_action") if name not in protocol]
    if missing_bindings:
        raise ResearchError("Protocol must declare decision bindings: {}".format(", ".join(missing_bindings)))
    expected_decision_id = latest_decision["payload"]["decision_id"] if latest_decision else None
    if protocol.get("decision_id") != expected_decision_id:
        raise ResearchError(
            "Protocol decision_id must reference the latest autonomous decision ({})".format(
                expected_decision_id or "none"
            )
        )
    expected_action = latest_decision["payload"]["selected_action"] if latest_decision else None
    if protocol.get("decision_action") != expected_action:
        raise ResearchError(
            "Protocol decision_action must match the latest autonomous decision ({})".format(
                expected_action or "none"
            )
        )
    if latest_decision and latest_decision["payload"].get("consultation_status") == "failed":
        fallback_limit = latest_decision["payload"].get("fallback_max_gpu_hours")
        fallback_wall_limit = latest_decision["payload"].get("fallback_max_wall_hours")
        if expected_action not in CONSERVATIVE_FALLBACK_ACTIONS or not isinstance(
            fallback_limit, (int, float)
        ) or not isinstance(fallback_wall_limit, (int, float)):
            raise ResearchError("Latest failed-Claude decision is not a valid conservative fallback")
        prior_children = [
            event
            for event in sprint_protocol_events(state)
            if event["payload"].get("decision_id") == expected_decision_id
        ]
        if prior_children:
            raise ResearchError("A failed-Claude decision authorizes exactly one bounded child protocol")
        if set(protocol["budget"]) != {"gpu_hours", "wall_hours"}:
            raise ResearchError("Failed-Claude fallback budget may only declare gpu_hours and wall_hours")
        if float(protocol["budget"].get("gpu_hours", 0.0)) > float(fallback_limit):
            raise ResearchError(
                "Protocol GPU budget exceeds the failed-Claude fallback limit ({:.3f} GPU-h)".format(
                    float(fallback_limit)
                )
            )
        if float(protocol["budget"].get("wall_hours", 0.0)) > float(fallback_wall_limit):
            raise ResearchError(
                "Protocol wall budget exceeds the failed-Claude fallback limit ({:.3f} hours)".format(
                    float(fallback_wall_limit)
                )
            )
        if protocol["lane"] == "confirmatory" and expected_action != "replicate":
            raise ResearchError("Failed-Claude confirmatory fallback may only replicate")
    expected_seeds = set(
        state["charter"]["evaluation"][
            "confirm_seeds" if protocol["lane"] == "confirmatory" else "search_seeds"
        ]
    )
    if protocol["lane"] == "confirmatory" and list(protocol["seeds"]) != list(
        state["charter"]["evaluation"]["confirm_seeds"]
    ):
        raise ResearchError("Confirmatory protocols must use every approved confirm seed in order")
    if not set(protocol["seeds"]).issubset(expected_seeds):
        raise ResearchError("Protocol seeds are outside the approved lane")
    recorded_ids = {
        event["payload"].get("experiment_id")
        for event in state["events"]
        if event["event_type"] == "protocol_recorded"
    }
    if experiment_id in recorded_ids:
        raise ResearchError("Experiment already has a recorded protocol: {}".format(experiment_id))
    target = paths["experiments"] / experiment_id / "protocol.json"
    if target.exists():
        raise ResearchError("Protocol target already exists: {}".format(target))
    write_json(target, protocol)
    payload = {
        "sprint_id": state["active_sprint"]["sprint_id"],
        "experiment_id": experiment_id,
        "hypothesis_id": protocol["hypothesis_id"],
        "parent_experiment_id": protocol.get("parent_experiment_id"),
        "decision_id": protocol.get("decision_id"),
        "decision_action": protocol.get("decision_action"),
        "lane": protocol["lane"],
        "charter_hash": state["charter_hash"],
        "single_change": protocol["single_change"],
        "budget": protocol["budget"],
        "protocol_path": str(target.relative_to(paths["root"])),
        "protocol_hash": sha256_file(target),
    }
    try:
        append_event(paths, "protocol_recorded", payload)
    except Exception:
        target.unlink(missing_ok=True)
        raise
    print("Recorded protocol {}".format(experiment_id))


def verify_receipt(paths, state, receipt_path, protocol, protocol_event, artifact_manifest_hash):
    receipt_bytes, receipt = read_json_bytes(receipt_path, "evaluator receipt")
    receipt_hash = sha256_bytes(receipt_bytes)
    frozen_charter = state.get("sprint_charter") or state["charter"]
    frozen_contract = state.get("sprint_contract") or state["contract"]
    frozen_charter_hash = state["active_sprint"]["charter_hash"]
    frozen_contract_hash = state["active_sprint"]["eval_contract_hash"]
    experiment_id = protocol["experiment_id"]
    lane = protocol["lane"]
    require_fields(
        receipt,
        [
            "receipt_id",
            "experiment_id",
            "evaluator_id",
            "evaluator_version",
            "charter_hash",
            "lane",
            "metrics",
            "issued_at",
            "verification",
        ],
        "receipt",
    )
    if receipt["experiment_id"] != experiment_id:
        raise ResearchError("Receipt experiment_id mismatch")
    if receipt["evaluator_id"] != frozen_contract["evaluator_id"]:
        raise ResearchError("Receipt evaluator_id mismatch")
    if str(receipt["evaluator_version"]) != str(frozen_contract["evaluator_version"]):
        raise ResearchError("Receipt evaluator_version mismatch")
    if receipt["charter_hash"] != frozen_charter_hash:
        raise ResearchError("Receipt charter hash mismatch")
    if receipt.get("eval_contract_hash") != frozen_contract_hash:
        raise ResearchError("Receipt evaluator contract hash mismatch")
    if receipt["lane"] != lane:
        raise ResearchError("Receipt lane mismatch")
    if set(receipt["metrics"]) != set(frozen_contract["metric_ids"]):
        raise ResearchError("Receipt metric ids do not match eval contract")
    for metric_id, metric in receipt["metrics"].items():
        values = metric.get("values") if isinstance(metric, dict) else None
        if not isinstance(values, list) or len(values) != len(protocol["seeds"]) or not all(
            isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
            for value in values
        ):
            raise ResearchError("Receipt metric {} needs numeric values".format(metric_id))
        if lane == "confirmatory":
            seed_values = metric.get("seed_values")
            expected_keys = [str(seed) for seed in protocol["seeds"]]
            if not isinstance(seed_values, dict) or set(seed_values) != set(expected_keys):
                raise ResearchError("Confirmatory metric {} must bind every approved seed".format(metric_id))
            if [seed_values[key] for key in expected_keys] != values:
                raise ResearchError("Confirmatory metric {} values do not match seed_values".format(metric_id))
    if receipt.get("artifact_manifest_hash") != artifact_manifest_hash:
        raise ResearchError("Receipt artifact manifest hash mismatch")
    trusted = False
    if frozen_contract["mode"] == "external":
        template = frozen_contract["receipt_verifier_command"]
        verifier = pinned_direct_verifier(
            template,
            frozen_contract.get("receipt_verifier_sha256"),
            "external evaluator verifier",
        )
        command = [str(verifier)] + [
            str(Path(receipt_path).resolve()) if token == "{receipt}" else token
            for token in template[1:]
        ]
        try:
            completed = subprocess.run(
                command,
                cwd=str(paths["root"]),
                capture_output=True,
                text=True,
                timeout=120,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ResearchError("External evaluator verifier could not run: {}".format(exc)) from exc
        if completed.returncode != 0:
            raise ResearchError(
                "External receipt verification failed: {}".format(completed.stderr.strip() or completed.stdout.strip())
            )
        verified_hashes = verifier_digest_output(
            completed, ("receipt_sha256",), "external evaluator verifier"
        )
        if verified_hashes["receipt_sha256"] != receipt_hash:
            raise ResearchError("External evaluator verifier examined different receipt bytes")
        require_unchanged_file(receipt_path, receipt_hash, "Evaluator receipt")
        trusted = True
    elif receipt.get("verification", {}).get("mode") != "development-untrusted":
        raise ResearchError("Development receipts must declare verification.mode=development-untrusted")
    if lane == "confirmatory" and not trusted:
        raise ResearchError("Confirmatory results require a trusted external receipt")
    attested = False
    if lane == "confirmatory":
        verification = receipt.get("verification") or {}
        expected_statistical_hash = sha256_json(frozen_charter["evaluation"]["statistical_rule"])
        if verification.get("gates_passed") is not True:
            raise ResearchError("Confirmatory receipt must attest gates_passed=true")
        if receipt.get("baseline_run_id") != frozen_charter["baseline"]["run_id"]:
            raise ResearchError("Confirmatory receipt baseline mismatch")
        if receipt.get("protocol_hash") != protocol_event["payload"]["protocol_hash"]:
            raise ResearchError("Confirmatory receipt protocol hash mismatch")
        if receipt.get("statistical_rule_hash") != expected_statistical_hash:
            raise ResearchError("Confirmatory receipt statistical rule mismatch")
        attested = True
    return receipt, trusted, attested


def artifact_entry(paths, raw):
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = paths["root"] / candidate
    return {
        "path": raw,
        "sha256": sha256_file(candidate) if candidate.is_file() else None,
        "exists": candidate.exists(),
    }


def append_experiment_log(paths, protocol, result, metrics, trusted):
    metric_text = ", ".join(
        "{}={:.6g}".format(metric_id, metric_mean(metric))
        for metric_id, metric in sorted(metrics.items())
        if metric_mean(metric) is not None
    ) or "none"
    lines = [
        "## {} {}\n".format(now_utc(), result["experiment_id"]),
        "- Goal/change: {}\n".format(protocol["single_change"]),
        "- Command/config: `{}`; config `{}`; commit `{}`\n".format(
            protocol["command"] if isinstance(protocol["command"], str) else " ".join(protocol["command"]),
            protocol["config_hash"],
            protocol["code_commit"],
        ),
        "- Data/evaluator: `{}`; `{}`\n".format(protocol["data_hash"], protocol["evaluator_id"]),
        "- Output paths: {}\n".format(", ".join(result.get("artifacts") or ["none"])),
        "- Result: status `{}`; {}; trusted `{}`\n".format(result["status"], metric_text, trusted),
        "- Interpretation: {}\n".format(result["interpretation"]),
        "- Next step: {}\n\n".format(result["next_step"]),
    ]
    with paths["experiments_log"].open("a", encoding="utf-8") as handle:
        handle.writelines(lines)


def record_result(args):
    paths = project_paths(args.project)
    state = ensure_active_sprint(paths)
    result = read_json(args.file)
    require_fields(
        result,
        ["experiment_id", "status", "conclusion", "interpretation", "next_step", "host"],
        "result",
    )
    if result["status"] not in RESULT_STATUSES:
        raise ResearchError("Invalid result status")
    if result["conclusion"] not in CONCLUSIONS:
        raise ResearchError("Invalid conclusion")
    experiment_id = result["experiment_id"]
    protocol_event = next(
        (
            event
            for event in state["events"]
            if event["event_type"] == "protocol_recorded"
            and event["payload"].get("experiment_id") == experiment_id
        ),
        None,
    )
    if not protocol_event:
        raise ResearchError("Result has no recorded protocol: {}".format(experiment_id))
    if protocol_event["payload"]["sprint_id"] != state["active_sprint"]["sprint_id"]:
        raise ResearchError("Result protocol is not part of the active sprint")
    if any(
        event["event_type"] == "result_recorded" and event["payload"].get("experiment_id") == experiment_id
        for event in state["events"]
    ):
        raise ResearchError("Experiment already has a recorded result")
    protocol_path = paths["root"] / protocol_event["payload"]["protocol_path"]
    protocol = read_json(protocol_path)
    if protocol.get("experiment_id") != experiment_id:
        raise ResearchError("Stored protocol experiment_id does not match its ledger event")
    if protocol.get("lane") != protocol_event["payload"].get("lane"):
        raise ResearchError("Stored protocol lane does not match its ledger event")
    if protocol.get("hypothesis_id") != protocol_event["payload"].get("hypothesis_id"):
        raise ResearchError("Stored protocol hypothesis_id does not match its ledger event")
    if protocol_event["payload"].get("charter_hash") != state["active_sprint"]["charter_hash"]:
        raise ResearchError("Protocol is not bound to the active charter")
    failure_only = result["status"] in {"invalid", "crash", "oom"}
    artifacts = [artifact_entry(paths, raw) for raw in result.get("artifacts") or []]
    if not failure_only and not artifacts:
        raise ResearchError("Non-failure results require at least one immutable artifact")
    missing_artifacts = [artifact["path"] for artifact in artifacts if not artifact["exists"]]
    if missing_artifacts:
        raise ResearchError("Result artifacts are missing: {}".format(", ".join(missing_artifacts)))
    artifact_manifest_hash = sha256_json(artifacts)
    receipt = None
    trusted = False
    attested = False
    if args.receipt:
        receipt, trusted, attested = verify_receipt(
            paths, state, args.receipt, protocol, protocol_event, artifact_manifest_hash
        )
    elif not failure_only:
        raise ResearchError("Non-failure results require an evaluator receipt")
    metrics = receipt["metrics"] if receipt else {}
    cost = (receipt or {}).get("cost", result.get("cost", {}))
    if not isinstance(cost, dict):
        raise ResearchError("Result cost must be an object")
    for cost_name, cost_value in cost.items():
        if not isinstance(cost_value, (int, float)) or isinstance(cost_value, bool) or not math.isfinite(cost_value) or cost_value < 0:
            raise ResearchError("Result cost {} must be a finite non-negative number".format(cost_name))
    analysis_path = result.get("analysis_path")
    if not failure_only and not analysis_path:
        raise ResearchError("Non-failure results require analysis_path")
    if analysis_path:
        analysis_candidate = Path(analysis_path)
        if not analysis_candidate.is_absolute():
            analysis_candidate = paths["root"] / analysis_candidate
        if not analysis_candidate.is_file():
            raise ResearchError("Analysis file does not exist: {}".format(analysis_path))
    target_dir = paths["experiments"] / experiment_id
    target = target_dir / "result.json"
    if target.exists():
        raise ResearchError("Result target already exists: {}".format(target))
    normalized_result = dict(result)
    normalized_result["trusted_evaluator"] = trusted
    normalized_result["external_attestation"] = attested
    normalized_result["charter_hash"] = state["active_sprint"]["charter_hash"]
    normalized_result["eval_contract_hash"] = state["active_sprint"]["eval_contract_hash"]
    normalized_result["artifact_manifest_hash"] = artifact_manifest_hash
    normalized_result["metrics"] = metrics
    normalized_result["decision_id"] = protocol.get("decision_id")
    normalized_result["decision_action"] = protocol.get("decision_action")
    write_json(target, normalized_result)
    receipt_target = None
    if receipt:
        receipt_target = target_dir / "evaluator-receipt.json"
        write_json(receipt_target, receipt)
    payload = {
        "sprint_id": state["active_sprint"]["sprint_id"],
        "experiment_id": experiment_id,
        "hypothesis_id": protocol["hypothesis_id"],
        "decision_id": protocol.get("decision_id"),
        "decision_action": protocol.get("decision_action"),
        "lane": protocol["lane"],
        "charter_hash": state["active_sprint"]["charter_hash"],
        "single_change": protocol["single_change"],
        "status": result["status"],
        "conclusion": result["conclusion"],
        "interpretation": result["interpretation"],
        "next_step": result["next_step"],
        "host": result["host"],
        "metrics": metrics,
        "trusted_evaluator": trusted,
        "external_attestation": attested,
        "eval_contract_hash": state["active_sprint"]["eval_contract_hash"],
        "cost": cost,
        "triggers": result.get("triggers") or [],
        "artifacts": artifacts,
        "artifact_manifest_hash": artifact_manifest_hash,
        "analysis_path": analysis_path,
        "analysis_hash": sha256_file(
            (paths["root"] / analysis_path) if analysis_path and not os.path.isabs(analysis_path) else analysis_path
        ) if analysis_path else None,
        "result_path": str(target.relative_to(paths["root"])),
        "result_hash": sha256_file(target),
        "receipt_path": str(receipt_target.relative_to(paths["root"])) if receipt_target else None,
        "receipt_hash": sha256_file(receipt_target) if receipt_target else None,
    }
    try:
        append_event(paths, "result_recorded", payload)
    except Exception:
        target.unlink(missing_ok=True)
        if receipt_target:
            receipt_target.unlink(missing_ok=True)
        raise
    append_experiment_log(paths, protocol, result, metrics, trusted)
    refreshed = derive_state(paths)
    human_reasons = human_review_reasons(paths, refreshed)
    internal_reasons = internal_decision_reasons(paths, refreshed)
    print("Recorded result {} (trusted={})".format(experiment_id, trusted))
    if human_reasons:
        print("Human review now required: {}".format(", ".join(human_reasons)))
    elif internal_reasons:
        print("Autonomous literature + Ask Claude decision required: {}".format(", ".join(internal_reasons)))


def record_claim(args):
    paths = project_paths(args.project)
    state = derive_state(paths)
    claim = read_json(args.file)
    require_fields(
        claim,
        ["claim_id", "claim", "source_id", "url", "locator", "relation", "source_type", "verification_status"],
        "claim",
    )
    if claim["relation"] not in {"support", "contradict", "background"}:
        raise ResearchError("Invalid claim relation")
    if claim["source_type"] not in {"primary", "secondary", "dataset", "documentation"}:
        raise ResearchError("Invalid claim source_type")
    if claim["verification_status"] not in {"verified", "pending", "rejected"}:
        raise ResearchError("Invalid claim verification_status")
    if claim["verification_status"] == "verified" and is_placeholder(claim.get("evidence")):
        raise ResearchError("Verified claims require a source-grounded evidence excerpt or paraphrase")
    normalized = dict(claim)
    normalized.pop("source_snapshot_sha256", None)
    snapshot = None
    snapshot_path = claim.get("source_snapshot_path")
    if claim["verification_status"] == "verified" and not snapshot_path:
        raise ResearchError("Verified claims require source_snapshot_path")
    if snapshot_path:
        snapshot, relative_snapshot = project_file(paths, snapshot_path, "literature source snapshot")
        normalized["source_snapshot_path"] = relative_snapshot
        normalized["source_snapshot_sha256"] = sha256_file(snapshot)
    existing = []
    with paths["claims"].open("r", encoding="utf-8") as handle:
        for line in handle:
            if line.strip():
                existing.append(json.loads(line))
    if any(item.get("claim_id") == normalized["claim_id"] for item in existing):
        raise ResearchError("Duplicate claim_id: {}".format(claim["claim_id"]))
    previous_content = paths["claims"].read_text(encoding="utf-8")
    atomic_write(paths["claims"], previous_content + canonical_json(normalized) + "\n")
    try:
        append_event(
            paths,
            "claim_recorded",
            {
                "sprint_id": state["active_sprint"]["sprint_id"] if state["active_sprint"] else None,
                "claim_id": normalized["claim_id"],
                "claim_hash": sha256_json(normalized),
                "verification_status": normalized["verification_status"],
                "source_snapshot_path": normalized.get("source_snapshot_path"),
                "source_snapshot_hash": normalized.get("source_snapshot_sha256"),
            },
        )
    except Exception:
        atomic_write(paths["claims"], previous_content)
        raise
    print("Recorded claim {}".format(normalized["claim_id"]))


def load_claude_receipt(paths, state, decision_id, context_hash, result_event_hashes, consultation):
    if not isinstance(consultation, dict):
        raise ResearchError("consultation must be an object containing receipt_path")
    unexpected = set(consultation) - {"receipt_path"}
    if unexpected:
        raise ResearchError(
            "Consultation metadata must come from the adapter receipt, not the decision input: {}".format(
                ", ".join(sorted(unexpected))
            )
        )
    require_fields(consultation, ["receipt_path"], "consultation")
    receipt_path, relative_receipt = project_file(
        paths, consultation["receipt_path"], "Ask Claude adapter receipt"
    )
    evidence_dir = paths["decisions"] / "evidence"
    try:
        receipt_path.relative_to(evidence_dir)
    except ValueError as exc:
        raise ResearchError("Ask Claude receipt must be under research/decisions/evidence") from exc
    receipt = read_json(receipt_path)
    receipt_keys = {
        "receipt_version",
        "provider",
        "status",
        "decision_id",
        "context_hash",
        "evidence_ledger_head_hash",
        "result_event_hashes",
        "requested_model",
        "requested_effort",
        "adapter_reported_requested_model",
        "adapter_reported_requested_effort",
        "primary_models",
        "models_used",
        "attempts",
        "adapter_path",
        "adapter_sha256",
        "prompt_sha256",
        "root",
        "repo_tools_enabled",
        "exit_code",
        "failure_class",
        "response",
        "stdout_sha256",
        "stderr_sha256",
        "sanitized_diagnostic",
        "created_at",
    }
    missing_receipt_keys = sorted(receipt_keys - set(receipt))
    if missing_receipt_keys:
        raise ResearchError(
            "Ask Claude receipt missing required keys: {}".format(", ".join(missing_receipt_keys))
        )
    require_fields(
        receipt,
        [
            "receipt_version",
            "provider",
            "status",
            "requested_model",
            "requested_effort",
            "adapter_path",
            "prompt_sha256",
            "root",
            "exit_code",
            "created_at",
        ],
        "Ask Claude receipt",
    )
    if receipt["receipt_version"] != 1 or receipt["provider"] != "claude":
        raise ResearchError("Ask Claude receipt version or provider is invalid")
    if receipt["status"] not in {"success", "failed"}:
        raise ResearchError("Ask Claude receipt status must be success or failed")
    if not isinstance(receipt["requested_model"], str) or not receipt["requested_model"].strip():
        raise ResearchError("Ask Claude receipt requested_model is invalid")
    if receipt["requested_effort"] not in {"low", "medium", "high", "xhigh", "max"}:
        raise ResearchError("Ask Claude receipt requested_effort is invalid")
    if receipt["root"] != str(paths["root"]):
        raise ResearchError("Ask Claude receipt is bound to a different project root")
    expected_head = state["events"][-1]["event_hash"]
    if receipt["decision_id"] != decision_id:
        raise ResearchError("Ask Claude receipt is bound to a different decision_id")
    if receipt["context_hash"] != context_hash:
        raise ResearchError("Ask Claude receipt is bound to a stale decision context")
    if receipt["evidence_ledger_head_hash"] != expected_head:
        raise ResearchError("Ask Claude receipt is bound to a stale evidence ledger head")
    if receipt["result_event_hashes"] != result_event_hashes:
        raise ResearchError("Ask Claude receipt is bound to different triggering results")
    if not result_event_hashes or not all(is_sha256(value) for value in result_event_hashes):
        raise ResearchError("Ask Claude receipt result-event bindings are invalid")
    if not is_sha256(receipt["prompt_sha256"]):
        raise ResearchError("Ask Claude receipt prompt_sha256 is invalid")
    if not is_sha256(receipt["stdout_sha256"]) or not is_sha256(receipt["stderr_sha256"]):
        raise ResearchError("Ask Claude receipt stream hashes are invalid")
    if not isinstance(receipt["repo_tools_enabled"], bool):
        raise ResearchError("Ask Claude receipt repo_tools_enabled is invalid")
    if not isinstance(receipt["sanitized_diagnostic"], str):
        raise ResearchError("Ask Claude receipt sanitized_diagnostic is invalid")
    if not isinstance(receipt["exit_code"], int) or isinstance(receipt["exit_code"], bool):
        raise ResearchError("Ask Claude receipt exit_code is invalid")
    try:
        created_at = dt.datetime.fromisoformat(receipt["created_at"])
    except (TypeError, ValueError) as exc:
        raise ResearchError("Ask Claude receipt created_at is invalid") from exc
    if created_at.tzinfo is None or created_at.utcoffset() is None:
        raise ResearchError("Ask Claude receipt created_at must be timezone-aware")
    current_time = dt.datetime.now(dt.timezone.utc)
    if created_at > current_time + dt.timedelta(minutes=5):
        raise ResearchError("Ask Claude receipt created_at is in the future")
    triggering_events = [
        event for event in sprint_result_events(state) if event["event_hash"] in set(result_event_hashes)
    ]
    latest_trigger = max(dt.datetime.fromisoformat(event["timestamp"]) for event in triggering_events)
    if created_at < latest_trigger:
        raise ResearchError("Ask Claude receipt predates its triggering result evidence")
    reported_model = receipt.get("adapter_reported_requested_model")
    reported_effort = receipt.get("adapter_reported_requested_effort")
    if reported_model and reported_model != receipt["requested_model"]:
        raise ResearchError("Ask Claude adapter-reported model does not match the requested model")
    if reported_effort and reported_effort != receipt["requested_effort"]:
        raise ResearchError("Ask Claude adapter-reported effort does not match the requested effort")

    failure_class = receipt.get("failure_class")
    adapter = Path(receipt["adapter_path"]).expanduser().resolve()
    approved_adapter, approved_hash = configured_claude_adapter(paths, state["charter"])
    if adapter != approved_adapter or receipt.get("adapter_sha256") != approved_hash:
        raise ResearchError("Ask Claude receipt was not produced by the human-approved adapter pin")
    if receipt.get("adapter_sha256") is None:
        if failure_class != "missing_adapter_or_claude":
            raise ResearchError("Ask Claude receipt is missing its adapter binding")
    else:
        if not adapter.is_file() or not is_sha256(receipt.get("adapter_sha256")):
            raise ResearchError("Ask Claude receipt does not bind an available adapter")
        if sha256_file(adapter) != receipt["adapter_sha256"]:
            raise ResearchError("Ask Claude adapter changed before the decision was recorded")

    if receipt["status"] == "success":
        if receipt["exit_code"] != 0 or failure_class not in {None, ""}:
            raise ResearchError("Successful Ask Claude receipt has inconsistent exit metadata")
        if not isinstance(receipt.get("response"), str) or len(receipt["response"].strip()) < 40:
            raise ResearchError("Successful Ask Claude receipt requires a substantive response")
        for field in ("primary_models", "models_used"):
            values = receipt.get(field)
            if not isinstance(values, list) or not values or not all(
                isinstance(value, str) and value.strip() for value in values
            ):
                raise ResearchError("Successful Ask Claude receipt {} is invalid".format(field))
        attempts = receipt.get("attempts")
        if not isinstance(attempts, int) or isinstance(attempts, bool) or attempts < 1:
            raise ResearchError("Successful Ask Claude receipt attempts is invalid")
    else:
        if receipt["exit_code"] == 0 or failure_class not in ALLOWED_CLAUDE_FAILURE_CLASSES:
            raise ResearchError("Failed Ask Claude receipt has an unsupported failure class")
        if receipt.get("response") not in (None, ""):
            raise ResearchError("Failed Ask Claude receipt must not contain a successful response")
    for event in state["events"]:
        if event["event_type"] != "autonomy_decision_recorded":
            continue
        payload = event["payload"]
        if payload.get("claude_receipt_hash") == sha256_file(receipt_path) or payload.get(
            "claude_receipt_path"
        ) == relative_receipt:
            raise ResearchError("Ask Claude receipt has already been consumed by another decision")
    return receipt, relative_receipt, sha256_file(receipt_path)


def record_autonomy_decision(args):
    paths = project_paths(args.project)
    state = ensure_active_sprint(paths)
    human_reasons = human_review_reasons(paths, state)
    if human_reasons:
        raise ResearchError("Cannot make an autonomous decision across a human boundary: {}".format(", ".join(human_reasons)))
    if heartbeat_accounting(state).get("qualifying_segment"):
        raise ResearchError("Continuity certificate must be recorded before another autonomous decision")
    reasons = internal_decision_reasons(paths, state)
    if not reasons:
        raise ResearchError("No autonomous decision checkpoint is pending")
    decision = read_json(args.file)
    require_fields(
        decision,
        [
            "decision_id",
            "context_hash",
            "reasons",
            "question",
            "literature_claim_ids",
            "literature_search_summary",
            "codex_preliminary_view",
            "claude_assessment",
            "strongest_counterargument",
            "synthesis",
            "evidence_limitations",
            "selected_action",
            "next_experiment",
            "consultation",
        ],
        "autonomy decision",
    )
    expected_id = next_id(state["events"], "autonomy_decision_recorded", "decision_id", "D")
    if decision["decision_id"] != expected_id:
        raise ResearchError("Expected autonomy decision id {}, not {}".format(expected_id, decision["decision_id"]))
    expected_context = autonomy_decision_context_hash(state, reasons)
    if decision["context_hash"] != expected_context:
        raise ResearchError("Autonomy decision context is stale or does not match the pending evidence")
    if set(decision["reasons"]) != set(reasons):
        raise ResearchError("Autonomy decision reasons must exactly match the pending triggers")
    if decision["selected_action"] not in AUTONOMY_ACTIONS:
        raise ResearchError("Autonomy decision selected_action is invalid")
    for field in (
        "question",
        "literature_search_summary",
        "codex_preliminary_view",
        "claude_assessment",
        "strongest_counterargument",
        "synthesis",
        "evidence_limitations",
        "next_experiment",
    ):
        if not isinstance(decision.get(field), str) or len(decision[field].strip()) < 40:
            raise ResearchError("Autonomy decision {} needs substantive content".format(field))
    claims = []
    with paths["claims"].open("r", encoding="utf-8") as handle:
        for line in handle:
            if line.strip():
                claims.append(json.loads(line))
    claims_by_id = {claim.get("claim_id"): claim for claim in claims}
    claim_ids = list(dict.fromkeys(decision["literature_claim_ids"]))
    if not claim_ids:
        raise ResearchError("Autonomy decisions require verified literature evidence")
    missing_claims = [claim_id for claim_id in claim_ids if claim_id not in claims_by_id]
    if missing_claims:
        raise ResearchError("Autonomy decision references missing claims: {}".format(", ".join(missing_claims)))
    unverified = [
        claim_id
        for claim_id in claim_ids
        if claims_by_id[claim_id].get("verification_status") != "verified"
    ]
    if unverified:
        raise ResearchError("Autonomy decision claims must be verified: {}".format(", ".join(unverified)))
    last_decision = latest_autonomy_decision(state)
    after_seq = last_decision["seq"] if last_decision else 0
    result_event_hashes = [
        event["event_hash"] for event in sprint_result_events(state, after_seq=after_seq)
    ]
    receipt, receipt_path, receipt_hash = load_claude_receipt(
        paths,
        state,
        decision["decision_id"],
        expected_context,
        result_event_hashes,
        decision["consultation"],
    )
    fallback_max_gpu_hours = None
    fallback_max_wall_hours = None
    if receipt["status"] == "failed":
        source_ids = {claims_by_id[claim_id].get("source_id") for claim_id in claim_ids}
        source_urls = {claims_by_id[claim_id].get("url") for claim_id in claim_ids}
        snapshot_hashes = {
            claims_by_id[claim_id].get("source_snapshot_sha256") for claim_id in claim_ids
        }
        if (
            None in source_ids
            or None in source_urls
            or None in snapshot_hashes
            or len(source_ids) < 2
            or len(source_urls) < 2
            or len(snapshot_hashes) < 2
        ):
            raise ResearchError("Claude failure fallback requires two independent source-bound verified claims")
        if decision["selected_action"] not in CONSERVATIVE_FALLBACK_ACTIONS:
            raise ResearchError("Claude failure fallback must choose ablate, replicate, or debug")
        if state["active_sprint"]["lane"] == "confirmatory" and decision["selected_action"] != "replicate":
            raise ResearchError("Failed-Claude confirmatory fallback may only replicate")
        fallback_max_gpu_hours = decision.get("fallback_max_gpu_hours")
        fallback_max_wall_hours = decision.get("fallback_max_wall_hours")
        if (
            not isinstance(fallback_max_gpu_hours, (int, float))
            or isinstance(fallback_max_gpu_hours, bool)
            or not math.isfinite(fallback_max_gpu_hours)
            or fallback_max_gpu_hours <= 0
        ):
            raise ResearchError("Claude failure fallback requires a positive fallback_max_gpu_hours")
        if (
            not isinstance(fallback_max_wall_hours, (int, float))
            or isinstance(fallback_max_wall_hours, bool)
            or not math.isfinite(fallback_max_wall_hours)
            or fallback_max_wall_hours <= 0
        ):
            raise ResearchError("Claude failure fallback requires a positive fallback_max_wall_hours")
        spent_gpu = sum(
            float((event["payload"].get("cost") or {}).get("gpu_hours", 0.0))
            for event in sprint_result_events(state)
        )
        reserved_gpu = sum(
            float(recorded_protocol_budget(paths, event).get("gpu_hours", 0.0))
            for event in pending_protocol_events(state)
        )
        remaining_gpu = max(
            0.0,
            float(state["charter"]["budget"]["max_gpu_hours"]) - spent_gpu - reserved_gpu,
        )
        checkpoint_limit = float(state["charter"]["review_gates"]["internal_decision_every_gpu_hours"])
        allowed_fallback = min(remaining_gpu, checkpoint_limit)
        if float(fallback_max_gpu_hours) > allowed_fallback:
            raise ResearchError(
                "fallback_max_gpu_hours exceeds the conservative approved limit ({:.3f})".format(
                    allowed_fallback
                )
            )
        reserved_wall = sum(
            float(recorded_protocol_budget(paths, event).get("wall_hours", 0.0))
            for event in pending_protocol_events(state)
        )
        remaining_wall = max(
            0.0,
            float(state["charter"]["budget"]["max_wall_hours"])
            - sprint_elapsed_hours(state)
            - reserved_wall,
        )
        policy_wall_limit = float(
            state["charter"]["autonomy_policy"]["claude_failure_max_wall_hours"]
        )
        allowed_wall_fallback = min(remaining_wall, policy_wall_limit)
        if float(fallback_max_wall_hours) > allowed_wall_fallback:
            raise ResearchError(
                "fallback_max_wall_hours exceeds the conservative approved limit ({:.3f})".format(
                    allowed_wall_fallback
                )
            )
    normalized = dict(decision)
    normalized["sprint_id"] = state["active_sprint"]["sprint_id"]
    normalized["charter_hash"] = state["charter_hash"]
    normalized["eval_contract_hash"] = state["eval_contract_hash"]
    normalized["reasons"] = sorted(set(reasons))
    normalized["literature_claim_ids"] = claim_ids
    normalized["consultation"] = {
        "receipt_path": receipt_path,
        "receipt_sha256": receipt_hash,
        "provider": receipt["provider"],
        "status": receipt["status"],
        "requested_model": receipt["requested_model"],
        "requested_effort": receipt["requested_effort"],
        "primary_models": receipt.get("primary_models") or [],
        "models_used": receipt.get("models_used") or [],
        "attempts": receipt.get("attempts"),
        "adapter_path": receipt["adapter_path"],
        "adapter_sha256": receipt.get("adapter_sha256"),
        "prompt_sha256": receipt["prompt_sha256"],
        "failure_class": receipt.get("failure_class"),
    }
    if fallback_max_gpu_hours is None:
        normalized.pop("fallback_max_gpu_hours", None)
        normalized.pop("fallback_max_wall_hours", None)
    else:
        normalized["fallback_max_gpu_hours"] = float(fallback_max_gpu_hours)
        normalized["fallback_max_wall_hours"] = float(fallback_max_wall_hours)
    normalized["recorded_at"] = now_utc()
    target = paths["decisions"] / "{}.json".format(decision["decision_id"])
    if target.exists():
        raise ResearchError("Autonomy decision target already exists: {}".format(target))
    write_json(target, normalized)
    payload = {
        "sprint_id": state["active_sprint"]["sprint_id"],
        "decision_id": decision["decision_id"],
        "context_hash": expected_context,
        "reasons": sorted(set(reasons)),
        "selected_action": decision["selected_action"],
        "literature_claim_ids": claim_ids,
        "consultation_status": receipt["status"],
        "claude_model": receipt["requested_model"],
        "claude_effort": receipt["requested_effort"],
        "claude_failure_class": receipt.get("failure_class"),
        "fallback_max_gpu_hours": float(fallback_max_gpu_hours) if fallback_max_gpu_hours is not None else None,
        "fallback_max_wall_hours": float(fallback_max_wall_hours) if fallback_max_wall_hours is not None else None,
        "evidence_ledger_head_hash": state["events"][-1]["event_hash"],
        "decision_path": str(target.relative_to(paths["root"])),
        "decision_hash": sha256_file(target),
        "claude_receipt_path": receipt_path,
        "claude_receipt_hash": receipt_hash,
    }
    try:
        append_event(paths, "autonomy_decision_recorded", payload)
    except Exception:
        target.unlink(missing_ok=True)
        raise
    print("Recorded autonomous literature + Ask Claude decision {}: {}".format(decision["decision_id"], decision["selected_action"]))


def escape_md(value):
    return str(value).replace("|", "\\|").replace("\n", " ")


def format_metric_summary(metrics):
    parts = []
    for metric_id, metric in sorted((metrics or {}).items()):
        values = [float(value) for value in metric.get("values", [])]
        if not values:
            continue
        mean = statistics.mean(values)
        spread = statistics.stdev(values) if len(values) > 1 else 0.0
        parts.append("{}={:.6g} +/- {:.3g} (n={})".format(metric_id, mean, spread, len(values)))
    return "; ".join(parts) or "none"


def prepare_review(args):
    paths = project_paths(args.project)
    state = ensure_active_sprint(paths)
    if state["pending_review"]:
        raise ResearchError("A review is already pending")
    reasons = human_review_reasons(paths, state)
    authorization = None
    if args.reason == "human_request":
        reasons.append("human_request")
        authorization = verify_human_authorization(
            paths,
            state,
            args.authorization,
            "review_prepare",
            "{}:human_request".format(state["active_sprint"]["sprint_id"]),
        )
    elif args.reason not in reasons:
        raise ResearchError(
            "Human review is not due before one certified uninterrupted 12-hour streak; resolve interim decisions with literature + Ask Claude"
        )
    sprint_events = events_for_sprint(state)
    protocols = [event["payload"] for event in sprint_events if event["event_type"] == "protocol_recorded"]
    results = [event["payload"] for event in sprint_events if event["event_type"] == "result_recorded"]
    decisions = [
        event["payload"] for event in sprint_events if event["event_type"] == "autonomy_decision_recorded"
    ]
    result_ids = {result.get("experiment_id") for result in results}
    outstanding_protocols = [
        protocol for protocol in protocols if protocol.get("experiment_id") not in result_ids
    ]
    if outstanding_protocols:
        raise ResearchError(
            "Review cannot be prepared with outstanding protocols: {}. Record a completed or terminal failure result for each first.".format(
                ", ".join(protocol["experiment_id"] for protocol in outstanding_protocols)
            )
        )
    review_class = "human_requested"
    if args.reason != "human_request":
        exceptional = [reason for reason in reasons if reason != "uninterrupted_window_elapsed"]
        review_class = "exceptional" if exceptional else "scheduled"
    heartbeat_audit = heartbeat_accounting(state)
    certificate_event = current_continuity_certificate_event(state)
    certificate_payload = certificate_event["payload"] if certificate_event else {}
    unresolved_scientific_reasons = internal_decision_reasons(
        paths, state, ignore_human_boundary=True
    )
    claims = []
    with paths["claims"].open("r", encoding="utf-8") as handle:
        for line in handle:
            if line.strip():
                claims.append(json.loads(line))
    review_id = next_id(state["events"], "review_prepared", "review_id", "R")
    gpu_hours = sum(float((result.get("cost") or {}).get("gpu_hours", 0.0)) for result in results)
    valid_count = sum(result.get("status") in {"completed", "negative", "inconclusive"} for result in results)
    trusted_count = sum(bool(result.get("trusted_evaluator")) for result in results)
    frozen_charter = state.get("sprint_charter") or state["charter"]
    frozen_hash = state["active_sprint"]["charter_hash"]
    lines = [
        "# Human Research Review {}\n\n".format(review_id),
        "## Frozen Charter\n\n",
        "- Sprint: `{}` (`{}`)\n".format(state["active_sprint"]["sprint_id"], state["active_sprint"]["lane"]),
        "- Charter: v{} `{}`\n".format(frozen_charter["version"], frozen_hash),
        "- Current charter hash: `{}`\n".format(state["charter_hash"]),
        "- Frozen evaluator contract: `{}`\n".format(state["active_sprint"]["eval_contract_hash"]),
        "- Current evaluator contract: `{}`\n".format(state["eval_contract_hash"]),
        "- Mission: {}\n".format(frozen_charter["mission"]),
        "- Research question: {}\n".format(frozen_charter["research_question"]),
        "- Review triggers: {}\n".format(", ".join(sorted(set(reasons))) or "human_request"),
        "- Review class: `{}`\n\n".format(review_class),
        "## Budget And Coverage\n\n",
        "- Protocols: {}\n".format(len(protocols)),
        "- Results: {} total, {} valid, {} trusted\n".format(len(results), valid_count, trusted_count),
        "- Autonomous decisions: {} ({} Claude failures)\n".format(
            len(decisions), sum(decision.get("consultation_status") == "failed" for decision in decisions)
        ),
        "- Outstanding protocols without results: {}\n".format(len(outstanding_protocols)),
        "- Unresolved scientific decision signals at review: {}\n".format(
            ", ".join(unresolved_scientific_reasons) or "none"
        ),
        "- Continuity evidence: `{}` (timing authenticated: {}; work scope attested: {}; Goal identity authenticated: {})\n".format(
            heartbeat_audit["proof_mode"],
            "yes" if heartbeat_audit["timing_authenticated"] else "no",
            "yes" if heartbeat_audit["work_scope_attested"] else "no",
            "yes" if heartbeat_audit["goal_identity_authenticated"] else "no",
        ),
        "- Current uninterrupted streak: {:.3f} hours\n".format(
            heartbeat_audit["current_streak_seconds"] / 3600.0
        ),
        "- Longest uninterrupted streak: {:.3f} hours\n".format(
            heartbeat_audit["longest_streak_seconds"] / 3600.0
        ),
        "- Total credited intervals (diagnostic only): {:.3f} hours\n".format(
            heartbeat_audit["total_credited_seconds"] / 3600.0
        ),
        "- Heartbeat intervals: {} credited, {} streak resets\n".format(
            heartbeat_audit["accepted_intervals"], heartbeat_audit["dropped_intervals"]
        ),
        "- Continuity certificate: `{}` (`{}`)\n".format(
            certificate_payload.get("continuity_certificate_path") or "none",
            certificate_payload.get("continuity_certificate_hash") or "none",
        ),
        "- Elapsed wall hours: {:.3f}\n".format(sprint_elapsed_hours(state)),
        "- GPU hours recorded: {:.3f}\n\n".format(gpu_hours),
        "## Autonomous Literature And Claude Decisions\n\n",
        "| Decision | Reasons | Action | Claims | Claude | Model | Failure | Receipt | Receipt SHA-256 |\n",
        "|---|---|---|---|---|---|---|---|---|\n",
        "## Complete Experiment Table\n\n",
        "| Experiment | Hypothesis | Change | Lane | Status | Metrics | Trusted | Cost GPU-h |\n",
        "|---|---|---|---|---|---|---:|---:|\n",
    ]
    decision_rows = []
    for decision in decisions:
        decision_rows.append(
            "| {} | {} | {} | {} | {} | {} | {} | {} | {} |\n".format(
                escape_md(decision.get("decision_id")),
                escape_md(", ".join(decision.get("reasons") or [])),
                escape_md(decision.get("selected_action")),
                escape_md(", ".join(decision.get("literature_claim_ids") or [])),
                escape_md(decision.get("consultation_status")),
                escape_md(decision.get("claude_model")),
                escape_md(decision.get("claude_failure_class") or "none"),
                escape_md(decision.get("claude_receipt_path")),
                escape_md(decision.get("claude_receipt_hash")),
            )
        )
    if not decision_rows:
        decision_rows.append("| none | none | none | none | none | none | none | none | none |\n")
    experiment_heading_index = lines.index("## Complete Experiment Table\n\n")
    lines[experiment_heading_index:experiment_heading_index] = decision_rows + ["\n"]
    for result in results:
        lines.append(
            "| {} | {} | {} | {} | {} | {} | {} | {:.3f} |\n".format(
                escape_md(result.get("experiment_id")),
                escape_md(result.get("hypothesis_id")),
                escape_md(result.get("single_change")),
                escape_md(result.get("lane")),
                escape_md(result.get("status")),
                escape_md(format_metric_summary(result.get("metrics"))),
                "yes" if result.get("trusted_evaluator") else "no",
                float((result.get("cost") or {}).get("gpu_hours", 0.0)),
            )
        )
    if not results:
        lines.append("| none | none | none | none | none | none | no | 0 |\n")
    lines.extend(
        [
            "\n## Outstanding Protocol Reservations\n\n",
            "| Experiment | Decision | Action | GPU-h Reserved | Wall-h Reserved | Protocol |\n",
            "|---|---|---|---:|---:|---|\n",
        ]
    )
    for protocol in outstanding_protocols:
        budget = protocol.get("budget") or {}
        lines.append(
            "| {} | {} | {} | {:.3f} | {:.3f} | {} |\n".format(
                escape_md(protocol.get("experiment_id")),
                escape_md(protocol.get("decision_id") or "none"),
                escape_md(protocol.get("decision_action") or "none"),
                float(budget.get("gpu_hours", 0.0)),
                float(budget.get("wall_hours", 0.0)),
                escape_md(protocol.get("protocol_path")),
            )
        )
    if not outstanding_protocols:
        lines.append("| none | none | none | 0 | 0 | none |\n")
    lines.extend(
        [
            "\n## Uninterrupted Streak Accounting\n\n",
            "| Timestamp | Streak | Kind | Gap min | Credited min | Status | Evidence |\n",
            "|---|---|---|---:|---:|---|---|\n",
        ]
    )
    for row in heartbeat_audit["rows"]:
        evidence = ", ".join(str(value) for value in row["evidence"]) or "none"
        lines.append(
            "| {} | {} | {} | {:.3f} | {:.3f} | {} | {} |\n".format(
                escape_md(row["timestamp"]),
                escape_md(row.get("streak_id") or "none"),
                escape_md(row.get("kind")),
                float(row["gap_seconds"]) / 60.0,
                float(row["credited_seconds"]) / 60.0,
                escape_md(row["status"]),
                escape_md(evidence),
            )
        )
    if not heartbeat_audit["rows"]:
        lines.append("| none | none | none | 0 | 0 | none | none |\n")
    failed = [
        result
        for result in results
        if result.get("status") in {"negative", "inconclusive", "invalid", "crash", "oom"}
    ]
    lines.extend(["\n## Failed, Invalid, And Negative Evidence\n\n"])
    if failed:
        for result in failed:
            lines.append("- `{}`: {}. {}\n".format(result["experiment_id"], result["status"], result["interpretation"]))
    else:
        lines.append("- No negative, inconclusive, invalid, crashed, or OOM runs were recorded in this sprint.\n")
    verified = sum(claim.get("verification_status") == "verified" for claim in claims)
    lines.extend(
        [
            "\n## Literature Evidence\n\n",
            "- Claims in ledger: {} total, {} verified.\n\n".format(len(claims), verified),
            "| Claim | Source | Status | Snapshot | Snapshot SHA-256 | Locator |\n",
            "|---|---|---|---|---|---|\n",
        ]
    )
    for claim in claims:
        lines.append(
            "| {} | {} | {} | {} | {} | {} |\n".format(
                escape_md(claim.get("claim_id")),
                escape_md(claim.get("source_id")),
                escape_md(claim.get("verification_status")),
                escape_md(claim.get("source_snapshot_path") or "none"),
                escape_md(claim.get("source_snapshot_sha256") or "none"),
                escape_md(claim.get("locator")),
            )
        )
    if not claims:
        lines.append("| none | none | none | none | none | none |\n")
    lines.extend(
        [
            "\n",
            "## AI Synthesis\n\n",
            "AI_FILL: Supported, refuted, and inconclusive hypotheses.\n\n",
            "## Strongest Interpretation And Alternative\n\n",
            "AI_FILL: State the strongest explanation and the strongest plausible alternative.\n\n",
            "## Integrity And Metric Audit\n\n",
            "AI_FILL: Discuss leakage, evaluator, split, cherry-picking, implementation, and metric risks.\n\n",
            "## Direction Options\n\n",
            "AI_FILL: Provide 2-4 bounded options with cost, expected information gain, and tradeoffs.\n\n",
            "## Recommendation And Human Decision\n\n",
            "AI_FILL: Recommend one option and state the exact decision needed from the human.\n\n",
            "Human decision: pending.\n",
        ]
    )
    target = paths["reviews"] / "{}.md".format(review_id)
    atomic_write(target, "".join(lines))
    append_event(
        paths,
        "review_prepared",
        {
            "sprint_id": state["active_sprint"]["sprint_id"],
            "review_id": review_id,
            "reason": sorted(set(reasons)),
            "review_class": review_class,
            "authorization": authorization,
            "review_path": str(target.relative_to(paths["root"])),
            "prepared_hash": sha256_file(target),
            "continuity_certificate_path": certificate_payload.get("continuity_certificate_path"),
            "continuity_certificate_hash": certificate_payload.get("continuity_certificate_hash"),
        },
    )
    print("Prepared review {} at {}".format(review_id, target))
    print("Fill all AI_FILL sections, then run review finalize.")


def finalize_review(args):
    paths = project_paths(args.project)
    state = derive_state(paths)
    pending = state["pending_review"]
    if not pending or pending.get("review_id") != args.review:
        raise ResearchError("Review {} is not pending".format(args.review))
    if pending.get("finalized"):
        print("Review {} is already finalized".format(args.review))
        return
    target = paths["root"] / pending["review_path"]
    content = target.read_text(encoding="utf-8")
    if "AI_FILL" in content:
        raise ResearchError("Review still contains AI_FILL placeholders")
    required_headings = [
        "## Complete Experiment Table",
        "## AI Synthesis",
        "## Strongest Interpretation And Alternative",
        "## Integrity And Metric Audit",
        "## Direction Options",
        "## Recommendation And Human Decision",
    ]
    missing = [heading for heading in required_headings if heading not in content]
    if missing:
        raise ResearchError("Review is missing required headings: {}".format(", ".join(missing)))
    thin_sections = []
    for index, heading in enumerate(required_headings[1:], 1):
        start = content.index(heading) + len(heading)
        later = [content.find(next_heading, start) for next_heading in required_headings[index + 1 :]]
        later = [position for position in later if position >= 0]
        end = min(later) if later else len(content)
        body = content[start:end].strip()
        if len(body) < 60:
            thin_sections.append(heading)
    if thin_sections:
        raise ResearchError("Review sections need substantive analysis: {}".format(", ".join(thin_sections)))
    append_event(
        paths,
        "review_finalized",
        {
            "sprint_id": state["active_sprint"]["sprint_id"],
            "review_id": args.review,
            "review_path": pending["review_path"],
            "file_hash": sha256_file(target),
        },
    )
    print("Finalized review {}".format(args.review))


def conclusion_ready(state):
    primary = next(metric for metric in state["charter"]["metrics"] if metric["role"] == "primary")
    guards = [metric for metric in state["charter"]["metrics"] if metric["role"] == "guard"]
    confirm_results = [
        event["payload"]
        for event in state["events"]
        if event["event_type"] == "result_recorded"
        and event["payload"].get("lane") == "confirmatory"
        and event["payload"].get("charter_hash") == state["charter_hash"]
        and event["payload"].get("eval_contract_hash") == state["eval_contract_hash"]
        and event["payload"].get("trusted_evaluator")
        and event["payload"].get("external_attestation")
        and event["payload"].get("status") == "completed"
        and event["payload"].get("conclusion") == "supported"
    ]
    for result in confirm_results:
        mean = metric_mean((result.get("metrics") or {}).get(primary["id"], {}))
        if mean is None:
            continue
        primary_ok = mean >= primary["confirm_threshold"] if primary["direction"] == "maximize" else mean <= primary["confirm_threshold"]
        guards_ok = True
        for guard in guards:
            guard_mean = metric_mean((result.get("metrics") or {}).get(guard["id"], {}))
            if guard_mean is None:
                guards_ok = False
                break
            violated = guard_mean < guard["failure_threshold"] if guard["direction"] == "maximize" else guard_mean > guard["failure_threshold"]
            if violated:
                guards_ok = False
                break
        if primary_ok and guards_ok:
            return True
    return False


def decide_review(args):
    paths = project_paths(args.project)
    state = derive_state(paths)
    pending = state["pending_review"]
    if not pending or pending.get("review_id") != args.review:
        raise ResearchError("Review {} is not pending".format(args.review))
    if not pending.get("finalized"):
        raise ResearchError("Review must be finalized before a human decision")
    if args.decision not in DECISIONS:
        raise ResearchError("Invalid decision")
    if args.decision == "confirm" and state["contract"].get("mode") != "external":
        raise ResearchError("Confirm decision requires an external evaluator")
    if args.decision == "conclude" and not conclusion_ready(state):
        raise ResearchError("Conclude requires trusted confirmatory evidence passing primary and guard gates")
    authorization = verify_human_authorization(
        paths,
        state,
        args.authorization,
        "review_decide",
        "{}:{}".format(args.review, args.decision),
    )
    append_event(
        paths,
        "review_decided",
        {
            "sprint_id": state["active_sprint"]["sprint_id"],
            "review_id": args.review,
            "decision": args.decision,
            "note": args.note,
            "actor": "human",
            "authorization": authorization,
        },
    )
    print("Recorded human decision {} for {}".format(args.decision, args.review))
    if args.decision == "revise-charter":
        print("Increment, edit, and explicitly approve the revised charter before another sprint.")


def status_payload(paths):
    state = derive_state(paths)
    human_reasons = human_review_reasons(paths, state)
    internal_reasons = internal_decision_reasons(paths, state)
    continuity = heartbeat_accounting(state)
    certificate_event = current_continuity_certificate_event(state)
    certificate = certificate_event["payload"] if certificate_event else {}
    outstanding_count = len(pending_protocol_events(state)) if state.get("active_sprint") else 0
    scheduled_review = "uninterrupted_window_elapsed" in human_reasons
    exceptional_reasons = [
        reason for reason in human_reasons if reason != "uninterrupted_window_elapsed"
    ]
    status = state["status"]
    next_action = state["next_action"]
    review_class = None
    if status == "sprint_active" and exceptional_reasons:
        status = "exceptional_boundary"
        next_action = "settle_outstanding_results" if outstanding_count else "prepare_exceptional_review"
        review_class = "exceptional"
    elif status == "sprint_active" and scheduled_review:
        if outstanding_count:
            status = "settling_after_streak"
            next_action = "record_outstanding_results"
        else:
            status = "scheduled_review_required"
            next_action = "prepare_scheduled_review"
        review_class = "scheduled"
    elif status == "sprint_active" and continuity.get("qualifying_segment") and not certificate_event:
        status = "continuity_certificate_ready"
        next_action = "continuity_certify"
    elif status == "sprint_active" and internal_reasons:
        status = "autonomy_decision_required"
        next_action = "research_then_ask_claude"
    elif status in {"review_draft", "human_review"} and state.get("pending_review"):
        human_reasons = list(state["pending_review"].get("reason") or [])
        review_class = state["pending_review"].get("review_class")
    sprint_events = events_for_sprint(state)
    results = [event["payload"] for event in sprint_events if event["event_type"] == "result_recorded"]
    decisions = [
        event["payload"] for event in sprint_events if event["event_type"] == "autonomy_decision_recorded"
    ]
    elapsed_hours = sprint_elapsed_hours(state)
    continuous_hours = continuity["current_streak_seconds"] / 3600.0
    review_after = (state["charter"].get("autonomy_policy") or {}).get(
        "human_review_after_continuous_hours"
    )
    last_decision = latest_autonomy_decision(state)
    after_seq = last_decision["seq"] if last_decision else 0
    pending_result_hashes = [
        event["event_hash"] for event in sprint_result_events(state, after_seq=after_seq)
    ] if internal_reasons else []
    return {
        "campaign_status": status,
        "next_action": next_action,
        "next_lane": state["next_lane"],
        "charter_version": state["charter"].get("version"),
        "charter_hash": state["charter_hash"],
        "approved_charter_hash": (state["approved"] or {}).get("charter_hash"),
        "eval_contract_hash": state["eval_contract_hash"],
        "approved_eval_contract_hash": (state["approved"] or {}).get("eval_contract_hash"),
        "active_sprint": (state["active_sprint"] or {}).get("sprint_id"),
        "goal_id": (state["active_sprint"] or {}).get("goal_id"),
        "goal_bound": bool((state["active_sprint"] or {}).get("goal_id")),
        "pending_review": (state["pending_review"] or {}).get("review_id"),
        "review_finalized": bool((state["pending_review"] or {}).get("finalized")),
        "review_triggers": human_reasons,
        "review_class": review_class,
        "autonomy_decision_triggers": internal_reasons,
        "autonomy_decision_context_hash": autonomy_decision_context_hash(state, internal_reasons) if internal_reasons else None,
        "expected_autonomy_decision_id": (
            next_id(state["events"], "autonomy_decision_recorded", "decision_id", "D")
            if internal_reasons
            else None
        ),
        "autonomy_decision_result_event_hashes": pending_result_hashes,
        "evidence_ledger_head_hash": state["events"][-1]["event_hash"] if state["events"] else None,
        "sprint_elapsed_hours": round(elapsed_hours, 6),
        "continuity_evidence_level": continuity["proof_mode"],
        "continuity_timing_authenticated": continuity["timing_authenticated"],
        "continuity_work_scope_attested": continuity["work_scope_attested"],
        "continuity_goal_identity_authenticated": continuity["goal_identity_authenticated"],
        "continuity_in_progress": continuity["current_streak_live"],
        "current_streak_id": (continuity.get("current_segment") or {}).get("streak_id"),
        "continuous_streak_hours": round(continuous_hours, 6),
        "continuous_streak_started_at": (continuity.get("current_segment") or {}).get("started_at"),
        "continuous_streak_ended_at": (continuity.get("current_segment") or {}).get("ended_at"),
        "longest_streak_hours": round(continuity["longest_streak_seconds"] / 3600.0, 6),
        "total_credited_hours_diagnostic": round(
            continuity["total_credited_seconds"] / 3600.0, 6
        ),
        "last_heartbeat_at": continuity["last_heartbeat_at"],
        "seconds_since_last_heartbeat": (
            round(continuity["seconds_since_last_heartbeat"], 3)
            if continuity["seconds_since_last_heartbeat"] is not None
            else None
        ),
        "heartbeat_gap_cap_seconds": continuity["heartbeat_gap_cap_seconds"],
        "continuity_break_count": continuity["streak_break_count"],
        "latest_continuity_break": continuity["latest_break"],
        "qualifying_streak_ready": bool(continuity.get("qualifying_segment")),
        "continuity_certificate_id": certificate.get("certificate_id"),
        "continuity_certificate_path": certificate.get("continuity_certificate_path"),
        "continuity_certificate_hash": certificate.get("continuity_certificate_hash"),
        "human_review_after_continuous_hours": review_after,
        "hours_until_human_review": (
            0.0
            if certificate_event or continuity.get("qualifying_segment")
            else round(max(0.0, float(review_after) - continuous_hours), 6)
            if review_after and state["active_sprint"]
            else None
        ),
        "sprint_result_count": len(results),
        "outstanding_protocol_count": outstanding_count,
        "autonomy_decision_count": len(decisions),
        "claude_consultation_failure_count": sum(
            decision.get("consultation_status") == "failed" for decision in decisions
        ),
        "trusted_result_count": sum(bool(result.get("trusted_evaluator")) for result in results),
        "ledger_events": len(state["events"]),
    }


def show_status(args):
    payload = status_payload(project_paths(args.project))
    if args.json:
        print(json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True))
        return
    for key, value in payload.items():
        print("{}: {}".format(key, value))


def verify_continuity(args):
    paths = project_paths(args.project)
    state = derive_state(paths)
    active_sprint_id = (state.get("active_sprint") or {}).get("sprint_id")
    sprint_id = args.sprint_id or active_sprint_id
    if not sprint_id:
        certificate_events = [
            event
            for event in state["events"]
            if event.get("event_type") == "continuity_certificate_recorded"
        ]
        start_events = [
            event for event in state["events"] if event.get("event_type") == "sprint_started"
        ]
        if certificate_events:
            sprint_id = certificate_events[-1]["payload"].get("sprint_id")
        elif start_events:
            sprint_id = start_events[-1]["payload"].get("sprint_id")
    replay = state_for_sprint(paths, state, sprint_id) if sprint_id else state
    historical = bool(sprint_id and sprint_id != active_sprint_id)
    accounting = heartbeat_accounting(replay, check_liveness=not historical)
    certificate_event = current_continuity_certificate_event(replay)
    payload = {
        "sprint_id": sprint_id,
        "goal_id": (replay.get("active_sprint") or {}).get("goal_id"),
        "historical_replay": historical,
        "evidence_level": accounting["proof_mode"],
        "timing_authenticated": accounting["timing_authenticated"],
        "work_scope_attested": accounting["work_scope_attested"],
        "goal_identity_authenticated": accounting["goal_identity_authenticated"],
        "current_streak_live": accounting["current_streak_live"] if not historical else False,
        "current_streak_hours": (
            round(accounting["current_streak_seconds"] / 3600.0, 6) if not historical else 0.0
        ),
        "longest_streak_hours": round(accounting["longest_streak_seconds"] / 3600.0, 6),
        "break_count": accounting["streak_break_count"],
        "qualifying_streak": accounting.get("qualifying_segment"),
        "certificate_valid": bool(certificate_event),
        "certificate_id": (certificate_event or {}).get("payload", {}).get("certificate_id"),
        "certificate_path": (certificate_event or {}).get("payload", {}).get(
            "continuity_certificate_path"
        ),
        "certificate_hash": (certificate_event or {}).get("payload", {}).get(
            "continuity_certificate_hash"
        ),
        "claim_boundary": (
            EXTERNAL_CONTINUITY_CLAIM
            if accounting["timing_authenticated"]
            else LOCAL_CONTINUITY_CLAIM
        ),
    }
    if args.json:
        print(json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True))
    else:
        for key, value in payload.items():
            print("{}: {}".format(key, value))


def goal_prompt(args):
    payload = status_payload(project_paths(args.project))
    if payload["campaign_status"] != "ready_for_sprint":
        raise ResearchError(
            "Project is not ready for a sprint Goal (status: {}, next: {})".format(
                payload["campaign_status"], payload["next_action"]
            )
        )
    print(
        "Use $hitl-autoresearch to execute one evidence-bounded {} research sprint from the approved "
        "project charter for one uninterrupted 12-hour autonomy streak. Before the scheduled review, resolve "
        "research decisions with verified literature and $ask-claude, record the Codex synthesis, and keep "
        "running with hashed-evidence heartbeats at least every 10 minutes. Any heartbeat gap beyond the "
        "approved cap resets the streak to zero; disconnected intervals must never be accumulated. At one "
        "certified uninterrupted 12-hour streak, finalize one human review packet and complete this sprint "
        "Goal. Treat local-tamper-evident certificates as unauthenticated audit records; external "
        "work-observed receipts authenticate witness timing and scope, not Goal identity or research quality. "
        "Do not change human-owned goals, directions, metrics, splits, evaluator, forbidden actions, or "
        "budget.".format(payload["next_lane"])
    )


def build_parser():
    parser = argparse.ArgumentParser(prog="researchctl", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    init_cmd = sub.add_parser("init", help="initialize project research documents")
    init_cmd.add_argument("--project", default=".")
    init_cmd.set_defaults(func=init_project)

    validate_cmd = sub.add_parser("validate", help="validate charter, ledger, and recorded files")
    validate_cmd.add_argument("--project", default=".")
    validate_cmd.add_argument("--strict", action="store_true")
    validate_cmd.set_defaults(func=validate_project)

    status_cmd = sub.add_parser("status", help="show derived campaign status")
    status_cmd.add_argument("--project", default=".")
    status_cmd.add_argument("--json", action="store_true")
    status_cmd.set_defaults(func=show_status)

    prompt_cmd = sub.add_parser("goal-prompt", help="print the recommended bounded Goal objective")
    prompt_cmd.add_argument("--project", default=".")
    prompt_cmd.set_defaults(func=goal_prompt)

    charter = sub.add_parser("charter", help="charter operations")
    charter_sub = charter.add_subparsers(dest="charter_command", required=True)
    approve = charter_sub.add_parser("approve", help="record explicit human charter approval")
    approve.add_argument("--project", default=".")
    approve.add_argument("--note", required=True)
    approve.add_argument("--authorization", help="external human authorization artifact")
    approve.set_defaults(func=approve_charter)

    sprint = sub.add_parser("sprint", help="sprint operations")
    sprint_sub = sprint.add_subparsers(dest="sprint_command", required=True)
    sprint_start = sprint_sub.add_parser("start", help="start the next approved sprint")
    sprint_start.add_argument("--project", default=".")
    sprint_start.add_argument("--lane", choices=("exploratory", "confirmatory"), required=True)
    sprint_start.add_argument("--goal-id", help="optional Codex Goal identifier to bind to this sprint")
    sprint_start.set_defaults(func=start_sprint)

    activity = sub.add_parser("activity", help="active-runtime heartbeat operations")
    activity_sub = activity.add_subparsers(dest="activity_command", required=True)
    heartbeat = activity_sub.add_parser("heartbeat", help="record evidence of ongoing autonomous work")
    heartbeat.add_argument("--project", default=".")
    heartbeat.add_argument("--goal-id", help="must match the Goal ID frozen at sprint start")
    heartbeat.add_argument(
        "--kind",
        choices=("research", "literature", "experiment", "analysis", "monitoring"),
        required=True,
    )
    heartbeat.add_argument("--note", required=True)
    heartbeat.add_argument("--evidence", action="append", default=[])
    heartbeat.set_defaults(func=record_activity_heartbeat)

    continuity = sub.add_parser("continuity", help="uninterrupted-streak evidence operations")
    continuity_sub = continuity.add_subparsers(dest="continuity_command", required=True)
    continuity_certify = continuity_sub.add_parser(
        "certify", help="materialize the first qualifying uninterrupted streak certificate"
    )
    continuity_certify.add_argument("--project", default=".")
    continuity_certify.set_defaults(func=certify_continuity)
    continuity_verify = continuity_sub.add_parser(
        "verify", help="replay continuity evidence and verify its certificate"
    )
    continuity_verify.add_argument("--project", default=".")
    continuity_verify.add_argument(
        "--sprint-id", help="verify a specific active or historical sprint"
    )
    continuity_verify.add_argument("--json", action="store_true")
    continuity_verify.set_defaults(func=verify_continuity)

    protocol = sub.add_parser("protocol", help="protocol operations")
    protocol_sub = protocol.add_subparsers(dest="protocol_command", required=True)
    protocol_record = protocol_sub.add_parser("record", help="record an immutable experiment protocol")
    protocol_record.add_argument("--project", default=".")
    protocol_record.add_argument("--file", required=True)
    protocol_record.set_defaults(func=record_protocol)

    result = sub.add_parser("result", help="result operations")
    result_sub = result.add_subparsers(dest="result_command", required=True)
    result_record = result_sub.add_parser("record", help="record a result and evaluator receipt")
    result_record.add_argument("--project", default=".")
    result_record.add_argument("--file", required=True)
    result_record.add_argument("--receipt")
    result_record.set_defaults(func=record_result)

    claim = sub.add_parser("claim", help="literature claim operations")
    claim_sub = claim.add_subparsers(dest="claim_command", required=True)
    claim_record = claim_sub.add_parser("record", help="append a claim-evidence record")
    claim_record.add_argument("--project", default=".")
    claim_record.add_argument("--file", required=True)
    claim_record.set_defaults(func=record_claim)

    decision = sub.add_parser("decision", help="autonomous literature + Ask Claude decision operations")
    decision_sub = decision.add_subparsers(dest="decision_command", required=True)
    decision_record = decision_sub.add_parser("record", help="record an auditable pre-review autonomy decision")
    decision_record.add_argument("--project", default=".")
    decision_record.add_argument("--file", required=True)
    decision_record.set_defaults(func=record_autonomy_decision)

    review = sub.add_parser("review", help="human review operations")
    review_sub = review.add_subparsers(dest="review_command", required=True)
    review_prepare = review_sub.add_parser("prepare", help="prepare a structured review packet")
    review_prepare.add_argument("--project", default=".")
    review_prepare.add_argument("--reason", required=True)
    review_prepare.add_argument("--authorization", help="external authorization for an early human_request review")
    review_prepare.set_defaults(func=prepare_review)
    review_finalize = review_sub.add_parser("finalize", help="validate and finalize a filled review packet")
    review_finalize.add_argument("--project", default=".")
    review_finalize.add_argument("--review", required=True)
    review_finalize.set_defaults(func=finalize_review)
    review_decide = review_sub.add_parser("decide", help="record an explicit human decision")
    review_decide.add_argument("--project", default=".")
    review_decide.add_argument("--review", required=True)
    review_decide.add_argument("--decision", choices=sorted(DECISIONS), required=True)
    review_decide.add_argument("--note", required=True)
    review_decide.add_argument("--authorization", help="external human authorization artifact")
    review_decide.set_defaults(func=decide_review)
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.func.__name__ in MUTATING_FUNCTIONS:
            with project_lock(project_paths(args.project)):
                args.func(args)
        else:
            args.func(args)
    except ResearchError as exc:
        print("researchctl: {}".format(exc), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
