"""Backstep as an MCP server: tools of its own, plus any other MCP servers passed through it.

Passed-through tools can be given a rule in backstep.toml:
    hold = 30                  wait 30 seconds before really calling, so an undo in that time means it never happened
    undo = "close_issue"       the tool that reverses it, with undo_args taken from the call or its reply
Reads pass straight through. Everything else is written to the timeline, marked as reversible or not.
"""
import asyncio
import contextlib
import json
import os
import subprocess
import sys
import time

from mcp import Client, StdioServerParameters, types
from mcp.server import Server
from mcp.server.stdio import stdio_server

from . import __version__
from .core import Backstep, BackstepError, expand

INSTRUCTIONS = ("Everything you do through these tools can be undone. Prefer them over other ways to run commands or SQL. If you notice you made a mistake, call undo with the action "
                "number instead of trying to repair the damage by hand. Use preview_sql before large or destructive SQL.")


def _tool(name, description, props, required, **hints):
    return types.Tool(name=name, description=description, input_schema={"type": "object", "properties": props, "required": required}, annotations=types.ToolAnnotations(**hints))


TEXT = {"type": "string"}
WHY = {"type": "string", "description": "One short sentence for the person reading the timeline"}
OWN = [
    _tool("run_command", "Run a shell command in the project. File and database changes are recorded and can be undone. Returns the output and an action number.",
          {"command": TEXT, "why": WHY, "timeout": {"type": "integer", "default": 120}}, ["command"], destructive_hint=False),
    _tool("sql", "Run SQL. Reads return rows. Writes, and even DROP TABLE, can be undone. Statements that could never be undone are refused.", {"query": TEXT, "why": WHY}, ["query"], destructive_hint=False),
    _tool("preview_sql", "Show exactly what a statement would change, including cascades, without changing anything.", {"query": TEXT}, ["query"], read_only_hint=True),
    _tool("history", "Recent actions, newest first, with what each one changed.", {"limit": {"type": "integer", "default": 15}}, [], read_only_hint=True),
    _tool("undo", "Undo actions by number. Work that people did since is kept. On a conflict nothing changes and the conflicts are returned; mode 'keep' undoes everything that does not conflict.",
          {"actions": {"type": "array", "items": {"type": "integer"}}, "mode": {"enum": ["safe", "keep", "look"], "default": "safe"}}, ["actions"], destructive_hint=False),
]


