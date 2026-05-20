"""CLI entrypoint for the IaC Copilot PoC.

Usage examples:

    # Image mode (one public image)
    python main.py "deploy nginx app"

    # Stack mode via manifest (build local apps and deploy them)
    python main.py --manifest examples/deploy.yaml --yes

    # Stack mode via natural language (paths inline)
    python main.py "deploy stack backend=./examples/backend frontend=./examples/frontend" --yes

    # Tools / cluster management
    python main.py --ingest                  # build RAG index
    python main.py --destroy                 # terraform destroy kind cluster
"""

from __future__ import annotations

import argparse
import json
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from agent.discovery import discover_from_manifest, finalize_plan
from agent.graph import build_graph
from rag.ingest import build_faiss_index
from tools.shell import require_binaries

PROJECT_ROOT = Path(__file__).resolve().parent
RUNS_DIR = PROJECT_ROOT / "runs"


# ---------------------------------------------------------------------------
# Console rendering
# ---------------------------------------------------------------------------


def _print_header(console: Console, intent: str, run_id: str) -> None:
    console.print(
        Panel.fit(
            f"[bold]IaC Copilot[/bold]\nIntent: [cyan]{intent}[/cyan]\nRun: [dim]{run_id}[/dim]",
            border_style="cyan",
        )
    )


def _print_plan(console: Console, state: dict) -> None:
    plan = state.get("deploy_plan") or {}
    apps = plan.get("apps") or []
    if not apps:
        return
    table = Table(title=f"Deploy plan ({state.get('deploy_mode', 'image')}, ns={plan.get('namespace', '?')})", show_header=True, header_style="bold")
    table.add_column("App")
    table.add_column("Role")
    table.add_column("Image")
    table.add_column("Port")
    table.add_column("Build")
    table.add_column("Env keys", overflow="fold")
    for a in apps:
        env_keys = ", ".join(e.get("name", "?") for e in (a.get("env") or [])) or "-"
        table.add_row(
            a.get("name", "?"),
            a.get("role", "?"),
            a.get("image", "?"),
            f"{a.get('container_port', '?')}/{a.get('service_port', '?')}",
            "yes" if a.get("build") else "no",
            env_keys,
        )
    console.print(table)


def _print_stages(console: Console, state: dict) -> None:
    table = Table(title="Stages", show_header=True, header_style="bold")
    table.add_column("Stage")
    table.add_column("Status")
    table.add_column("Detail", overflow="fold")
    for s in state.get("stages") or []:
        color = {"ok": "green", "fail": "red", "skipped": "yellow", "pending": "dim"}.get(s.get("status", ""), "white")
        table.add_row(s.get("name", "?"), f"[{color}]{s.get('status', '?')}[/{color}]", s.get("detail", ""))
    console.print(table)


def _print_eval(console: Console, state: dict) -> None:
    eval_res = state.get("eval_results") or {}
    checks = eval_res.get("checks") or []
    if not checks:
        return
    table = Table(title="Eval", show_header=True, header_style="bold")
    table.add_column("Check")
    table.add_column("Result")
    table.add_column("Detail", overflow="fold", max_width=80)
    for c in checks:
        color = "green" if c.get("passed") else "red"
        table.add_row(
            c.get("name", "?"),
            f"[{color}]{'PASS' if c.get('passed') else 'FAIL'}[/{color}]",
            (c.get("detail") or "").strip()[:200],
        )
    console.print(table)


def _save_run(state: dict, run_id: str) -> Path:
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    path = RUNS_DIR / f"{run_id}.json"

    def _default(o):
        try:
            return o.model_dump()
        except Exception:
            return str(o)

    path.write_text(json.dumps(state, indent=2, default=_default), encoding="utf-8")
    return path


def _check_dependencies(console: Console, *, want_terraform: bool, want_docker: bool) -> bool:
    required = ["helm", "kubectl"]
    if want_terraform:
        required += ["terraform", "kind"]
    if want_docker:
        required += ["docker", "kind"]  # kind needed for image load
    required = list(dict.fromkeys(required))
    missing = require_binaries(required)
    if missing:
        console.print(
            Panel.fit(
                "[red]Missing required CLI binaries:[/red] " + ", ".join(missing) +
                "\nSee README.md -> 'Required system dependencies'.",
                border_style="red",
            )
        )
        return False
    return True


def _confirm_plan(console: Console, state: dict, *, auto_approve: bool) -> bool:
    _print_plan(console, state)
    if auto_approve:
        console.print("[dim]Auto-approved (--yes).[/dim]")
        return True
    try:
        answer = input("Proceed with this plan? [Y/n] ").strip().lower()
    except EOFError:
        answer = ""
    return answer in ("", "y", "yes")


