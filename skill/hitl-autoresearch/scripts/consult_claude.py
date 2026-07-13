#!/usr/bin/env python3
"""Invoke the installed Ask Claude adapter and write an auditable receipt."""

import argparse
import datetime as dt
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path


FAILURE_CLASSES = {
    20: "missing_adapter_or_claude",
    21: "authentication",
    22: "wall_timeout",
    23: "claude_failure",
    24: "malformed_output",
    25: "model_validation",
    26: "rate_limit_or_quota",
    27: "transient_exhausted",
    28: "error_max_turns",
    29: "model_unavailable",
}


def sha256_bytes(value):
    return hashlib.sha256(value).hexdigest()


def sha256_file(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".{}-".format(path.name), dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def default_adapter():
    candidates = [
        Path.home() / ".skills-manager" / "skills" / "ask-claude" / "scripts" / "ask_claude.py",
        Path.home() / ".codex" / "skills" / "ask-claude" / "scripts" / "ask_claude.py",
    ]
    return next((candidate for candidate in candidates if candidate.is_file()), candidates[0])


def charter_adapter(root):
    charter = root / "research" / "research-charter.json"
    if not charter.is_file():
        return default_adapter(), None
    try:
        value = json.loads(charter.read_text(encoding="utf-8"))
        policy = value.get("autonomy_policy") or {}
        raw = policy.get("ask_claude_adapter_path")
        expected_hash = policy.get("ask_claude_adapter_sha256")
    except (OSError, json.JSONDecodeError):
        return default_adapter(), None
    if not isinstance(raw, str) or not raw.strip() or "REPLACE_ME" in raw:
        return default_adapter(), None
    adapter = Path(raw).expanduser()
    adapter = adapter if adapter.is_absolute() else root / adapter
    return adapter, expected_hash


def valid_sha256(value):
    return isinstance(value, str) and len(value) == 64 and all(
        character in "0123456789abcdef" for character in value
    )


def parse_metadata(stderr):
    prefix = "[ask-claude metadata] "
    for line in reversed(stderr.splitlines()):
        if line.startswith(prefix):
            try:
                value = json.loads(line[len(prefix) :])
            except json.JSONDecodeError:
                return {}
            return value if isinstance(value, dict) else {}
    return {}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True)
    parser.add_argument("--prompt-file", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--adapter")
    parser.add_argument("--model", default="claude-fable-5")
    parser.add_argument("--effort", default="max", choices=("low", "medium", "high", "xhigh", "max"))
    parser.add_argument("--no-repo-tools", action="store_true")
    parser.add_argument("--decision-id", required=True)
    parser.add_argument("--context-hash", required=True)
    parser.add_argument("--ledger-head-hash", required=True)
    parser.add_argument("--result-event-hash", action="append", required=True)
    args = parser.parse_args(argv)

    root = Path(args.root).expanduser().resolve()
    prompt = Path(args.prompt_file).expanduser().resolve()
    pinned_adapter, pinned_hash = charter_adapter(root)
    adapter = Path(args.adapter).expanduser().resolve() if args.adapter else pinned_adapter.resolve()
    output = Path(args.output).expanduser().resolve()
    if not root.is_dir() or not prompt.is_file():
        parser.error("root must be a directory and prompt-file must exist")
    evidence_dir = root / "research" / "decisions" / "evidence"
    try:
        output.relative_to(evidence_dir)
    except ValueError:
        parser.error("output must be under <root>/research/decisions/evidence")
    if output.exists():
        parser.error("output receipt already exists")
    if valid_sha256(pinned_hash):
        if adapter != pinned_adapter.resolve():
            parser.error("adapter does not match the human-approved charter path")
        if not adapter.is_file() or sha256_file(adapter) != pinned_hash:
            parser.error("human-approved adapter SHA-256 does not match the live file")
    if not args.decision_id.startswith("D") or not args.decision_id[1:].isdigit():
        parser.error("decision-id must use the DNNN form")
    binding_hashes = [args.context_hash, args.ledger_head_hash, *args.result_event_hash]
    if not all(valid_sha256(value) for value in binding_hashes):
        parser.error("context, ledger-head, and result-event hashes must be lowercase SHA-256")
    try:
        prompt_text = prompt.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        parser.error("prompt-file must be UTF-8 text")
    missing_bindings = [
        value
        for value in [args.decision_id, args.context_hash, args.ledger_head_hash, *args.result_event_hash]
        if value not in prompt_text
    ]
    if missing_bindings:
        parser.error("prompt-file must contain every decision/context/evidence binding")

    command = [
        sys.executable,
        str(adapter),
        "--root",
        str(root),
        "--prompt-file",
        str(prompt),
        "--model",
        args.model,
        "--effort",
        args.effort,
    ]
    if args.no_repo_tools:
        command.append("--no-repo-tools")
    if adapter.is_file():
        completed = subprocess.run(command, cwd=str(root), capture_output=True, text=True)
        exit_code = completed.returncode
        stdout = completed.stdout
        stderr = completed.stderr
    else:
        exit_code = 20
        stdout = ""
        stderr = "ask-claude adapter is missing"
    metadata = parse_metadata(stderr)
    status = "success" if exit_code == 0 else "failed"
    receipt = {
        "receipt_version": 1,
        "provider": "claude",
        "status": status,
        "decision_id": args.decision_id,
        "context_hash": args.context_hash,
        "evidence_ledger_head_hash": args.ledger_head_hash,
        "result_event_hashes": list(args.result_event_hash),
        "requested_model": args.model,
        "requested_effort": args.effort,
        "adapter_reported_requested_model": metadata.get("requested_model"),
        "adapter_reported_requested_effort": metadata.get("requested_effort"),
        "primary_models": metadata.get("primary_models") or [],
        "models_used": metadata.get("models_used") or [],
        "attempts": metadata.get("attempts"),
        "adapter_path": str(adapter),
        "adapter_sha256": sha256_file(adapter) if adapter.is_file() else None,
        "prompt_sha256": sha256_file(prompt),
        "root": str(root),
        "repo_tools_enabled": not args.no_repo_tools,
        "exit_code": exit_code,
        "failure_class": None if status == "success" else FAILURE_CLASSES.get(exit_code, "unclassified_failure"),
        "response": stdout.strip() if status == "success" else None,
        "stdout_sha256": sha256_bytes(stdout.encode("utf-8")),
        "stderr_sha256": sha256_bytes(stderr.encode("utf-8")),
        "sanitized_diagnostic": " | ".join(line.strip() for line in stderr.splitlines() if line.strip())[-2000:],
        "created_at": dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat(),
    }
    atomic_json(output, receipt)
    print("Wrote Ask Claude receipt {} ({})".format(output, status))
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
