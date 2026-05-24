"""Deterministic risk scoring + ``risk_summary.md`` generator.

We score the run from the deploy plan and the policy report alone, no LLM
required. If ``OPENAI_API_KEY`` is set, ``maybe_llm_polish`` can rewrite the
prose section — it is purely optional and gated on import-time failure.
"""

from __future__ import annotations

import os
from typing import Any

from .policy import summarize_report


def _has_role(plan: dict[str, Any], role: str) -> bool:
    return any(a.get("role") == role for a in plan.get("apps") or [])


def _has_mutable_tag_warning(report: dict[str, Any]) -> bool:
    for c in report.get("checks") or []:
        if c.get("id", "").startswith("no_latest_tag") and c.get("status") != "pass":
            return True
    return False


def score_risk(plan: dict[str, Any], report: dict[str, Any]) -> str:
    """Return one of ``low``, ``medium``, ``high``."""
    passed, warned, failed = summarize_report(report)
    if failed > 0:
        return "high"

    apps = plan.get("apps") or []
    medium_hits = 0
    if warned >= 2:
        medium_hits += 1
    if _has_role(plan, "web") and _has_role(plan, "api"):
        medium_hits += 1
    if _has_mutable_tag_warning(report):
        medium_hits += 1
    if len(apps) > 1:
        medium_hits += 1
    if medium_hits >= 1:
        return "medium"
    return "low"


# ---------------------------------------------------------------------------
# Markdown rendering
# ---------------------------------------------------------------------------


def _bullet_apps(plan: dict[str, Any]) -> str:
    lines = []
    for a in plan.get("apps") or []:
        role = a.get("role", "?")
        img = a.get("image", "?")
        ports = f"{a.get('container_port', '?')}/{a.get('service_port', '?')}"
        builds = "build" if a.get("build") else "external"
        lines.append(f"- **{a.get('name', '?')}** ({role}, {builds}) — image `{img}`, port {ports}")
    return "\n".join(lines) or "- (none)"


def _bullet_changes(plan: dict[str, Any], deploy_mode: str) -> str:
    apps = plan.get("apps") or []
    lines: list[str] = []
    builds = [a for a in apps if a.get("build")]
    for a in builds:
        lines.append(f"- Builds local image for `{a.get('name')}` from `{a.get('path') or '(workspace)'}`")
    for a in apps:
        if not a.get("build") and a.get("image"):
            lines.append(f"- Pulls external image `{a.get('image')}` for `{a.get('name')}`")
    lines.append(f"- Deploys {len(apps)} Helm release(s) into namespace `{plan.get('namespace', 'default')}`")
    if _has_role(plan, "web") and _has_role(plan, "api"):
        lines.append("- Frontend depends on backend via in-cluster Service DNS")
    if deploy_mode == "image" and len(apps) == 1:
        lines.append("- Single public image deploy; no build step")
    return "\n".join(lines) or "- (none)"


def _bullet_policy(report: dict[str, Any]) -> str:
    lines = []
    for c in report.get("checks") or []:
        marker = {"pass": "PASS", "warn": "WARN", "fail": "FAIL"}.get(c.get("status", "?"), "?")
        lines.append(f"- **{marker}** `{c.get('id')}` — {c.get('message')}")
    return "\n".join(lines) or "- (no checks)"


def render_risk_summary_md(
    *,
    plan: dict[str, Any],
    environment: str,
    deploy_mode: str,
    policy_report: dict[str, Any],
    risk_level: str,
    run_id: str,
    plan_file_rel: str,
    blocked: bool,
) -> str:
    """Render the full ``risk_summary.md`` body."""
    requires_approval = bool(policy_report.get("policy", {}).get("require_approval"))
    apps_block = _bullet_apps(plan)
    changes_block = _bullet_changes(plan, deploy_mode)
    policy_block = _bullet_policy(policy_report)

    passed, warned, failed = summarize_report(policy_report)

    approval_line = (
        f"Required before deployment (env=`{environment}`)."
        if requires_approval
        else f"Not required for env=`{environment}` (but recommended)."
    )

    next_cmd = f"python main.py deploy --plan {plan_file_rel} --approve"
    next_block = (
        "Deployment is **blocked** by policy. Resolve failing checks above before retrying."
        if blocked
        else f"```\n{next_cmd}\n```"
    )

    return f"""# Deployment Risk Summary

**Run:** `{run_id}`
**Environment:** `{environment}`
**Deploy mode:** `{deploy_mode}`
**Risk level:** **{risk_level.upper()}**

## Apps

{apps_block}

## Notable changes

{changes_block}

## Policy

- Summary: {passed} passed, {warned} warned, {failed} failed (overall: **{policy_report.get('status', '?').upper()}**)

{policy_block}

## Approval

{approval_line}

## Next

{next_block}
"""


# ---------------------------------------------------------------------------
# Optional LLM polish (off by default)
# ---------------------------------------------------------------------------


def maybe_llm_polish(markdown: str) -> str:
    """If ``OPENAI_API_KEY`` is set, ask the LLM for a one-paragraph TL;DR
    prepended to the markdown. Failures are swallowed silently."""
    if not os.getenv("OPENAI_API_KEY"):
        return markdown
    try:
        from langchain_core.messages import HumanMessage, SystemMessage
        from langchain_openai import ChatOpenAI
    except Exception:
        return markdown
    try:
        llm = ChatOpenAI(model=os.getenv("OPENAI_MODEL", "gpt-4o-mini"), temperature=0)
        resp = llm.invoke(
            [
                SystemMessage(
                    content=(
                        "You are an SRE reviewer. Read the deployment risk summary and "
                        "write a single-paragraph TL;DR (<= 3 sentences) summarizing "
                        "what changes, the main risk, and whether approval is required. "
                        "Plain text. No headers, no emojis."
                    )
                ),
                HumanMessage(content=markdown),
            ]
        )
        tldr = (resp.content if hasattr(resp, "content") else str(resp)).strip()
        if not tldr:
            return markdown
        return f"> **TL;DR:** {tldr}\n\n{markdown}"
    except Exception:
        return markdown
