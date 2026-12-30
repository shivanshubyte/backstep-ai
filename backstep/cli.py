import argparse
import json
import os
import sys
import time
from pathlib import Path

from .core import Backstep, BackstepError

CONFIG = '''# Backstep settings for this project.
{database}
# Folders and files to leave alone (names or patterns). The default skips node_modules, .venv, caches.
# ignore = ["node_modules", ".venv", "*.log"]

# Pass other MCP servers through Backstep, and say how their tools are undone:
# [servers.mail]
# command = "npx"
# args = ["-y", "some-mail-server"]
# [tools."mail.send_email"]
# hold = 30
# [tools."tracker.create_issue"]
# undo = "close_issue"
# undo_args = {{ id = "$reply.id" }}
'''


def ago(t):
    s = int(time.time() - t)
    return f"{s}s" if s < 60 else f"{s // 60}m" if s < 3600 else f"{s // 3600}h" if s < 86400 else f"{s // 86400}d"


def describe(r: dict) -> str:
    parts = [f"{len(v)} file{'s' * (len(v) != 1)} {k}" for k, v in (r.get("files") or {}).items() if v]
    parts += [f"{t.removeprefix('public.')}: " + ", ".join(f"{n:,} {k}" for k, n in c.items()) for t, c in (r.get("rows") or {}).items()]
    return "; ".join(parts + list(r.get("schema") or []) + list(r.get("calls") or []))


def show_undo(r: dict) -> int:
    if r.get("conflicts"):
        print("Left as it is:" if r["ok"] else "Nothing was undone. These have changed since:")
        for c in r["conflicts"][:20]:
            where = c.get("file") or c.get("call") or f"{c['table']} {c['row']}"
            who = f" (by {c['who']}" + (f", database action {c['action']}" if c.get("action") else "") + ")" if c.get("who") else ""
            print(f"  {where}: {c['why']}{who}")
        if not r["ok"]:
            print("Use --keep to undo everything else, or --force to let the old values win.")
    if r["ok"]:
        print(f"Undone as #{r.get('action')}. {describe(r)}" if r.get("action") else f"Would undo: {describe(r) or 'nothing'}")
        for n in r.get("notes") or []:
            print("  Note:", n)
    elif not r.get("conflicts"):
        print(r.get("error", "Nothing was undone."))
    return 0 if r["ok"] else 1


def init(a):
    root = Path.cwd()
    conf = root / "backstep.toml"
    if not conf.exists():
        url = a.database or ("$DATABASE_URL" if os.getenv("DATABASE_URL") else "")
        conf.write_text(CONFIG.format(database=f'database = "{url}"' if url else '# database = "$DATABASE_URL"'))
        print("Wrote backstep.toml")
    bs = Backstep(root)
    if bs.db_url:
        r = bs.install_engine()
        print(f"Watching {r['tables']} tables." + ("" if r["guard"] else " This database account cannot install the drop guard, so a DROP TABLE sent outside `backstep sql` would not be recoverable."))
    if a.claude:
        from .hook import settings
        path = root / ".claude/settings.json"
        path.parent.mkdir(exist_ok=True)
        s = json.loads(path.read_text()) if path.exists() else {}
        for event, entries in settings().items():
            have = s.setdefault("hooks", {}).setdefault(event, [])
            if not any("backstep hook" in h.get("command", "") for e in have for h in e.get("hooks", [])):
                have.extend(entries)
        path.write_text(json.dumps(s, indent=2) + "\n")
        print("Claude Code will be watched in this folder (.claude/settings.json). Restart Claude Code to begin.")
    t = time.time()
    n = len(bs.files.snapshot())
    print(f"First snapshot: {n:,} files and folders in {time.time() - t:.1f}s. History is kept in {bs.dir}")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="backstep", description="An undo button for AI agents.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("init", help="set up this folder")
    p.add_argument("--database", help="Postgres URL, or $NAME to read it from the environment")
    p.add_argument("--claude", action="store_true", help="watch Claude Code through its hooks")
    p = sub.add_parser("log", help="what agents did, newest first")
    p.add_argument("-n", type=int, default=20)
    p = sub.add_parser("show", help="one action in full")
    p.add_argument("id", type=int)
    p = sub.add_parser("undo", help="undo the last action that still stands, or the ones you name")
    p.add_argument("ids", type=int, nargs="*")
    p.add_argument("--to", type=int, metavar="ID", help="undo this action and everything agents did after it")
    p.add_argument("--look", action="store_true", help="only say what would happen")
    p.add_argument("--keep", action="store_true", help="undo what does not conflict, leave the rest")
    p.add_argument("--force", action="store_true", help="old values win over later changes")
    for name, text in (("sql", "run SQL so that it can be undone"), ("preview", "what would this SQL change?"), ("run", "run a shell command so that it can be undone")):
        p = sub.add_parser(name, help=text)
        p.add_argument("text")
        if name == "sql":
            p.add_argument("--allow-loss", action="store_true", help="run even if part of it can never be undone")
    sub.add_parser("mcp", help="serve agents over MCP (stdio)")
    sub.add_parser("hook", help="called by Claude Code")
    sub.add_parser("outbox", help="send held calls when they are due (started automatically)")
    p = sub.add_parser("ui", help="open the timeline in a browser")
    p.add_argument("--port", type=int, default=4747)
    p = sub.add_parser("forget", help="delete old history")
    p.add_argument("--days", type=float, default=30)
    a = ap.parse_args(argv)
    try:
        return run(a) or 0
    except BackstepError as e:
        print(e, file=sys.stderr)
        return 1


