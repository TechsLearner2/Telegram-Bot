"""Sandboxed Python execution — agent-grade code running, safely.

Hard guarantees (configurable caps):
* wall-clock timeout (default 15s, max 60s)
* memory, CPU, and file-size ceilings via RLIMIT_AS / RLIMIT_CPU / RLIMIT_FSIZE on Linux
* no inherited environment variables (secrets are stripped)
* C-level PEP 578 runtime audit hook blocking outbound network sockets, subprocess
  spawning, writes outside the ephemeral workdir, and read/write access to bot
  databases, .env, OAuth tokens, and other users' workspaces
* user's uploaded workspace files mirrored into ./uploads/
* headless matplotlib (Agg) ready for generating charts/plots
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
from dataclasses import dataclass
from pathlib import Path

MAX_OUTPUT = 8000
APP_ROOT = Path(__file__).resolve().parent.parent

_SANDBOX_BOOTSTRAP = """\
import os
import sys

def _run():
    cfg = __SANDBOX_CFG__
    real_workdir = os.path.realpath(cfg["workdir"])
    protected_roots = [os.path.realpath(p) for p in cfg["protected_roots"] if p]
    py_prefixes = [
        os.path.realpath(p)
        for p in cfg["py_prefixes"]
        if p and os.path.realpath(p) != os.path.realpath(cfg["app_root"])
    ]

    with open(os.path.join(real_workdir, ".user_code.py"), "r", encoding="utf-8") as fh:
        source = fh.read()
    compiled = compile(source, "sandbox_script.py", "exec")

    WRITE_FLAGS = (
        os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
    )
    BLOCKED_PROC = {
        "subprocess.Popen",
        "os.system",
        "os.exec",
        "os.spawn",
        "os.posix_spawn",
        "os.fork",
        "os.forkpty",
        "pty.spawn",
    }
    # Network policy: "off" (default) blocks everything, "allowlist" permits
    # only NET_ALLOW destinations (hosts/CIDRs), "all" permits full egress.
    # Listening sockets (bind) and AF_UNIX are denied in every mode.
    NET_MODE = str(cfg.get("net_mode", "off") or "off").lower()
    if NET_MODE not in ("off", "allowlist", "all"):
        NET_MODE = "off"
    NET_ALLOW = tuple(
        str(entry).strip().strip("[]").lower()
        for entry in (cfg.get("net_allowlist") or ())
        if str(entry).strip()
    )
    OFFLINE_MSG = "Outbound network access is disabled in sandbox."
    LISTEN_MSG = "Listening sockets are disabled in sandbox."
    _RESOLVE_CACHE = {}

    def _addr_of(args):
        # Address is the first tuple/str argument across CPython versions
        # (connect/bind: (sock, addr); sendto/sendmsg may put data first).
        for item in args:
            if isinstance(item, (tuple, str)):
                return item
        return None

    def _ip_in_allow(ip_str):
        import ipaddress

        try:
            ip = ipaddress.ip_address(ip_str)
        except ValueError:
            return False
        for entry in NET_ALLOW:
            try:
                if ip in ipaddress.ip_network(entry, strict=False):
                    return True
            except ValueError:
                continue
        return False

    def _peer_allowed(addr):
        if isinstance(addr, str) or not isinstance(addr, tuple) or not addr:
            return False  # AF_UNIX / malformed addresses never allowed, any mode
        if NET_MODE == "all":
            return True
        if NET_MODE != "allowlist" or not NET_ALLOW:
            return False
        host = str(addr[0]).strip().strip("[]").lower()
        if not host:
            return False
        if host in NET_ALLOW:
            return True
        try:
            import ipaddress

            ipaddress.ip_address(host)
        except ValueError:
            host_is_ip = False
        else:
            host_is_ip = True
        if host_is_ip:
            return _ip_in_allow(host)
        # Hostname entry matched exactly above; otherwise resolve once and
        # compare the resulting IPs against IP/CIDR allowlist entries.
        if host in _RESOLVE_CACHE:
            return _RESOLVE_CACHE[host]
        import socket as _socket

        ok = False
        try:
            for info in _socket.getaddrinfo(host, None):
                peer = info[4][0] if info[4] else ""
                if peer and (peer in NET_ALLOW or _ip_in_allow(peer)):
                    ok = True
                    break
        except Exception:
            ok = False
        _RESOLVE_CACHE[host] = ok
        return ok

    MUTATE_FS = {
        "os.remove",
        "os.unlink",
        "os.rmdir",
        "os.chmod",
        "os.chown",
        "os.mkdir",
        "shutil.rmtree",
    }

    def _in_dir(target, root):
        return target == root or target.startswith(root + os.sep)

    def _check_path(raw_path, is_write=False):
        if raw_path is None or isinstance(raw_path, int):
            return
        try:
            p_str = os.fsdecode(raw_path)
        except Exception:
            raise PermissionError("Invalid path in sandbox.")
        real = os.path.realpath(p_str)
        if _in_dir(real, real_workdir) or real == "/dev/null":
            return
        if is_write:
            raise PermissionError(f"Sandbox blocked write outside workspace: {p_str}")
        if real.startswith("/proc/") and real.endswith("/environ"):
            raise PermissionError("Sandbox blocked access to process environment.")
        for proot in protected_roots:
            if _in_dir(real, proot):
                if any(_in_dir(real, py_p) for py_p in py_prefixes):
                    return
                raise PermissionError("Sandbox blocked access to protected application files.")

    def _audit_hook(event, args):
        if event in BLOCKED_PROC:
            raise PermissionError(f"Process spawning ({event}) is disabled in sandbox.")
        if event == "socket.bind":
            raise PermissionError(LISTEN_MSG)
        if event in ("socket.connect", "socket.sendto", "socket.sendmsg"):
            if NET_MODE == "off":
                raise PermissionError(OFFLINE_MSG)
            addr = _addr_of(args)
            if addr is None and event != "socket.connect":
                return  # destinationless send on a socket already vetted at connect
            if not _peer_allowed(addr):
                raise PermissionError(
                    "Sandbox network policy blocked outbound connection to %r "
                    "(LAB_NETWORK_MODE=%s)." % (addr, NET_MODE)
                )
        if event == "open":
            path_arg = args[0] if len(args) > 0 else None
            mode = args[1] if len(args) > 1 else ""
            flags = args[2] if len(args) > 2 and isinstance(args[2], int) else 0
            is_w = bool(mode and any(c in str(mode) for c in "wax+")) or bool(flags & WRITE_FLAGS)
            _check_path(path_arg, is_write=is_w)
        elif event in MUTATE_FS:
            if args:
                _check_path(args[0], is_write=True)
        elif event in ("os.rename", "os.link", "os.symlink"):
            if len(args) >= 2:
                _check_path(args[0], is_write=(event == "os.rename"))
                _check_path(args[1], is_write=True)
        elif event in ("os.listdir", "os.scandir"):
            if args and args[0] is not None:
                _check_path(args[0], is_write=False)
        elif event == "sqlite3.connect":
            db_arg = str(args[0]) if args else ""
            if db_arg and db_arg != ":memory:" and "mode=memory" not in db_arg:
                clean_db = db_arg
                if clean_db.startswith("file:"):
                    clean_db = clean_db[5:].split("?", 1)[0]
                if clean_db and clean_db != ":memory:":
                    _check_path(clean_db, is_write=False)

    sys.addaudithook(_audit_hook)
    ns = {"__name__": "__main__", "__file__": os.path.join(real_workdir, "sandbox_script.py")}
    exec(compiled, ns)

