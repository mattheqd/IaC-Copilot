"""Terraform CLI wrappers.

Each function returns a :class:`tools.shell.CommandResult` so the LangGraph
state can record exactly what happened.
"""

from __future__ import annotations

from .shell import CommandResult, run_command


def tf_fmt(cwd: str) -> CommandResult:
    """Run ``terraform fmt -check -recursive`` — purely a style gate."""
    return run_command(["terraform", "fmt", "-check", "-recursive"], cwd=cwd)


def tf_init(cwd: str) -> CommandResult:
    """Initialize the Terraform working directory and download providers."""
    return run_command(
        ["terraform", "init", "-input=false", "-upgrade"],
        cwd=cwd,
        timeout=900,
    )


def tf_validate(cwd: str) -> CommandResult:
    """Validate Terraform syntax and provider config."""
    return run_command(["terraform", "validate", "-no-color"], cwd=cwd)


def tf_plan(cwd: str, out_file: str = "tfplan") -> CommandResult:
    """Generate a plan file we can apply deterministically later."""
    return run_command(
        ["terraform", "plan", "-input=false", "-no-color", f"-out={out_file}"],
        cwd=cwd,
        timeout=600,
    )


def tf_apply(cwd: str, plan_file: str = "tfplan") -> CommandResult:
    """Apply a previously generated plan file."""
    return run_command(
        ["terraform", "apply", "-input=false", "-auto-approve", "-no-color", plan_file],
        cwd=cwd,
        timeout=1200,
    )


def tf_destroy(cwd: str) -> CommandResult:
    """Tear the cluster down (used by the optional cleanup CLI)."""
    return run_command(
        ["terraform", "destroy", "-input=false", "-auto-approve", "-no-color"],
        cwd=cwd,
        timeout=1200,
    )
