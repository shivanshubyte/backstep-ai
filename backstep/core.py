"""One timeline over files, a database and outside tools."""
import contextlib
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import time
import tomllib
from pathlib import Path

from .files import Workspace, changed

SCHEMA = """
create table if not exists actions (
    id integer primary key autoincrement, at real not null, actor text not null, tool text not null, summary text not null,
    kind text not null default 'act',             -- act | undo
    status text not null default 'open',          -- open | done | undone | cancelled
    before text, after text,                      -- file trees
    db integer,                                   -- action id inside Postgres
    result text,                                  -- json: what changed, for people
    undoes text, undone_by integer,
    ended real);
create table if not exists calls (                -- calls to outside tools: emails, payments, tickets
    action integer primary key, server text, tool text, args text, undo_tool text, undo_args text,
    state text not null, due real, reply text);   -- held | sending | sent | cancelled | failed | compensated
create table if not exists pending (key text primary key, action integer, session text, agent text);
"""
ADDED = ("actions add column ended real", "pending add column session text", "pending add column agent text")      # for logs made before these existed


class BackstepError(Exception):
    pass


def project_root(start: Path | None = None) -> Path:
    here = Path(start or os.getenv("CLAUDE_PROJECT_DIR") or os.getcwd()).resolve()
    for p in (here, *here.parents):
        if (p / "backstep.toml").exists():
            return p
    return here


def expand(text: str) -> str:
    return re.sub(r"\$\{?(\w+)\}?", lambda m: os.getenv(m[1], ""), text)


