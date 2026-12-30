import asyncio
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest
from mcp import Client, StdioServerParameters

from backstep import hook
from backstep.core import Backstep, BackstepError

from .conftest import URL, state

HERE = Path(__file__).parent
BIN = str(Path(sys.executable).parent / "backstep")


@pytest.fixture
def project(db, tmp_path, monkeypatch):
    root = tmp_path / "shop"
    root.mkdir()
    (root / "app.py").write_text("a = 1\nb = 2\nc = 3\nd = 4\ne = 5\n")
    url = URL.rsplit("/", 1)[0] + "/" + db.name_
    monkeypatch.setenv("BACKSTEP_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setenv("FAKE_OUT", str(tmp_path / "sent.txt"))
    (root / "backstep.toml").write_text(f'''database = "$DATABASE_URL"
[servers.fake]
command = "{sys.executable}"
args = ["{HERE}/fake_mail.py"]
[tools."fake.send_email"]
hold = 1.5
[tools."fake.create_issue"]
undo = "close_issue"
undo_args = {{ id = "$reply.id" }}
''')
    monkeypatch.chdir(root)
    bs = Backstep(root)
    bs.install_engine()
    bs.sent = lambda: Path(os.environ["FAKE_OUT"]).read_text().split("\n")[:-1] if Path(os.environ["FAKE_OUT"]).exists() else []
    return bs


def tree(bs):
    return bs.files.snapshot()


def test_files_and_rows_move_together(project, db):
    before, rows = tree(project), state(db)
    r = project.shell('rm app.py; mkdir x; echo hi > x/y; psql -q "$DATABASE_URL" -c "delete from customers; update audit set msg = 1"')
    assert r["changed"]["rows"]["public.customers"] == {"deleted": 20} and r["changed"]["files"]["deleted"] == ["app.py"]
    assert project.undo([r["action"]])["ok"] and tree(project) == before and state(db) == rows


def test_a_conflict_on_either_side_moves_neither(project, db):
    r = project.shell('perl -pi -e s/1/9/ app.py; psql -q "$DATABASE_URL" -c "update customers set balance = 0"')
    db.execute("update customers set balance = 7 where id = 1")
    now = tree(project)
    u = project.undo([r["action"]])
    assert not u["ok"] and u["conflicts"][0]["table"] == "public.customers" and tree(project) == now
    db.execute("update customers set balance = 0 where id = 1")
    (project.root / "app.py").write_text("a = 7\nb = 2\nc = 3\nd = 4\ne = 5\n")
    u = project.undo([r["action"]])
    assert not u["ok"] and u["conflicts"][0]["file"] == "app.py" and float(db.execute("select sum(balance) from customers").fetchone()[0]) == 0
    assert project.undo([r["action"]], "keep")["ok"] and float(db.execute("select balance from customers where id = 2").fetchone()[0]) == 2.2


def test_a_failed_file_write_leaves_the_database_alone(project, db, monkeypatch):
    r = project.shell('rm app.py; psql -q "$DATABASE_URL" -c "delete from orders"')
    real, calls = project.files.apply, []

    def broken(now, want):
        calls.append(1)
        if len(calls) == 1:
            raise OSError("disk full")
        return real(now, want)
    monkeypatch.setattr(project.files, "apply", broken)
    with pytest.raises(BackstepError, match="disk full"):
        project.undo([r["action"]])
    assert db.execute("select count(*) from orders").fetchone()[0] == 0 and project.get(r["action"])["status"] == "done"
    assert project.undo([r["action"]])["ok"] and db.execute("select count(*) from orders").fetchone()[0] == 40


def test_untracked_drop_is_stopped(project, db):
    r = project.shell('psql "$DATABASE_URL" -c "drop table orders cascade"')
    assert "Backstep stopped this" in r["output"] and "backstep sql" in r["output"]
    assert "stopped" in project.shell('psql "$DATABASE_URL" -c "alter table audit alter column msg type int using 1"')["output"]
    assert "stopped" not in project.shell('psql "$DATABASE_URL" -c "create temp table z (a int); drop table z"')["output"]
    db.execute("drop table audit")                              # people, on their own connections, are not affected
    assert project.sql("drop table orders cascade")["ran"]


def test_sql_reads_and_errors(project):
    assert project.sql("select id, name from customers order by id limit 2")["rows"] == [[1, "c1"], [2, "c2"]]
    with pytest.raises(BackstepError, match="does not exist"):
        project.sql("select * from nope")
    with pytest.raises(BackstepError, match="violates"):
        project.sql("insert into customers (id, name) values (1, 'x')")
    assert project.history() == []


def test_undo_of_undo_of_undo_keeps_the_log_straight(project):
    a = project.shell("echo x > new")["action"]
    status = lambda: {h["id"]: h["status"] for h in project.history()}  # noqa: E731
    b = project.undo([a])["action"]
    c = project.undo([b])["action"]
    assert status()[a] == "done" and (project.root / "new").exists()
    project.undo([c])
    assert status()[a] == "undone" and status()[b] == "done" and not (project.root / "new").exists()
    with pytest.raises(BackstepError, match="already undone"):
        project.undo([a])


def test_forget_frees_space_but_keeps_the_rest(project):
    old = project.shell("head -c 300000 /dev/urandom > big; rm big; echo 1 > keep")["action"]
    project.log.execute("update actions set at = at - 90 * 86400")
    new = project.shell("echo 2 > keep")["action"]
    assert project.forget(30) == 1
    with pytest.raises(BackstepError):
        project.get(old)
    assert project.undo([new])["ok"] and (project.root / "keep").read_text() == "1\n"


# ---------------------------------------------------------------- MCP

def mcp(project, script):
    async def go():
        async with Client(StdioServerParameters(command=BIN, args=["mcp"], env=dict(os.environ), cwd=str(project.root))) as c:
            async def call(name, **args):
                r = await c.call_tool(name, args)
                text = r.content[0].text
                try:
                    return json.loads(text)
                except ValueError:
                    return ("ERROR " if r.is_error else "") + text
            return await script(c, call)
    return asyncio.run(go())


def test_an_agent_wrecks_and_repairs(project, db):
    before = state(db)

    async def script(c, call):
        names = {t.name for t in (await c.list_tools()).tools}
        assert {"run_command", "sql", "preview_sql", "history", "undo", "fake_send_email", "fake_inbox"} <= names
        look = await call("preview_sql", query="delete from customers where id > 3")
        assert look["would_change"] == {"public.customers": {"deleted": 17}, "public.orders": {"deleted": 34}}
        a = await call("sql", query="delete from customers where id > 3", why="Clean up")
        b = await call("run_command", command="rm app.py")
        assert [h["id"] for h in await call("history")] == [b["action"], a["action"]]
        assert "Only a person" in await call("undo", actions=[a["action"]], mode="force")
        assert "no action #99" in await call("undo", actions=[99])
        return await call("undo", actions=[a["action"], b["action"]])
    assert mcp(project, script)["ok"] and state(db) == before and (project.root / "app.py").exists()


def test_held_mail_cancelled_in_time_is_never_sent(project):
    async def script(c, call):
        a = await call("fake_send_email", to="all@customers", body="oops")
        b = await call("fake_send_email", to="boss", body="fine")
        assert a["status"] == "waiting" and project.sent() == []
        r = await call("undo", actions=[a["action"]])
        await asyncio.sleep(2)
        late = await call("undo", actions=[b["action"]])
        return r, late
    r, late = mcp(project, script)
    assert r["calls"] == ["fake.send_email was never sent"] and project.sent() == ["mail boss"]
    assert not late["ok"] and late["conflicts"][0]["why"] == "it was already sent and has no reverse"


def test_held_mail_still_goes_out_when_the_agent_leaves(project):
    async def script(c, call):
        await call("fake_send_email", to="boss", body="report")
    mcp(project, script)
    for _ in range(100):
        if project.sent():
            break
        time.sleep(0.1)
    assert project.sent() == ["mail boss"]


def test_mail_overdue_after_a_crash_is_not_sent_late(project):
    project.log.execute("insert into actions (id, at, actor, tool, summary, status) values (900, 0, 'agent', 'fake.send_email', '', 'done')")
    project.log.execute("insert into calls (action, server, tool, args, undo_args, state, due) values (900, 'fake', 'send_email', '{}', '{}', 'held', ?)", (time.time() - 3600,))
    subprocess.run([BIN, "outbox"], check=True)
    assert project.sent() == [] and project.history()[0]["call"]["state"] == "failed"


def test_reversible_calls_are_reversed_and_others_admit_it(project):
    async def script(c, call):
        assert "3 new" in await call("fake_inbox")
        await call("fake_create_issue", title="bug")
        await call("fake_charge_card", amount=500)
        hist = await call("history")
        ticket = next(h for h in hist if "issue" in h["tool"])["id"]
        card = next(h for h in hist if "charge" in h["tool"])["id"]
        return len(hist), await call("undo", actions=[ticket]), await call("undo", actions=[card])
    n, ok, no = mcp(project, script)
    assert n == 2 and ok["calls"] == ["fake.create_issue was reversed with close_issue"]
    assert not no["ok"] and project.sent() == ["open bug", "charge 500", "close 41"]


# ---------------------------------------------------------------- Claude Code hooks (events as documented; not run inside Claude Code)

def fire(project, **event):
    subprocess.run([BIN, "hook"], input=json.dumps({"session_id": "s1", "cwd": str(project.root), **event}), text=True, check=True, capture_output=True)


def test_claude_code_session(project, db, tmp_path, monkeypatch):
    before, rows, env = tree(project), state(db), tmp_path / "env.sh"
    monkeypatch.setenv("CLAUDE_ENV_FILE", str(env))
    fire(project, hook_event_name="SessionStart", source="startup")
    for i, (tool, given, does) in enumerate([
        ("Edit", {"file_path": "app.py"}, "perl -pi -e s/a/A/ app.py"),
        ("Bash", {"command": "clean.sh", "description": "Clean old data"}, 'rm app.py; psql -q "$DATABASE_URL" -c "truncate customers cascade"'),
        ("Bash", {"command": "ls"}, "ls")]):
        fire(project, hook_event_name="PreToolUse", tool_name=tool, tool_input=given, tool_use_id=f"t{i}")
        subprocess.run(f". {env}; {does}", shell=True, cwd=project.root, check=True, capture_output=True)
        fire(project, hook_event_name="PostToolUse", tool_name=tool, tool_input=given, tool_use_id=f"t{i}", tool_response={})
    db.execute("insert into customers (id, name) values (5000, 'a real customer')")     # outside any tool call: not the agent's
    h = project.history()
    assert [(x["tool"], x["who"]) for x in h] == [("Bash", "Claude"), ("Edit", "Claude")]      # `ls` changed nothing and is not listed
    assert h[0]["result"]["rows"]["public.orders"] == {"deleted": 40}
    assert project.undo([x["id"] for x in h])["ok"] and tree(project) == before
    db.execute("delete from customers where id = 5000")
    assert state(db) == rows


def before_tool(project, key, command, **more):
    fire(project, hook_event_name="PreToolUse", tool_name="Bash", tool_input={"command": command}, tool_use_id=key, **more)


def after_tool(project, key, command, **more):
    fire(project, hook_event_name="PostToolUse", tool_name="Bash", tool_input={"command": command}, tool_use_id=key, tool_response={}, **more)


def test_plain_undo_never_brings_the_damage_back(project):
    (project.root / "b").write_text("b")
    project.shell("rm app.py")
    project.shell("rm b")
    undo = lambda: subprocess.run([BIN, "undo"], text=True, capture_output=True)  # noqa: E731
    assert undo().returncode == 0 and (project.root / "b").exists() and not (project.root / "app.py").exists()
    assert undo().returncode == 0 and (project.root / "b").exists() and (project.root / "app.py").exists()
    last = undo()
    assert last.returncode == 1 and "Nothing to undo" in last.stderr and (project.root / "app.py").exists()
    redo = next(h["id"] for h in project.history() if h["kind"] == "undo")
    assert project.undo([redo])["ok"] and not (project.root / "app.py").exists()          # asked for by number, it is still a redo


def test_an_agents_own_undo_command_is_not_listed_twice(project, db):
    before, rows = tree(project), state(db)
    a = project.shell('rm app.py; psql -q "$DATABASE_URL" -c "delete from customers"')["action"]
    before_tool(project, "u1", f"backstep undo {a}; echo hi > more")
    subprocess.run(f"{BIN} undo {a}; echo hi > more", shell=True, check=True, capture_output=True)
    after_tool(project, "u1", f"backstep undo {a}; echo hi > more")
    undid, mine = sorted(project.history(2), key=lambda h: h["kind"], reverse=True)
    assert undid["kind"] == "undo" and mine["result"]["files"] == {"created": ["more"]}    # what else the command did is still on record
    assert project.undo([mine["id"]])["ok"] and tree(project) == before and state(db) == rows
    b = project.shell("rm app.py")["action"]
    before_tool(project, "u2", f"backstep undo {b}")
    subprocess.run([BIN, "undo", str(b)], check=True, capture_output=True)
    after_tool(project, "u2", f"backstep undo {b}")
    assert [h["kind"] for h in project.history(2)] == ["undo", "act"] and project.history(2)[1]["id"] == b


@pytest.mark.parametrize("end", ["Stop", "Interrupt", "SessionEnd"])
def test_a_refused_command_is_closed_when_the_turn_ends(project, end):
    before_tool(project, "ok", "echo 1 > one")
    before_tool(project, "no", "rm -rf /")                      # refused: Claude Code sends nothing more about it
    (project.root / "one").write_text("1")
    after_tool(project, "ok", "echo 1 > one")
    before_tool(project, "ok2", "rm app.py")
    (project.root / "app.py").unlink()
    after_tool(project, "ok2", "rm app.py")
    first = next(h["id"] for h in project.history() if h["summary"] == "rm app.py")
    project.undo([first])
    assert [h["summary"] for h in project.history() if h["status"] == "open"] == ["rm -rf /"]
    fire(project, hook_event_name=end)
    assert [h["summary"] for h in project.history()] == [f"Undid #{first}", "rm app.py", "echo 1 > one"]
    assert project.log.execute("select count(*) from pending").fetchone()[0] == 0


def test_an_interrupted_command_keeps_what_it_did(project, db, tmp_path, monkeypatch):
    before, rows, env = tree(project), state(db), tmp_path / "env.sh"
    monkeypatch.setenv("CLAUDE_ENV_FILE", str(env))
    fire(project, hook_event_name="SessionStart", source="startup")
    before_tool(project, "cut", "wreck.sh")
    subprocess.run(f'. {env}; rm app.py; psql -q "$DATABASE_URL" -c "delete from orders"', shell=True, cwd=project.root, check=True, capture_output=True)
    fire(project, hook_event_name="Interrupt", reason="user_interrupt")
    h = project.history()
    assert len(h) == 1 and h[0]["status"] == "done" and h[0]["result"]["files"] == {"deleted": ["app.py"]} and h[0]["result"]["rows"] == {"public.orders": {"deleted": 40}}
    assert project.undo([h[0]["id"]])["ok"] and tree(project) == before and state(db) == rows


def test_a_helper_agent_still_at_work_is_left_alone(project):
    before_tool(project, "h1", "rm app.py", agent_id="helper")
    fire(project, hook_event_name="Stop")
    assert project.history()[0]["status"] == "open"
    (project.root / "app.py").unlink()
    after_tool(project, "h1", "rm app.py", agent_id="helper")
    assert project.history()[0]["result"]["files"] == {"deleted": ["app.py"]}
    before_tool(project, "h2", "refused", agent_id="helper")
    fire(project, hook_event_name="SubagentStop", agent_id="helper")
    assert len(project.history()) == 1


def test_a_log_from_an_older_version_still_opens(project):
    a = project.shell("rm app.py")["action"]
    for column in ("actions drop column ended", "pending drop column session", "pending drop column agent"):
        project.log.execute(f"alter table {column}")
    again = Backstep(project.root)
    assert again.history()[0]["id"] == a and again.undo([a])["ok"] and (project.root / "app.py").exists()
    before_tool(project, "x", "ls")
    fire(project, hook_event_name="Stop")
    assert [h["kind"] for h in again.history()] == ["undo", "act"]


def test_hook_never_blocks(project):
    p = subprocess.run([BIN, "hook"], input="not json", text=True, capture_output=True)
    assert p.returncode == 1 and "could not record" in p.stderr      # 2 would block Claude


def test_files_are_still_recorded_when_the_database_is_down(project, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://nobody@localhost:1/none")
    fire(project, hook_event_name="PreToolUse", tool_name="Bash", tool_input={"command": "rm app.py"}, tool_use_id="d1")
    (project.root / "app.py").unlink()
    fire(project, hook_event_name="PostToolUse", tool_name="Bash", tool_input={"command": "rm app.py"}, tool_use_id="d1")
    assert project.undo([project.history()[0]["id"]])["ok"] and (project.root / "app.py").exists()


def test_the_demo_runs_the_same_engine():
    assert (HERE.parent / "demo/engine.txt").read_text() == (HERE.parent / "backstep/engine.sql").read_text()


def test_init_adds_hooks_once_and_keeps_yours(project):
    s = project.root / ".claude/settings.json"
    s.parent.mkdir()
    s.write_text('{"model": "x", "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "mine.sh"}]}]}}')
    for _ in range(2):
        subprocess.run([BIN, "init", "--claude"], check=True, capture_output=True)
    got = json.loads(s.read_text())
    assert got["model"] == "x" and len(got["hooks"]["PreToolUse"]) == 2 and got["hooks"]["PreToolUse"][0]["hooks"][0]["command"] == "mine.sh"
    assert set(hook.settings()) <= set(got["hooks"])


def test_ui_only_answers_its_own_page(project):
    a = project.shell("rm app.py")["action"]
    p = subprocess.Popen([BIN, "ui", "--port", "4799"], stdout=subprocess.DEVNULL)

    def ask(path, body=None, **headers):
        try:
            return urllib.request.urlopen(urllib.request.Request("http://127.0.0.1:4799" + path, body and json.dumps(body).encode(), headers), timeout=5).read()
        except urllib.error.HTTPError as e:
            return e.code
    try:
        for _ in range(50):
            try:
                ask("/api/history")
                break
            except OSError:
                time.sleep(0.1)
        assert ask("/api/history", Host="evil.example") == 403 and ask("/api/undo", {"ids": [a]}) == 403
        assert json.loads(ask("/api/undo", {"ids": [a]}, **{"X-Backstep": "1"}))["ok"] and (project.root / "app.py").exists()
    finally:
        p.terminate()
