"""Helm CLI wrappers."""

from __future__ import annotations

from .shell import CommandResult, run_command


def helm_lint(chart_path: str) -> CommandResult:
    return run_command(["helm", "lint", chart_path])


def helm_template(
    release: str,
    chart_path: str,
    namespace: str = "default",
    values: dict[str, str] | None = None,
    values_files: list[str] | None = None,
) -> CommandResult:
    """Render the chart to plain YAML without touching the cluster."""
    cmd = ["helm", "template", release, chart_path, "--namespace", namespace]
    for f in values_files or []:
        cmd += ["-f", f]
    for k, v in (values or {}).items():
        cmd += ["--set", f"{k}={v}"]
    return run_command(cmd)


def helm_upgrade_install(
    release: str,
    chart_path: str,
    namespace: str = "default",
    values: dict[str, str] | None = None,
    values_files: list[str] | None = None,
    create_namespace: bool = True,
    wait: bool = True,
    timeout: str = "180s",
) -> CommandResult:
    """Idempotent deploy: ``helm upgrade --install``."""
    cmd = [
        "helm",
        "upgrade",
        "--install",
        release,
        chart_path,
        "--namespace",
        namespace,
        f"--timeout={timeout}",
    ]
    if wait:
        cmd.append("--wait")
    if create_namespace:
        cmd.append("--create-namespace")
    for f in values_files or []:
        cmd += ["-f", f]
    for k, v in (values or {}).items():
        cmd += ["--set", f"{k}={v}"]
    return run_command(cmd, timeout=600)


def helm_uninstall(release: str, namespace: str = "default") -> CommandResult:
    return run_command(["helm", "uninstall", release, "--namespace", namespace])
