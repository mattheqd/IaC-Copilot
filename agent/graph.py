"""Wire the nodes into a LangGraph state graph.

The first version is intentionally linear:

    parse_intent
        -> retrieve_docs
        -> ensure_cluster
        -> validate_helm
        -> deploy_helm
        -> validate_k8s
        -> evaluate
        -> summarize
        -> END

Failures inside any node are captured in ``state`` (terraform_status,
helm_status, etc). Downstream nodes check those flags and ``skipped`` their
own work — we never raise. This keeps the evaluation stage reachable on every
run, which is the whole point.
"""

from __future__ import annotations

from langgraph.graph import END, StateGraph

from .nodes import (
    deploy_helm,
    ensure_cluster,
    evaluate,
    parse_intent,
    retrieve_docs,
    summarize,
    validate_helm,
    validate_k8s,
)
from .state import AgentState


def build_graph():
    builder = StateGraph(AgentState)

    builder.add_node("parse_intent", parse_intent)
    builder.add_node("retrieve_docs", retrieve_docs)
    builder.add_node("ensure_cluster", ensure_cluster)
    builder.add_node("validate_helm", validate_helm)
    builder.add_node("deploy_helm", deploy_helm)
    builder.add_node("validate_k8s", validate_k8s)
    builder.add_node("evaluate", evaluate)
    builder.add_node("summarize", summarize)

    builder.set_entry_point("parse_intent")
    builder.add_edge("parse_intent", "retrieve_docs")
    builder.add_edge("retrieve_docs", "ensure_cluster")
    builder.add_edge("ensure_cluster", "validate_helm")
    builder.add_edge("validate_helm", "deploy_helm")
    builder.add_edge("deploy_helm", "validate_k8s")
    builder.add_edge("validate_k8s", "evaluate")
    builder.add_edge("evaluate", "summarize")
    builder.add_edge("summarize", END)

    return builder.compile()
