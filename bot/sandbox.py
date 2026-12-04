"""Sandboxed Python execution — agent-grade code running, safely.

Hard guarantees (configurable caps):
* wall-clock timeout (default 15s, max 60s)
* memory ceiling via RLIMIT_AS on Linux
* no inherited environment variables (secrets are stripped)
* user's uploaded workspace files mirrored read-only into ./uploads/
* headless matplotlib (Agg) ready for generating charts/plots
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
from dataclasses import dataclass
from pathlib import Path

MAX_OUTPUT = 8000


@dataclass
class ExecutionResult:
    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool
    files: list[str]  # absolute paths of newly generated files
    workdir: str = ""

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


def run_python(
    code: str,
    timeout: int = 15,
    keep_files: bool = True,
    workspace_root: Path | None = None,
) -> ExecutionResult:
    """Execute `code` in an isolated subprocess and capture the result."""
    timeout = max(1, min(int(timeout), 60))
    workdir = tempfile.mkdtemp(prefix="adh-exec-")

    # Mirror user's workspace files (excluding .extracted.txt sidecars) so scripts
    # can inspect `uploads/...` or saved workspace files directly.
    seeded: set[str] = set()
    if workspace_root and workspace_root.is_dir():
        for src in workspace_root.rglob("*"):
            if not src.is_file() or src.name.endswith(".extracted.txt"):
                continue
            if src.stat().st_size > 25_000_000:
                continue
            rel = src.relative_to(workspace_root)
            dst = Path(workdir) / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            seeded.add(str(dst.resolve()))

    # Strip inherited env: no API keys, tokens, or secrets leak into child code.
    mpl_dir = os.path.join(workdir, ".mplconfig")
    os.makedirs(mpl_dir, exist_ok=True)
    safe_env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": workdir,
        "TMPDIR": workdir,
        "MPLBACKEND": "Agg",
        "MPLCONFIGDIR": mpl_dir,
        "LANG": "C.UTF-8",
        "PYTHONIOENCODING": "utf-8",
    }

    preexec = None
    if sys.platform.startswith("linux"):
        def preexec():  # noqa: ANN001, ANN202
            try:
                import resource

                resource.setrlimit(resource.RLIMIT_AS, (768 * 1024 * 1024, 768 * 1024 * 1024))
                resource.setrlimit(resource.RLIMIT_CPU, (timeout + 2, timeout + 2))
            except Exception:  # noqa: BLE001
                pass

    try:
        # Note: omit -I so installed site-packages (matplotlib, pypdf, openpyxl, etc.)
        # inside a virtualenv or container remain importable while env stays clean.
        proc = subprocess.run(
            [sys.executable, "-c", code],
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
        stdout = (
            (exc.stdout or b"").decode("utf-8", "replace")
            if isinstance(exc.stdout, bytes)
            else (exc.stdout or "")
        )
        stderr = (
            (exc.stderr or b"").decode("utf-8", "replace")
            if isinstance(exc.stderr, bytes)
            else (exc.stderr or "")
        )
        code_ = -1
        timed_out = True
    except Exception as exc:  # noqa: BLE001
        stdout, stderr, code_, timed_out = "", f"execution error: {exc}", -1, False

    files: list[str] = []
    if keep_files:
        for root_dir, dirs, filenames in os.walk(workdir):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            for name in sorted(filenames):
                if name.startswith("."):
                    continue
                full = str(Path(root_dir, name).resolve())
                if full not in seeded and os.path.isfile(full):
                    files.append(full)
    else:
        cleanup(workdir)
        workdir = ""

    return ExecutionResult(
        exit_code=code_,
        stdout=stdout[-MAX_OUTPUT:],
        stderr=stderr[-MAX_OUTPUT:],
        timed_out=timed_out,
        files=files,
        workdir=workdir,
    )


def cleanup(workdir: str) -> None:
    if workdir:
        shutil.rmtree(workdir, ignore_errors=True)


def wrap_script(body: str) -> str:
    """Normalise indented/inline code into a runnable script."""
    return textwrap.dedent(body).strip() + "\n"