class Backstep:
    def __init__(self, root: Path | None = None):
        self.root = project_root(root)
        # Outside the project, so "rm -rf *" in the project cannot take the history with it.
        home = Path(os.getenv("BACKSTEP_HOME") or Path.home() / ".backstep")
        self.dir = home / f"{self.root.name}-{hashlib.sha256(str(self.root).encode()).hexdigest()[:10]}"
        self.dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        conf = self.root / "backstep.toml"
        self.conf = tomllib.loads(conf.read_text()) if conf.exists() else {}
        self.files = Workspace(self.root, self.dir, self.conf.get("ignore"))
        self.db_url = expand(self.conf.get("database", ""))
        self.log = sqlite3.connect(self.dir / "log.db", isolation_level=None, timeout=30, check_same_thread=False)
        self.log.row_factory = sqlite3.Row
        self.log.execute("pragma journal_mode = wal")
        self.log.executescript(SCHEMA)
        for column in ADDED:
            with contextlib.suppress(sqlite3.OperationalError):
                self.log.execute(f"alter table {column}")

    @contextlib.contextmanager
    def lock(self):
        with open(self.dir / "lock", "w") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            yield

    # ------------------------------------------------------------ Postgres

    def pg(self):
        import psycopg
        if not self.db_url:
            raise BackstepError("No database is set. Add  database = \"postgresql://...\"  to backstep.toml.")
        try:
            con = psycopg.connect(self.db_url, autocommit=True, connect_timeout=10)
        except psycopg.OperationalError as e:
            raise BackstepError(f"Cannot reach the database: {str(e).splitlines()[0]}") from None
        con.execute("set client_min_messages = warning")
        return con

    def install_engine(self) -> dict:
        with self.pg() as con:
            con.execute(Path(__file__).with_name("engine.sql").read_text())
            tables = con.execute("select backstep.protect()").fetchone()[0]
            return {"new_tables": tables, "guard": con.execute("select backstep.guard()").fetchone()[0],
                    "tables": con.execute("select count(*) from backstep.user_tables()").fetchone()[0]}

    # ------------------------------------------------------------ recording actions

    def begin(self, tool: str, summary: str, actor="agent", files=True, db=True, session: str | None = None) -> int:
        dbid = None
        if db and self.db_url:
            with self.pg() as con:
                con.execute("select backstep.protect()")
                dbid = con.execute("select backstep.begin_action(%s, %s)", (actor, summary[:300])).fetchone()[0]
                if session:
                    con.execute("insert into backstep.sessions values (%s, %s) on conflict (session) do update set action = excluded.action", (session, dbid))
        with self.lock():
            before = self.files.blobs.put_tree(self.files.snapshot()) if files else None
        return self.log.execute("insert into actions (at, actor, tool, summary, before, db) values (?,?,?,?,?,?)",
                                (time.time(), actor, tool, summary, before, dbid)).lastrowid

    def finish(self, aid: int, keep=False, session: str | None = None, extra: dict | None = None, command: str | None = None) -> dict | None:
        """Close an action and describe what it changed. Actions that changed nothing are forgotten."""
        a = self.get(aid)
        result, after = dict(extra or {}), None
        if a["before"]:
            with self.lock():
                before = self.get(aid)["before"]                     # read under the lock: an undo may just have moved it
                tree = self.files.snapshot()
                after = self.files.blobs.put_tree(tree)
            if after != before:
                result["files"] = changed(self.files.blobs.get_tree(before), tree) or {"changed": ["(folders or permissions)"]}
        if a["db"]:
            with self.pg() as con:
                if session:
                    con.execute("update backstep.sessions set action = null where session = %s and action = %s", (session, a["db"]))
                rows = con.execute("select backstep.row_counts(%s, 0)", (a["db"],)).fetchone()[0]
                if rows:
                    result["rows"] = rows
                elif not result.get("schema"):
                    con.execute("delete from backstep.actions where id = %s", (a["db"],))
                    self.log.execute("update actions set db = null where id = ?", (aid,))
        if not result and not keep:
            self.log.execute("delete from actions where id = ?", (aid,))
            return None
        self.log.execute("update actions set status = 'done', ended = ?, after = ?, result = ? where id = ?", (time.time(), after, json.dumps(result | ({"command": command} if command else {})), aid))
        return {"action": aid, **result}

    def finish_unreported(self, aid: int, session: str | None = None):
        """Close an action whose end was never reported: refused by the person, or interrupted. What others recorded meanwhile is theirs."""
        with self.lock():
            a = self.get(aid)
            for r in self.log.execute("select before, after from actions where id <> ? and ended >= ? and after is not null order by ended", (aid, a["at"])).fetchall():
                self._not_by(aid, self.files.blobs.get_tree(r["before"]), self.files.blobs.get_tree(r["after"]))
        return self.finish(aid, session=session)

    def _not_by(self, aid: int, before: dict, after: dict):
        """The step before -> after happened during open action `aid` but is not its work: move its starting point past it."""
        start = self.get(aid)["before"]
        if not start:
            return
        tree = self.files.blobs.get_tree(start)
        for rel in set(before) | set(after):
            old, new = before.get(rel), after.get(rel)
            if old != new and tree.get(rel) == old:                  # otherwise the action had touched it first: keep that on record
                if new:
                    tree[rel] = new
                else:
                    tree.pop(rel, None)
        self.log.execute("update actions set before = ? where id = ?", (self.files.blobs.put_tree(tree), aid))

    def get(self, aid: int) -> sqlite3.Row:
        row = self.log.execute("select * from actions where id = ?", (aid,)).fetchone()
        if not row:
            raise BackstepError(f"There is no action #{aid}.")
        return row

    def history(self, limit=30) -> list[dict]:
        out = []
        for a in self.log.execute("select a.*, c.state, c.due, c.undo_tool from actions a left join calls c on c.action = a.id order by a.id desc limit ?", (limit,)):
            out.append({"id": a["id"], "at": a["at"], "who": a["actor"], "tool": a["tool"], "summary": a["summary"], "kind": a["kind"], "status": a["status"], "undone_by": a["undone_by"],
                        "result": json.loads(a["result"] or "{}"), "call": {"state": a["state"], "due": a["due"], "undo": a["undo_tool"]} if a["state"] else None})
        return out

    # ------------------------------------------------------------ doing things

    def env_for(self, aid: int) -> dict:
        db = self.get(aid)["db"]
        extra = {"PGOPTIONS": (os.getenv("PGOPTIONS", "") + f" -c backstep.action={db}").strip()} if db else {}
        return {**os.environ, **extra, "BACKSTEP_ACTION": str(aid)}

    def shell(self, command: str, why="", actor="agent", timeout=600) -> dict:
        aid = self.begin("shell", why or command, actor)
        try:
            p = subprocess.run(command, shell=True, cwd=self.root, env=self.env_for(aid), capture_output=True, text=True, timeout=timeout, errors="replace", stdin=subprocess.DEVNULL)
            out, code = (p.stdout + p.stderr), p.returncode
        except subprocess.TimeoutExpired as e:
            out, code = f"{(e.stdout or b'').decode(errors='replace')}\nStopped after {timeout} seconds.", -1
        done = self.finish(aid, command=command if why else None)
        return {"exit_code": code, "output": out[-20000:], "action": done and done["action"], "changed": {k: v for k, v in (done or {}).items() if k in ("files", "rows", "schema")}}

    def sql(self, query: str, why="", actor="agent", allow_loss=False) -> dict:
        import psycopg
        with self.pg() as con:
            # Reads need no undo. Postgres itself decides what a read is.
            try:
                with con.transaction():
                    con.execute("set transaction read only")
                    cur = con.execute(query)
                    if cur.description:
                        rows = cur.fetchmany(200)
                        return {"columns": [c.name for c in cur.description], "rows": [list(r) for r in rows], "more": bool(cur.fetchone())}
            except (psycopg.errors.ReadOnlySqlTransaction, psycopg.errors.ActiveSqlTransaction):
                pass
            except psycopg.Error as e:
                if not re.match(r"\s*(select|with|show|explain|table|values)\b", query, re.I):
                    pass                                            # let run() report it in the context of the real attempt
                else:
                    raise BackstepError(_pg_message(e)) from None
            aid = self.begin("sql", why or query.strip(), actor, files=False)
            dbid = self.get(aid)["db"]
            try:
                with con.transaction():
                    con.execute("select set_config('backstep.action', %s, true)", (str(dbid),))
                    r = con.execute("select backstep.run(%s, %s, %s, %s)", (query, actor, why or None, allow_loss)).fetchone()[0]
            except psycopg.Error as e:
                self.finish(aid)
                raise BackstepError(_pg_message(e)) from None
        if not r["ran"]:
            self.finish(aid)
            return {"ran": False, "cannot_undo": r["cannot_undo"], "note": "Not run: part of this could never be undone. A person can run it with: backstep sql --allow-loss"}
        done = self.finish(aid, extra={"schema": r["schema"]} if r["schema"] else None, command=query if why else None)
        return {"ran": True, "action": done and done["action"], "rows": r["rows"], "schema": r["schema"]}

    def preview(self, query: str) -> dict:
        import psycopg
        with self.pg() as con:
            try:
                r = con.execute("select backstep.preview(%s)", (query,)).fetchone()[0]
            except psycopg.Error as e:
                raise BackstepError(_pg_message(e)) from None
        return {"would_change": r["rows"], "schema": r["schema"], "could_not_be_undone": r["cannot_undo"]}

    # ------------------------------------------------------------ undo

    def undo(self, ids: list[int], mode="safe", actor="you", compensate=None) -> dict:
        """Take these actions out of the world. `safe`: all or nothing. Files, rows and outside calls move together."""
        with self.lock():
            rows = [self.get(i) for i in sorted(set(ids), reverse=True)]
            for r in rows:
                if r["status"] in ("undone", "cancelled"):
                    raise BackstepError(f"#{r['id']} is already undone.")
                if r["status"] == "open":
                    raise BackstepError(f"#{r['id']} is still running.")
            calls = [self.log.execute("select * from calls where action = ?", (r["id"],)).fetchone() for r in rows]
            stuck = [c for c in calls if c and c["state"] in ("sent", "sending") and not c["undo_tool"]]
            conflicts = [{"call": f"{c['server']}.{c['tool']}", "why": "it was already sent and has no reverse", "undoing": c["action"]} for c in stuck]
            now = self.files.snapshot()
            steps = [(r["id"], self.files.blobs.get_tree(r["before"]), self.files.blobs.get_tree(r["after"])) for r in rows if r["before"] and r["after"]]
            want, file_conflicts = self.files.plan_undo(now, steps, "force" if mode == "force" else "safe")
            conflicts += file_conflicts
            db_ids = [r["db"] for r in rows if r["db"]]
            if mode in ("safe", "look") and conflicts and not db_ids:
                return {"ok": False, "conflicts": conflicts}
            dbr, db_action = {}, None
            with (self.pg() if db_ids else contextlib.nullcontext()) as con, (con.transaction() if con else contextlib.nullcontext()):
                if con:
                    dbr = con.execute("select backstep.undo(%s::bigint[], %s, %s)", (db_ids, "look" if mode == "safe" and conflicts else mode, actor)).fetchone()[0]
                    conflicts += dbr["conflicts"]
                    db_action = dbr.get("action")
                if mode == "look" or (con and not dbr["ok"]) or (conflicts and mode == "safe"):
                    return {"ok": not conflicts and mode == "look", "conflicts": conflicts, "rows": dbr.get("rows"), "schema": dbr.get("schema"), "files": changed(now, want)}
                # Last in, so a failed write leaves the database as it was too (this block is one transaction).
                try:
                    self.files.apply(now, want)
                except OSError as e:
                    self.files.apply(self.files.snapshot(), now)
                    raise BackstepError(f"Could not write files, so nothing was undone: {e}") from None
            cancelled = []
            for c in calls:
                if not c:
                    continue
                if self.log.execute("update calls set state = 'cancelled' where action = ? and state = 'held'", (c["action"],)).rowcount:
                    cancelled.append(f"{c['server']}.{c['tool']} was never sent")
                elif c["state"] == "sent" and c["undo_tool"]:
                    if compensate and compensate(c):
                        self.log.execute("update calls set state = 'compensated' where action = ?", (c["action"],))
                        cancelled.append(f"{c['server']}.{c['tool']} was reversed with {c['undo_tool']}")
                    else:
                        conflicts.append({"call": f"{c['server']}.{c['tool']}", "why": f"reverse it with {c['undo_tool']} {c['undo_args']}", "undoing": c["action"]})
            result = {k: v for k, v in {"files": changed(now, want), "rows": dbr.get("rows"), "schema": dbr.get("schema"), "calls": cancelled, "notes": dbr.get("notes")}.items() if v}
            put, after = self.files.blobs.put_tree, self.files.snapshot()
            for r in self.log.execute("select id from actions where status = 'open'").fetchall():      # say, the agent's own `backstep undo` command
                self._not_by(r["id"], now, after)
            uid = self.log.execute("insert into actions (at, actor, tool, summary, kind, status, before, after, db, result, undoes, ended) values (?,?,'undo',?,'undo','done',?,?,?,?,?,?)",
                                   (time.time(), actor, "Undid " + ", ".join(f"#{r['id']}" for r in reversed(rows)), put(now), put(after), db_action, json.dumps(result),
                                    json.dumps([r["id"] for r in rows]), time.time())).lastrowid
            for r in rows:
                self._mark(r["id"], uid)
            return {"ok": True, "action": uid, "conflicts": conflicts, **result}

    def _mark(self, aid: int, by: int | None):
        """Undone by `by`, or standing again. Undoing an undo stands its targets up again, and so on down."""
        self.log.execute("update actions set status = ?, undone_by = ? where id = ?", ("undone" if by else "done", by, aid))
        for target in json.loads(self.get(aid)["undoes"] or "[]"):
            self._mark(target, None if by else aid)

    def undo_to(self, aid: int, **kw) -> dict:
        """Undo this action and every agent action after it. What people did in between stays."""
        ids = [r["id"] for r in self.log.execute("select id from actions where id >= ? and kind = 'act' and status = 'done'", (aid,))]
        if not ids:
            raise BackstepError("Nothing to undo from there.")
        return self.undo(ids, **kw)

    def forget(self, days: float) -> int:
        """Drop history older than this, and free the space."""
        cut = time.time() - days * 86400
        with self.lock():
            n = self.log.execute("delete from actions where at < ? and status <> 'open'", (cut,)).rowcount
            self.log.execute("delete from calls where action not in (select id from actions)")
            live = set()
            for r in self.log.execute("select before, after from actions"):
                for key in filter(None, (r["before"], r["after"])):
                    if key not in live:
                        live.add(key)
                        live |= {v[2] for v in self.files.blobs.get_tree(key).values() if v[0] == "f"}
            for f in self.files.blobs.dir.glob("*/*"):
                if f.parent.name + f.name not in live:
                    f.unlink()
            self.files.cache_file.unlink(missing_ok=True)
        if self.db_url:
            with self.pg() as con:
                con.execute("select backstep.forget(make_interval(secs => %s))", (days * 86400,))
        return n


def _pg_message(e) -> str:
    d = e.diag
    return ". ".join(x for x in (d.message_primary or str(e).strip(), d.message_detail, d.message_hint) if x)