def run(a):
    if a.cmd == "init":
        return init(a)
    if a.cmd == "hook":
        from .hook import main as hook
        return hook()
    bs = Backstep()
    if a.cmd in ("mcp", "outbox"):
        import asyncio

        from . import mcp_server
        return asyncio.run(mcp_server.serve(bs) if a.cmd == "mcp" else mcp_server.outbox(bs))
    if a.cmd == "ui":
        from .ui import serve
        return serve(bs, a.port)
    if a.cmd == "log":
        rows = bs.history(a.n)
        for r in rows:
            mark = {"undone": "undone ", "cancelled": "undone ", "open": "running"}.get(r["status"], "       ")
            call = f" [{r['call']['state']}]" if r["call"] else ""
            print(f"#{r['id']:<4} {ago(r['at']):>4}  {mark}  {r['tool']:<8} {r['summary'][:70]}{call}\n{'':22}{describe(r['result'])}")
        if not rows:
            print("Nothing yet.")
    elif a.cmd == "show":
        print(json.dumps(next((h for h in bs.history(10**6) if h["id"] == a.id), None) or bs.get(a.id), indent=1, default=str, ensure_ascii=False))
    elif a.cmd == "undo":
        mode = "look" if a.look else "force" if a.force else "keep" if a.keep else "safe"
        if a.to:
            return show_undo(bs.undo_to(a.to, mode=mode))
        ids = a.ids or [h["id"] for h in bs.history(1000) if h["status"] == "done" and h["kind"] == "act"][:1]      # never an undo: that would bring the damage back
        if not ids:
            raise BackstepError("Nothing to undo.")
        return show_undo(bs.undo(ids, mode))
    elif a.cmd == "sql":
        r = bs.sql(a.text, actor=os.getenv("BACKSTEP_ACTOR", "agent"), allow_loss=a.allow_loss)
        print(json.dumps(r, indent=1, default=str, ensure_ascii=False))
        return 0 if r.get("ran", True) else 1
    elif a.cmd == "preview":
        print(json.dumps(bs.preview(a.text), indent=1, ensure_ascii=False))
    elif a.cmd == "run":
        r = bs.shell(a.text, actor="you")
        print(r["output"], end="")
        if r["action"]:
            print(f"[#{r['action']}: {describe(r['changed'])}]", file=sys.stderr)
        return r["exit_code"]
    elif a.cmd == "forget":
        print(f"Forgot {bs.forget(a.days)} actions.")


if __name__ == "__main__":
    sys.exit(main())
