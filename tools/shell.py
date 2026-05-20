"""Thin subprocess wrapper that always captures stdout, stderr, return code, and duration.

Every other tool in this project goes through ``run_command`` so that the
LangGraph state can keep a complete, structured log of everything the agent did.
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import time
from dataclasses import dataclass, asdict, field
from typing import Sequence


@dataclass
class CommandResult:
    """Structured result of a single shell command."""

    command: str
    cwd: str
    return_code: int
    stdout: str
    stderr: str
    duration_seconds: float
    started_at: float
    ok: bool = field(init=False)

    def __post_init__(self) -> None:
        self.ok = self.return_code == 0

    def to_dict(self) -> dict:
        return asdict(self)

    def short(self, max_chars: int = 400) -> str:
        """Return a compact one-string summary, handy for printing."""
        out = (self.stdout or "").strip()
        err = (self.stderr or "").strip()
        tail = out[-max_chars:] if out else err[-max_chars:]
        status = "OK " if self.ok else "FAIL"
        return f"[{status}] ({self.duration_seconds:.2f}s) $ {self.command}\n{tail}"


def which(binary: str) -> str | None:
    """Return absolute path to ``binary`` if present on PATH, else None."""
    return shutil.which(binary)


def require_binaries(binaries: Sequence[str]) -> list[str]:
    """Return a list of binary names that are *missing* on PATH."""
    return [b for b in binaries if which(b) is None]


def run_command(
    cmd: Sequence[str] | str,
    cwd: str | None = None,
    env: dict | None = None,
    timeout: int | None = 600,
    check: bool = False,
) -> CommandResult:
    """Execute a command and capture stdout/stderr/return-code/duration.

    Args:
        cmd: Either a list of arguments (preferred, safer) or a single string.
        cwd: Working directory for the subprocess.
        env: Optional extra environment variables, merged with ``os.environ``.
        timeout: Hard timeout in seconds. ``None`` for no timeout.
        check: If True, raise on non-zero exit. Default False — we never want
            an exception to swallow a structured failure result.
    """
    if isinstance(cmd, str):
        display = cmd
        args: Sequence[str] | str = cmd
        shell = True
    else:
        args = list(cmd)
        display = " ".join(shlex.quote(a) for a in args)
        shell = False

    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)

    started_at = time.time()
    try:
        completed = subprocess.run(
            args,
            cwd=cwd,
            env=merged_env,
            shell=shell,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        stdout = completed.stdout or ""
        stderr = completed.stderr or ""
        rc = completed.returncode
    except subprocess.TimeoutExpired as e:
        stdout = (e.stdout or b"").decode("utf-8", errors="replace") if isinstance(e.stdout, (bytes, bytearray)) else (e.stdout or "")
        stderr = (e.stderr or b"").decode("utf-8", errors="replace") if isinstance(e.stderr, (bytes, bytearray)) else (e.stderr or "")
        stderr = (stderr or "") + f"\n[timeout after {timeout}s]"
        rc = 124
    except FileNotFoundError as e:
        stdout = ""
        stderr = f"binary not found: {e}"
        rc = 127

    duration = time.time() - started_at

    result = CommandResult(
        command=display,
        cwd=cwd or os.getcwd(),
        return_code=rc,
        stdout=stdout,
        stderr=stderr,
        duration_seconds=duration,
        started_at=started_at,
    )

    if check and not result.ok:
        raise RuntimeError(f"command failed: {display}\nstderr: {stderr}")

    return result
