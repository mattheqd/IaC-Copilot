"""Deterministic policy checker.

Loads ``envs/<env>/policy.yaml`` and runs a fixed set of checks against the
deploy plan and the generated Helm values for each app. Output schema is
designed to be diff-friendly and machine-readable:

    {
      "environment": "staging",
      "status": "pass" | "warn" | "fail",
      "checks": [
        {
          "id": "no_latest_tag",
          "severity": "warn" | "fail",
          "status": "pass" | "warn" | "fail",
          "message": "...",
          "evidence": {...}
        }
      ]
    }

Severity semantics:
- ``fail`` severity + failing check  → ``fail`` (blocks deploy).
- ``warn`` severity + failing check  → ``warn`` (does not block).
- All checks pass                     → ``pass``.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

try:
    import yaml  # type: ignore
except Exception:
    yaml = None

PROJECT_ROOT = Path(__file__).resolve().parent.parent
ENVS_DIR = PROJECT_ROOT / "envs"

_VALID_ENVS = ("dev", "staging", "prod")


@dataclass
class Policy:
    environment: str
    allow_latest_tag: bool = True
    require_resource_limits: bool = False
    require_readiness_probe: bool = False
    require_approval: bool = False
    forbid_destroy: bool = False
    forbidden_namespaces: list[str] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "environment": self.environment,
            "allow_latest_tag": self.allow_latest_tag,
            "require_resource_limits": self.require_resource_limits,
            "require_readiness_probe": self.require_readiness_probe,
            "require_approval": self.require_approval,
            "forbid_destroy": self.forbid_destroy,
            "forbidden_namespaces": list(self.forbidden_namespaces or []),
        }


def normalize_env(env: str | None) -> str:
    e = (env or "dev").strip().lower()
    return e if e in _VALID_ENVS else "dev"


def load_policy(env: str) -> Policy:
    """Read ``envs/<env>/policy.yaml``. Falls back to permissive defaults."""
    env = normalize_env(env)
    path = ENVS_DIR / env / "policy.yaml"
    data: dict[str, Any] = {}
    if path.exists() and yaml is not None:
        try:
            loaded = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            if isinstance(loaded, dict):
                data = loaded
        except Exception:
            data = {}
    return Policy(
        environment=env,
        allow_latest_tag=bool(data.get("allow_latest_tag", env == "dev")),
        require_resource_limits=bool(data.get("require_resource_limits", env != "dev")),
        require_readiness_probe=bool(data.get("require_readiness_probe", env != "dev")),
        require_approval=bool(data.get("require_approval", env != "dev")),
        forbid_destroy=bool(data.get("forbid_destroy", env == "prod")),
        forbidden_namespaces=list(data.get("forbidden_namespaces") or []),
    )


# ---------------------------------------------------------------------------
# Check helpers
# ---------------------------------------------------------------------------

_MUTABLE_TAGS = {"latest", "main", "master", "dev", "edge", ""}


def _check(id_: str, severity: str, passed: bool, message: str, evidence: dict[str, Any] | None = None) -> dict[str, Any]:
    if passed:
        status = "pass"
    else:
        status = "fail" if severity == "fail" else "warn"
    return {
        "id": id_,
        "severity": severity,
        "status": status,
        "message": message,
        "evidence": evidence or {},
    }


def _app_image_tag(app: dict[str, Any]) -> str:
    image = str(app.get("image") or "")
    if ":" in image.rsplit("/", 1)[-1]:
        return image.rsplit(":", 1)[-1]
    return ""


def _values_has_resource_limits(values: dict[str, Any] | None) -> bool:
    if not isinstance(values, dict):
        return False
    res = values.get("resources") or {}
    limits = res.get("limits") if isinstance(res, dict) else None
    return bool(isinstance(limits, dict) and (limits.get("cpu") or limits.get("memory")))


def _values_has_readiness_probe(values: dict[str, Any] | None) -> bool:
    if not isinstance(values, dict):
        return False
    probes = values.get("probes") or {}
    if isinstance(probes, dict) and probes.get("enabled"):
        return True
    # Also accept a chart-style explicit readinessProbe block.
    rp = values.get("readinessProbe")
    return bool(isinstance(rp, dict) and rp)


# ---------------------------------------------------------------------------
# Per-app checks
# ---------------------------------------------------------------------------


def _check_image_tag(app: dict[str, Any], policy: Policy) -> dict[str, Any]:
    tag = _app_image_tag(app)
    is_mutable = tag.lower() in _MUTABLE_TAGS
    severity = "warn" if policy.allow_latest_tag else "fail"
    passed = not is_mutable
    return _check(
        id_=f"no_latest_tag::{app.get('name', '?')}",
        severity=severity,
        passed=passed,
        message=(
            f"app '{app.get('name')}' uses mutable image tag '{tag or '(none)'}'"
            if not passed
            else f"app '{app.get('name')}' pins image tag '{tag}'"
        ),
        evidence={"app": app.get("name"), "image": app.get("image"), "tag": tag},
    )


def _check_resource_limits(app: dict[str, Any], values: dict[str, Any] | None, policy: Policy) -> dict[str, Any] | None:
    if not policy.require_resource_limits:
        return None
    ok = _values_has_resource_limits(values)
    return _check(
        id_=f"resource_limits::{app.get('name', '?')}",
        severity="fail",
        passed=ok,
        message=(
            f"app '{app.get('name')}' has explicit resource limits"
            if ok
            else f"app '{app.get('name')}' is missing resources.limits in generated values"
        ),
        evidence={"app": app.get("name"), "resources": (values or {}).get("resources")},
    )


def _check_readiness_probe(app: dict[str, Any], values: dict[str, Any] | None, policy: Policy) -> dict[str, Any] | None:
    if not policy.require_readiness_probe:
        return None
    ok = _values_has_readiness_probe(values)
    return _check(
        id_=f"readiness_probe::{app.get('name', '?')}",
        severity="fail",
        passed=ok,
        message=(
            f"app '{app.get('name')}' has a readiness probe configured"
            if ok
            else f"app '{app.get('name')}' is missing a readiness probe in generated values"
        ),
        evidence={"app": app.get("name"), "probes": (values or {}).get("probes")},
    )


def _check_service_port(app: dict[str, Any]) -> dict[str, Any]:
    port = app.get("service_port")
    ok = bool(isinstance(port, int) and 1 <= port <= 65535)
    return _check(
        id_=f"service_port_declared::{app.get('name', '?')}",
        severity="fail",
        passed=ok,
        message=(
            f"app '{app.get('name')}' declares service port {port}"
            if ok
            else f"app '{app.get('name')}' has no valid service port"
        ),
        evidence={"app": app.get("name"), "service_port": port},
    )


def _check_build_or_image(app: dict[str, Any]) -> dict[str, Any]:
    build = bool(app.get("build"))
    image = str(app.get("image") or "")
    # Image is always populated by finalize_plan, but if build=false the user
    # must be supplying a real registry image (not a local placeholder).
    looks_local = image.startswith("iac-copilot/") or image.startswith("local/")
    ok = build or (bool(image) and not looks_local)
    return _check(
        id_=f"build_or_image::{app.get('name', '?')}",
        severity="fail",
        passed=ok,
        message=(
            f"app '{app.get('name')}' has build=true or an explicit registry image"
            if ok
            else f"app '{app.get('name')}' has build=false but no explicit registry image (got '{image}')"
        ),
        evidence={"app": app.get("name"), "build": build, "image": image},
    )


# ---------------------------------------------------------------------------
# Plan-level checks
# ---------------------------------------------------------------------------


def _check_namespace(plan: dict[str, Any], policy: Policy) -> dict[str, Any]:
    ns = str(plan.get("namespace") or "")
    forbidden = set(policy.forbidden_namespaces or [])
    if not forbidden and ns == "default":
        # Even when policy is silent, surface 'default' in non-dev as a warn.
        severity = "warn" if policy.environment == "dev" else "fail"
        ok = policy.environment == "dev"
    else:
        severity = "fail"
        ok = ns not in forbidden
    return _check(
        id_="namespace_isolation",
        severity=severity,
        passed=ok,
        message=(
            f"namespace '{ns}' is allowed for env={policy.environment}"
            if ok
            else f"namespace '{ns}' is not allowed for env={policy.environment}"
        ),
        evidence={"namespace": ns, "forbidden": sorted(forbidden)},
    )


def _check_approval_required(policy: Policy, *, approval_granted: bool) -> dict[str, Any]:
    if not policy.require_approval:
        return _check(
            id_="approval_not_required",
            severity="warn",
            passed=True,
            message=f"env={policy.environment} does not require approval",
            evidence={"environment": policy.environment},
        )
    return _check(
        id_="approval_required",
        severity="fail",
        passed=approval_granted,
        message=(
            f"approval supplied for env={policy.environment}"
            if approval_granted
            else f"env={policy.environment} requires explicit approval before deploy"
        ),
        evidence={"environment": policy.environment, "approval_granted": approval_granted},
    )


# ---------------------------------------------------------------------------
# Top-level entry
# ---------------------------------------------------------------------------


def run_policy_checks(
    plan: dict[str, Any],
    *,
    environment: str,
    values_by_app: dict[str, dict[str, Any]] | None = None,
    approval_granted: bool = False,
) -> dict[str, Any]:
    """Run all checks and return the full policy report dict."""
    policy = load_policy(environment)
    values_by_app = values_by_app or {}
    checks: list[dict[str, Any]] = []

    checks.append(_check_namespace(plan, policy))

    for app in plan.get("apps") or []:
        name = app.get("name", "?")
        v = values_by_app.get(name)
        checks.append(_check_image_tag(app, policy))
        rl = _check_resource_limits(app, v, policy)
        if rl is not None:
            checks.append(rl)
        rp = _check_readiness_probe(app, v, policy)
        if rp is not None:
            checks.append(rp)
        checks.append(_check_service_port(app))
        checks.append(_check_build_or_image(app))

    # Approval is plan-level; it only really matters for plan→deploy.
    checks.append(_check_approval_required(policy, approval_granted=approval_granted))

    statuses = {c["status"] for c in checks}
    if "fail" in statuses:
        overall = "fail"
    elif "warn" in statuses:
        overall = "warn"
    else:
        overall = "pass"

    return {
        "environment": policy.environment,
        "policy": policy.to_dict(),
        "status": overall,
        "checks": checks,
    }


def report_blocks_deploy(report: dict[str, Any]) -> bool:
    """A deploy is blocked when any check has status=='fail'."""
    return any(c.get("status") == "fail" for c in (report.get("checks") or []))


def summarize_report(report: dict[str, Any]) -> tuple[int, int, int]:
    """Return ``(passed, warned, failed)`` counts."""
    p = w = f = 0
    for c in report.get("checks") or []:
        s = c.get("status")
        if s == "pass":
            p += 1
        elif s == "warn":
            w += 1
        elif s == "fail":
            f += 1
    return p, w, f
