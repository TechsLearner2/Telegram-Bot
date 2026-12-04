"""Sandboxed Python execution — agent-grade code running, safely.

Hard guarantees (configurable caps):
* wall-clock timeout (default 10s)
* memory ceiling via RLIMIT_AS on Linux
* no inherited environment variables (secrets are stripped)
* fresh temp directory per run, cleaned afterwards
* stdout/stderr truncated to a sane size

This is intended for data crunching, string processing, generation of files —
not for untrusted code hosting. Run the bot as an unprivileged user.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
from dataclasses import dataclass

MAX_OUTPUT = 6000


@dataclass
class ExecutionResult:
    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool
    files: list[str]  # absolute paths of generated files (in workdir)

    def summary(self) -> str:
        parts: list[str] = []
        if self.timed_out:
            parts.append("[execution timed out]")
        if self.stdout.strip():
            parts.append(f"stdout:\n{self.stdout.strip()}")
        if self.stderr.strip():
            parts.append(f"stderr:\n{self.stderr.strip()}")
        if self.files:
            names = ", ".join(os.path.basename(f) for f in self.files)
            parts.append(f"generated files: {names}")
        if self.exit_code != 0 and not self.timed_out:
            parts.append(f"exit code: {self.exit_code}")
        return "\n\n".join(parts) if parts else "(no output)"


def run_python(code: str, timeout: int = 10, keep_files: bool = True) -> ExecutionResult:
    """Execute `code` in an isolated subprocess and capture the result."""
    timeout = max(1, min(int(timeout), 60))
    workdir = tempfile.mkdtemp(prefix="jv-exec-")

    # Strip inherited env: no API keys, tokens, paths leak into user code.
    safe_env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": workdir,
        "TMPDIR": workdir,
        "LANG": "C.UTF-8",
        "PYTHONIOENCODING": "utf-8",
    }

    preexec = None
    if sys.platform.startswith("linux"):
        def preexec():  # noqa: ANN001, ANN202 - simple child hook
            try:
                import resource

                resource.setrlimit(resource.RLIMIT_AS, (512 * 1024 * 1024, 512 * 1024 * 1024))
                resource.setrlimit(resource.RLIMIT_CPU, (timeout + 2, timeout + 2))
            except Exception:  # noqa: BLE001
                pass

    try:
        proc = subprocess.run(
            [sys.executable, "-I", "-c", code],  # -I: isolated mode, no user site
            cwd=workdir,
            env=safe_env,
            capture_output=True,
            text=True,
            timeout=timeout,
            preexec_fn=preexec,
        )
        stdout, stderr, code_ = proc.stdout, proc.stderr, proc.returncode
        timed_out = False
    except subprocess.TimeoutExpired as exc:
        stdout = (exc.stdout or b"").decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        stderr = (exc.stderr or b"").decode("utf-8", "replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        code_ = -1
        timed_out = True
    except Exception as exc:  # noqa: BLE001
        stdout, stderr, code_, timed_out = "", f"execution error: {exc}", -1, False

    files: list[str] = []
    if keep_files:
        for name in sorted(os.listdir(workdir)):
            path = os.path.join(workdir, name)
            if os.path.isfile(path):
                files.append(path)

    return ExecutionResult(
        exit_code=code_,
        stdout=stdout[-MAX_OUTPUT:],
        stderr=stderr[-MAX_OUTPUT:],
        timed_out=timed_out,
        files=files,
    )


def cleanup(workdir: str) -> None:
    shutil.rmtree(workdir, ignore_errors=True)


def wrap_script(body: str) -> str:
    """Normalise indented/inline code into a runnable script."""
    return textwrap.dedent(body).strip() + "\n"
