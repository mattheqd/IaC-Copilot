"""kubectl wrappers used by the validation and health-check nodes."""

from __future__ import annotations

from .shell import CommandResult, run_command


def kubectl_apply_dry_run(manifest_path_or_stdin: str, namespace: str = "default", from_stdin: bool = False) -> CommandResult:
    """Validate manifests against the cluster API without applying.

    If ``from_stdin`` is True, ``manifest_path_or_stdin`` is treated as raw YAML
    and piped via stdin.
    """
    if from_stdin:
        cmd = f'kubectl apply --dry-run=client -n {namespace} -f -'
        import subprocess
        import time
        started = time.time()
        proc = subprocess.run(
            cmd,
            input=manifest_path_or_stdin,
            shell=True,
            capture_output=True,
            text=True,
            timeout=120,
        )
        duration = time.time() - started
        return CommandResult(
            command=cmd + " (stdin)",
            cwd=".",
            return_code=proc.returncode,
            stdout=proc.stdout or "",
            stderr=proc.stderr or "",
            duration_seconds=duration,
            started_at=started,
        )
    return run_command(
        [
            "kubectl",
            "apply",
            "--dry-run=client",
            "-n",
            namespace,
            "-f",
            manifest_path_or_stdin,
        ]
    )


def kubectl_get_pods(namespace: str = "default", selector: str | None = None) -> CommandResult:
    cmd = ["kubectl", "get", "pods", "-n", namespace, "-o", "wide"]
    if selector:
        cmd += ["-l", selector]
    return run_command(cmd)


def kubectl_rollout_status(
    resource: str,
    name: str,
    namespace: str = "default",
    timeout: str = "120s",
) -> CommandResult:
    return run_command(
        [
            "kubectl",
            "rollout",
            "status",
            f"{resource}/{name}",
            "-n",
            namespace,
            f"--timeout={timeout}",
        ],
        timeout=240,
    )


def kubectl_get_service(name: str, namespace: str = "default") -> CommandResult:
    return run_command(["kubectl", "get", "service", name, "-n", namespace, "-o", "wide"])


def kubectl_get_endpoints(name: str, namespace: str = "default") -> CommandResult:
    return run_command(["kubectl", "get", "endpoints", name, "-n", namespace])


def kubectl_cluster_info() -> CommandResult:
    return run_command(["kubectl", "cluster-info"])


def kubectl_cluster_reachable() -> bool:
    """Return True if kubectl can talk to a cluster (context set and API up)."""
    result = run_command(["kubectl", "cluster-info"], timeout=20)
    return result.ok


def kubectl_set_context(context_name: str) -> CommandResult:
    return run_command(["kubectl", "config", "use-context", context_name])
