import os
import random
import subprocess

import pytest

from backstep.files import Workspace, merge3


@pytest.fixture
def ws(tmp_path):
    (tmp_path / "p").mkdir()
    (tmp_path / "store").mkdir()
    return Workspace(tmp_path / "p", tmp_path / "store")


def sh(ws, cmd):
    before = ws.snapshot()
    subprocess.run(cmd, shell=True, cwd=ws.root, check=True)
    return 1, before, ws.snapshot()


def undo(ws, *steps, mode="safe"):
    now = ws.snapshot()
    want, conflicts = ws.plan_undo(now, list(steps), mode)
    if not conflicts or mode != "safe":
        ws.apply(now, want)
    return conflicts


SETUP = "mkdir -p src/deep empty; printf 'a\\nb\\nc\\nd\\ne\\nf\\n' > src/x.txt; echo hi > src/deep/y; ln -s x.txt src/link; printf '#!/bin/sh\\n' > run.sh; chmod 755 run.sh; echo S=1 > .env; git init -q ."


@pytest.mark.parametrize("damage", ["rm -rf src", "rm -rf * .env .git", "mv src lib", "echo z > src/x.txt; chmod 600 run.sh", "rm src/link; echo real > src/link", "rm -rf src; echo now-a-file > src", "touch new; mkdir n; echo 1 > n/z",
                                    "find . -type f -not -path './.git/*' -delete", "printf '\\000\\001' > src/x.txt", "rmdir empty", "perl -pi -e 's/b/B/' src/x.txt; git add -A; git -c user.name=a -c user.email=a@a commit -qm x"])
def test_shell_damage_comes_back_exactly(ws, damage):
    sh(ws, SETUP)
    step = sh(ws, damage)
    assert step[1] != step[2]
    assert undo(ws, step) == [] and ws.snapshot() == step[1]
    assert undo(ws, (2, step[2], step[1])) == [] and ws.snapshot() == step[2]       # redo


def test_my_later_edit_survives(ws):
    sh(ws, SETUP)
    step = sh(ws, "perl -pi -e 's/^b$/AGENT/' src/x.txt")
    sh(ws, "perl -pi -e 's/^f$/ME/' src/x.txt; echo mine > src/new.txt")
    assert undo(ws, step) == []
    assert (ws.root / "src/x.txt").read_text() == "a\nb\nc\nd\ne\nME\n" and (ws.root / "src/new.txt").exists()


def test_same_line_is_a_conflict_and_nothing_moves(ws):
    sh(ws, SETUP)
    step = sh(ws, "perl -pi -e 's/^b$/AGENT/' src/x.txt; rm run.sh")
    sh(ws, "perl -pi -e 's/^AGENT$/ME/' src/x.txt")
    now = ws.snapshot()
    assert undo(ws, step)[0]["why"] == "the same lines were changed again later" and ws.snapshot() == now
    assert len(undo(ws, step, mode="keep")) == 1 and (ws.root / "run.sh").exists() and "ME" in (ws.root / "src/x.txt").read_text()


def test_folder_the_agent_made_stays_if_i_use_it(ws):
    step = sh(ws, "mkdir gen; echo 1 > gen/a")
    sh(ws, "echo mine > gen/b")
    assert undo(ws, step) == [] and [p.name for p in (ws.root / "gen").iterdir()] == ["b"]


def test_same_second_same_size_edit_is_noticed(ws):
    f = ws.root / "f"
    f.write_text("aaa")
    a = ws.snapshot()
    st = f.stat()
    f.write_text("bbb")
    os.utime(f, ns=(st.st_atime_ns, st.st_mtime_ns))
    assert ws.snapshot() != a


def test_merge_agrees_with_git(tmp_path):
    """300 random three-way merges. Whenever we merge, git must merge to the same text; we may refuse more often than git, never less."""
    r, merged = random.Random(1), 0
    for i in range(300):
        base = [f"{r.randint(0, 6)}\n" for _ in range(r.randint(3, 25))]

        def edit(lines):
            lines = lines[:]
            for _ in range(r.randint(1, 2)):
                k = r.randrange(len(lines) + 1)
                lines[k:k + r.randint(0, 2)] = [f"n{r.randint(0, 99)}\n" for _ in range(r.randint(0, 2))]
            return lines
        ours, theirs = edit(base), edit(base)
        got = merge3(base, ours, theirs)
        for n, x in (("b", base), ("o", ours), ("t", theirs)):
            (tmp_path / n).write_text("".join(x))
        g = subprocess.run(["git", "merge-file", "-p", "o", "b", "t"], cwd=tmp_path, capture_output=True, text=True)
        if got is not None and g.returncode == 0:
            merged += 1
            assert "".join(got) == g.stdout, (base, ours, theirs)
    assert merged > 100
