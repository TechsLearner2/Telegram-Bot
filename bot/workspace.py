"""Persistent per-user workspace with path-safety guarantees, chunk paging & search.

Each Telegram user gets their own directory under WORKSPACE_DIR, which survives
across conversations and restarts. All file tools resolve paths strictly inside
that directory — path traversal is rejected.
"""
from __future__ import annotations

import os
import re
import shutil
from pathlib import Path

_NESTED_QUANTIFIER_RE = re.compile(r"\([^()]*[+*][^()]*\)\s*[+*?{]")


class Workspace:
    def __init__(self, root: Path, user_id: int) -> None:
        self.root = (Path(root) / str(int(user_id))).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.root, 0o700)
        except OSError:
            pass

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

    def write_bytes(self, relative: str, data: bytes) -> str:
        path = self.resolve(relative)
        if path == self.root or path.is_dir():
            raise ValueError("Refusing to overwrite a directory.")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return str(path.relative_to(self.root))

    def _readable_target(self, path: Path) -> Path:
        """If `path` is a binary upload with an `.extracted.txt` sidecar, read that."""
        sidecar = path.with_name(path.name + ".extracted.txt")
        if sidecar.is_file():
            return sidecar
        return path

    def read(self, relative: str, offset: int = 0, max_chars: int = 20_000) -> str:
        path = self.resolve(relative)
        if not path.is_file():
            raise ValueError(f"No such file: {relative}")
        target = self._readable_target(path)
        text = target.read_text(encoding="utf-8", errors="replace")
        total = len(text)
        offset = max(0, int(offset))
        max_chars = max(500, min(int(max_chars), 40_000))
        chunk = text[offset : offset + max_chars]
        if offset > 0 or offset + max_chars < total:
            end_pos = min(total, offset + max_chars)
            return (
                f"[Showing chars {offset:,}–{end_pos:,} of {total:,} from {relative}]\n"
                f"{chunk}\n"
                f"[End of slice — call workspace_read with offset={end_pos} to continue]"
            )
        return chunk

    def search(self, query: str, relative: str = "", max_hits: int = 25) -> str:
        query = (query or "").strip()
        if not query:
            raise ValueError("Empty search query.")
        if len(query) > 200 or _NESTED_QUANTIFIER_RE.search(query):
            pattern = re.compile(re.escape(query[:200]), re.IGNORECASE)
        else:
            try:
                pattern = re.compile(query, re.IGNORECASE)
            except re.error:
                pattern = re.compile(re.escape(query), re.IGNORECASE)

        if relative.strip():
            p = self.resolve(relative)
            if not p.exists():
                raise ValueError(f"No such path: {relative}")
            candidates = [self._readable_target(p)] if p.is_file() else sorted(p.rglob("*"))
        else:
            candidates = sorted(self.root.rglob("*"))

        hits: list[str] = []
        seen: set[Path] = set()
        for fpath in candidates:
            if fpath.is_symlink() or not fpath.is_file():
                continue
            target = self._readable_target(fpath)
            if target.is_symlink() or target in seen:
                continue
            seen.add(target)
            # Display clean original path name if reading a sidecar
            disp_name = str(target.relative_to(self.root)).removesuffix(".extracted.txt")
            try:
                raw = target.read_bytes()
                if b"\x00" in raw[:4096]:
                    continue
                lines = raw.decode("utf-8", errors="replace").splitlines()
            except Exception:  # noqa: BLE001
                continue

            for idx, line in enumerate(lines):
                if pattern.search(line[:4096]):
                    ctx_start = max(0, idx - 1)
                    ctx_end = min(len(lines), idx + 2)
                    snippet = "\n".join(
                        f"  L{n + 1}: {lines[n][:220]}" for n in range(ctx_start, ctx_end)
                    )
                    hits.append(f"📄 {disp_name} (line {idx + 1}):\n{snippet}")
                    if len(hits) >= max_hits:
                        return "\n\n".join(hits) + f"\n\n… [stopped at {max_hits} matches]"

        return "\n\n".join(hits) if hits else f"No matches found for {query!r}."

    def list(self) -> list[str]:
        entries: list[str] = []
        for path in sorted(self.root.rglob("*")):
            if path.name.endswith(".extracted.txt"):
                continue  # hide internal text-cache sidecars from listing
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
        sidecar = path.with_name(path.name + ".extracted.txt")
        if path.is_dir():
            shutil.rmtree(path)
        elif path.exists():
            path.unlink()
            sidecar.unlink(missing_ok=True)
        else:
            raise ValueError(f"No such file: {relative}")
        return str(path.relative_to(self.root))

    def usage(self) -> tuple[int, int]:
        """(file count, total bytes) — excluding sidecars."""
        files = [
            p for p in self.root.rglob("*")
            if p.is_file() and not p.name.endswith(".extracted.txt")
        ]
        return len(files), sum(p.stat().st_size for p in files)
