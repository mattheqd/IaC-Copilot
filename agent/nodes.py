"""LangGraph node implementations.

Each node is a pure-ish function: it reads from ``state``, runs side effects
(shelling out to terraform/helm/kubectl/docker), and returns a *partial*
state update. LangGraph merges those updates into the canonical state.

Both pipeline modes share the same downstream nodes by normalizing every
deploy into a ``deploy_plan`` with an ``apps`` list:

- ``image`` mode: parse_intent fills a one-app plan immediately.
- ``stack`` mode: discover_and_plan + build_images run before deploy.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    import yaml  # type: ignore
except Exception:
    yaml = None

from evals.checks import build_eval_report
from rag.retriever import Retriever
from tools.docker_tools import (
    docker_build,
    ensure_dockerfile,
    kind_load_image,
    split_image_ref,
)
from tools.helm import helm_lint, helm_template, helm_upgrade_install
from tools.kubectl import (
    kubectl_apply_dry_run,
    kubectl_cluster_info,
    kubectl_cluster_reachable,
    kubectl_get_endpoints,
    kubectl_get_pods,
    kubectl_get_service,
    kubectl_rollout_status,
    kubectl_set_context,
)
from tools.shell import CommandResult
from tools.terraform import tf_apply, tf_fmt, tf_init, tf_plan, tf_validate

from . import artifacts as artifacts_mod
from .commands_preview import build_command_list, render_commands_preview_md
from .discovery import (
    AppSpec,
    discover_app,
    discover_from_manifest,
    finalize_plan,
)
from .policy import (
    load_policy,
    report_blocks_deploy,
    run_policy_checks,
)
from .prompts import (
    INTENT_PARSER_SYSTEM,
    INTENT_PARSER_USER,
    SUMMARY_SYSTEM,
    SUMMARY_USER,
)
from .risk import maybe_llm_polish, render_risk_summary_md, score_risk
from .state import AgentState
from .values_builder import build_values, write_values_file

# ---------------------------------------------------------------------------
# Paths / constants
# ---------------------------------------------------------------------------

PROJECT_ROOT = Path(__file__).resolve().parent.parent
TERRAFORM_DIR = PROJECT_ROOT / "infra" / "kind"
CHART_DIR = PROJECT_ROOT / "charts" / "sample-app"
TMP_ROOT = PROJECT_ROOT / "runs" / ".tmp"

_NAME_RE = re.compile(r"[^a-z0-9-]+")

_KNOWN_IMAGE_TAGS: dict[str, str] = {
    "nginx": "1.27",
    "redis": "7",
    "postgres": "16",
}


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
    s = (s or "").lower().strip()
    s = _NAME_RE.sub("-", s)
    s = s.strip("-")
    return s or "app"


def _llm_client():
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


def _run_tmp_dir(state: AgentState) -> Path:
    run_id = state.get("run_id") or "run"
    p = TMP_ROOT / run_id
    p.mkdir(parents=True, exist_ok=True)
    return p


def _write_values_file(tmp_dir: Path, app: dict, *, environment: str = "dev") -> Path:
    """Render per-app values.yaml that the chart consumes via ``-f``."""
    values = build_values(app, environment=environment)
    path = tmp_dir / f"values-{app['name']}.yaml"
    if yaml is not None:
        path.write_text(yaml.safe_dump(values, sort_keys=False), encoding="utf-8")
    else:
        path.write_text(json.dumps(values), encoding="utf-8")
    return path


def _values_file_for(state: AgentState, app: dict, tmp_dir: Path) -> Path:
    """Use the plan-generated values file when present; otherwise render a
    fresh one into the run-temp dir."""
    pre = (state.get("values_files_by_app") or {}).get(app["name"])
    if pre and Path(pre).exists():
        return Path(pre)
    env = state.get("environment") or "dev"
    return _write_values_file(tmp_dir, app, environment=env)


# ---------------------------------------------------------------------------
# Intent helpers
# ---------------------------------------------------------------------------


_STACK_HINTS = (
    "stack",
    "fullstack",
    "backend",
    "frontend",
    "node + react",
    "node and react",
    "react app and",
)

_PATH_PAIR_RE = re.compile(
    r"\b(backend|frontend|api|web|ui|client|server)\s*[=:]\s*([./\w\\-]+)",
    re.IGNORECASE,
)


def _looks_like_stack(text: str) -> bool:
    t = text.lower()
    if "--manifest" in t or t.endswith(".yaml") or t.endswith(".yml"):
        return True
    if any(h in t for h in _STACK_HINTS) and (
        "/" in t or "\\" in t or "manifest" in t or "deploy.yaml" in t
    ):
        return True
    return bool(_PATH_PAIR_RE.search(text))


def _stack_apps_from_text(text: str) -> list[dict[str, Any]]:
    apps: list[dict[str, Any]] = []
    seen: set[str] = set()
    for m in _PATH_PAIR_RE.finditer(text):
        role_word = m.group(1).lower()
        path = m.group(2)
        role = "api" if role_word in ("backend", "api", "server") else "web"
        name = "backend" if role == "api" else "frontend"
        if name in seen:
            continue
        seen.add(name)
        apps.append({"name": name, "role": role, "path": path})
    return apps


def _rule_based_parse(intent: str) -> dict[str, Any]:
    text = intent.lower()

    # Stack mode by content?
    if _looks_like_stack(intent):
        apps = _stack_apps_from_text(intent)
        manifest_match = re.search(r"([\w./\\-]+\.ya?ml)", intent)
        return {
            "deploy_mode": "stack",
            "action": "deploy",
            "namespace": os.getenv("K8S_NAMESPACE", "iac-copilot-apps"),
            "apps": apps,
            "manifest_path": manifest_match.group(1) if manifest_match else None,
        }

    # Image mode
    action = "deploy"
    for verb in ("delete", "remove", "uninstall"):
        if verb in text:
            action = "delete"
            break
    for verb in ("update", "upgrade", "rollout"):
        if verb in text:
            action = "update"
            break

    known = {
        "nginx": ("nginx", "1.27"),
        "redis": ("redis", "7"),
        "postgres": ("postgres", "16"),
        "httpbin": ("kennethreitz/httpbin", "latest"),
        "hello-world": ("nginxdemos/hello", "latest"),
    }
    image_repo, image_tag, app_name = "nginx", "1.27", "nginx"
    for key, (repo, tag) in known.items():
        if key in text:
            image_repo, image_tag, app_name = repo, tag, key
            break

    m = re.search(r"image[=:]\s*([\w./-]+)(?::([\w.-]+))?", text)
    if m:
        image_repo = m.group(1)
        image_tag = m.group(2) or "latest"
        app_name = _slugify(image_repo.split("/")[-1])

    return {
        "deploy_mode": "image",
        "action": action,
        "app_name": _slugify(app_name),
        "image_repo": image_repo,
        "image_tag": image_tag,
        "namespace": os.getenv("K8S_NAMESPACE", "default"),
        "replicas": 1,
    }


def _image_mode_plan(parsed: dict[str, Any], run_id: str) -> dict[str, Any]:
    repo = str(parsed.get("image_repo", "nginx"))
    repo_base = repo.split("/")[-1]
    tag = str(parsed.get("image_tag") or "latest")
    if tag in ("latest", "") and repo_base in _KNOWN_IMAGE_TAGS:
        tag = _KNOWN_IMAGE_TAGS[repo_base]
    app_name = _slugify(parsed.get("app_name") or repo_base or "app")
    return {
        "namespace": parsed.get("namespace") or os.getenv("K8S_NAMESPACE", "default"),
        "image_tag": tag,
        "apps": [
            {
                "name": app_name,
                "role": "generic",
                "path": "",
                "image": f"{repo}:{tag}",
                "container_port": 80,
                "service_port": 80,
                "env": [],
                "build": False,
                "build_args": {},
                "dockerfile": None,
                "release": app_name,
                "replicas": int(parsed.get("replicas", 1) or 1),
            }
        ],
    }


# ---------------------------------------------------------------------------
# Node: parse_intent
# ---------------------------------------------------------------------------


def parse_intent(state: AgentState) -> dict[str, Any]:
    intent = (state.get("user_intent") or "").strip()
    run_id = state.get("run_id") or _now_iso()

    if not intent and not state.get("deploy_plan"):
        parsed = _rule_based_parse("deploy nginx")
        plan = _image_mode_plan(parsed, run_id)
        return {
            "parsed_intent": parsed,
            "deploy_mode": "image",
            "deploy_plan": plan,
            "stages": (state.get("stages") or [])
            + [_stage("parse_intent", "ok", "empty intent; defaulted to nginx")],
        }

    # If main.py already injected a deploy_plan (e.g. via --manifest), trust it.
    if state.get("deploy_plan"):
        plan = state["deploy_plan"]
        return {
            "parsed_intent": state.get("parsed_intent")
            or {"deploy_mode": "stack", "action": "deploy"},
            "deploy_mode": "stack",
            "deploy_plan": plan,
            "stages": (state.get("stages") or [])
            + [_stage("parse_intent", "ok", f"stack via manifest ({len(plan.get('apps', []))} app(s))")],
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
            raw = re.sub(r"^```(?:json)?", "", raw).rstrip("`").strip()
            parsed = json.loads(raw)
        except Exception:
            parsed = None

    if not isinstance(parsed, dict):
        parsed = _rule_based_parse(intent)

    mode = (parsed.get("deploy_mode") or "image").lower()
    if mode not in ("image", "stack"):
        mode = "image"

    if mode == "image":
        parsed["app_name"] = _slugify(parsed.get("app_name") or "app")
        parsed.setdefault("namespace", os.getenv("K8S_NAMESPACE", "default"))
        parsed.setdefault("replicas", 1)
        parsed.setdefault("image_repo", "nginx")
        parsed.setdefault("image_tag", "latest")
        repo_base = str(parsed["image_repo"]).split("/")[-1]
        if parsed.get("image_tag") in ("latest", "") and repo_base in _KNOWN_IMAGE_TAGS:
            parsed["image_tag"] = _KNOWN_IMAGE_TAGS[repo_base]
        parsed["release"] = parsed["app_name"]
        plan = _image_mode_plan(parsed, run_id)
        detail = (
            f"image mode app={parsed['app_name']} image={parsed['image_repo']}:{parsed['image_tag']}"
        )
    else:
        parsed.setdefault("namespace", os.getenv("K8S_NAMESPACE", "iac-copilot-apps"))
        # Plan stays empty here; discover_and_plan will fill it.
        plan = {}
        detail = "stack mode (will discover apps)"

    return {
        "parsed_intent": parsed,
        "deploy_mode": mode,
        "deploy_plan": plan,
        "stages": (state.get("stages") or []) + [_stage("parse_intent", "ok", detail)],
    }


# ---------------------------------------------------------------------------
# Node: discover_and_plan (stack mode only)
# ---------------------------------------------------------------------------


def discover_and_plan(state: AgentState) -> dict[str, Any]:
    stages = list(state.get("stages") or [])
    pi = state.get("parsed_intent") or {}
    plan = dict(state.get("deploy_plan") or {})
    run_id = state.get("run_id") or "dev"
    image_tag = (plan.get("image_tag") or run_id or "dev").replace(":", "-")

    # Already finalized (e.g. main.py loaded manifest).
    if plan.get("apps"):
        try:
            specs = [_app_dict_to_spec(a) for a in plan["apps"]]
            namespace = plan.get("namespace") or pi.get("namespace") or "iac-copilot-apps"
            final = finalize_plan(specs, namespace=namespace, image_tag=image_tag)
            stages.append(_stage("discover_and_plan", "ok", f"{len(final['apps'])} app(s)"))
            return {"deploy_plan": final, "stages": stages}
        except Exception as e:
            stages.append(_stage("discover_and_plan", "fail", f"finalize error: {e}"))
            return {"stages": stages}

    namespace = pi.get("namespace") or "iac-copilot-apps"
    specs: list[AppSpec] = []

    manifest = pi.get("manifest_path")
    if manifest:
        try:
            ns, specs = discover_from_manifest(manifest)
            namespace = ns or namespace
        except Exception as e:
            stages.append(_stage("discover_and_plan", "fail", f"manifest load failed: {e}"))
            return {"stages": stages}
    else:
        for entry in pi.get("apps") or []:
            if not isinstance(entry, dict) or not entry.get("path"):
                continue
            try:
                specs.append(
                    discover_app(
                        entry["path"],
                        name=entry.get("name"),
                        role=entry.get("role"),
                        overrides=entry,
                    )
                )
            except Exception as e:
                stages.append(
                    _stage("discover_and_plan", "fail", f"discover {entry.get('name')}: {e}")
                )
                return {"stages": stages}

    if not specs:
        stages.append(_stage("discover_and_plan", "fail", "no apps to deploy"))
        return {"stages": stages}

    final = finalize_plan(specs, namespace=namespace, image_tag=image_tag)
    summary = ", ".join(
        f"{a['name']}({a['role']}:{a['container_port']})" for a in final["apps"]
    )
    stages.append(_stage("discover_and_plan", "ok", summary))
    return {"deploy_plan": final, "stages": stages}


def _app_dict_to_spec(d: dict[str, Any]) -> AppSpec:
    spec = AppSpec(
        name=d["name"],
        role=d.get("role", "generic"),
        path=d.get("path", ""),
        image=d.get("image", ""),
        container_port=int(d.get("container_port", 80)),
        service_port=int(d.get("service_port", d.get("container_port", 80))),
        env=list(d.get("env") or []),
        build=bool(d.get("build", True)),
        build_args=dict(d.get("build_args") or {}),
        dockerfile=d.get("dockerfile"),
    )
    spec.release = d.get("release") or d["name"]
    return spec


# ---------------------------------------------------------------------------
# Node: retrieve_docs
# ---------------------------------------------------------------------------


def retrieve_docs(state: AgentState) -> dict[str, Any]:
    retriever = Retriever(top_k=4)
    pi = state.get("parsed_intent") or {}
    plan = state.get("deploy_plan") or {}
    parts = [state.get("user_intent", "")]
    apps = plan.get("apps") or []
    if apps:
        roles = " ".join(a.get("role", "") for a in apps)
        names = " ".join(a.get("name", "") for a in apps)
        parts.append(f"helm deployment {names} {roles}")
    elif pi.get("app_name"):
        parts.append(f"helm deployment {pi['app_name']}")
    parts.append("kind kubernetes terraform")
    query = " ".join(p for p in parts if p)
    hits = retriever.search(query)
    docs = [h.to_dict() for h in hits]
    return {
        "retrieved_docs": docs,
        "stages": (state.get("stages") or [])
        + [_stage("retrieve_docs", "ok", f"{len(docs)} doc(s)")],
    }


# ---------------------------------------------------------------------------
# Node: ensure_cluster
# ---------------------------------------------------------------------------


def ensure_cluster(state: AgentState) -> dict[str, Any]:
    logs = list(state.get("command_logs") or [])
    stages = list(state.get("stages") or [])
    cwd = str(TERRAFORM_DIR)

    r_fmt = tf_fmt(cwd)
    logs.append(_log_entry("terraform fmt", r_fmt))

    r_init = tf_init(cwd)
    if not r_init.ok and any(
        s in (r_init.stderr or "").lower()
        for s in ("deadline exceeded", "failed to install provider", "try again later")
    ):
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
# Node: build_images (stack mode)
# ---------------------------------------------------------------------------


def build_images(state: AgentState) -> dict[str, Any]:
    logs = list(state.get("command_logs") or [])
    stages = list(state.get("stages") or [])
    plan = dict(state.get("deploy_plan") or {})
    apps = list(plan.get("apps") or [])
    results: list[dict[str, Any]] = []
    cluster_name = os.getenv("KIND_CLUSTER_NAME", "iac-copilot")
    cluster_ok = state.get("terraform_status") == "ok"

    buildable = [a for a in apps if a.get("build") and a.get("path")]
    if not buildable:
        stages.append(_stage("build_images", "skipped", "no apps require build"))
        return {"build_status": "skipped", "stages": stages}

    any_fail = False
    for app in buildable:
        app_path = Path(app["path"]).resolve()
        if not app_path.is_dir():
            any_fail = True
            results.append(
                {"name": app["name"], "image": app["image"], "built": False, "loaded": False, "error": f"path missing: {app_path}"}
            )
            continue

        dockerfile = app.get("dockerfile")
        if not dockerfile:
            df_path = ensure_dockerfile(app_path, app.get("role", "generic"))
            dockerfile = str(df_path) if df_path else None
            if df_path:
                app["dockerfile"] = str(df_path)

        if not dockerfile:
            any_fail = True
            results.append(
                {"name": app["name"], "image": app["image"], "built": False, "loaded": False, "error": "no Dockerfile and no template for role"}
            )
            continue

        r_build = docker_build(
            context=str(app_path),
            tag=app["image"],
            dockerfile=dockerfile,
            build_args=dict(app.get("build_args") or {}),
        )
        logs.append(_log_entry(f"docker build {app['name']}", r_build))
        if not r_build.ok:
            any_fail = True
            results.append(
                {"name": app["name"], "image": app["image"], "built": False, "loaded": False, "error": "docker build failed"}
            )
            continue

        loaded = False
        if cluster_ok:
            r_load = kind_load_image(app["image"], cluster_name)
            logs.append(_log_entry(f"kind load {app['name']}", r_load))
            loaded = r_load.ok
            if not r_load.ok:
                any_fail = True
                results.append(
                    {"name": app["name"], "image": app["image"], "built": True, "loaded": False, "error": "kind load failed"}
                )
                continue

        results.append(
            {"name": app["name"], "image": app["image"], "built": True, "loaded": loaded, "error": None}
        )

    plan["apps"] = apps
    status = "fail" if any_fail else "ok"
    detail = f"built {sum(1 for r in results if r['built'])}/{len(buildable)}"
    stages.append(_stage("build_images", status, detail))
    return {
        "command_logs": logs,
        "stages": stages,
        "build_status": status,
        "build_results": results,
        "deploy_plan": plan,
    }


# ---------------------------------------------------------------------------
# Node: validate_helm
# ---------------------------------------------------------------------------


def validate_helm(state: AgentState) -> dict[str, Any]:
    logs = list(state.get("command_logs") or [])
    stages = list(state.get("stages") or [])
    plan = state.get("deploy_plan") or {}
    apps = plan.get("apps") or []
    namespace = plan.get("namespace") or "default"

    if not apps:
        stages.append(_stage("validate_helm", "fail", "no apps in deploy_plan"))
        return {
            "command_logs": logs,
            "stages": stages,
            "helm_status": "fail",
            "dry_run_status": "skipped",
            "chart_path": str(CHART_DIR),
        }

    tmp_dir = _run_tmp_dir(state)
    cluster_ready = state.get("terraform_status") == "ok" and kubectl_cluster_reachable()
    helm_ok = True
    dry_ok = True
    dry_ran = False
    rendered_all = ""

    for app in apps:
        values_file = _values_file_for(state, app, tmp_dir)

        r_lint = helm_lint(str(CHART_DIR))
        logs.append(_log_entry(f"helm lint {app['name']}", r_lint))
        if not r_lint.ok:
            helm_ok = False
            continue

        r_tpl = helm_template(
            release=app["release"],
            chart_path=str(CHART_DIR),
            namespace=namespace,
            values_files=[str(values_file)],
        )
        logs.append(_log_entry(f"helm template {app['name']}", r_tpl))
        if not r_tpl.ok:
            helm_ok = False
            continue

        rendered_all += r_tpl.stdout + "\n---\n"

        if cluster_ready:
            r_dry = kubectl_apply_dry_run(
                r_tpl.stdout, namespace=namespace, from_stdin=True
            )
            logs.append(_log_entry(f"kubectl apply --dry-run {app['name']}", r_dry))
            dry_ran = True
            if not r_dry.ok:
                dry_ok = False

    dry_status = "ok" if (dry_ran and dry_ok) else ("skipped" if not dry_ran else "fail")
    validate_ok = helm_ok and dry_status in ("ok", "skipped")
    stages.append(
        _stage(
            "validate_helm",
            "ok" if validate_ok else "fail",
            f"apps={len(apps)} helm={'ok' if helm_ok else 'fail'} dryrun={dry_status}",
        )
    )
    return {
        "command_logs": logs,
        "stages": stages,
        "helm_status": "ok" if helm_ok else "fail",
        "dry_run_status": dry_status,
        "chart_path": str(CHART_DIR),
        "rendered_manifests": rendered_all,
    }


# ---------------------------------------------------------------------------
# Node: deploy_helm
# ---------------------------------------------------------------------------


def deploy_helm(state: AgentState) -> dict[str, Any]:
    logs = list(state.get("command_logs") or [])
    stages = list(state.get("stages") or [])
    plan = state.get("deploy_plan") or {}
    apps = plan.get("apps") or []
    namespace = plan.get("namespace") or "default"

    if state.get("terraform_status") != "ok":
        stages.append(_stage("deploy_helm", "skipped", "cluster not provisioned"))
        return {"command_logs": logs, "stages": stages, "deploy_status": "skipped"}
    if state.get("helm_status") != "ok":
        stages.append(_stage("deploy_helm", "skipped", "helm validation failed"))
        return {"command_logs": logs, "stages": stages, "deploy_status": "skipped"}
    if state.get("dry_run_status") == "fail":
        stages.append(_stage("deploy_helm", "skipped", "kubectl dry-run failed"))
        return {"command_logs": logs, "stages": stages, "deploy_status": "skipped"}
    build_status = state.get("build_status")
    if build_status == "fail":
        stages.append(_stage("deploy_helm", "skipped", "image build failed"))
        return {"command_logs": logs, "stages": stages, "deploy_status": "skipped"}

    tmp_dir = _run_tmp_dir(state)
    any_fail = False
    deployed: list[str] = []
    for app in apps:
        values_file = _values_file_for(state, app, tmp_dir)
        r_install = helm_upgrade_install(
            release=app["release"],
            chart_path=str(CHART_DIR),
            namespace=namespace,
            values_files=[str(values_file)],
            create_namespace=True,
            wait=True,
            timeout="180s",
        )
        logs.append(_log_entry(f"helm upgrade --install {app['name']}", r_install))
        if r_install.ok:
            deployed.append(app["name"])
        else:
            any_fail = True

    status = "fail" if any_fail else "ok"
    detail = f"deployed=[{', '.join(deployed)}] ns={namespace}"
    stages.append(_stage("deploy_helm", status, detail))
    return {"command_logs": logs, "stages": stages, "deploy_status": status}


# ---------------------------------------------------------------------------
# Node: validate_k8s
# ---------------------------------------------------------------------------


def validate_k8s(state: AgentState) -> dict[str, Any]:
    logs = list(state.get("command_logs") or [])
    stages = list(state.get("stages") or [])
    plan = state.get("deploy_plan") or {}
    apps = plan.get("apps") or []
    namespace = plan.get("namespace") or "default"

    if state.get("deploy_status") != "ok":
        stages.append(_stage("validate_k8s", "skipped", "deploy did not succeed"))
        return {"command_logs": logs, "stages": stages, "health_status": "skipped"}

    any_fail = False
    for app in apps:
        name = app["name"]
        selector = f"app.kubernetes.io/name=sample-app,app.kubernetes.io/instance={app['release']}"

        r_pods = kubectl_get_pods(namespace=namespace, selector=selector)
        logs.append(_log_entry(f"kubectl get pods {name}", r_pods))

        r_rollout = kubectl_rollout_status(
            resource="deployment", name=name, namespace=namespace, timeout="120s"
        )
        logs.append(_log_entry(f"kubectl rollout status {name}", r_rollout))

        r_svc = kubectl_get_service(name=name, namespace=namespace)
        logs.append(_log_entry(f"kubectl get service {name}", r_svc))

        r_ep = kubectl_get_endpoints(name=name, namespace=namespace)
        logs.append(_log_entry(f"kubectl get endpoints {name}", r_ep))

        healthy = r_pods.ok and r_rollout.ok and r_svc.ok and r_ep.ok
        if healthy and "<none>" in (r_ep.stdout or ""):
            healthy = False
        if not healthy:
            any_fail = True

    status = "fail" if any_fail else "ok"
    stages.append(_stage("validate_k8s", status, f"apps={len(apps)}"))
    return {"command_logs": logs, "stages": stages, "health_status": status}


# ---------------------------------------------------------------------------
# Node: evaluate
# ---------------------------------------------------------------------------


def evaluate(state: AgentState) -> dict[str, Any]:
    report = build_eval_report(dict(state))
    stages = list(state.get("stages") or [])
    stages.append(_stage("evaluate", "ok", report.summary))
    return {"eval_results": report.model_dump(), "stages": stages}


# ---------------------------------------------------------------------------
# Node: summarize
# ---------------------------------------------------------------------------


def _heuristic_summary(state: AgentState) -> str:
    plan = state.get("deploy_plan") or {}
    apps = plan.get("apps") or []
    eval_res = state.get("eval_results") or {}
    checks = eval_res.get("checks") or []
    passed = [c["name"] for c in checks if c.get("passed")]
    failed = [c["name"] for c in checks if not c.get("passed")]

    lines: list[str] = []
    mode = state.get("deploy_mode", "image")
    if mode == "stack":
        lines.append(
            f"Stack deploy ({len(apps)} app(s)) to ns={plan.get('namespace', '?')}: "
            + ", ".join(f"{a['name']}({a.get('role', '?')})" for a in apps)
        )
    else:
        a = apps[0] if apps else {}
        lines.append(
            f"Image deploy app={a.get('name', '?')} image={a.get('image', '?')} ns={plan.get('namespace', '?')}"
        )
    lines.append(
        f"Stages: terraform={state.get('terraform_status', '-')} build={state.get('build_status', '-')} "
        f"helm={state.get('helm_status', '-')} dry_run={state.get('dry_run_status', '-')} "
        f"deploy={state.get('deploy_status', '-')} health={state.get('health_status', '-')}"
    )
    lines.append(f"Eval: {len(passed)}/{len(checks)} checks passed.")
    if failed:
        lines.append(f"Failed checks: {', '.join(failed)}")
        lines.append("Next: read stderr_tail of failing commands in runs/<id>.json.")
    elif mode == "stack":
        web = next((a for a in apps if a.get("role") == "web"), None)
        if web:
            lines.append(
                f"Try: kubectl -n {plan.get('namespace', 'default')} port-forward svc/{web['name']} 8080:{web['service_port']}"
            )
    else:
        a = apps[0] if apps else {}
        lines.append(
            f"Try: kubectl -n {plan.get('namespace', 'default')} port-forward svc/{a.get('name', 'app')} 8080:80"
        )
    return "\n".join(lines)


def summarize(state: AgentState) -> dict[str, Any]:
    summary = _heuristic_summary(state)
    llm = _llm_client()
    if llm is not None:
        try:
            from langchain_core.messages import HumanMessage, SystemMessage

            record = {
                "user_intent": state.get("user_intent"),
                "deploy_mode": state.get("deploy_mode"),
                "deploy_plan": state.get("deploy_plan"),
                "stages": state.get("stages"),
                "eval_results": state.get("eval_results"),
                "build_results": state.get("build_results"),
                "command_logs_tail": (state.get("command_logs") or [])[-8:],
            }
            resp = llm.invoke(
                [
                    SystemMessage(content=SUMMARY_SYSTEM),
                    HumanMessage(content=SUMMARY_USER.format(record_json=json.dumps(record, default=str))),
                ]
            )
            text = (resp.content if hasattr(resp, "content") else str(resp)).strip()
            if text:
                summary = text
        except Exception:
            pass

    stages = list(state.get("stages") or [])
    stages.append(_stage("summarize", "ok"))
    return {"final_summary": summary, "stages": stages, "finished_at": _now_iso()}


# ---------------------------------------------------------------------------
# v3: plan-mode nodes
# ---------------------------------------------------------------------------


def generate_values_artifacts(state: AgentState) -> dict[str, Any]:
    """Write per-app values files into ``generated/<run_id>/values/``."""
    stages = list(state.get("stages") or [])
    run_id = state.get("run_id") or "run"
    plan = state.get("deploy_plan") or {}
    apps = plan.get("apps") or []
    environment = state.get("environment") or "dev"

    if not apps:
        stages.append(_stage("generate_values_artifacts", "fail", "no apps in deploy_plan"))
        return {"stages": stages}

    art_dir = artifacts_mod.ensure_artifact_dir(run_id)
    values_dir = art_dir / "values"
    values_by_app_path: dict[str, str] = {}
    for app in apps:
        p = write_values_file(values_dir, app, environment=environment)
        values_by_app_path[app["name"]] = str(p)

    stages.append(
        _stage(
            "generate_values_artifacts",
            "ok",
            f"{len(values_by_app_path)} values file(s) -> {artifacts_mod.relpath(values_dir)}",
        )
    )
    return {
        "stages": stages,
        "artifact_dir": str(art_dir),
        "values_files_by_app": values_by_app_path,
    }


def policy_check(state: AgentState) -> dict[str, Any]:
    """Run the deterministic policy checker against the plan + values."""
    stages = list(state.get("stages") or [])
    plan = state.get("deploy_plan") or {}
    environment = state.get("environment") or "dev"
    approval_granted = bool(state.get("approval_granted"))

    values_by_app: dict[str, dict[str, Any]] = {}
    for app in plan.get("apps") or []:
        values_by_app[app["name"]] = build_values(app, environment=environment)

    report = run_policy_checks(
        plan,
        environment=environment,
        values_by_app=values_by_app,
        approval_granted=approval_granted,
    )

    blocked = report_blocks_deploy(report)
    detail = f"status={report['status']} (blocks_deploy={blocked})"
    status = "ok" if report["status"] != "fail" else "fail"
    stages.append(_stage("policy_check", status, detail))

    policy_obj = report.get("policy") or {}
    return {
        "stages": stages,
        "policy_report": report,
        "approval_required": bool(policy_obj.get("require_approval")),
    }


def risk_summary(state: AgentState) -> dict[str, Any]:
    """Score risk and render ``risk_summary.md`` (in memory only)."""
    stages = list(state.get("stages") or [])
    plan = state.get("deploy_plan") or {}
    report = state.get("policy_report") or {"checks": [], "status": "pass"}
    deploy_mode = state.get("deploy_mode") or "image"
    environment = state.get("environment") or "dev"
    run_id = state.get("run_id") or "run"

    level = score_risk(plan, report)
    blocked = report_blocks_deploy(report)
    plan_file_rel = f"generated/{run_id}/deployment_plan.json"
    md = render_risk_summary_md(
        plan=plan,
        environment=environment,
        deploy_mode=deploy_mode,
        policy_report=report,
        risk_level=level,
        run_id=run_id,
        plan_file_rel=plan_file_rel,
        blocked=blocked,
    )
    md = maybe_llm_polish(md)

    stages.append(_stage("risk_summary", "ok", f"level={level}"))
    return {
        "stages": stages,
        "risk_level": level,
        "risk_summary": md,
    }


def write_plan_artifacts(state: AgentState) -> dict[str, Any]:
    """Persist all plan artifacts (commands preview, policy report, risk
    summary, deployment_plan.json) to ``generated/<run_id>/``."""
    stages = list(state.get("stages") or [])
    run_id = state.get("run_id") or "run"
    plan = state.get("deploy_plan") or {}
    deploy_mode = state.get("deploy_mode") or "image"
    environment = state.get("environment") or "dev"

    art_dir = Path(state.get("artifact_dir") or artifacts_mod.ensure_artifact_dir(run_id))

    cmds = build_command_list(plan=plan, deploy_mode=deploy_mode, run_id=run_id)
    cmds_md = render_commands_preview_md(
        commands=cmds, run_id=run_id, deploy_mode=deploy_mode, environment=environment
    )
    cmds_path = artifacts_mod.write_commands_preview(art_dir, cmds_md)

    policy_path = artifacts_mod.write_policy_report(art_dir, state.get("policy_report") or {})
    risk_path = artifacts_mod.write_risk_summary(art_dir, state.get("risk_summary") or "")

    values_files_by_app = {
        name: Path(p) for name, p in (state.get("values_files_by_app") or {}).items()
    }
    plan_path = artifacts_mod.write_deployment_plan(
        run_id=run_id,
        operation_mode=state.get("operation_mode") or "plan",
        environment=environment,
        deploy_mode=deploy_mode,
        plan=plan,
        values_files=values_files_by_app,
        policy_report_path=policy_path,
        risk_summary_path=risk_path,
        commands_preview_path=cmds_path,
        source_manifest=state.get("source_manifest"),
        requires_approval=bool(state.get("approval_required")),
        artifact_dir=art_dir,
    )

    stages.append(
        _stage("write_plan_artifacts", "ok", f"artifacts at {artifacts_mod.relpath(art_dir)}")
    )

    blocked = report_blocks_deploy(state.get("policy_report") or {})
    requires_approval = bool(state.get("approval_required"))
    final_lines = [
        f"Plan generated at {artifacts_mod.relpath(art_dir)} (env={environment}, risk={state.get('risk_level', '?')})",
        f"Policy: {state.get('policy_report', {}).get('status', '?').upper()}"
        + (" — deploy blocked" if blocked else ""),
        f"Next: python main.py deploy --plan {artifacts_mod.relpath(plan_path)}"
        + (" --approve" if requires_approval else ""),
    ]

    return {
        "stages": stages,
        "commands_preview": cmds,
        "plan_file": str(plan_path),
        "final_summary": "\n".join(final_lines),
        "finished_at": _now_iso(),
    }


# ---------------------------------------------------------------------------
# v3: deploy_from_plan helpers
# ---------------------------------------------------------------------------


def load_plan_artifact(state: AgentState) -> dict[str, Any]:
    """Hydrate state from a previously written ``deployment_plan.json``."""
    stages = list(state.get("stages") or [])
    plan_file = state.get("plan_file")
    if not plan_file:
        stages.append(_stage("load_plan", "fail", "no plan_file in state"))
        return {"stages": stages}

    try:
        data = artifacts_mod.load_deployment_plan(plan_file)
    except Exception as e:
        stages.append(_stage("load_plan", "fail", f"{e}"))
        return {"stages": stages}

    deploy_plan = {
        "namespace": data["namespace"],
        "image_tag": (data.get("apps") or [{}])[0].get("image", "").split(":")[-1] or "dev",
        "apps": data["apps"],
    }
    values_map: dict[str, str] = {}
    for name, rel in (data.get("values_files") or {}).items():
        resolved = artifacts_mod.resolve_artifact_path(data, rel)
        if resolved:
            values_map[name] = str(resolved)

    artifact_dir = artifacts_mod.artifact_dir_for(data["run_id"])
    stages.append(
        _stage(
            "load_plan",
            "ok",
            f"loaded {len(data.get('apps') or [])} app(s) from {artifacts_mod.relpath(plan_file)}",
        )
    )
    parsed = {
        "deploy_mode": data["deploy_mode"],
        "action": "deploy",
        "namespace": data["namespace"],
        "manifest_path": data.get("source_manifest"),
    }
    return {
        "stages": stages,
        "deploy_plan": deploy_plan,
        "deploy_mode": data["deploy_mode"],
        "parsed_intent": parsed,
        "environment": data.get("environment", state.get("environment") or "dev"),
        "values_files_by_app": values_map,
        "artifact_dir": str(artifact_dir),
        "approval_required": bool(data.get("requires_approval")),
        "source_manifest": data.get("source_manifest"),
    }


def enforce_approval(state: AgentState) -> dict[str, Any]:
    """Re-run policy against the loaded plan and gate the deploy.

    The node *always* runs (so we record the gate in stages), but it writes a
    sentinel into ``state['approval_blocked']`` that downstream nodes check.
    """
    stages = list(state.get("stages") or [])
    plan = state.get("deploy_plan") or {}
    environment = state.get("environment") or "dev"
    approval_granted = bool(state.get("approval_granted"))

    values_by_app = {
        a["name"]: build_values(a, environment=environment) for a in plan.get("apps") or []
    }
    report = run_policy_checks(
        plan,
        environment=environment,
        values_by_app=values_by_app,
        approval_granted=approval_granted,
    )
    blocked = report_blocks_deploy(report)

    if blocked:
        detail = f"policy={report['status']} -> blocked"
        stages.append(_stage("enforce_approval", "fail", detail))
        return {
            "stages": stages,
            "policy_report": report,
            "approval_blocked": True,
            "terraform_status": "skipped",
            "build_status": "skipped",
            "helm_status": "skipped",
            "dry_run_status": "skipped",
            "deploy_status": "skipped",
            "health_status": "skipped",
        }

    stages.append(
        _stage("enforce_approval", "ok", f"policy={report['status']} approval={'yes' if approval_granted else 'n/a'}")
    )
    return {"stages": stages, "policy_report": report, "approval_blocked": False}


def write_deploy_report(state: AgentState) -> dict[str, Any]:
    """Mirror the final eval/summary into the plan's ``generated/<run_id>/``
    folder so plan + deploy artifacts live side-by-side."""
    stages = list(state.get("stages") or [])
    art_dir = state.get("artifact_dir")
    if not art_dir:
        run_id = state.get("run_id") or "run"
        art_dir = str(artifacts_mod.artifact_dir_for(run_id))
    art_path = Path(art_dir)
    if not art_path.exists():
        stages.append(_stage("write_deploy_report", "skipped", "no artifact_dir on disk"))
        return {"stages": stages}

    report = {
        "run_id": state.get("run_id"),
        "operation_mode": state.get("operation_mode"),
        "environment": state.get("environment"),
        "deploy_mode": state.get("deploy_mode"),
        "stages": state.get("stages") or [],
        "terraform_status": state.get("terraform_status"),
        "build_status": state.get("build_status"),
        "helm_status": state.get("helm_status"),
        "dry_run_status": state.get("dry_run_status"),
        "deploy_status": state.get("deploy_status"),
        "health_status": state.get("health_status"),
        "eval_results": state.get("eval_results"),
        "final_summary": state.get("final_summary"),
        "finished_at": state.get("finished_at") or _now_iso(),
    }
    path = artifacts_mod.write_eval_report(art_path, report)
    stages.append(_stage("write_deploy_report", "ok", artifacts_mod.relpath(path)))
    return {"stages": stages}
