"""CLI entrypoint for the IaC Copilot.

v3 introduces a ``plan → validate → risk summary → approval → deploy →
report`` workflow without breaking the original direct-deploy commands.

Legacy (still supported):

    python main.py "deploy nginx app"
    python main.py --manifest examples/deploy.yaml --yes
    python main.py --destroy
    python main.py --ingest

New v3 workflow:

    python main.py plan --manifest examples/deploy.yaml --env staging
    python main.py plan "deploy nginx app" --env dev

    python main.py deploy --plan generated/<run_id>/deployment_plan.json --approve
    python main.py deploy --manifest examples/deploy.yaml --env dev --approve

If no subcommand is given, the legacy positional/flag form is used.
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

from agent import artifacts as artifacts_mod
from agent.discovery import discover_from_manifest, finalize_plan
from agent.graph import (
    build_deploy_from_plan_graph,
    build_graph,
    build_plan_graph,
)
from agent.policy import load_policy, normalize_env, report_blocks_deploy, summarize_report
from rag.ingest import build_faiss_index
from tools.shell import require_binaries

PROJECT_ROOT = Path(__file__).resolve().parent
RUNS_DIR = PROJECT_ROOT / "runs"

VALID_ENVS = ("dev", "staging", "prod")


# ---------------------------------------------------------------------------
# Console rendering
# ---------------------------------------------------------------------------


def _print_header(console: Console, intent: str, run_id: str, *, mode: str = "deploy", environment: str | None = None) -> None:
    env_line = f"\nEnv: [yellow]{environment}[/yellow]" if environment else ""
    console.print(
        Panel.fit(
            f"[bold]IaC Copilot[/bold] [dim]({mode})[/dim]\n"
            f"Intent: [cyan]{intent}[/cyan]{env_line}\n"
            f"Run: [dim]{run_id}[/dim]",
            border_style="cyan",
        )
    )


def _print_plan(console: Console, state: dict) -> None:
    plan = state.get("deploy_plan") or {}
    apps = plan.get("apps") or []
    if not apps:
        return
    table = Table(
        title=f"Deploy plan ({state.get('deploy_mode', 'image')}, ns={plan.get('namespace', '?')})",
        show_header=True, header_style="bold",
    )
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


def _print_policy(console: Console, report: dict) -> None:
    checks = report.get("checks") or []
    if not checks:
        return
    p, w, f = summarize_report(report)
    table = Table(
        title=f"Policy ({report.get('environment', '?')}, {p} pass / {w} warn / {f} fail)",
        show_header=True, header_style="bold",
    )
    table.add_column("Check")
    table.add_column("Status")
    table.add_column("Severity")
    table.add_column("Message", overflow="fold", max_width=80)
    for c in checks:
        color = {"pass": "green", "warn": "yellow", "fail": "red"}.get(c.get("status", ""), "white")
        table.add_row(
            c.get("id", "?"),
            f"[{color}]{c.get('status', '?').upper()}[/{color}]",
            c.get("severity", "?"),
            c.get("message", ""),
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
        required += ["docker", "kind"]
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
        console.print("[dim]Auto-approved (--yes / --approve).[/dim]")
        return True
    try:
        answer = input("Proceed with this plan? [Y/n] ").strip().lower()
    except EOFError:
        answer = ""
    return answer in ("", "y", "yes")


def _new_run_id() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:6]


# ---------------------------------------------------------------------------
# Legacy direct-deploy pipeline (unchanged behavior)
# ---------------------------------------------------------------------------


def run_pipeline(
    intent: str,
    *,
    skip_terraform: bool = False,
    manifest: str | None = None,
    auto_approve: bool = False,
    no_build: bool = False,
    environment: str = "dev",
) -> int:
    console = Console()

    initial_state: dict = {
        "user_intent": intent or (f"deploy stack from {manifest}" if manifest else ""),
        "started_at": datetime.now(timezone.utc).isoformat(),
        "stages": [],
        "command_logs": [],
        "auto_approve": auto_approve,
        "operation_mode": "deploy",
        "environment": normalize_env(environment),
    }
    run_id = _new_run_id()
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

    _print_header(console, initial_state["user_intent"], run_id, mode="deploy", environment=initial_state["environment"])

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
            initial_state["source_manifest"] = str(Path(manifest).resolve())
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
# v3: plan mode
# ---------------------------------------------------------------------------


def run_plan(
    intent: str,
    *,
    manifest: str | None,
    environment: str,
) -> int:
    """Run the plan graph. Generates artifacts only; never touches the cluster."""
    console = Console()
    environment = normalize_env(environment)

    run_id = _new_run_id()
    initial_state: dict = {
        "user_intent": intent or (f"plan stack from {manifest}" if manifest else ""),
        "started_at": datetime.now(timezone.utc).isoformat(),
        "stages": [],
        "command_logs": [],
        "operation_mode": "plan",
        "environment": environment,
        "run_id": run_id,
    }

    _print_header(console, initial_state["user_intent"], run_id, mode="plan", environment=environment)

    # Pre-load manifest so the plan table is shown before we run the graph.
    if manifest:
        try:
            namespace, specs = discover_from_manifest(manifest)
            plan = finalize_plan(specs, namespace=namespace, image_tag=run_id)
            initial_state["deploy_plan"] = plan
            initial_state["deploy_mode"] = "stack"
            initial_state["parsed_intent"] = {
                "deploy_mode": "stack",
                "action": "deploy",
                "namespace": namespace,
                "manifest_path": str(Path(manifest).resolve()),
            }
            initial_state["source_manifest"] = str(Path(manifest).resolve())
        except Exception as e:
            console.print(Panel.fit(f"[red]Failed to load manifest:[/red] {e}", border_style="red"))
            return 2

    graph = build_plan_graph()
    try:
        final_state = graph.invoke(initial_state)
    except Exception as e:
        console.print(f"[red]Plan crashed:[/red] {e}")
        final_state = {**initial_state, "final_summary": f"crashed: {e}"}

    _print_plan(console, final_state)
    _print_stages(console, final_state)
    if final_state.get("policy_report"):
        _print_policy(console, final_state["policy_report"])

    risk_md = final_state.get("risk_summary")
    if risk_md:
        console.print(Panel(risk_md, title=f"Risk: {final_state.get('risk_level', '?').upper()}", border_style="yellow"))

    summary = final_state.get("final_summary") or "(no summary)"
    console.print(Panel(summary, title="Plan complete", border_style="magenta"))

    # Save run log under runs/ for parity with deploy runs.
    out_path = _save_run(final_state, run_id)
    console.print(f"\n[dim]Run log saved to[/dim] [bold]{out_path}[/bold]")
    if final_state.get("plan_file"):
        console.print(f"[dim]Plan artifact:[/dim] [bold]{final_state['plan_file']}[/bold]")

    blocked = report_blocks_deploy(final_state.get("policy_report") or {})
    return 1 if blocked else 0


# ---------------------------------------------------------------------------
# v3: deploy modes
# ---------------------------------------------------------------------------


def run_deploy_from_plan(
    *,
    plan_path: str,
    approve: bool,
    skip_terraform: bool,
    no_build: bool,
) -> int:
    console = Console()
    try:
        loaded = artifacts_mod.load_deployment_plan(plan_path)
    except Exception as e:
        console.print(Panel.fit(f"[red]Failed to load plan:[/red] {e}", border_style="red"))
        return 2

    run_id = loaded["run_id"]
    environment = normalize_env(loaded.get("environment"))
    deploy_mode = loaded.get("deploy_mode", "image")
    requires_approval = bool(loaded.get("requires_approval"))

    initial_state: dict = {
        "user_intent": f"deploy from plan {plan_path}",
        "started_at": datetime.now(timezone.utc).isoformat(),
        "stages": [],
        "command_logs": [],
        "operation_mode": "deploy_from_plan",
        "environment": environment,
        "run_id": run_id,
        "plan_file": str(Path(plan_path).resolve()),
        "approval_granted": bool(approve),
        "auto_approve": bool(approve),
        "deploy_mode": deploy_mode,
    }

    if not _check_dependencies(
        console,
        want_terraform=not skip_terraform,
        want_docker=deploy_mode == "stack" and not no_build,
    ):
        return 2

    _print_header(console, initial_state["user_intent"], run_id, mode="deploy_from_plan", environment=environment)

    # Show the policy report and risk summary BEFORE running anything that
    # touches the cluster, so an operator can bail out early.
    art_dir = artifacts_mod.artifact_dir_for(run_id)
    policy_path = art_dir / "policy_report.json"
    if policy_path.exists():
        try:
            existing_report = json.loads(policy_path.read_text(encoding="utf-8"))
            _print_policy(console, existing_report)
        except Exception:
            pass
    risk_path = art_dir / "risk_summary.md"
    if risk_path.exists():
        try:
            console.print(Panel(risk_path.read_text(encoding="utf-8"), title="Risk Summary", border_style="yellow"))
        except Exception:
            pass

    if requires_approval and not approve:
        console.print(
            Panel.fit(
                f"[red]Approval required for env={environment}.[/red]\n"
                f"Re-run with [bold]--approve[/bold] to proceed.",
                border_style="red",
            )
        )
        return 1

    graph = build_deploy_from_plan_graph()
    try:
        final_state = graph.invoke(initial_state)
    except Exception as e:
        console.print(f"[red]Pipeline crashed:[/red] {e}")
        final_state = {**initial_state, "final_summary": f"crashed: {e}"}

    _print_plan(console, final_state)
    _print_stages(console, final_state)
    _print_eval(console, final_state)
    if final_state.get("policy_report"):
        _print_policy(console, final_state["policy_report"])

    summary = final_state.get("final_summary") or "(no summary)"
    console.print(Panel(summary, title="Summary", border_style="magenta"))

    out_path = _save_run(final_state, run_id)
    console.print(f"\n[dim]Run artifact saved to[/dim] [bold]{out_path}[/bold]")

    if final_state.get("approval_blocked"):
        console.print("[red]Deploy blocked by policy.[/red]")
        return 1

    eval_res = final_state.get("eval_results") or {}
    checks = eval_res.get("checks") or []
    failed = [c for c in checks if not c.get("passed")]
    return 0 if checks and not failed else 1


# ---------------------------------------------------------------------------
# argparse
# ---------------------------------------------------------------------------


def _build_legacy_parser() -> argparse.ArgumentParser:
    """Original (v1/v2) flag-style CLI. Preserved verbatim except for adding
    ``--env`` / ``--approve`` aliases that don't change default behavior."""
    parser = argparse.ArgumentParser(
        prog="iac-copilot",
        description="Agentic IaC copilot (LangGraph + Terraform + Helm + Docker). "
                    "v3 adds the `plan` and `deploy` subcommands; without one of those, "
                    "this works exactly like the v2 PoC.",
    )
    parser.add_argument(
        "intent",
        nargs="?",
        help="Natural-language deployment request, e.g. 'deploy nginx app' or "
             "'deploy stack backend=./api frontend=./web'.",
    )
    parser.add_argument("--manifest", help="Path to a deploy.yaml describing a stack of apps.")
    parser.add_argument("--env", choices=VALID_ENVS, default="dev", help="Target environment (dev|staging|prod).")
    parser.add_argument("--yes", "-y", action="store_true", help="Auto-approve the deploy plan (no prompt).")
    parser.add_argument("--approve", action="store_true", help="Alias of --yes; explicit approval for the deploy.")
    parser.add_argument("--no-build", action="store_true", help="Skip docker build / kind load (use existing images).")
    parser.add_argument("--ingest", action="store_true", help="Build / rebuild the FAISS index from rag/docs and exit.")
    parser.add_argument("--destroy", action="store_true", help="Run `terraform destroy` on infra/kind and exit.")
    parser.add_argument("--no-cluster", action="store_true", help="Skip the terraform binary check (cluster assumed to exist).")
    return parser


