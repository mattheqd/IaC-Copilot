"""LangGraph node implementations.

Each node is a pure-ish function: it reads from ``state``, runs side effects
(shelling out to terraform/helm/kubectl), and returns a *partial* state
update. LangGraph merges those updates into the canonical state.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from evals.checks import build_eval_report
from rag.retriever import Retriever
from tools.helm import helm_lint, helm_template, helm_upgrade_install
from tools.kubectl import (
    kubectl_apply_dry_run,
    kubectl_cluster_info,
    kubectl_get_endpoints,
    kubectl_get_pods,
    kubectl_get_service,
    kubectl_rollout_status,
    kubectl_set_context,
)
from tools.shell import CommandResult
from tools.terraform import tf_apply, tf_fmt, tf_init, tf_plan, tf_validate

from .prompts import (
    INTENT_PARSER_SYSTEM,
    INTENT_PARSER_USER,
    SUMMARY_SYSTEM,
    SUMMARY_USER,
)
from .state import AgentState

# ---------------------------------------------------------------------------
# Paths / constants
# ---------------------------------------------------------------------------

PROJECT_ROOT = Path(__file__).resolve().parent.parent
TERRAFORM_DIR = PROJECT_ROOT / "infra" / "kind"
CHART_DIR = PROJECT_ROOT / "charts" / "sample-app"

_NAME_RE = re.compile(r"[^a-z0-9-]+")


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _tail(s: str, n: int = 2000) -> str:
    if not s:
        return ""
    return s[-n:]


def _log_entry(label: str, result: CommandResult) -> dict:
    return {
        "label": label,
        "command": result.command,
        "cwd": result.cwd,
        "return_code": result.return_code,
        "duration_seconds": round(result.duration_seconds, 3),
        "stdout_tail": _tail(result.stdout),
        "stderr_tail": _tail(result.stderr),
        "ok": result.ok,
    }


def _stage(name: str, status: str, detail: str = "") -> dict:
    return {"name": name, "status": status, "detail": detail}


def _slugify(s: str) -> str:
    s = s.lower().strip()
    s = _NAME_RE.sub("-", s)
    s = s.strip("-")
    return s or "app"


def _llm_client():
    """Return a ``langchain_openai.ChatOpenAI`` instance, or None if unavailable."""
    if not os.getenv("OPENAI_API_KEY"):
        return None
    try:
        from langchain_openai import ChatOpenAI
    except Exception:
        return None
    try:
        return ChatOpenAI(
            model=os.getenv("OPENAI_MODEL", "gpt-4o-mini"),
            temperature=0,
        )
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Node: parse_intent
# ---------------------------------------------------------------------------


def _rule_based_parse(intent: str) -> dict[str, Any]:
    """Cheap, deterministic fallback when no LLM is configured."""
    text = intent.lower()

    # action
    action = "deploy"
    for verb in ("delete", "remove", "uninstall"):
        if verb in text:
            action = "delete"
            break
    for verb in ("update", "upgrade", "rollout"):
        if verb in text:
            action = "update"
            break

    # known images we recognise out of the box
    known = {
        "nginx": ("nginx", "1.27"),
        "redis": ("redis", "7"),
        "postgres": ("postgres", "16"),
        "httpbin": ("kennethreitz/httpbin", "latest"),
        "hello-world": ("nginxdemos/hello", "latest"),
    }
    image_repo = "nginx"
    image_tag = "1.27"
    app_name = "nginx"
    for key, (repo, tag) in known.items():
        if key in text:
            image_repo = repo
            image_tag = tag
            app_name = key
            break

    # explicit image override: "image=foo/bar:1.2"
    m = re.search(r"image[=:]\s*([\w./-]+)(?::([\w.-]+))?", text)
    if m:
        image_repo = m.group(1)
        image_tag = m.group(2) or "latest"
        app_name = _slugify(image_repo.split("/")[-1])

    return {
        "action": action,
        "app_name": _slugify(app_name),
        "image_repo": image_repo,
        "image_tag": image_tag,
        "namespace": os.getenv("K8S_NAMESPACE", "default"),
        "replicas": 1,
    }


def parse_intent(state: AgentState) -> dict[str, Any]:
    intent = state.get("user_intent", "").strip()
    if not intent:
        return {
            "parsed_intent": _rule_based_parse("deploy nginx"),
            "stages": (state.get("stages") or [])
            + [_stage("parse_intent", "ok", "empty intent; defaulted to nginx")],
        }

    parsed: dict[str, Any] | None = None
    llm = _llm_client()
    if llm is not None:
        try:
            from langchain_core.messages import HumanMessage, SystemMessage

            resp = llm.invoke(
                [
                    SystemMessage(content=INTENT_PARSER_SYSTEM),
                    HumanMessage(content=INTENT_PARSER_USER.format(intent=intent)),
                ]
            )
            raw = (resp.content if hasattr(resp, "content") else str(resp)).strip()
            # strip code fences if the model added them anyway
            raw = re.sub(r"^```(?:json)?", "", raw).rstrip("`").strip()
            parsed = json.loads(raw)
        except Exception:
            parsed = None

    if not isinstance(parsed, dict):
        parsed = _rule_based_parse(intent)

    parsed.setdefault("namespace", os.getenv("K8S_NAMESPACE", "default"))
    parsed["app_name"] = _slugify(str(parsed.get("app_name", "app")))
    parsed.setdefault("replicas", 1)
    parsed.setdefault("image_tag", "latest")
    parsed["release"] = parsed["app_name"]

    return {
        "parsed_intent": parsed,
        "stages": (state.get("stages") or [])
        + [_stage("parse_intent", "ok", f"app={parsed['app_name']} image={parsed['image_repo']}:{parsed['image_tag']}")],
    }


# ---------------------------------------------------------------------------
# Node: retrieve_docs
# ---------------------------------------------------------------------------


def retrieve_docs(state: AgentState) -> dict[str, Any]:
    retriever = Retriever(top_k=4)
    query_parts = [state.get("user_intent", "")]
    pi = state.get("parsed_intent") or {}
    if pi:
        query_parts.append(f"helm deployment {pi.get('app_name', '')}")
        query_parts.append("kind kubernetes terraform")
    query = " ".join(p for p in query_parts if p)

    hits = retriever.search(query)
    docs = [h.to_dict() for h in hits]
    return {
        "retrieved_docs": docs,
        "stages": (state.get("stages") or [])
        + [_stage("retrieve_docs", "ok", f"{len(docs)} doc(s)")],
    }


# ---------------------------------------------------------------------------
# Node: ensure_cluster (terraform fmt/validate/init/plan/apply)
# ---------------------------------------------------------------------------


def ensure_cluster(state: AgentState) -> dict[str, Any]:
    logs = list(state.get("command_logs") or [])
    stages = list(state.get("stages") or [])
    cwd = str(TERRAFORM_DIR)

    # We treat fmt as advisory: warn but don't block.
    r_fmt = tf_fmt(cwd)
    logs.append(_log_entry("terraform fmt", r_fmt))

    r_validate_pre = None
    r_init = tf_init(cwd)
    logs.append(_log_entry("terraform init", r_init))
    if not r_init.ok:
        stages.append(_stage("ensure_cluster", "fail", "terraform init failed"))
        return {
            "command_logs": logs,
            "stages": stages,
            "terraform_status": "fail",
            "terraform_dir": cwd,
        }

    r_validate = tf_validate(cwd)
    logs.append(_log_entry("terraform validate", r_validate))
    if not r_validate.ok:
        stages.append(_stage("ensure_cluster", "fail", "terraform validate failed"))
        return {
            "command_logs": logs,
            "stages": stages,
            "terraform_status": "fail",
            "terraform_dir": cwd,
        }

    r_plan = tf_plan(cwd)
    logs.append(_log_entry("terraform plan", r_plan))
    if not r_plan.ok:
        stages.append(_stage("ensure_cluster", "fail", "terraform plan failed"))
        return {
            "command_logs": logs,
            "stages": stages,
            "terraform_status": "fail",
            "terraform_dir": cwd,
        }

    r_apply = tf_apply(cwd)
    logs.append(_log_entry("terraform apply", r_apply))
    if not r_apply.ok:
        stages.append(_stage("ensure_cluster", "fail", "terraform apply failed"))
        return {
            "command_logs": logs,
            "stages": stages,
            "terraform_status": "fail",
            "terraform_dir": cwd,
        }

    # Best-effort: switch kubectl context to the kind cluster we just made.
    cluster_name = os.getenv("KIND_CLUSTER_NAME", "iac-copilot")
    r_ctx = kubectl_set_context(f"kind-{cluster_name}")
    logs.append(_log_entry("kubectl use-context", r_ctx))

    r_info = kubectl_cluster_info()
    logs.append(_log_entry("kubectl cluster-info", r_info))

    stages.append(_stage("ensure_cluster", "ok", f"cluster={cluster_name}"))
    return {
        "command_logs": logs,
        "stages": stages,
        "terraform_status": "ok",
        "terraform_dir": cwd,
    }


# ---------------------------------------------------------------------------
# Node: validate_helm (lint + template + kubectl dry-run)
# ---------------------------------------------------------------------------


def validate_helm(state: AgentState) -> dict[str, Any]:
    logs = list(state.get("command_logs") or [])
    stages = list(state.get("stages") or [])
    pi = state.get("parsed_intent") or {}
    release = pi.get("release") or pi.get("app_name") or "app"
    namespace = pi.get("namespace", "default")
    values = {
        "image.repository": pi.get("image_repo", "nginx"),
        "image.tag": pi.get("image_tag", "1.27"),
        "fullnameOverride": pi.get("app_name", "app"),
        "replicaCount": str(pi.get("replicas", 1)),
    }

    r_lint = helm_lint(str(CHART_DIR))
    logs.append(_log_entry("helm lint", r_lint))
    if not r_lint.ok:
        stages.append(_stage("validate_helm", "fail", "helm lint failed"))
        return {
            "command_logs": logs,
            "stages": stages,
            "helm_status": "fail",
            "dry_run_status": "skipped",
            "chart_path": str(CHART_DIR),
        }

    r_tpl = helm_template(release, str(CHART_DIR), namespace=namespace, values=values)
    logs.append(_log_entry("helm template", r_tpl))
    if not r_tpl.ok:
        stages.append(_stage("validate_helm", "fail", "helm template failed"))
        return {
            "command_logs": logs,
            "stages": stages,
            "helm_status": "fail",
            "dry_run_status": "skipped",
            "chart_path": str(CHART_DIR),
        }

    rendered = r_tpl.stdout
    r_dry = kubectl_apply_dry_run(rendered, namespace=namespace, from_stdin=True)
    logs.append(_log_entry("kubectl apply --dry-run", r_dry))

    helm_ok = r_lint.ok and r_tpl.ok
    dry_ok = r_dry.ok
    stages.append(
        _stage(
            "validate_helm",
            "ok" if (helm_ok and dry_ok) else "fail",
            f"lint={'ok' if r_lint.ok else 'fail'} template={'ok' if r_tpl.ok else 'fail'} dryrun={'ok' if dry_ok else 'fail'}",
        )
    )

    return {
        "command_logs": logs,
        "stages": stages,
        "helm_status": "ok" if helm_ok else "fail",
        "dry_run_status": "ok" if dry_ok else "fail",
        "chart_path": str(CHART_DIR),
        "rendered_manifests": rendered,
    }


# ---------------------------------------------------------------------------
# Node: deploy_helm
# ---------------------------------------------------------------------------


def deploy_helm(state: AgentState) -> dict[str, Any]:
    logs = list(state.get("command_logs") or [])
    stages = list(state.get("stages") or [])
    pi = state.get("parsed_intent") or {}
    release = pi.get("release") or pi.get("app_name") or "app"
    namespace = pi.get("namespace", "default")
    values = {
        "image.repository": pi.get("image_repo", "nginx"),
        "image.tag": pi.get("image_tag", "1.27"),
        "fullnameOverride": pi.get("app_name", "app"),
        "replicaCount": str(pi.get("replicas", 1)),
    }

    # Don't try to deploy if the earlier validation gates failed.
    if state.get("helm_status") != "ok" or state.get("dry_run_status") != "ok":
        stages.append(_stage("deploy_helm", "skipped", "validation gates not green"))
        return {"command_logs": logs, "stages": stages, "deploy_status": "skipped"}

    r_install = helm_upgrade_install(
        release=release,
        chart_path=str(CHART_DIR),
        namespace=namespace,
        values=values,
        create_namespace=True,
        wait=True,
        timeout="180s",
    )
    logs.append(_log_entry("helm upgrade --install", r_install))

    status = "ok" if r_install.ok else "fail"
    stages.append(_stage("deploy_helm", status, f"release={release} ns={namespace}"))
    return {"command_logs": logs, "stages": stages, "deploy_status": status}


# ---------------------------------------------------------------------------
# Node: validate_k8s (health checks)
# ---------------------------------------------------------------------------


def validate_k8s(state: AgentState) -> dict[str, Any]:
    logs = list(state.get("command_logs") or [])
    stages = list(state.get("stages") or [])
    pi = state.get("parsed_intent") or {}
    name = pi.get("app_name", "app")
    namespace = pi.get("namespace", "default")
    selector = f"app.kubernetes.io/name=sample-app,app.kubernetes.io/instance={pi.get('release', name)}"

    if state.get("deploy_status") != "ok":
        stages.append(_stage("validate_k8s", "skipped", "deploy did not succeed"))
        return {"command_logs": logs, "stages": stages, "health_status": "skipped"}

    r_pods = kubectl_get_pods(namespace=namespace, selector=selector)
    logs.append(_log_entry("kubectl get pods", r_pods))

    r_rollout = kubectl_rollout_status(
        resource="deployment", name=name, namespace=namespace, timeout="120s"
    )
    logs.append(_log_entry("kubectl rollout status", r_rollout))

    r_svc = kubectl_get_service(name=name, namespace=namespace)
    logs.append(_log_entry("kubectl get service", r_svc))

    r_ep = kubectl_get_endpoints(name=name, namespace=namespace)
    logs.append(_log_entry("kubectl get endpoints", r_ep))

    healthy = r_pods.ok and r_rollout.ok and r_svc.ok and r_ep.ok
    if healthy and "<none>" in (r_ep.stdout or ""):
        healthy = False

    status = "ok" if healthy else "fail"
    stages.append(_stage("validate_k8s", status, f"rollout={'ok' if r_rollout.ok else 'fail'}"))
    return {"command_logs": logs, "stages": stages, "health_status": status}


# ---------------------------------------------------------------------------
# Node: evaluate
# ---------------------------------------------------------------------------


def evaluate(state: AgentState) -> dict[str, Any]:
    report = build_eval_report(dict(state))
    stages = list(state.get("stages") or [])
    stages.append(_stage("evaluate", "ok", report.summary))
    return {
        "eval_results": report.model_dump(),
        "stages": stages,
    }


# ---------------------------------------------------------------------------
# Node: summarize
# ---------------------------------------------------------------------------


def _heuristic_summary(state: AgentState) -> str:
    pi = state.get("parsed_intent") or {}
    eval_res = state.get("eval_results") or {}
    checks = eval_res.get("checks") or []
    passed = [c["name"] for c in checks if c.get("passed")]
    failed = [c["name"] for c in checks if not c.get("passed")]

    lines: list[str] = []
    lines.append(
        f"Intent: {state.get('user_intent', '?')} -> app={pi.get('app_name', '?')} "
        f"image={pi.get('image_repo', '?')}:{pi.get('image_tag', '?')} ns={pi.get('namespace', '?')}"
    )
    lines.append(f"Stages: terraform={state.get('terraform_status', '?')} helm={state.get('helm_status', '?')} "
                 f"dry_run={state.get('dry_run_status', '?')} deploy={state.get('deploy_status', '?')} "
                 f"health={state.get('health_status', '?')}")
    lines.append(f"Eval: {len(passed)}/{len(checks)} checks passed.")
    if failed:
        lines.append(f"Failed checks: {', '.join(failed)}")
        lines.append("Next: read the stderr_tail of the failing command in runs/<id>.json and re-run.")
    else:
        lines.append(f"Try: kubectl -n {pi.get('namespace', 'default')} port-forward svc/{pi.get('app_name', 'app')} 8080:80")
    return "\n".join(lines)


def summarize(state: AgentState) -> dict[str, Any]:
    summary = _heuristic_summary(state)

    llm = _llm_client()
    if llm is not None:
        try:
            from langchain_core.messages import HumanMessage, SystemMessage

            # Send a compact slice of state, not the whole log volume.
            record = {
                "user_intent": state.get("user_intent"),
                "parsed_intent": state.get("parsed_intent"),
                "stages": state.get("stages"),
                "eval_results": state.get("eval_results"),
                "command_logs_tail": (state.get("command_logs") or [])[-6:],
            }
            resp = llm.invoke(
                [
                    SystemMessage(content=SUMMARY_SYSTEM),
                    HumanMessage(content=SUMMARY_USER.format(record_json=json.dumps(record))),
                ]
            )
            text = (resp.content if hasattr(resp, "content") else str(resp)).strip()
            if text:
                summary = text
        except Exception:
            pass

    stages = list(state.get("stages") or [])
    stages.append(_stage("summarize", "ok"))
    return {
        "final_summary": summary,
        "stages": stages,
        "finished_at": _now_iso(),
    }
