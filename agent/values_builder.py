"""Env-aware Helm values builder.

Centralizes the shape of values.yaml so that both plan mode (writing
``generated/<run_id>/values/*.yaml``) and the existing deploy pipeline
(writing ``runs/.tmp/<run_id>/values-*.yaml``) produce identical files.

Staging and prod inject sensible defaults for ``resources`` and ``probes``
so the deterministic policy checks pass without forcing the user to fill
those in manually. Dev keeps the existing minimal shape.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

try:
    import yaml  # type: ignore
except Exception:
    yaml = None

from tools.docker_tools import split_image_ref

_DEFAULT_PROBE_PATH_BY_ROLE = {
    "web": "/",
    "api": "/health",
    "generic": "/",
}

_DEFAULT_RESOURCES = {
    "requests": {"cpu": "50m", "memory": "64Mi"},
    "limits": {"cpu": "250m", "memory": "256Mi"},
}


def build_values(app: dict[str, Any], *, environment: str = "dev") -> dict[str, Any]:
    """Return the values dict that the sample-app chart consumes."""
    repo, tag = split_image_ref(app["image"])
    values: dict[str, Any] = {
        "replicaCount": int(app.get("replicas", 1) or 1),
        "image": {"repository": repo, "tag": tag, "pullPolicy": "IfNotPresent"},
        "fullnameOverride": app["name"],
        "service": {
            "type": "ClusterIP",
            "port": int(app["service_port"]),
            "targetPort": int(app["container_port"]),
        },
        "containerPort": int(app["container_port"]),
        "env": app.get("env") or [],
    }

    # Staging / prod: opt apps into explicit resources + readiness probes so the
    # policy gate has something to validate. Dev keeps it minimal on purpose.
    if environment in ("staging", "prod"):
        values["resources"] = dict(_DEFAULT_RESOURCES)
        role = app.get("role", "generic")
        values["probes"] = {
            "enabled": True,
            "path": _DEFAULT_PROBE_PATH_BY_ROLE.get(role, "/"),
            "initialDelaySeconds": 5,
            "periodSeconds": 10,
        }

    return values


def write_values_file(target_dir: Path, app: dict[str, Any], *, environment: str = "dev", filename: str | None = None) -> Path:
    """Render ``build_values(app)`` to ``target_dir / filename`` and return the path."""
    target_dir.mkdir(parents=True, exist_ok=True)
    values = build_values(app, environment=environment)
    name = filename or f"{app['name']}.values.yaml"
    path = target_dir / name
    if yaml is not None:
        path.write_text(yaml.safe_dump(values, sort_keys=False), encoding="utf-8")
    else:
        path.write_text(json.dumps(values), encoding="utf-8")
    return path