def _build_plan_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="iac-copilot plan",
        description="Generate a reviewable deployment plan. Does NOT mutate the cluster.",
    )
    parser.add_argument("intent", nargs="?", help="Optional natural-language intent.")
    parser.add_argument("--manifest", help="Path to a deploy.yaml describing a stack of apps.")
    parser.add_argument("--env", choices=VALID_ENVS, default="dev", help="Target environment (dev|staging|prod).")
    return parser


def _build_deploy_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="iac-copilot deploy",
        description="Deploy from a previously generated plan, or directly from a manifest with policy.",
    )
    parser.add_argument("intent", nargs="?", help="Optional natural-language intent.")
    parser.add_argument("--plan", dest="plan_file", help="Path to deployment_plan.json (deploy-from-plan mode).")
    parser.add_argument("--manifest", help="Path to a deploy.yaml (direct deploy).")
    parser.add_argument("--env", choices=VALID_ENVS, default="dev", help="Target environment (dev|staging|prod).")
    parser.add_argument("--approve", action="store_true", help="Grant approval (required for staging/prod).")
    parser.add_argument("--yes", "-y", action="store_true", help="Alias of --approve.")
    parser.add_argument("--no-build", action="store_true", help="Skip docker build / kind load.")
    parser.add_argument("--no-cluster", action="store_true", help="Skip terraform binary check.")
    return parser


