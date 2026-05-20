"""Build an EvalReport from the final LangGraph state.

Kept intentionally simple: each check is a pure function over the state dict.
"""

from __future__ import annotations

from typing import Any

from .schemas import EvalCheck, EvalReport


def _last_log(state: dict[str, Any], label_prefix: str) -> dict | None:
    """Return the most recent command_log whose label starts with ``label_prefix``."""
    for entry in reversed(state.get("command_logs", [])):
        if entry.get("label", "").startswith(label_prefix):
            return entry
    return None


def _stage_ok(state: dict[str, Any], stage_name: str) -> bool:
    for s in state.get("stages", []):
        if s.get("name") == stage_name:
            return s.get("status") == "ok"
    return False


def build_eval_report(state: dict[str, Any]) -> EvalReport:
    """Aggregate all pass/fail signals from the run into a single report."""
    checks: list[EvalCheck] = []

    # --- Terraform gates ----------------------------------------------------
    tf_validate = _last_log(state, "terraform validate")
    checks.append(
        EvalCheck(
            name="terraform_validate",
            passed=bool(tf_validate and tf_validate.get("ok")),
            detail=(tf_validate or {}).get("stderr_tail", "") or "ok",
        )
    )

    tf_apply = _last_log(state, "terraform apply")
    checks.append(
        EvalCheck(
            name="terraform_apply",
            passed=bool(tf_apply and tf_apply.get("ok")),
            detail=(tf_apply or {}).get("stderr_tail", "") or "ok",
        )
    )

    # --- Helm gates ---------------------------------------------------------
    helm_lint = _last_log(state, "helm lint")
    checks.append(
        EvalCheck(
            name="helm_lint",
            passed=bool(helm_lint and helm_lint.get("ok")),
            detail=(helm_lint or {}).get("stderr_tail", "") or "ok",
        )
    )

    helm_template = _last_log(state, "helm template")
    checks.append(
        EvalCheck(
            name="helm_template",
            passed=bool(helm_template and helm_template.get("ok")),
            detail=(helm_template or {}).get("stderr_tail", "") or "ok",
        )
    )

    dry_run = _last_log(state, "kubectl apply --dry-run")
    checks.append(
        EvalCheck(
            name="kubectl_dry_run",
            passed=bool(dry_run and dry_run.get("ok")),
            detail=(dry_run or {}).get("stderr_tail", "") or "ok",
        )
    )

    # --- Deploy + health ----------------------------------------------------
    helm_install = _last_log(state, "helm upgrade --install")
    checks.append(
        EvalCheck(
            name="helm_deploy",
            passed=bool(helm_install and helm_install.get("ok")),
            detail=(helm_install or {}).get("stderr_tail", "") or "ok",
        )
    )

    rollout = _last_log(state, "kubectl rollout status")
    checks.append(
        EvalCheck(
            name="rollout_ready",
            passed=bool(rollout and rollout.get("ok")),
            detail=(rollout or {}).get("stderr_tail", "") or "ok",
        )
    )

    endpoints = _last_log(state, "kubectl get endpoints")
    endpoints_ok = bool(endpoints and endpoints.get("ok"))
    # An endpoints object exists but has no addresses -> still considered a fail.
    if endpoints_ok:
        body = endpoints.get("stdout_tail", "")
        if "<none>" in body:
            endpoints_ok = False
    checks.append(
        EvalCheck(
            name="service_has_endpoints",
            passed=endpoints_ok,
            detail=(endpoints or {}).get("stdout_tail", "") or "no endpoints output",
        )
    )

    return EvalReport(checks=checks)
