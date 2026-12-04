"""Persistent per-user workspace with path-safety guarantees.

Each Telegram user gets their own directory under WORKSPACE_DIR, which survives
across conversations and restarts. All file tools resolve paths strictly inside
that directory — path traversal is rejected.
"""
from __future__ import annotations

import os
import shutil
from pathlib import Path


class Workspace:
    def __init__(self, root: Path, user_id: int) -> None:
        self.root = (Path(root) / str(user_id)).resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    # ── Path safety ──────────────────────────────────────────
    def resolve(self, relative: str) -> Path:
        """Resolve a user-supplied path, refusing anything outside the workspace."""
        relative = (relative or "").strip().lstrip("/\\")
        candidate = (self.root / relative).resolve()
        if candidate != self.root and self.root not in candidate.parents:
            raise ValueError("Path escapes the workspace.")
        return candidate

    # ── File operations ──────────────────────────────────────
    def write(self, relative: str, content: str) -> str:
        path = self.resolve(relative)
        if path == self.root or path.is_dir():
            raise ValueError("Refusing to overwrite a directory.")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return str(path.relative_to(self.root))

    def read(self, relative: str, max_chars: int = 20_000) -> str:
        path = self.resolve(relative)
        if not path.is_file():
            raise ValueError(f"No such file: {relative}")
        text = path.read_text(encoding="utf-8", errors="replace")
        if len(text) > max_chars:
            text = text[:max_chars] + f"\n…[truncated, {len(text):,} chars total]"
        return text

    def list(self) -> list[str]:
        entries: list[str] = []
        for path in sorted(self.root.rglob("*")):
            rel = path.relative_to(self.root)
            if path.is_dir():
                entries.append(f"{rel}/")
            else:
                size = path.stat().st_size
                entries.append(f"{rel} ({size:,} bytes)")
        return entries

    def delete(self, relative: str) -> str:
        path = self.resolve(relative)
        if path == self.root:
            raise ValueError("Refusing to delete the workspace root.")
        if path.is_dir():
            shutil.rmtree(path)
        elif path.exists():
            path.unlink()
        else:
            raise ValueError(f"No such file: {relative}")
        return str(path.relative_to(self.root))

    def usage(self) -> tuple[int, int]:
        """(file count, total bytes) — handy for quotas later."""
        files = [p for p in self.root.rglob("*") if p.is_file()]
        return len(files), sum(p.stat().st_size for p in files)