def _dispatch_subcommand(argv: list[str]) -> int | None:
    """If argv starts with a v3 subcommand, parse + dispatch and return its
    exit code. Otherwise return ``None`` to fall through to the legacy CLI."""
    if not argv or argv[0] not in ("plan", "deploy"):
        return None

    sub, rest = argv[0], argv[1:]
    if sub == "plan":
        args = _build_plan_parser().parse_args(rest)
        return run_plan(
            intent=args.intent or "",
            manifest=args.manifest,
            environment=args.env,
        )

    # sub == "deploy"
    args = _build_deploy_parser().parse_args(rest)
    approve = bool(args.approve or args.yes)
    if args.plan_file:
        return run_deploy_from_plan(
            plan_path=args.plan_file,
            approve=approve,
            skip_terraform=args.no_cluster,
            no_build=args.no_build,
        )
    if not args.intent and not args.manifest:
        _build_deploy_parser().print_help()
        return 2

    # Direct-deploy via the `deploy` subcommand: gate on the env policy so
    # staging/prod deploys still need explicit approval even without --plan.
    env = normalize_env(args.env)
    policy = load_policy(env)
    if policy.require_approval and not approve:
        Console().print(
            Panel.fit(
                f"[red]Approval required for env={env}.[/red]\n"
                f"Re-run with [bold]--approve[/bold] (or use `python main.py plan` first).",
                border_style="red",
            )
        )
        return 1

    return run_pipeline(
        args.intent or "",
        skip_terraform=args.no_cluster,
        manifest=args.manifest,
        auto_approve=approve,
        no_build=args.no_build,
        environment=env,
    )


def main(argv: list[str] | None = None) -> int:
    load_dotenv()
    argv = list(argv) if argv is not None else sys.argv[1:]

    sub_rc = _dispatch_subcommand(argv)
    if sub_rc is not None:
        return sub_rc

    parser = _build_legacy_parser()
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
        auto_approve=args.yes or args.approve,
        no_build=args.no_build,
        environment=args.env,
    )


if __name__ == "__main__":
    sys.exit(main())