# ---------------------------------------------------------------------------
# Pipeline runner
# ---------------------------------------------------------------------------


def run_pipeline(
    intent: str,
    *,
    skip_terraform: bool = False,
    manifest: str | None = None,
    auto_approve: bool = False,
    no_build: bool = False,
) -> int:
    console = Console()

    initial_state: dict = {
        "user_intent": intent or (f"deploy stack from {manifest}" if manifest else ""),
        "started_at": datetime.now(timezone.utc).isoformat(),
        "stages": [],
        "command_logs": [],
        "auto_approve": auto_approve,
    }
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:6]
    initial_state["run_id"] = run_id

    is_stack_intent = bool(manifest) or any(
        k in (intent or "").lower() for k in ("stack", "backend", "frontend", "deploy.yaml")
    )

    if not _check_dependencies(
        console,
        want_terraform=not skip_terraform,
        want_docker=is_stack_intent and not no_build,
    ):
        return 2

    _print_header(console, initial_state["user_intent"], run_id)

    # If --manifest was passed, do discovery up-front so the plan can be
    # confirmed before we touch Terraform.
    if manifest:
        try:
            namespace, specs = discover_from_manifest(manifest)
            for s in specs:
                if no_build:
                    s.build = False
            plan = finalize_plan(specs, namespace=namespace, image_tag=run_id)
            initial_state["deploy_plan"] = plan
            initial_state["deploy_mode"] = "stack"
            initial_state["parsed_intent"] = {
                "deploy_mode": "stack",
                "action": "deploy",
                "namespace": namespace,
                "manifest_path": str(Path(manifest).resolve()),
            }
        except Exception as e:
            console.print(Panel.fit(f"[red]Failed to load manifest:[/red] {e}", border_style="red"))
            return 2

        if not _confirm_plan(console, initial_state, auto_approve=auto_approve):
            console.print("[yellow]Aborted by user.[/yellow]")
            return 1

    graph = build_graph()
    try:
        final_state = graph.invoke(initial_state)
    except Exception as e:
        console.print(f"[red]Pipeline crashed:[/red] {e}")
        final_state = {**initial_state, "final_summary": f"crashed: {e}"}

    _print_plan(console, final_state)
    _print_stages(console, final_state)
    _print_eval(console, final_state)

    summary = final_state.get("final_summary") or "(no summary)"
    console.print(Panel(summary, title="Summary", border_style="magenta"))

    out_path = _save_run(final_state, run_id)
    console.print(f"\n[dim]Run artifact saved to[/dim] [bold]{out_path}[/bold]")

    eval_res = final_state.get("eval_results") or {}
    checks = eval_res.get("checks") or []
    failed = [c for c in checks if not c.get("passed")]
    return 0 if checks and not failed else 1


# ---------------------------------------------------------------------------
# argparse
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    load_dotenv()

    parser = argparse.ArgumentParser(
        prog="iac-copilot",
        description="Agentic IaC copilot PoC (LangGraph + Terraform + Helm + Docker).",
    )
    parser.add_argument(
        "intent",
        nargs="?",
        help="Natural-language deployment request, e.g. 'deploy nginx app' or "
             "'deploy stack backend=./api frontend=./web'.",
    )
    parser.add_argument("--manifest", help="Path to a deploy.yaml describing a stack of apps.")
    parser.add_argument("--yes", "-y", action="store_true", help="Auto-approve the deploy plan (no prompt).")
    parser.add_argument("--no-build", action="store_true", help="Skip docker build / kind load (use existing images).")
    parser.add_argument("--ingest", action="store_true", help="Build / rebuild the FAISS index from rag/docs and exit.")
    parser.add_argument("--destroy", action="store_true", help="Run `terraform destroy` on infra/kind and exit.")
    parser.add_argument("--no-cluster", action="store_true", help="Skip the terraform binary check (cluster assumed to exist).")
    args = parser.parse_args(argv)

    if args.ingest:
        ok = build_faiss_index(force=True)
        print("FAISS index built." if ok else "FAISS index NOT built. Set OPENAI_API_KEY and install faiss-cpu / langchain-openai.")
        return 0 if ok else 1

    if args.destroy:
        from tools.terraform import tf_destroy

        cwd = str(PROJECT_ROOT / "infra" / "kind")
        result = tf_destroy(cwd)
        print(result.short(max_chars=1000))
        return 0 if result.ok else 1

    if not args.intent and not args.manifest:
        parser.print_help()
        return 2

    return run_pipeline(
        args.intent or "",
        skip_terraform=args.no_cluster,
        manifest=args.manifest,
        auto_approve=args.yes,
        no_build=args.no_build,
    )


if __name__ == "__main__":
    sys.exit(main())
