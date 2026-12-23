"""`ensoul` console script: capture-inbox CLI for CLI hooks (P2 auto-capture).

Two subcommands, both printing JSON to stdout (hooks / tests can parse it;
errors print {"error": ...} and exit 1):

    ensoul capture --agent <id> [--source <s>] [--note <text>] [--text <excerpt>]
        Park a session excerpt in <agent_dir>/_inbox/<id>.md. When --text is
        omitted the excerpt is read from stdin (pipe a hook's transcript tail):

            some-hook | ensoul capture --agent ensoul-dev --source claude-hook

        Capture is NOT memory: it writes no concept and never touches the FTS
        index. It is a fallback for sessions where explicit distillation was
        skipped.

    ensoul inbox --agent <id> list|read|consume|discard [--id <item-id>]
        list    pending items + pending count
        read    full text of one item
        consume mark as distilled (archived under _inbox/.consumed/)
        discard delete the item

Logic lives in okf.py (same functions the MCP tools wiki_capture / wiki_inbox
call); this module is only argument parsing + JSON output.
"""
from __future__ import annotations

import argparse
import json
import sys

from . import okf


def _dump(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2)


def cmd_capture(args: argparse.Namespace) -> int:
    text = args.text
    if text is None:
        try:
            text = sys.stdin.read()
        except (OSError, UnicodeDecodeError) as e:
            print(_dump({"error": f"failed to read stdin: {e}"}))
            return 1
    try:
        out = okf.capture(args.agent, text, args.source or "session",
                          args.note or "")
    except (ValueError, FileNotFoundError) as e:
        print(_dump({"error": str(e)}))
        return 1
    print(_dump(out))
    return 0


def cmd_inbox(args: argparse.Namespace) -> int:
    try:
        out = okf.inbox(args.agent, args.action, args.id or "")
    except (ValueError, FileNotFoundError) as e:
        print(_dump({"error": str(e)}))
        return 1
    print(_dump(out))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ensoul",
        description="sill-ensoul capture inbox CLI (P2 auto-capture fallback). "
                    "Capture is not memory; review with `inbox` and distill "
                    "with wiki_write_concept.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_cap = sub.add_parser(
        "capture", help="park a session excerpt in an agent's inbox")
    p_cap.add_argument("--agent", required=True, help="agent id (must exist)")
    p_cap.add_argument("--source", default="session",
                       help="where the excerpt came from (default: session)")
    p_cap.add_argument("--note", default="",
                       help="optional short note stored in frontmatter")
    p_cap.add_argument("--text", default=None,
                       help="excerpt text; omit to read stdin")
    p_cap.set_defaults(func=cmd_capture)

    p_in = sub.add_parser("inbox", help="manage pending captures")
    p_in.add_argument("--agent", required=True, help="agent id (must exist)")
    p_in.add_argument("action", choices=["list", "read", "consume", "discard"])
    p_in.add_argument("--id", default="", help="inbox item id (read/consume/discard)")
    p_in.set_defaults(func=cmd_inbox)

    return parser


def main() -> int:
    # Windows consoles default to GBK; force UTF-8 for piped/redirected use too.
    # Windows consoles default to GBK; force UTF-8 for piped/redirected use too
    # (hooks pipe UTF-8 excerpts on stdin, and JSON output must stay parseable).
    for name in ("stdout", "stderr", "stdin"):
        reconfigure = getattr(getattr(sys, name, None), "reconfigure", None)
        if not callable(reconfigure):
            continue
        try:
            if name == "stdin":
                reconfigure(encoding="utf-8", errors="replace")
            else:
                reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass
    args = build_parser().parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
