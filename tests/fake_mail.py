"""A stand-in mail and ticket server. Whatever is really "sent" is written to a file."""
import os
from pathlib import Path

from mcp.server import MCPServer
from mcp.types import ToolAnnotations

OUT = Path(os.environ["FAKE_OUT"])
mcp = MCPServer("fake")


def note(x):
    with OUT.open("a") as f:
        f.write(x + "\n")


@mcp.tool()
def send_email(to: str, body: str) -> str:
    """Send an email."""
    note(f"mail {to}")
    return "sent"


@mcp.tool()
def create_issue(title: str) -> dict:
    """Open a ticket."""
    note(f"open {title}")
    return {"id": 41, "title": title}


@mcp.tool()
def close_issue(id: int) -> str:
    """Close a ticket."""
    note(f"close {id}")
    return "ok"


@mcp.tool()
def charge_card(amount: int) -> str:
    """Charge a card."""
    note(f"charge {amount}")
    return "ok"


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
def inbox() -> str:
    """Read mail."""
    return "3 new"


mcp.run("stdio")
