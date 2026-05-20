"""Discover app metadata (role, port, env) from local project directories.

Used by the ``discover_and_plan`` LangGraph node. Inputs are either a path to
a manifest (``deploy.yaml``) or a list of paths/names parsed out of the user
intent. Output is a normalized ``deploy_plan`` dict:

    {
      "namespace": "iac-copilot-apps",
      "image_tag": "<run-id>",
      "apps": [AppSpec.to_dict(), ...],
    }

Everything in this module is deterministic — no LLM calls.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

try:
    import yaml  # type: ignore
except Exception:
    yaml = None  # we degrade gracefully if PyYAML isn't installed

_NAME_RE = re.compile(r"[^a-z0-9-]+")


def _slugify(s: str) -> str:
    s = _NAME_RE.sub("-", (s or "").lower()).strip("-")
    return s or "app"


# ---------------------------------------------------------------------------
# AppSpec
# ---------------------------------------------------------------------------


@dataclass
class AppSpec:
    """Single deployable unit: image + Helm values for one app."""

    name: str
    role: str = "generic"  # api | web | generic
    path: str = ""
    image: str = ""
    container_port: int = 80
    service_port: int = 80
    env: list[dict[str, str]] = field(default_factory=list)
    build: bool = True
    build_args: dict[str, str] = field(default_factory=dict)
    dockerfile: str | None = None
    release: str = ""

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["release"] = d["release"] or d["name"]
        return d


# ---------------------------------------------------------------------------
# File parsers
# ---------------------------------------------------------------------------


def _read_env_file(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.exists():
        return out
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return out
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def _parse_port(value: str | None, default: int) -> int:
    if not value:
        return default
    m = re.search(r"\d+", str(value))
    if not m:
        return default
    try:
        p = int(m.group())
    except ValueError:
        return default
    return p if 1 <= p <= 65535 else default


def _read_package_json(path: Path) -> dict[str, Any]:
    pkg_path = path / "package.json"
    if not pkg_path.exists():
        return {}
    try:
        return json.loads(pkg_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _dockerfile_expose(path: Path) -> int | None:
    df = path / "Dockerfile"
    if not df.exists():
        return None
    try:
        text = df.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    m = re.search(r"^\s*EXPOSE\s+(\d+)", text, re.MULTILINE | re.IGNORECASE)
    return int(m.group(1)) if m else None


def _detect_role(path: Path, pkg: dict[str, Any]) -> str:
    deps = {**pkg.get("dependencies", {}), **pkg.get("devDependencies", {})}
    if any(k in deps for k in ("react", "react-dom", "@vitejs/plugin-react", "next")):
        return "web"
    if any(k in deps for k in ("express", "fastify", "@nestjs/core", "koa", "hapi")):
        return "api"
    name = path.name.lower()
    if any(x in name for x in ("front", "web", "ui", "client")):
        return "web"
    if any(x in name for x in ("back", "api", "server")):
        return "api"
    return "generic"


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------


def discover_app(
    path: str | Path,
    *,
    name: str | None = None,
    role: str | None = None,
    overrides: dict[str, Any] | None = None,
) -> AppSpec:
    """Inspect ``path`` and return an ``AppSpec`` with inferred fields.

    ``overrides`` (e.g. from a manifest) win over discovery.
    """
    root = Path(path).resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"app path not found: {root}")

    overrides = overrides or {}
    pkg = _read_package_json(root)
    detected_role = role or overrides.get("role") or _detect_role(root, pkg)

    env_file_vars = _read_env_file(root / ".env.example") or _read_env_file(root / ".env")

    default_port = 3000 if detected_role == "api" else 80
    port = _parse_port(env_file_vars.get("PORT") or env_file_vars.get("SERVER_PORT"), default_port)
    expose = _dockerfile_expose(root)
    if expose:
        port = expose
    if detected_role == "web":
        # Production web image is nginx on 80 regardless of dev port.
        port = expose or 80
    if "container_port" in overrides:
        port = int(overrides["container_port"])

    env_list: list[dict[str, str]] = []
    for k, v in env_file_vars.items():
        # Skip frontend build-time variables; they come from build_args later.
        if k.startswith("VITE_") or k.startswith("REACT_APP_"):
            continue
        env_list.append({"name": k, "value": v})
    if detected_role == "api" and not any(e["name"] == "PORT" for e in env_list):
        env_list.append({"name": "PORT", "value": str(port)})

    # Manifest-supplied env entries take precedence and append/override.
    for entry in overrides.get("env", []) or []:
        if not isinstance(entry, dict) or "name" not in entry:
            continue
        env_list = [e for e in env_list if e["name"] != entry["name"]]
        env_list.append({"name": str(entry["name"]), "value": str(entry.get("value", ""))})

    spec = AppSpec(
        name=_slugify(name or overrides.get("name") or root.name),
        role=detected_role,
        path=str(root),
        container_port=int(port),
        service_port=int(overrides.get("service_port", port)),
        env=env_list,
        build=bool(overrides.get("build", True)),
        build_args=dict(overrides.get("build_args") or {}),
        dockerfile=overrides.get("dockerfile"),
    )
    spec.release = _slugify(overrides.get("release") or spec.name)
    return spec


# ---------------------------------------------------------------------------
# Manifest loading + plan finalization
# ---------------------------------------------------------------------------


def load_manifest(manifest_path: str | Path) -> dict[str, Any]:
    """Load a YAML stack manifest. Returns ``{namespace, apps:[{...}]}``."""
    if yaml is None:
        raise RuntimeError("PyYAML is required to load manifests. Run: pip install PyYAML")
    p = Path(manifest_path).resolve()
    if not p.exists():
        raise FileNotFoundError(f"manifest not found: {p}")
    data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise ValueError(f"manifest must be a mapping at top level: {p}")
    apps = data.get("apps") or []
    if not isinstance(apps, list) or not apps:
        raise ValueError(f"manifest has no apps[]: {p}")

    # Resolve relative paths against the manifest's own directory.
    base = p.parent
    for app in apps:
        if isinstance(app, dict) and app.get("path"):
            ap = Path(app["path"])
            if not ap.is_absolute():
                app["path"] = str((base / ap).resolve())
    return data


def discover_from_manifest(manifest_path: str | Path) -> tuple[str, list[AppSpec]]:
    """Return ``(namespace, [AppSpec])`` from a manifest file."""
    data = load_manifest(manifest_path)
    namespace = str(data.get("namespace") or "default")
    specs: list[AppSpec] = []
    for entry in data["apps"]:
        if not isinstance(entry, dict):
            continue
        path = entry.get("path")
        if not path:
            raise ValueError(f"manifest app missing path: {entry}")
        specs.append(
            discover_app(
                path,
                name=entry.get("name"),
                role=entry.get("role"),
                overrides=entry,
            )
        )
    return namespace, specs


def finalize_plan(
    apps: list[AppSpec],
    *,
    namespace: str,
    image_tag: str,
    image_prefix: str = "iac-copilot",
) -> dict[str, Any]:
    """Assign image names, wire frontend→backend URLs, sort deploy order."""
    api_apps = [a for a in apps if a.role == "api"]
    primary_api = api_apps[0] if api_apps else None

    for app in apps:
        if not app.image:
            app.image = f"{image_prefix}/{app.name}:{image_tag}"
        if not app.release:
            app.release = app.name

        if app.role == "web" and primary_api is not None:
            api_url = f"http://{primary_api.name}:{primary_api.service_port}"
            app.build_args.setdefault("VITE_API_URL", "/api")
            app.build_args.setdefault("REACT_APP_API_URL", "/api")
            # Runtime env for nginx-based images that proxy /api -> backend.
            existing = {e["name"] for e in app.env}
            if "BACKEND_HOST" not in existing:
                app.env.append({"name": "BACKEND_HOST", "value": primary_api.name})
            if "BACKEND_PORT" not in existing:
                app.env.append({"name": "BACKEND_PORT", "value": str(primary_api.service_port)})
            # Convenience env, for any code that wants the in-cluster URL.
            if "API_URL" not in existing:
                app.env.append({"name": "API_URL", "value": api_url})

    # Deploy APIs first so the UI starts only after the backend is up.
    apps_sorted = sorted(apps, key=lambda a: (0 if a.role == "api" else 1, a.name))

    return {
        "namespace": namespace,
        "image_tag": image_tag,
        "apps": [a.to_dict() for a in apps_sorted],
    }
