"""Docker build + kind image load wrappers.

Used by the ``build_images`` LangGraph node. Each function returns the same
:class:`tools.shell.CommandResult` as the other tool wrappers so build steps
land in ``state['command_logs']`` alongside terraform/helm/kubectl calls.
"""

from __future__ import annotations

import shutil
from pathlib import Path

from .shell import CommandResult, run_command

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DOCKERFILE_TEMPLATES = PROJECT_ROOT / "build" / "dockerfiles"


def docker_build(
    context: str,
    tag: str,
    dockerfile: str | None = None,
    build_args: dict[str, str] | None = None,
) -> CommandResult:
    """Run ``docker build -t <tag> <context>``."""
    cmd = ["docker", "build", "-t", tag]
    if dockerfile:
        cmd += ["-f", dockerfile]
    for k, v in (build_args or {}).items():
        cmd += ["--build-arg", f"{k}={v}"]
    cmd.append(context)
    return run_command(cmd, timeout=1800)


def kind_load_image(tag: str, cluster_name: str) -> CommandResult:
    """Load a locally-built docker image into the kind cluster's node(s)."""
    return run_command(
        ["kind", "load", "docker-image", tag, "--name", cluster_name],
        timeout=600,
    )


def ensure_dockerfile(app_path: Path, role: str) -> Path | None:
    """Return the Dockerfile to use for ``app_path``.

    Order:
    1. ``<app_path>/Dockerfile`` if present.
    2. Generated copy of a template under ``build/dockerfiles/``
       (``node-backend.Dockerfile`` for api, ``react-frontend.Dockerfile`` for web)
       written to ``<app_path>/.iac-copilot.Dockerfile``.
    Returns ``None`` if no template exists for the role.
    """
    existing = app_path / "Dockerfile"
    if existing.exists():
        return existing

    template_name = {
        "api": "node-backend.Dockerfile",
        "web": "react-frontend.Dockerfile",
    }.get(role)
    if not template_name:
        return None

    template = DOCKERFILE_TEMPLATES / template_name
    if not template.exists():
        return None

    generated = app_path / ".iac-copilot.Dockerfile"
    shutil.copy(template, generated)
    return generated


def split_image_ref(image: str) -> tuple[str, str]:
    """Split ``repo:tag`` into ``(repo, tag)``. Default tag = ``latest``."""
    if ":" in image and not image.endswith(":"):
        repo, tag = image.rsplit(":", 1)
        return repo, tag
    return image, "latest"
