"""CLI entrypoint for the IaC Copilot PoC.

Usage:
    python main.py "deploy nginx app"
    python main.py "deploy nginx app" --no-cluster   # skip terraform stages
    python main.py "deploy nginx app" --dry-run      # stop after validate stages
    python main.py --ingest                          # build RAG index
    python main.py --destroy                         # tear the kind cluster down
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

from agent.graph import build_graph
from rag.ingest import build_faiss_index
from tools.shell import require_binaries

PROJECT_ROOT = Path(__file__).resolve().parent
RUNS_DIR = PROJECT_ROOT / "runs"


def _print_header(console: Console, intent: str, run_id: str) -> None:
    console.print(
        Panel.fit(
            f"[bold]IaC Copilot[/bold]\nIntent: [cyan]{intent}[/cyan]\nRun: [dim]{run_id}[/dim]",
            border_style="cyan",
        )
    )


def _print_stages(console: Console, state: dict) -> None:
    table = Table(title="Stages", show_header=True, header_style="bold")
    table.add_column("Stage")
    table.add_column("Status")
    table.add_column("Detail", overflow="fold")
    for s in state.get("stages") or []:
        color = {
            "ok": "green",
            "fail": "red",
            "skipped": "yellow",
            "pending": "dim",
        }.get(s.get("status", ""), "white")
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
            return o.model_dump()  # pydantic
        except Exception:
            return str(o)

    path.write_text(json.dumps(state, indent=2, default=_default), encoding="utf-8")
    return path


def _check_dependencies(console: Console, skip_terraform: bool) -> bool:
    required = ["helm", "kubectl"]
    if not skip_terraform:
        required += ["terraform", "kind", "docker"]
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


def run_pipeline(intent: str, skip_terraform: bool = False) -> int:
    console = Console()

    if not _check_dependencies(console, skip_terraform=skip_terraform):
        return 2

    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:6]
    _print_header(console, intent, run_id)

    initial_state: dict = {
        "user_intent": intent,
        "run_id": run_id,
        "started_at": datetime.now(timezone.utc).isoformat(),
        "stages": [],
        "command_logs": [],
    }

    graph = build_graph()
    try:
        final_state = graph.invoke(initial_state)
    except Exception as e:
        console.print(f"[red]Pipeline crashed:[/red] {e}")
        final_state = {**initial_state, "final_summary": f"crashed: {e}"}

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


def main(argv: list[str] | None = None) -> int:
    load_dotenv()

    parser = argparse.ArgumentParser(
        prog="iac-copilot",
        description="Agentic IaC copilot PoC (LangGraph + Terraform + Helm).",
    )
    parser.add_argument(
        "intent",
        nargs="?",
        help="Natural-language deployment request, e.g. 'deploy nginx app'.",
    )
    parser.add_argument(
        "--ingest",
        action="store_true",
        help="Build / rebuild the FAISS index from rag/docs and exit.",
    )
    parser.add_argument(
        "--destroy",
        action="store_true",
        help="Run `terraform destroy` on infra/kind and exit.",
    )
    parser.add_argument(
        "--no-cluster",
        action="store_true",
        help="Skip the terraform binary check (cluster assumed to exist).",
    )
    args = parser.parse_args(argv)

    if args.ingest:
        ok = build_faiss_index(force=True)
        if ok:
            print("FAISS index built.")
            return 0
        print("FAISS index NOT built. Set OPENAI_API_KEY and install faiss-cpu / langchain-openai.")
        return 1

    if args.destroy:
        from tools.terraform import tf_destroy

        cwd = str(PROJECT_ROOT / "infra" / "kind")
        result = tf_destroy(cwd)
        print(result.short(max_chars=1000))
        return 0 if result.ok else 1

    if not args.intent:
        parser.print_help()
        return 2

    return run_pipeline(args.intent, skip_terraform=args.no_cluster)


if __name__ == "__main__":
    sys.exit(main())
