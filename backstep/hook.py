"""Claude Code hooks. Claude keeps its own tools; Backstep watches around them. Never blocks Claude: on any trouble it steps aside."""
import json
import os
import shlex
import sys
import time

from .core import Backstep, BackstepError

WATCH = "Bash|Edit|Write|MultiEdit|NotebookEdit"
ENDS = ("Stop", "Interrupt", "SubagentStop", "SessionEnd")          # after these, nothing Claude started is still running. Older versions have no Interrupt


def settings() -> dict:
    cmd = {"type": "command", "command": "backstep hook", "timeout": 60}
    return {"SessionStart": [{"hooks": [cmd]}], **{e: [{"matcher": WATCH, "hooks": [cmd]}] for e in ("PreToolUse", "PostToolUse", "PostToolUseFailure")},
            **{e: [{"hooks": [cmd]}] for e in ENDS}}


def summary(tool: str, given: dict) -> str:
    return str(given.get("command") or given.get("file_path") or given.get("notebook_path") or tool)


def handle(event: dict) -> dict | None:
    bs = Backstep(event.get("cwd"))
    kind, session, key = event["hook_event_name"], event.get("session_id", ""), event.get("tool_use_id", "")
    if kind == "SessionStart":
        env = os.getenv("CLAUDE_ENV_FILE")
        if env and bs.db_url:       # every psql, script or migration Claude starts now belongs to its current action
            with open(env, "a") as f:
                f.write(f"export PGOPTIONS={shlex.quote(f'-c backstep.session={session}')}\n")
        return None
    if kind == "PreToolUse":
        given = event.get("tool_input") or {}
        said = given.get("description") or summary(event["tool_name"], given)
        try:
            aid = bs.begin(event["tool_name"], said, "Claude", session=session)
        except BackstepError as e:                                   # database down: still look after the files
            print(f"Backstep: {e} Recording files only.", file=sys.stderr)
            aid = bs.begin(event["tool_name"], said, "Claude", db=False)
        bs.log.execute("insert or replace into pending (key, action, session, agent) values (?, ?, ?, ?)", (key, aid, session, event.get("agent_id")))
    elif kind in ENDS:
        # A tool call that was refused or interrupted never reports back. A helper agent may still be at work when the main one stops, so each closes its own.
        for r in bs.log.execute("select key, action from pending where session = ? and (agent is ? or ?)", (session, event.get("agent_id"), kind == "SessionEnd")).fetchall():
            close(bs, r, session)
    else:
        row = bs.log.execute("select action from pending where key = ?", (key,)).fetchone()
        if row:
            bs.finish(row["action"], session=session, command=summary(event["tool_name"], event.get("tool_input") or {}))
            bs.log.execute("delete from pending where key = ?", (key,))
    # Leftovers of a session that ended without a word.
    for r in bs.log.execute("select p.key, p.action from pending p join actions a on a.id = p.action where a.at < ?", (time.time() - 3600,)).fetchall():
        close(bs, r)
    return None


def close(bs: Backstep, row, session: str | None = None):
    bs.finish_unreported(row["action"], session)
    bs.log.execute("delete from pending where key = ?", (row["key"],))


def main():
    try:
        handle(json.load(sys.stdin))
    except Exception as e:                                           # a safety net must not trip the person it protects
        print(f"Backstep could not record this step: {type(e).__name__}: {e}", file=sys.stderr)
        sys.exit(1)                                                  # non-blocking: Claude Code shows it and goes on