_run()
"""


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
    *,
    net_mode: str = "off",
    net_allowlist: tuple[str, ...] | list[str] = (),
) -> ExecutionResult:
    """Execute `code` in an isolated subprocess and capture the result.

    `net_mode`/`net_allowlist` drive the audit hook's outbound policy:
    "off" (default) blocks all sockets, "allowlist" permits only the listed
    hosts/CIDRs (AF_UNIX and listening sockets stay blocked in every mode),
    "all" permits full egress from the host.
    """
    timeout = max(1, min(int(timeout), 60))
    if net_mode not in {"off", "allowlist", "all"}:
        net_mode = "off"
    workdir = tempfile.mkdtemp(prefix="adh-exec-")

    # Mirror user's workspace files (excluding .extracted.txt sidecars) so scripts
    # can inspect `uploads/...` or saved workspace files directly.
    seeded: set[str] = set()
    if workspace_root and workspace_root.is_dir():
        for src in workspace_root.rglob("*"):
            if src.is_symlink() or not src.is_file() or src.name.endswith(".extracted.txt"):
                continue
            if src.stat().st_size > 25_000_000:
                continue
            rel = src.relative_to(workspace_root)
            dst = Path(workdir) / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            seeded.add(str(dst.resolve()))

    # Strip inherited env: no API keys, tokens, or secrets leak into child code.
    # Thread/worker env vars keep numpy/scipy/pandas/scikit-learn fast, quiet,
    # and strictly single-process inside the PEP 578 audit-hooked sandbox.
    mpl_dir = os.path.join(workdir, ".mplconfig")
    os.makedirs(mpl_dir, exist_ok=True)
    safe_env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": workdir,
        "TMPDIR": workdir,
        "MPLBACKEND": "Agg",
        "MPLCONFIGDIR": mpl_dir,
        "JOBLIB_TEMP_FOLDER": workdir,
        "JOBLIB_MULTIPROCESSING": "0",
        "LOKY_MAX_CPU_COUNT": "1",
        "OPENBLAS_NUM_THREADS": "1",
        "OMP_NUM_THREADS": "1",
        "MKL_NUM_THREADS": "1",
        "VECLIB_MAXIMUM_THREADS": "1",
        "NUMEXPR_NUM_THREADS": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "LANG": "C.UTF-8",
        "PYTHONIOENCODING": "utf-8",
    }

    protected_roots = [str(APP_ROOT)]
    if workspace_root is not None:
        # Protect parent workspaces root containing other users' folders
        protected_roots.append(str(workspace_root.resolve().parent))
    db_env = os.environ.get("DATABASE_PATH", "").strip()
    if db_env:
        protected_roots.append(str(Path(db_env).resolve().parent))

    cfg_json = json.dumps(
        {
            "workdir": workdir,
            "app_root": str(APP_ROOT),
            "protected_roots": protected_roots,
            "py_prefixes": [sys.prefix, sys.base_prefix],
            "net_mode": net_mode,
            "net_allowlist": list(net_allowlist or ()),
        }
    )
    Path(workdir, ".user_code.py").write_text(code, encoding="utf-8")
    runner_path = Path(workdir, ".runner.py")
    runner_path.write_text(
        _SANDBOX_BOOTSTRAP.replace("__SANDBOX_CFG__", cfg_json),
        encoding="utf-8",
    )

    preexec = None
    if sys.platform.startswith("linux"):
        def preexec():  # noqa: ANN001, ANN202
            try:
                import resource

                resource.setrlimit(resource.RLIMIT_AS, (2048 * 1024 * 1024, 2048 * 1024 * 1024))
                resource.setrlimit(resource.RLIMIT_CPU, (timeout + 2, timeout + 2))
                resource.setrlimit(resource.RLIMIT_FSIZE, (64 * 1024 * 1024, 64 * 1024 * 1024))
            except Exception:  # noqa: BLE001
                pass

    try:
        proc = subprocess.run(  # nosec B603
            [sys.executable, "-B", str(runner_path)],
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