class Gateway:
    def __init__(self, bs: Backstep):
        self.bs, self.rules = bs, bs.conf.get("tools", {})
        self.clients: dict[str, Client] = {}
        self.outside: dict[str, tuple[str, types.Tool]] = {}
        self.tasks: set[asyncio.Task] = set()

    async def connect(self, stack: contextlib.AsyncExitStack):
        for name, s in self.bs.conf.get("servers", {}).items():
            target = s["url"] if "url" in s else StdioServerParameters(command=s["command"], args=s.get("args", []), env={**os.environ, **{k: expand(v) for k, v in s.get("env", {}).items()}})
            client = await stack.enter_async_context(Client(target))
            self.clients[name] = client
            for t in (await client.list_tools()).tools:
                self.outside[f"{name}_{t.name}"] = (name, t)

    def tools(self) -> list[types.Tool]:
        out = list(OWN) if self.bs.db_url else [t for t in OWN if t.name not in ("sql", "preview_sql")]
        for full, (server, t) in self.outside.items():
            rule, note = self.rules.get(f"{server}.{t.name}", {}), ""
            if rule.get("hold"):
                note = f" Sent after a {rule['hold']}-second pause; until then undo cancels it."
            # a held call answers "waiting" first, so it cannot promise the tool's own reply format
            out.append(t.model_copy(update={"name": full, "description": (t.description or "") + note} | ({"output_schema": None} if rule.get("hold") else {})))
        return out

    async def call(self, name: str, args: dict) -> types.CallToolResult:
        if name in self.outside:
            return await self.call_outside(*self.outside[name], args)
        bs = self.bs
        fn = {"run_command": lambda: bs.shell(args["command"], args.get("why", ""), timeout=args.get("timeout", 120)), "sql": lambda: bs.sql(args["query"], args.get("why", "")),
              "preview_sql": lambda: bs.preview(args["query"]), "history": lambda: bs.history(args.get("limit", 15))}.get(name)
        if name == "undo":
            loop = asyncio.get_running_loop()
            mode = args.get("mode", "safe")
            if mode not in ("safe", "keep", "look"):
                raise BackstepError("Only a person can force an undo.")
            fn = lambda: bs.undo(args["actions"], mode, "agent", lambda c: asyncio.run_coroutine_threadsafe(self.reverse(c), loop).result(60))  # noqa: E731
        if not fn:
            raise BackstepError(f"Unknown tool {name}")
        out = await asyncio.to_thread(fn)
        return types.CallToolResult(content=[types.TextContent(type="text", text=json.dumps(out, default=str, ensure_ascii=False))], is_error=False)

    # ------------------------------------------------------------ outside tools

    async def call_outside(self, server: str, tool: types.Tool, args: dict) -> types.CallToolResult:
        rule = self.rules.get(f"{server}.{tool.name}", {})
        if tool.annotations and tool.annotations.read_only_hint and not rule:
            return await self.clients[server].call_tool(tool.name, args)
        aid = await asyncio.to_thread(self.bs.begin, f"{server}.{tool.name}", json.dumps(args, ensure_ascii=False)[:300], "agent", False, False)
        hold = float(rule.get("hold", 0))
        self.bs.log.execute("insert into calls (action, server, tool, args, undo_tool, undo_args, state, due) values (?,?,?,?,?,?,?,?)",
                            (aid, server, tool.name, json.dumps(args), rule.get("undo"), json.dumps(rule.get("undo_args", {})), "held", time.time() + hold))
        await asyncio.to_thread(self.bs.finish, aid, True)
        if hold:
            task = asyncio.create_task(self.send_later(aid, hold))
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)
            return _text({"status": "waiting", "action": aid, "sends_in_seconds": hold, "note": f"Not sent yet. undo([{aid}]) before then cancels it completely."})
        reply = await self.send(aid)
        if reply and not reply.is_error:
            reply.content.append(types.TextContent(type="text", text=f"(Backstep action #{aid}" + (", can be reversed)" if rule.get("undo") else ", cannot be undone)")))
        return reply

    async def send_later(self, aid: int, hold: float):
        await asyncio.sleep(hold)
        await self.send(aid)

    async def send(self, aid: int) -> types.CallToolResult | None:
        db = self.bs.log
        if not db.execute("update calls set state = 'sending' where action = ? and state = 'held'", (aid,)).rowcount:
            return None                                             # cancelled in time
        c = db.execute("select * from calls where action = ?", (aid,)).fetchone()
        try:
            reply = await self.clients[c["server"]].call_tool(c["tool"], json.loads(c["args"]))
        except Exception as e:
            db.execute("update calls set state = 'failed', reply = ? where action = ?", (str(e), aid))
            raise
        data = reply.structured_content
        if data is None and reply.content and getattr(reply.content[0], "text", None):
            with contextlib.suppress(ValueError):
                data = json.loads(reply.content[0].text)
        filled = {k: _pick(v, json.loads(c["args"]), data) for k, v in json.loads(c["undo_args"]).items()}
        db.execute("update calls set state = ?, reply = ?, undo_args = ? where action = ?", ("failed" if reply.is_error else "sent", json.dumps(data, default=str), json.dumps(filled), aid))
        return reply

    async def reverse(self, c) -> bool:
        reply = await self.clients[c["server"]].call_tool(c["undo_tool"], json.loads(c["undo_args"]))
        return not reply.is_error

    async def outbox(self):
        """Send what is still held, each at its time. Anything long overdue (the machine was off) is not sent behind your back."""
        for c in self.bs.log.execute("select action, due from calls where state = 'held' order by due").fetchall():
            if c["due"] < time.time() - 60:
                self.bs.log.execute("update calls set state = 'failed', reply = 'Not sent: Backstep was not running at the time.' where action = ? and state = 'held'", (c["action"],))
                continue
            await asyncio.sleep(max(0, c["due"] - time.time()))
            with contextlib.suppress(Exception):
                await self.send(c["action"])


def _pick(path, args, reply):
    """"$args.to" or "$reply.issue.id"; anything else is used as it is."""
    if not isinstance(path, str) or not path.startswith(("$args.", "$reply.")):
        return path
    value = args if path.startswith("$args.") else reply
    for key in path.split(".")[1:]:
        value = value.get(key) if isinstance(value, dict) else None
    return value


def _text(x) -> types.CallToolResult:
    return types.CallToolResult(content=[types.TextContent(type="text", text=json.dumps(x, ensure_ascii=False))], is_error=False)


def build(gw: Gateway) -> Server:
    async def list_tools(ctx, params):
        return types.ListToolsResult(tools=gw.tools())

    async def call_tool(ctx, params):
        try:
            return await gw.call(params.name, params.arguments or {})
        except (BackstepError, KeyError) as e:
            text = str(e) if isinstance(e, BackstepError) else f"Missing argument: {e}"
            return types.CallToolResult(content=[types.TextContent(type="text", text=text)], is_error=True)

    return Server("backstep", version=__version__, instructions=INSTRUCTIONS, on_list_tools=list_tools, on_call_tool=call_tool)


async def serve(bs: Backstep):
    if bs.db_url:
        await asyncio.to_thread(bs.install_engine)
    gw = Gateway(bs)
    async with contextlib.AsyncExitStack() as stack:
        await gw.connect(stack)
        server = build(gw)
        async with stdio_server() as (r, w):
            await server.run(r, w, server.create_initialization_options())
        if gw.tasks:        # the agent has left and its client will kill us in a moment: a process of its own finishes the mail
            subprocess.Popen([sys.executable, "-m", "backstep.cli", "outbox"], cwd=bs.root, start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            for t in gw.tasks:
                t.cancel()


async def outbox(bs: Backstep):
    gw = Gateway(bs)
    async with contextlib.AsyncExitStack() as stack:
        await gw.connect(stack)
        await gw.outbox()
