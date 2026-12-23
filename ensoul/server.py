"""sill-ensoul MCP server: exposes an OKF knowledge base as agent tools.

Run as a stdio MCP server:  python -m ensoul.server
Register it from Codex / Claude Code / OpenCode (see README.md).

Terminology: an "agent" in the tool names below is what users call an "ensouler"
(a role-scoped memory bundle). The MCP tool names keep the `agent_*` prefix for
contract stability (existing shells reference them); the user-facing term is
"ensouler". See docs/ROADMAP.md (rename decision) for rationale.
"""
from __future__ import annotations

import json
from datetime import date, datetime

import yaml
from mcp.server.fastmcp import FastMCP

from . import okf

mcp = FastMCP("sill-ensoul-mcp")


def _json_default(o):
    """YAML frontmatter may contain datetime/date objects (e.g. an unquoted
    `timestamp: 2026-03-10T08:00:00Z` parses to datetime); json.dumps can't
    serialize them by default. ISO-format keeps them lossless and round-trips."""
    if isinstance(o, (datetime, date)):
        return o.isoformat()
    raise TypeError(f"{type(o).__name__} is not JSON serializable")


def _dump(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2, default=_json_default)


# ---- Phase 1: per-agent OKF wiki ----

@mcp.tool()
def list_agents() -> str:
    """List every agent that owns an OKF knowledge bundle."""
    return _dump(okf.list_agents())


@mcp.tool()
def create_agent(agent_id: str, name: str = "", persona: str = "") -> str:
    """Create a new agent bundle (directory + AGENT.md persona + index.md +
    log.md). Use when starting a new role that doesn't exist yet.
    `name`: display name (defaults to agent_id). `persona`: free-text identity
    and strengths for the AGENT.md body; omit for a fill-in template.
    Fails if the agent already exists — don't clobber."""
    try:
        return _dump(okf.create_agent(agent_id, name or None, persona or None))
    except (ValueError, FileExistsError) as e:
        return _dump({"error": str(e)})


@mcp.tool()
def delete_agent(agent_id: str) -> str:
    """Delete an agent's entire bundle (all concepts + persona + log).
    IRREVERSIBLE — confirm with the user before calling. Refuses paths that
    escape the agents dir. Use when an agent is retired or created by mistake."""
    try:
        return _dump(okf.delete_agent(agent_id))
    except (ValueError, FileNotFoundError) as e:
        return _dump({"error": str(e)})


@mcp.tool()
def agent_index(agent_id: str) -> str:
    """Open an agent's wiki: persona preview, index.md text, and all concepts.
    Call this when waking an agent in a new project, before working.
    Switch agents by calling this with a different agent_id."""
    try:
        return _dump(okf.agent_index(agent_id))
    except FileNotFoundError as e:
        return _dump({"error": str(e)})


@mcp.tool()
def wiki_search(agent_id: str, query: str, limit: int = 5) -> str:
    """Full-text search within one agent's wiki."""
    return _dump(okf.search(agent_id, query, limit))


@mcp.tool()
def wiki_read(agent_id: str, concept_id: str) -> str:
    """Read one concept (frontmatter + body). concept_id uses '/' (e.g. 'projects/x')."""
    try:
        return _dump(okf.read_concept(agent_id, concept_id))
    except FileNotFoundError as e:
        return _dump({"error": str(e)})


@mcp.tool()
def wiki_write_concept(agent_id: str, concept_id: str, type: str,
                       title: str = "", description: str = "", body: str = "",
                       tags: list[str] | None = None, extra_json: str = "") -> str:
    """Create or update a concept file in an agent's wiki. 'type' is required (OKF).
    extra_json: optional JSON object string for custom frontmatter fields."""
    try:
        extra = json.loads(extra_json) if extra_json else None
    except json.JSONDecodeError as e:
        return _dump({"error": f"invalid extra_json: {e}"})
    try:
        return _dump(okf.write_concept(
            agent_id, concept_id, type, title or None, description or None,
            body, tags, extra))
    except ValueError as e:
        return _dump({"error": str(e)})


@mcp.tool()
def wiki_delete_concept(agent_id: str, concept_id: str) -> str:
    """Move one concept to <agent_dir>/.trash/<concept_id>.<UTC ts>.md
    (recoverable) and remove it from the search index. Refuses reserved
    OKF/persona files and path traversal."""
    try:
        return _dump(okf.delete_concept(agent_id, concept_id))
    except (ValueError, FileNotFoundError) as e:
        return _dump({"error": str(e)})


@mcp.tool()
def wiki_capture(agent_id: str, text: str, source: str = "session",
                 note: str = "") -> str:
    """Park a session excerpt in the agent's capture inbox
    (<agent_dir>/_inbox/<id>.md). Capture is NOT memory: it never touches
    concept files or the search index. Review pending items via agent_index
    (inbox_pending) / wiki_inbox, then distill with wiki_write_concept and
    consume (or discard) the item. Rejects empty text and unknown agents."""
    try:
        return _dump(okf.capture(agent_id, text, source or "session", note or ""))
    except (ValueError, FileNotFoundError) as e:
        return _dump({"error": str(e)})


@mcp.tool()
def wiki_inbox(agent_id: str, action: str, id: str = "") -> str:
    """Manage an agent's capture inbox. action: list | read | consume | discard.
    list: pending items (id/captured_at/source/length/preview) + pending count;
    read: full item by id; consume: mark as distilled (moved to
    _inbox/.consumed/); discard: delete the item. Unknown id / invalid action
    return {"error": ...}."""
    try:
        return _dump(okf.inbox(agent_id, action, id or ""))
    except (ValueError, FileNotFoundError) as e:
        return _dump({"error": str(e)})


@mcp.tool()
def wiki_append_log(agent_id: str, action: str, detail: str) -> str:
    """Append one update entry to the agent's log.md (today's date group)."""
    try:
        return _dump(okf.append_log(agent_id, action, detail))
    except FileNotFoundError as e:
        return _dump({"error": str(e)})


def main() -> None:
    """Entry point for the `sill-ensoul-mcp` console script (see pyproject.toml).
    Runs the stdio MCP server. Works from any cwd once the package is installed."""
    mcp.run()


if __name__ == "__main__":
    main()
