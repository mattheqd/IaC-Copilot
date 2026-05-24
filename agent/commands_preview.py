"""Generate ``commands_preview.md`` — the human-readable list of shell
commands that ``deploy_from_plan`` would actually run, in order.

Pure string generation. No side effects. Mirrors the real pipeline:

    terraform fmt -check
    terraform init
    terraform validate
    terraform plan
    terraform apply
    docker build ...                (stack, per buildable app)
    kind load docker-image ...      (stack, per buildable app)
    helm lint ...                   (per app)
    helm template ...               (per app)
    kubectl apply --dry-run=client  (per app)
    helm upgrade --install ...      (per app)
    kubectl rollout status ...      (per app)
    kubectl get endpoints ...       (per app)
"""

from __future__ import annotations

import os
from typing import Any

CHART_DIR_REL = "charts/sample-app"


def _terraform_commands(terraform_dir_rel: str = "infra/kind") -> list[str]:
    return [
        f"terraform -chdir={terraform_dir_rel} fmt -check",
        f"terraform -chdir={terraform_dir_rel} init",
        f"terraform -chdir={terraform_dir_rel} validate",
        f"terraform -chdir={terraform_dir_rel} plan",
        f"terraform -chdir={terraform_dir_rel} apply -auto-approve",
    ]


def _build_commands(plan: dict[str, Any], cluster_name: str) -> list[str]:
    cmds: list[str] = []
    for app in plan.get("apps") or []:
        if not app.get("build") or not app.get("path"):
            continue
        df = app.get("dockerfile") or f"{app.get('path', '.')}/Dockerfile"
        cmds.append(
            f"docker build -t {app['image']} -f {df} {app.get('path', '.')}"
        )
        cmds.append(f"kind load docker-image {app['image']} --name {cluster_name}")
    return cmds


def _helm_commands(plan: dict[str, Any], values_files: dict[str, str], namespace: str) -> list[str]:
    cmds: list[str] = []
    for app in plan.get("apps") or []:
        v = values_files.get(app["name"], f"{app['name']}.values.yaml")
        cmds.append(f"helm lint {CHART_DIR_REL}")
        cmds.append(
            f"helm template {app['release']} {CHART_DIR_REL} --namespace {namespace} -f {v}"
        )
        cmds.append(
            f"helm template {app['release']} {CHART_DIR_REL} --namespace {namespace} -f {v} "
            f"| kubectl apply --dry-run=client -f -"
        )
    return cmds


def _deploy_commands(plan: dict[str, Any], values_files: dict[str, str], namespace: str) -> list[str]:
    cmds: list[str] = []
    for app in plan.get("apps") or []:
        v = values_files.get(app["name"], f"{app['name']}.values.yaml")
        cmds.append(
            f"helm upgrade --install {app['release']} {CHART_DIR_REL} "
            f"--namespace {namespace} --create-namespace --wait --timeout=180s -f {v}"
        )
    return cmds


def _health_commands(plan: dict[str, Any], namespace: str) -> list[str]:
    cmds: list[str] = []
    for app in plan.get("apps") or []:
        cmds.append(
            f"kubectl rollout status deployment/{app['name']} --namespace {namespace} --timeout=120s"
        )
        cmds.append(f"kubectl get endpoints {app['name']} --namespace {namespace}")
    return cmds


def build_command_list(
    *,
    plan: dict[str, Any],
    deploy_mode: str,
    run_id: str | None = None,
    cluster_name: str | None = None,
) -> list[str]:
    """Return the ordered list of commands that would execute on deploy."""
    cluster_name = cluster_name or os.getenv("KIND_CLUSTER_NAME", "iac-copilot")
    namespace = plan.get("namespace") or "default"

    run_id_segment = run_id or "<run_id>"
    values_files = {
        a["name"]: f"generated/{run_id_segment}/values/{a['name']}.values.yaml"
        for a in plan.get("apps") or []
    }

    cmds: list[str] = []
    cmds += _terraform_commands()
    if deploy_mode == "stack":
        cmds += _build_commands(plan, cluster_name)
    cmds += _helm_commands(plan, values_files, namespace)
    cmds += _deploy_commands(plan, values_files, namespace)
    cmds += _health_commands(plan, namespace)
    return cmds


def render_commands_preview_md(*, commands: list[str], run_id: str, deploy_mode: str, environment: str) -> str:
    body = "\n".join(commands)
    return f"""# Commands Preview

Run: `{run_id}`
Environment: `{environment}`
Deploy mode: `{deploy_mode}`

The following commands would run, in order, during `deploy --plan`:

```bash
{body}
```
"""
