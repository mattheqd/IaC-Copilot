"""TypedDict describing the LangGraph state passed between nodes.

We use a flat dict (not a Pydantic model) because LangGraph merges partial
updates from each node into the same state object. Each node returns a dict
with just the keys it wants to change.
"""

from __future__ import annotations

from typing import Any, TypedDict


class AgentState(TypedDict, total=False):
    # --- Inputs ---------------------------------------------------------
    user_intent: str
    """Raw natural-language request, e.g. 'deploy nginx app'."""

    parsed_intent: dict[str, Any]
    """Structured intent: {action, app_name, image_repo, image_tag, namespace, release}."""

    # --- RAG -----------------------------------------------------------
    retrieved_docs: list[dict[str, Any]]

    # --- Coarse stage statuses (one of pending/ok/fail/skipped) --------
    terraform_status: str
    helm_status: str
    dry_run_status: str
    deploy_status: str
    health_status: str

    # --- Detailed per-stage breadcrumbs --------------------------------
    stages: list[dict[str, Any]]
    """Each entry: {name, status, detail}."""

    command_logs: list[dict[str, Any]]
    """Append-only structured log: one entry per shell command executed."""

    eval_results: dict[str, Any]
    """Final EvalReport.model_dump()."""

    final_summary: str

    # --- Run metadata --------------------------------------------------
    run_id: str
    started_at: str
    finished_at: str | None

    # --- Internal hand-offs --------------------------------------------
    chart_path: str
    terraform_dir: str
    rendered_manifests: str
