"""Build an EvalReport from the final LangGraph state.

Multi-app aware: scans ``command_logs`` for entries whose label starts with a
known prefix (e.g. ``helm template``) and aggregates pass/fail across all
apps in ``deploy_plan``.
"""

from __future__ import annotations

from typing import Any

from .schemas import EvalCheck, EvalReport


# ---------------------------------------------------------------------------
# Log helpers
# ---------------------------------------------------------------------------


def _logs_with_prefix(state: dict[str, Any], prefix: str) -> list[dict]:
    """Return ALL command_log entries whose label starts with ``prefix``."""
    return [
        e for e in state.get("command_logs", [])
        if isinstance(e, dict) and isinstance(e.get("label"), str) and e["label"].startswith(prefix)
    ]


def _last_log(state: dict[str, Any], prefix: str) -> dict | None:
    for entry in reversed(state.get("command_logs", [])):
        if isinstance(entry.get("label"), str) and entry["label"].startswith(prefix):
            return entry
    return None


def _log_detail(log: dict | None) -> str:
    if not log:
        return ""
    if log.get("stderr_tail"):
        return str(log["stderr_tail"]).strip()
    if log.get("stdout_tail"):
        return str(log["stdout_tail"]).strip()
    return "ok" if log.get("ok") else ""


def _aggregate_check(
    name: str,
    logs: list[dict],
    *,
    skipped_detail: str | None = None,
    none_detail: str = "not run",
    extra_check=None,
) -> EvalCheck:
    """Pass iff every matching log is ok.

    ``extra_check`` is an optional callable(log) -> bool used on top of return
    code (e.g. reject ``<none>`` endpoint output).
    """
    if skipped_detail is not None and not logs:
        return EvalCheck(name=name, passed=True, detail=skipped_detail)
    if not logs:
        return EvalCheck(name=name, passed=False, detail=none_detail)

    failed: list[str] = []
    for log in logs:
        ok = bool(log.get("ok"))
        if extra_check is not None and ok:
            ok = bool(extra_check(log))
        if not ok:
            label = log.get("label", "?")
            tail = (log.get("stderr_tail") or log.get("stdout_tail") or "").strip()
            failed.append(f"{label}: {tail[:160]}")

    if failed:
        return EvalCheck(name=name, passed=False, detail=" | ".join(failed))
    return EvalCheck(name=name, passed=True, detail=f"ok ({len(logs)} run(s))")


def _terraform_upstream_failure(state: dict[str, Any]) -> str:
    for prefix in ("terraform init", "terraform validate", "terraform plan", "terraform apply"):
        log = _last_log(state, prefix)
        if log and not log.get("ok"):
            return _log_detail(log) or f"{prefix} failed"
    return "terraform stage did not complete"


def _endpoints_extra(log: dict) -> bool:
    body = log.get("stdout_tail", "") or ""
    return "<none>" not in body


# ---------------------------------------------------------------------------
# Build report
# ---------------------------------------------------------------------------


def build_eval_report(state: dict[str, Any]) -> EvalReport:
    checks: list[EvalCheck] = []
    is_stack = state.get("deploy_mode") == "stack"

    # --- Terraform ----------------------------------------------------------
    tf_validate = _last_log(state, "terraform validate")
    if tf_validate:
        checks.append(EvalCheck(name="terraform_validate", passed=bool(tf_validate.get("ok")), detail=_log_detail(tf_validate)))
    else:
        checks.append(EvalCheck(name="terraform_validate", passed=False, detail=_terraform_upstream_failure(state)))

    tf_apply = _last_log(state, "terraform apply")
    if tf_apply:
        checks.append(EvalCheck(name="terraform_apply", passed=bool(tf_apply.get("ok")), detail=_log_detail(tf_apply)))
    else:
        checks.append(EvalCheck(name="terraform_apply", passed=False, detail=_terraform_upstream_failure(state)))

    # --- Build (stack only) -------------------------------------------------
    if is_stack:
        build_logs = _logs_with_prefix(state, "docker build")
        load_logs = _logs_with_prefix(state, "kind load")
        if state.get("build_status") == "skipped":
            checks.append(EvalCheck(name="docker_build", passed=True, detail="skipped (no apps to build)"))
            checks.append(EvalCheck(name="kind_load", passed=True, detail="skipped (no apps to build)"))
        else:
            checks.append(_aggregate_check("docker_build", build_logs))
            checks.append(_aggregate_check("kind_load", load_logs, skipped_detail="skipped (no cluster yet)"))

    # --- Helm gates ---------------------------------------------------------
    checks.append(_aggregate_check("helm_lint", _logs_with_prefix(state, "helm lint")))
    checks.append(_aggregate_check("helm_template", _logs_with_prefix(state, "helm template")))

    dry_logs = _logs_with_prefix(state, "kubectl apply --dry-run")
    if state.get("dry_run_status") == "skipped" and not dry_logs:
        checks.append(EvalCheck(name="kubectl_dry_run", passed=True, detail="skipped: cluster not ready"))
    else:
        checks.append(_aggregate_check("kubectl_dry_run", dry_logs))

    # --- Deploy + health (multi-app) ---------------------------------------
    deploy_logs = _logs_with_prefix(state, "helm upgrade --install")
    if not deploy_logs and state.get("deploy_status") == "skipped":
        checks.append(EvalCheck(name="helm_deploy", passed=False, detail="skipped: validation gates not green"))
    else:
        checks.append(_aggregate_check("helm_deploy", deploy_logs))

    rollout_logs = _logs_with_prefix(state, "kubectl rollout status")
    if not rollout_logs and state.get("health_status") == "skipped":
        checks.append(EvalCheck(name="rollout_ready", passed=False, detail="skipped: deploy did not run"))
    else:
        checks.append(_aggregate_check("rollout_ready", rollout_logs))

    endpoint_logs = _logs_with_prefix(state, "kubectl get endpoints")
    if not endpoint_logs and state.get("health_status") == "skipped":
        checks.append(EvalCheck(name="service_has_endpoints", passed=False, detail="skipped: deploy did not run"))
    else:
        checks.append(_aggregate_check("service_has_endpoints", endpoint_logs, extra_check=_endpoints_extra))

    return EvalReport(checks=checks)
