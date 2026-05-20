"""Wire the nodes into a LangGraph state graph.

Two modes share most of the pipeline. The only branching happens right after
``parse_intent``: stack mode adds discovery + image builds before deploy.

    parse_intent
      ├─ stack  → discover_and_plan → retrieve_docs → ensure_cluster
      │             → build_images → validate_helm → deploy_helm
      │             → validate_k8s → evaluate → summarize → END
      └─ image  → retrieve_docs → ensure_cluster → validate_helm
                    → deploy_helm → validate_k8s → evaluate → summarize → END

Failures inside any node land in ``state`` (terraform_status, helm_status,
etc). Downstream nodes check those flags and ``skipped`` their own work — we
never raise. This keeps ``evaluate`` reachable on every run.
"""

from __future__ import annotations

from langgraph.graph import END, StateGraph

from .nodes import (
    build_images,
    deploy_helm,
    discover_and_plan,
    ensure_cluster,
    evaluate,
    parse_intent,
    retrieve_docs,
    summarize,
    validate_helm,
    validate_k8s,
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
