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
    """Raw natural-language request, e.g. 'deploy nginx app' or
    'deploy stack ./api ./web'."""

    parsed_intent: dict[str, Any]
    """Structured intent. For ``image`` mode includes app_name, image_repo,
    image_tag, namespace, release. For ``stack`` mode includes
    manifest_path or apps list."""

    deploy_mode: str
    """Either ``image`` (default; single public image) or ``stack`` (one or
    more apps built from local source)."""

    deploy_plan: dict[str, Any]
    """Normalized plan used by every downstream node:

        {
          "namespace": str,
          "image_tag": str,
          "apps": [
            {name, role, path, image, container_port, service_port,
             env: [{name, value}], build, build_args, dockerfile, release},
            ...
          ],
        }
    """

    # --- RAG -----------------------------------------------------------
    retrieved_docs: list[dict[str, Any]]

    # --- Coarse stage statuses (one of pending/ok/fail/skipped) --------
    terraform_status: str
    build_status: str
    helm_status: str
    dry_run_status: str
    deploy_status: str
    health_status: str

    # --- Detailed per-stage breadcrumbs --------------------------------
    stages: list[dict[str, Any]]
    """Each entry: {name, status, detail}."""

    command_logs: list[dict[str, Any]]
    """Append-only structured log: one entry per shell command executed."""

    build_results: list[dict[str, Any]]
    """Per-app build outcome: {name, image, built, loaded, error}."""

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
    auto_approve: bool

    # --- v3: plan / approval workflow ----------------------------------
    operation_mode: str
    """One of ``deploy`` (legacy direct deploy), ``plan`` (generate artifacts
    only, no cluster mutation), or ``deploy_from_plan`` (load a previously
    generated plan and run the pipeline)."""

    environment: str
    """One of ``dev``, ``staging``, ``prod``. Drives policy + values shape."""

    artifact_dir: str
    """Absolute path to ``generated/<run_id>/`` for plan mode runs."""

    source_manifest: str | None
    """Path to the originating ``deploy.yaml``, if any."""

    policy_report: dict[str, Any]
    """Full policy report dict (see ``agent/policy.py``)."""

    risk_summary: str
    """Rendered ``risk_summary.md`` body."""

    risk_level: str
    """``low`` | ``medium`` | ``high`` from deterministic scoring."""

    approval_required: bool
    approval_granted: bool

    plan_file: str | None
    """When ``operation_mode == 'deploy_from_plan'``, path to the loaded
    ``deployment_plan.json``."""

    commands_preview: list[str]
    """Ordered list of shell commands that would run on deploy."""

    values_files_by_app: dict[str, str]
    """Map of app name -> absolute path of the per-app values file written
    by ``generate_values_artifacts``. Reused by validate/deploy nodes so they
    don't re-render in the temp dir."""
