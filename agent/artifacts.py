"""Write and load the ``generated/<run_id>/`` artifact bundle.

A plan artifact bundle has this layout:

    generated/<run_id>/
      deployment_plan.json
      risk_summary.md
      policy_report.json
      eval_report.json         (only after deploy_from_plan completes)
      commands_preview.md
      values/
        <app>.values.yaml      (one per app)

``deployment_plan.json`` is the source of truth — reloadable so that
``deploy --plan`` can pick up exactly the values + policy + risk artifacts
produced by ``plan``.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
GENERATED_DIR = PROJECT_ROOT / "generated"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def artifact_dir_for(run_id: str) -> Path:
    return GENERATED_DIR / run_id


def ensure_artifact_dir(run_id: str) -> Path:
    d = artifact_dir_for(run_id)
    (d / "values").mkdir(parents=True, exist_ok=True)
    return d


def relpath(p: Path | str) -> str:
    """Best-effort POSIX-style path relative to project root."""
    try:
        return Path(p).resolve().relative_to(PROJECT_ROOT).as_posix()
    except Exception:
        return str(p).replace("\\", "/")


def write_deployment_plan(
    *,
    run_id: str,
    operation_mode: str,
    environment: str,
    deploy_mode: str,
    plan: dict[str, Any],
    values_files: dict[str, Path],
    policy_report_path: Path,
    risk_summary_path: Path,
    commands_preview_path: Path,
    source_manifest: str | None,
    requires_approval: bool,
    artifact_dir: Path,
) -> Path:
    """Persist ``deployment_plan.json`` and return its path."""
    payload: dict[str, Any] = {
        "run_id": run_id,
        "created_at": _now_iso(),
        "operation_mode": operation_mode,
        "environment": environment,
        "deploy_mode": deploy_mode,
        "namespace": plan.get("namespace"),
        "apps": plan.get("apps") or [],
        "values_files": {name: relpath(p) for name, p in values_files.items()},
        "policy_report_path": relpath(policy_report_path),
        "risk_summary_path": relpath(risk_summary_path),
        "commands_preview_path": relpath(commands_preview_path),
        "source_manifest": relpath(source_manifest) if source_manifest else None,
        "requires_approval": bool(requires_approval),
        "plan_root": relpath(artifact_dir),
    }
    path = artifact_dir / "deployment_plan.json"
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path


def write_policy_report(artifact_dir: Path, report: dict[str, Any]) -> Path:
    path = artifact_dir / "policy_report.json"
    path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return path


def write_risk_summary(artifact_dir: Path, markdown: str) -> Path:
    path = artifact_dir / "risk_summary.md"
    path.write_text(markdown, encoding="utf-8")
    return path


def write_commands_preview(artifact_dir: Path, markdown: str) -> Path:
    path = artifact_dir / "commands_preview.md"
    path.write_text(markdown, encoding="utf-8")
    return path


def write_eval_report(artifact_dir: Path, report: dict[str, Any]) -> Path:
    path = artifact_dir / "eval_report.json"
    path.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# Loading (for deploy --plan)
# ---------------------------------------------------------------------------


def load_deployment_plan(plan_path: str | Path) -> dict[str, Any]:
    """Read ``deployment_plan.json`` and validate the minimum required fields."""
    p = Path(plan_path)
    if not p.exists():
        raise FileNotFoundError(f"deployment plan not found: {p}")
    data = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"deployment plan is not a JSON object: {p}")
    required = ("run_id", "deploy_mode", "apps", "namespace")
    missing = [k for k in required if k not in data]
    if missing:
        raise ValueError(f"deployment plan missing fields {missing}: {p}")
    data["_plan_path"] = str(p.resolve())
    return data


def resolve_artifact_path(plan_data: dict[str, Any], rel: str | None) -> Path | None:
    """Resolve a relative artifact path stored in the plan against the plan's
    own directory (or the project root)."""
    if not rel:
        return None
    plan_path = Path(plan_data.get("_plan_path") or "")
    # Try project root first (paths stored as POSIX-relative).
    candidate = PROJECT_ROOT / rel
    if candidate.exists():
        return candidate
    if plan_path:
        candidate2 = plan_path.parent / rel
        if candidate2.exists():
            return candidate2
    return candidate
