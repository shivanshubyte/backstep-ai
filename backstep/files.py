"""File snapshots and file undo. Content-addressed like git, but independent of it: untracked, ignored and .git files count too."""
import hashlib
import json
import os
import stat
import tempfile
import time
import zlib
from difflib import SequenceMatcher
from fnmatch import fnmatch
from pathlib import Path

DEFAULT_IGNORE = ["node_modules", ".venv", "venv", "__pycache__", ".DS_Store", ".next", ".cache"]
MAX_FILE = 100 * 2**20

# A tree is {relative path: [kind, mode, content id]} with kind f (file), d (directory), l (symlink), x (too big to keep).
Tree = dict[str, list]


class Blobs:
    def __init__(self, folder: Path):
        self.dir = folder / "blobs"
        self.dir.mkdir(parents=True, exist_ok=True, mode=0o700)

    def put(self, data: bytes) -> str:
        key = hashlib.sha256(data).hexdigest()
        path = self.dir / key[:2] / key[2:]
        if not path.exists():
            path.parent.mkdir(exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=path.parent)
            with os.fdopen(fd, "wb") as f:
                f.write(zlib.compress(data, 1))
            os.replace(tmp, path)
        return key

    def get(self, key: str) -> bytes:
        return zlib.decompress((self.dir / key[:2] / key[2:]).read_bytes())

    def put_tree(self, tree: Tree) -> str:
        return self.put(json.dumps(tree, sort_keys=True).encode())

    def get_tree(self, key: str) -> Tree:
        return json.loads(self.get(key))


