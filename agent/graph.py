"""Wire the nodes into LangGraph state graphs.

There are three graphs that share the same node library:

1. ``build_graph()`` — legacy direct deploy. Unchanged shape:

       parse_intent
         ├─ stack  → discover_and_plan → retrieve_docs → ensure_cluster
         │             → build_images → validate_helm → deploy_helm
         │             → validate_k8s → evaluate → summarize → END
         └─ image  → retrieve_docs → ensure_cluster → validate_helm
                       → deploy_helm → validate_k8s → evaluate → summarize → END

2. ``build_plan_graph()`` — v3 plan mode. Generates artifacts only:

       parse_intent → (discover_and_plan if stack) → retrieve_docs
         → generate_values_artifacts → policy_check → risk_summary
         → write_plan_artifacts → END

3. ``build_deploy_from_plan_graph()`` — v3 deploy from a saved plan. Reloads
   the artifact, re-runs policy, and only enters the real pipeline when the
   policy gate is green:

       load_plan_artifact → enforce_approval
         ├─ blocked  → write_deploy_report → summarize → END
         └─ ok       → ensure_cluster → (build_images?) → validate_helm
                         → deploy_helm → validate_k8s → evaluate → summarize
                         → write_deploy_report → END

Failures inside any node land in ``state`` flags. Downstream nodes mark
themselves ``skipped`` — we never raise. This keeps ``evaluate`` reachable.
"""

from __future__ import annotations

from langgraph.graph import END, StateGraph

from .nodes import (
    build_images,
    deploy_helm,
    discover_and_plan,
    enforce_approval,
    ensure_cluster,
    evaluate,
    generate_values_artifacts,
    load_plan_artifact,
    parse_intent,
    policy_check,
    retrieve_docs,
    risk_summary,
    summarize,
    validate_helm,
    validate_k8s,
    write_deploy_report,
    write_plan_artifacts,
)
from .state import AgentState


def _route_after_parse(state: AgentState) -> str:
    return "discover_and_plan" if state.get("deploy_mode") == "stack" else "retrieve_docs"


def _route_after_cluster(state: AgentState) -> str:
    """Stack mode builds images after the cluster exists; image mode skips it."""
    if state.get("deploy_mode") == "stack":
        plan = state.get("deploy_plan") or {}
        if any(a.get("build") for a in (plan.get("apps") or [])):
            return "build_images"
    return "validate_helm"


def _route_after_approval(state: AgentState) -> str:
    return "write_deploy_report" if state.get("approval_blocked") else "ensure_cluster"


def build_graph():
    builder = StateGraph(AgentState)

    builder.add_node("parse_intent", parse_intent)
    builder.add_node("discover_and_plan", discover_and_plan)
    builder.add_node("retrieve_docs", retrieve_docs)
    builder.add_node("ensure_cluster", ensure_cluster)
    builder.add_node("build_images", build_images)
    builder.add_node("validate_helm", validate_helm)
    builder.add_node("deploy_helm", deploy_helm)
    builder.add_node("validate_k8s", validate_k8s)
    builder.add_node("evaluate", evaluate)
    builder.add_node("summarize", summarize)

    builder.set_entry_point("parse_intent")
    builder.add_conditional_edges(
        "parse_intent",
        _route_after_parse,
        {"discover_and_plan": "discover_and_plan", "retrieve_docs": "retrieve_docs"},
    )
    builder.add_edge("discover_and_plan", "retrieve_docs")
    builder.add_edge("retrieve_docs", "ensure_cluster")
    builder.add_conditional_edges(
        "ensure_cluster",
        _route_after_cluster,
        {"build_images": "build_images", "validate_helm": "validate_helm"},
    )
    builder.add_edge("build_images", "validate_helm")
    builder.add_edge("validate_helm", "deploy_helm")
    builder.add_edge("deploy_helm", "validate_k8s")
    builder.add_edge("validate_k8s", "evaluate")
    builder.add_edge("evaluate", "summarize")
    builder.add_edge("summarize", END)

    return builder.compile()


def build_plan_graph():
    """Plan-only graph: no cluster mutation."""
    builder = StateGraph(AgentState)

    builder.add_node("parse_intent", parse_intent)
    builder.add_node("discover_and_plan", discover_and_plan)
    builder.add_node("retrieve_docs", retrieve_docs)
    builder.add_node("generate_values_artifacts", generate_values_artifacts)
    builder.add_node("policy_check", policy_check)
    builder.add_node("risk_summary", risk_summary)
    builder.add_node("write_plan_artifacts", write_plan_artifacts)

    builder.set_entry_point("parse_intent")
    builder.add_conditional_edges(
        "parse_intent",
        _route_after_parse,
        {"discover_and_plan": "discover_and_plan", "retrieve_docs": "retrieve_docs"},
    )
    builder.add_edge("discover_and_plan", "retrieve_docs")
    builder.add_edge("retrieve_docs", "generate_values_artifacts")
    builder.add_edge("generate_values_artifacts", "policy_check")
    builder.add_edge("policy_check", "risk_summary")
    builder.add_edge("risk_summary", "write_plan_artifacts")
    builder.add_edge("write_plan_artifacts", END)

    return builder.compile()


def build_deploy_from_plan_graph():
    """Deploy by replaying a previously-generated plan artifact."""
    builder = StateGraph(AgentState)

    builder.add_node("load_plan_artifact", load_plan_artifact)
    builder.add_node("enforce_approval", enforce_approval)
    builder.add_node("ensure_cluster", ensure_cluster)
    builder.add_node("build_images", build_images)
    builder.add_node("validate_helm", validate_helm)
    builder.add_node("deploy_helm", deploy_helm)
    builder.add_node("validate_k8s", validate_k8s)
    builder.add_node("evaluate", evaluate)
    builder.add_node("summarize", summarize)
    builder.add_node("write_deploy_report", write_deploy_report)

    builder.set_entry_point("load_plan_artifact")
    builder.add_edge("load_plan_artifact", "enforce_approval")
    builder.add_conditional_edges(
        "enforce_approval",
        _route_after_approval,
        {"ensure_cluster": "ensure_cluster", "write_deploy_report": "write_deploy_report"},
    )
    builder.add_conditional_edges(
        "ensure_cluster",
        _route_after_cluster,
        {"build_images": "build_images", "validate_helm": "validate_helm"},
    )
    builder.add_edge("build_images", "validate_helm")
    builder.add_edge("validate_helm", "deploy_helm")
    builder.add_edge("deploy_helm", "validate_k8s")
    builder.add_edge("validate_k8s", "evaluate")
    builder.add_edge("evaluate", "summarize")
    builder.add_edge("summarize", "write_deploy_report")
    builder.add_edge("write_deploy_report", END)

    return builder.compile()