class Workspace:
    def __init__(self, root: Path, store: Path, ignore=None):
        self.root, self.blobs = Path(root).resolve(), Blobs(store)
        self.ignore = DEFAULT_IGNORE if ignore is None else ignore
        self.cache_file = store / "stat-cache.json"

    def snapshot(self) -> Tree:
        """The whole folder. Unchanged files are recognised by size and time and not read again."""
        try:
            old = json.loads(self.cache_file.read_text())
        except (OSError, ValueError):
            old = {}
        cache, tree, began = {}, {}, time.time_ns()
        stack = [""]
        while stack:
            rel_dir = stack.pop()
            try:
                entries = list(os.scandir(self.root / rel_dir))
            except (PermissionError, FileNotFoundError):
                continue
            for e in entries:
                if any(fnmatch(e.name, p) for p in self.ignore):
                    continue
                rel = f"{rel_dir}/{e.name}" if rel_dir else e.name
                try:
                    st = e.stat(follow_symlinks=False)
                    if stat.S_ISLNK(st.st_mode):
                        tree[rel] = ["l", 0, os.readlink(e.path)]
                    elif stat.S_ISDIR(st.st_mode):
                        tree[rel] = ["d", stat.S_IMODE(st.st_mode), ""]
                        stack.append(rel)
                    elif stat.S_ISREG(st.st_mode):
                        mode = stat.S_IMODE(st.st_mode)
                        if st.st_size > MAX_FILE:
                            tree[rel] = ["x", mode, f"{st.st_size}:{st.st_mtime_ns}"]
                            continue
                        sig = [st.st_size, st.st_mtime_ns, st.st_ino, st.st_ctime_ns]
                        known = old.get(rel)
                        # A file written in the same instant as the last snapshot could change again without its time moving: read it.
                        if known and known[0] == sig and st.st_mtime_ns < known[2] - 2 * 10**9:
                            key = known[1]
                        else:
                            key = self.blobs.put(Path(e.path).read_bytes())
                        cache[rel] = [sig, key, began]
                        tree[rel] = ["f", mode, key]
                except (FileNotFoundError, PermissionError):
                    continue            # vanished or unreadable while we looked
        tmp = self.cache_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(cache))
        os.replace(tmp, self.cache_file)
        return tree

    def apply(self, now: Tree, want: Tree):
        """Turn the folder from `now` into `want`. Each file is replaced atomically."""
        for rel in sorted(set(now) - set(want), reverse=True):        # children before parents
            path = self.root / rel
            if now[rel][0] == "d":
                try:
                    path.rmdir()
                except OSError:
                    pass                                              # holds ignored files: leave it
            else:
                path.unlink(missing_ok=True)
        for rel in sorted(want):
            if now.get(rel) == want[rel]:
                continue
            kind, mode, content = want[rel]
            path = self.root / rel
            if rel in now and now[rel][0] != kind and not (now[rel][0] in "fx" and kind in "fx"):
                path.rmdir() if now[rel][0] == "d" else path.unlink(missing_ok=True)
            if kind == "d":
                path.mkdir(exist_ok=True)
                os.chmod(path, mode)
            elif kind == "l":
                path.unlink(missing_ok=True)
                path.symlink_to(content)
            elif kind == "f":
                path.parent.mkdir(parents=True, exist_ok=True)
                fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".backstep-")
                with os.fdopen(fd, "wb") as f:
                    f.write(self.blobs.get(content))
                os.chmod(tmp, mode)
                os.replace(tmp, path)

    def plan_undo(self, now: Tree, steps: list[tuple[int, Tree, Tree]], mode: str) -> tuple[Tree, list[dict]]:
        """Work out, without touching the disk, what the folder looks like with these (id, before, after) steps taken out.
        Newest step first. Edits made by others since are merged, not overwritten."""
        out, conflicts = dict(now), []
        for step, before, after in steps:
            for rel in sorted(set(before) | set(after)):
                b, a, c = before.get(rel), after.get(rel), out.get(rel)
                if a == b or c == b:
                    continue
                if c == a or mode == "force":
                    new = b
                else:
                    new, why = self._merge(b, a, c)
                    if why:
                        conflicts.append({"file": rel, "why": why, "undoing": step})
                        continue
                if new and new[0] == "x":
                    conflicts.append({"file": rel, "why": f"it was over {MAX_FILE // 2**20} MB, so no copy was kept", "undoing": step})
                elif new is None:
                    out.pop(rel, None)
                else:
                    out[rel] = new
        for rel in list(out):                                         # a file someone added keeps its folder
            parent = os.path.dirname(rel)
            while parent and parent not in out:
                out[parent] = now.get(parent) or ["d", 0o755, ""]
                parent = os.path.dirname(parent)
        return out, conflicts

    def _merge(self, before, after, current):
        if after and current and before and after[0] == current[0] == before[0] == "d":
            return before, None
        if current is None:
            return (None, "it was deleted later") if before else (None, None)
        if before is None:
            return None, "it was edited after the agent created it"
        if after is None:
            return None, "a different file with this name exists now"
        if not after[0] == current[0] == before[0] == "f":
            return None, "it was replaced later"
        mode = before[1] if current[1] == after[1] else current[1]
        if current[2] == after[2]:
            return ["f", mode, before[2]], None
        if before[2] == after[2]:
            return ["f", mode, current[2]], None
        texts = [self.blobs.get(x[2]) for x in (after, current, before)]
        if any(b"\0" in t[:8000] for t in texts):
            return None, "it was changed again later (binary file)"
        merged = merge3(*(t.splitlines(keepends=True) for t in texts))
        if merged is None:
            return None, "the same lines were changed again later"
        return ["f", mode, self.blobs.put(b"".join(merged))], None


def merge3(base, ours, theirs):
    """Lines of `ours` with the change base -> theirs applied, or None where both changed the same or touching lines."""
    if ours == base:
        return theirs
    if theirs in (base, ours):
        return ours
    edits = []
    for side, new in enumerate((ours, theirs)):
        for tag, i1, i2, j1, j2 in SequenceMatcher(None, base, new, autojunk=False).get_opcodes():
            if tag != "equal":
                edits.append((i1, i2, side, new[j1:j2]))
    edits.sort(key=lambda e: (e[0], e[1]))
    out, pos, last = [], 0, None
    for i1, i2, side, lines in edits:
        if last and last[2] != side and i1 <= last[1]:
            if (i1, i2, lines) == (last[0], last[1], last[3]):        # both made the identical change
                continue
            return None
        out += base[pos:i1] + lines
        pos, last = i2, (i1, i2, side, lines)
    return out + base[pos:]


def changed(before: Tree, after: Tree) -> dict[str, list[str]]:
    paths = lambda f: sorted(p for p in set(before) | set(after) if f(before.get(p), after.get(p)) and (after.get(p) or before.get(p))[0] != "d")  # noqa: E731
    return {k: v for k, v in {"created": paths(lambda b, a: b is None), "deleted": paths(lambda b, a: a is None),
                              "changed": paths(lambda b, a: a and b and a != b)}.items() if v}
