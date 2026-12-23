"""P2 auto-capture fallback regression tests: capture inbox + agent_index hint
+ CLI.

Covers:
  1. wiki_capture / okf.capture writes <agent_dir>/_inbox/<UTC ts>-<short id>.md
     (frontmatter type: Capture, captured_at, source, status: pending), does
     NOT touch concepts or the FTS index, and agent_index reports
     `inbox_pending` + inbox_items (still there on a second / fresh wake-up);
  2. inbox items are excluded from wiki_search in BOTH the pure-FTS and the
     hybrid (fake embedding server) paths, from the concept list, from the FTS
     meta/concepts tables and from write-time dedup lookups;
  3. wiki_inbox list/read/consume/discard work; consume archives to
     _inbox/.consumed/ and discard deletes; pending decreases / disappears and
     agent_index stops reporting inbox_pending at 0; unknown id / bad action
     raise clear errors;
  4. rejections: empty text, unknown agent, path-traversal ids and invalid
     agent ids;
  5. MCP stdio registration (11 tools), HTTP transport route and the `ensoul`
     CLI subprocess (capture --text / stdin + inbox list/read/consume/discard);
  6. docs/rule consistency: SHELL.md + WORKFLOW.md carry the inbox rules,
     README (en/zh) + tool lists show 11 tools incl. wiki_capture/wiki_inbox.

Usage: python -m tests.test_p2_capture
"""
import asyncio
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from ensoul import fts, okf

REPO = Path(__file__).resolve().parent.parent

_ENV_NAMES = ("ENSOUL_EMBEDDING_URL", "ENSOUL_EMBEDDING_MODEL",
              "ENSOUL_EMBEDDING_KEY", "ENSOUL_EMBEDDING_TIMEOUT")


def _clear_embedding_env():
    for name in _ENV_NAMES:
        os.environ.pop(name, None)


# ---- 1) capture + agent_index hint --------------------------------------

def test_capture_and_agent_index(check):
    agent = "p2-capture"
    okf.create_agent(agent, name="p2 capture")
    base = okf.kb_root() / "agents" / agent

    # Unknown agent / empty text are rejected before any file is written.
    try:
        okf.capture("no-such-agent-p2", "some text")
        check("capture：不存在 agent 报错", False)
    except FileNotFoundError as e:
        check(f"capture：不存在 agent 报错 ({e})", "not found" in str(e))
    for bad_text in ("", "   \n\t "):
        try:
            okf.capture(agent, bad_text)
            check(f"capture：空文本被拒 ({bad_text!r})", False)
        except ValueError:
            check(f"capture：空文本被拒 ({bad_text!r})", True)
    check("capture：拒绝后 _inbox 里没有文件",
          not (base / "_inbox").exists()
          or not list((base / "_inbox").glob("*.md")))

    # agent_index default shape: no inbox keys for an agent that never captured.
    idx0 = okf.agent_index(agent)
    check("agent_index：无捕获时返回形状不变（无 inbox_pending/inbox_items）",
          "inbox_pending" not in idx0 and "inbox_items" not in idx0
          and set(idx0.keys()) == {"agent_id", "persona_preview",
                                   "index_md", "concepts"})

    r = okf.capture(agent, "会话摘录：双塔召回 + GBDT 精排，负采样 1:4。",
                    source="claude-hook", note="end of session")
    check("capture：返回 {id, path, pending} 且 pending=1",
          bool(r.get("id")) and r.get("pending") == 1
          and r.get("path") == f"_inbox/{r['id']}.md"
          and r.get("source") == "claude-hook")
    inbox_file = base / "_inbox" / f"{r['id']}.md"
    check("capture：文件落在 <agent_dir>/_inbox/<UTC ts>-<short id>.md",
          inbox_file.is_file()
          and r["id"].count("-") >= 1
          and r["id"].split("-")[0].endswith("Z")
          and len(r["id"].split("-")[-1]) >= 4)
    fm, body = okf.parse_markdown(inbox_file.read_text(encoding="utf-8"))
    check("capture：frontmatter 含 type: Capture / captured_at / source / status",
          fm.get("type") == "Capture" and bool(fm.get("captured_at"))
          and fm.get("source") == "claude-hook"
          and fm.get("status") == "pending"
          and fm.get("note") == "end of session")
    check("capture：body 为摘录文本", "双塔召回" in body)

    # agent_index surfaces inbox_pending + items while pending.
    idx = okf.agent_index(agent)
    check("agent_index：inbox_pending == 1", idx.get("inbox_pending") == 1)
    items = idx.get("inbox_items") or []
    check("agent_index：inbox_items 给出 id/source/预览（不含全文）",
          len(items) == 1 and items[0].get("id") == r["id"]
          and items[0].get("source") == "claude-hook"
          and "text" not in items[0]
          and "双塔召回" in (items[0].get("preview") or ""))
    check("agent_index：原字段仍在且 concepts 不含 inbox 条目",
          "persona_preview" in idx and "index_md" in idx
          and all(not c["concept_id"].startswith("_inbox")
                  for c in idx["concepts"]))

    # Second wake-up (new session) still sees the pending capture.
    idx2 = okf.agent_index(agent)
    check("agent_index：再次唤醒仍提示 inbox_pending + 同一条目",
          idx2.get("inbox_pending") == 1
          and (idx2.get("inbox_items") or [{}])[0].get("id") == r["id"])

    # Capture never creates concept files and never touches the FTS index.
    md_files = [p for p in base.rglob("*.md")
                if "_inbox" not in p.relative_to(base).parts]
    check("capture：未写入任何 concept 文件（只有保留文件）",
          sorted(p.name for p in md_files) == ["AGENT.md", "index.md", "log.md"])
    check("capture：fts meta 不含 inbox 条目",
          all(not m["concept_id"].startswith("_inbox")
              for m in fts.list_meta(base)))
    conn = fts._connect(base)
    fts_ids = [row["concept_id"] for row in conn.execute(
        "SELECT concept_id FROM concepts").fetchall()]
    check("capture：FTS concepts 表不含 inbox 条目",
          all(not cid.startswith("_inbox") for cid in fts_ids))
    check("capture：本 agent 的 inbox 目录独立于概念树",
          "_inbox" in okf.NON_CONCEPT_DIRS
          and ".trash" in okf.NON_CONCEPT_DIRS)

    # Reading/writing an inbox path as a concept id is refused.
    for bad in ("_inbox/x", "_inbox/" + r["id"], ".trash/x"):
        try:
            okf.read_concept(agent, bad)
            check(f"concept 路径：拒绝对 {bad!r} 读写", False)
        except ValueError:
            check(f"concept 路径：拒绝对 {bad!r} 读写", True)


# ---- 2) exclusion from search (pure FTS + hybrid) / meta / dedup --------

def test_inbox_excluded_from_search(check, srv):
    from tests.test_hybrid_search import emb_env, _EMB_MODEL

    agent = "p2-search-exclusion"
    okf.create_agent(agent, name="p2 search exclusion")
    base = okf.kb_root() / "agents" / agent
    okf.write_concept(agent, "projects/db-migration", "Project",
                      title="数据库迁移方案", body="数据库 迁移 切流 双写",
                      tags=["database"])
    r = okf.capture(agent, "数据库 迁移 的会话摘录：切流前先双写，回滚预案必须写清楚。",
                    source="codex-hook")

    # Pure FTS path: the inbox excerpt is NOT a search hit.
    hits = okf.search(agent, "数据库 迁移")
    ids = [h["concept_id"] for h in hits]
    check("搜索(纯 FTS)：只命中 concept，不命中 inbox 摘录",
          "projects/db-migration" in ids
          and all(not cid.startswith("_inbox") for cid in ids)
          and all(repr(r["id"]) not in json.dumps(h, ensure_ascii=False)
                  for h in hits))
    hits_excerpt = okf.search(agent, "回滚预案")
    check("搜索(纯 FTS)：摘录独有词搜不到任何东西", hits_excerpt == [])

    # Write-time dedup lookups iterate concepts only (inbox never considered).
    w = okf.write_concept(agent, "expertise/unrelated-topic", "Reference",
                          title="完全无关主题", body="nothing shared")
    check("查重：写入不把 inbox 摘录当作近似条目",
          "warnings" not in w
          or all((x.get("concept_id") or "").startswith("projects/")
                 for x in w.get("warnings", [])))

    # Hybrid path (fake embedding server): still no inbox hit, no embedding
    # row for the capture, and the capture never called the provider.
    with emb_env(url=srv.base + "/v1", model=_EMB_MODEL, timeout="2"):
        okf.rebuild_index(agent)
        srv.reset()
        r2 = okf.capture(agent, "数据库 迁移 召回 排序 会话摘录第二段",
                         source="hook")
        check("hybrid：capture 不触发 embedding 请求",
              len(srv.httpd.requests) == 0)
        h_hits = okf.search(agent, "数据库 迁移")
        h_ids = [h["concept_id"] for h in h_hits]
        check("搜索(hybrid)：命中存在且不含 inbox 条目",
              "projects/db-migration" in h_ids
              and all(not cid.startswith("_inbox") for cid in h_ids))
        emb_rows = [row["concept_id"] for row in fts._connect(base).execute(
            "SELECT concept_id FROM embeddings").fetchall()]
        check("hybrid：embeddings 表不含 inbox 条目",
              emb_rows and all(not cid.startswith("_inbox")
                               for cid in emb_rows))
        check("hybrid：agent_index 仍报 inbox_pending=2",
              okf.agent_index(agent).get("inbox_pending") == 2)
        hits_excerpt_h = okf.search(agent, "第二段摘录独有词")
        check("搜索(hybrid)：摘录独有词仍搜不到", hits_excerpt_h == [])

    # cleanup the two captures of this agent via discard
    for it in okf.inbox(agent, "list")["items"]:
        okf.inbox(agent, "discard", it["id"])


# ---- 3) inbox list / read / consume / discard + errors ------------------

def test_inbox_actions(check):
    agent = "p2-inbox-actions"
    okf.create_agent(agent, name="p2 inbox actions")
    base = okf.kb_root() / "agents" / agent

    r1 = okf.capture(agent, "first excerpt: 要点一", source="hook-a")
    r2 = okf.capture(agent, "second excerpt: 要点二", source="hook-b",
                     note="keep an eye")
    check("capture：两条 pending=2", r1["pending"] == 1 and r2["pending"] == 2)

    lst = okf.inbox(agent, "list")
    check("inbox list：pending=2 且列出两条（含 id/captured_at/source/length/preview）",
          lst.get("pending") == 2 and len(lst.get("items") or []) == 2
          and {it["id"] for it in lst["items"]} == {r1["id"], r2["id"]}
          and all("preview" in it and "length" in it
                  and "captured_at" in it and "source" in it
                  and "text" not in it for it in lst["items"]))
    check("inbox list：预览含长度信息且为短预览",
          all(it["length"] > 0 and len(it["preview"]) <= 120
              for it in lst["items"]))

    rd = okf.inbox(agent, "read", r1["id"])
    check("inbox read：返回全文 + 时间/source/status",
          rd.get("id") == r1["id"]
          and "first excerpt: 要点一" in (rd.get("text") or "")
          and rd.get("source") == "hook-a"
          and bool(rd.get("captured_at"))
          and rd.get("status") == "pending"
          and rd.get("pending") == 2)
    rd2 = okf.inbox(agent, "read", r2["id"])
    check("inbox read：note 一并返回",
          rd2.get("note") == "keep an eye"
          and "second excerpt" in (rd2.get("text") or ""))

    # consume: moves to _inbox/.consumed/, drops from pending.
    c = okf.inbox(agent, "consume", r1["id"])
    check("inbox consume：返回 consumed/archived/pending=1",
          c.get("consumed") is True and c.get("pending") == 1
          and isinstance(c.get("archived"), str)
          and c["archived"].startswith("_inbox/.consumed/"))
    archived = base / "_inbox" / ".consumed" / f"{r1['id']}.md"
    check("inbox consume：文件移入 _inbox/.consumed/（可恢复）",
          archived.is_file() and not (base / "_inbox" / f"{r1['id']}.md").exists())
    check("inbox consume：agent_index 的 inbox_pending 减为 1",
          okf.agent_index(agent).get("inbox_pending") == 1)
    try:
        okf.inbox(agent, "read", r1["id"])
        check("inbox：已 consume 的 id 不再可读", False)
    except FileNotFoundError:
        check("inbox：已 consume 的 id 不再可读", True)
    check("inbox consume：归档文件不被当作 concept 收录",
          all(not m["concept_id"].startswith("_inbox")
              for m in fts.list_meta(base)))

    # discard: removes the file.
    d = okf.inbox(agent, "discard", r2["id"])
    check("inbox discard：返回 discarded/pending=0",
          d.get("discarded") is True and d.get("pending") == 0)
    check("inbox discard：文件已删除",
          not (base / "_inbox" / f"{r2['id']}.md").exists())
    idx = okf.agent_index(agent)
    check("agent_index：pending 归零后不再出现 inbox_pending",
          "inbox_pending" not in idx and "inbox_items" not in idx)
    check("inbox list：清空后 pending=0 / items 空",
          okf.inbox(agent, "list") == {"agent_id": agent, "action": "list",
                                       "pending": 0, "items": []})

    # Errors: unknown id / invalid action / unknown agent / traversal ids.
    try:
        okf.inbox(agent, "read", "no-such-id")
        check("inbox：未知 id 报错", False)
    except FileNotFoundError as e:
        check(f"inbox：未知 id 报错 ({e})", "not found" in str(e).lower())
    try:
        okf.inbox(agent, "consume", "no-such-id")
        check("inbox：consume 未知 id 报错", False)
    except FileNotFoundError:
        check("inbox：consume 未知 id 报错", True)
    try:
        okf.inbox(agent, "bogus")
        check("inbox：非法 action 报错", False)
    except ValueError as e:
        check(f"inbox：非法 action 报错 ({e})",
              "invalid inbox action" in str(e))
    try:
        okf.inbox("no-such-agent-p2", "list")
        check("inbox：不存在 agent 报错", False)
    except FileNotFoundError:
        check("inbox：不存在 agent 报错", True)


# ---- 4) rejections: traversal / bad agent ids ---------------------------

def test_rejections(check):
    agent = "p2-reject"
    okf.create_agent(agent, name="p2 reject")
    base = okf.kb_root() / "agents" / agent
    outside = okf.kb_root() / "agents" / "outside-p2.md"
    outside.write_text("---\ntype: Capture\n---\nsecret", encoding="utf-8")
    for bad_id in ("../outside-p2", "..\\outside-p2", "/etc/passwd",
                   "a/b", "a\\b", "..", ".consumed", "x:y", "", "  "):
        for act in ("read", "consume", "discard"):
            try:
                okf.inbox(agent, act, bad_id)
                check(f"inbox：拒绝穿越/非法 id {bad_id!r} ({act})", False)
            except ValueError:
                check(f"inbox：拒绝穿越/非法 id {bad_id!r} ({act})", True)
    check("inbox：穿越尝试未触碰外部文件", outside.exists())
    outside.unlink()

    for bad_agent in ("../outside", "..\\outside", "a/b", "", "  "):
        try:
            okf.capture(bad_agent, "text")
            check(f"capture：拒绝非法 agent_id {bad_agent!r}", False)
        except ValueError:
            check(f"capture：拒绝非法 agent_id {bad_agent!r}", True)

    # Server tool pass-through returns the {"error": ...} shape.
    from ensoul import server
    err = json.loads(server.wiki_capture(agent, "   "))
    check("MCP 工具：wiki_capture 空文本返回 error", "error" in err)
    err2 = json.loads(server.wiki_inbox(agent, "read", "missing"))
    check("MCP 工具：wiki_inbox 未知 id 返回 error", "error" in err2)
    ok = json.loads(server.wiki_capture(agent, "via server tool"))
    check("MCP 工具：wiki_capture 正常返回 pending=1",
          "error" not in ok and ok.get("pending") == 1)
    served = json.loads(server.agent_index(agent))
    check("MCP 工具：agent_index 经壳层也带 inbox_pending",
          served.get("inbox_pending") == 1)
    json.loads(server.wiki_inbox(agent, "discard", ok["id"]))


# ---- 5a) CLI subprocess --------------------------------------------------

def _run_cli(env_kb, args, stdin_text=None):
    env = {**os.environ, "ENSOUL_KB": env_kb}
    for name in _ENV_NAMES:
        env.pop(name, None)
    return subprocess.run(
        [sys.executable, "-m", "ensoul.capture_cmd", *args],
        cwd=str(REPO), env=env, input=stdin_text,
        capture_output=True, text=True, encoding="utf-8", timeout=60)


def test_cli_subprocess(check):
    with tempfile.TemporaryDirectory() as tmp_kb:
        # agent must exist first (create via okf with the temp KB active)
        from ensoul import okf as _okf
        saved = os.environ.get("ENSOUL_KB")
        os.environ["ENSOUL_KB"] = tmp_kb
        try:
            _okf.create_agent("p2-cli", name="p2 cli")
        finally:
            if saved is None:
                os.environ.pop("ENSOUL_KB", None)
            else:
                os.environ["ENSOUL_KB"] = saved

        p = _run_cli(tmp_kb, ["capture", "--agent", "p2-cli",
                              "--source", "claude-hook",
                              "--text", "CLI 摘录：要点 A"])
        check("CLI：capture --text 退出码 0 且输出 JSON",
              p.returncode == 0)
        out = json.loads(p.stdout) if p.returncode == 0 else {}
        check("CLI：capture --text 返回 id + pending=1",
              bool(out.get("id")) and out.get("pending") == 1
              and out.get("source") == "claude-hook")
        item_id = out.get("id", "")

        p_stdin = _run_cli(tmp_kb, ["capture", "--agent", "p2-cli"],
                           stdin_text="stdin 摘录：要点 B")
        out2 = json.loads(p_stdin.stdout) if p_stdin.returncode == 0 else {}
        check("CLI：capture 从 stdin 读文本并写入 pending=2",
              p_stdin.returncode == 0 and out2.get("pending") == 2
              and bool(out2.get("id")))
        item2 = out2.get("id", "")

        p_list = _run_cli(tmp_kb, ["inbox", "--agent", "p2-cli", "list"])
        lst = json.loads(p_list.stdout) if p_list.returncode == 0 else {}
        check("CLI：inbox list 返回 pending=2 两条",
              p_list.returncode == 0 and lst.get("pending") == 2
              and len(lst.get("items") or []) == 2)

        p_read = _run_cli(tmp_kb, ["inbox", "--agent", "p2-cli", "read",
                                   "--id", item_id])
        rd = json.loads(p_read.stdout) if p_read.returncode == 0 else {}
        check("CLI：inbox read 返回全文",
              p_read.returncode == 0
              and "要点 A" in (rd.get("text") or ""))

        p_cons = _run_cli(tmp_kb, ["inbox", "--agent", "p2-cli", "consume",
                                   "--id", item_id])
        cons = json.loads(p_cons.stdout) if p_cons.returncode == 0 else {}
        check("CLI：inbox consume 归档且 pending=1",
              p_cons.returncode == 0 and cons.get("consumed") is True
              and cons.get("pending") == 1)

        p_disc = _run_cli(tmp_kb, ["inbox", "--agent", "p2-cli", "discard",
                                   "--id", item2])
        disc = json.loads(p_disc.stdout) if p_disc.returncode == 0 else {}
        check("CLI：inbox discard 删除且 pending=0",
              p_disc.returncode == 0 and disc.get("discarded") is True
              and disc.get("pending") == 0)

        # Error paths: non-zero exit + JSON error.
        p_bad = _run_cli(tmp_kb, ["inbox", "--agent", "p2-cli", "read",
                                  "--id", "nope"])
        check("CLI：未知 id 退出码 1 且输出 error",
              p_bad.returncode == 1 and "error" in json.loads(p_bad.stdout))
        p_empty = _run_cli(tmp_kb, ["capture", "--agent", "p2-cli",
                                    "--text", "   "])
        check("CLI：空文本退出码 1 且输出 error",
              p_empty.returncode == 1 and "error" in json.loads(p_empty.stdout))
        p_noagent = _run_cli(tmp_kb, ["capture", "--agent", "nope",
                                      "--text", "x"])
        check("CLI：不存在 agent 退出码 1 且输出 error",
              p_noagent.returncode == 1
              and "error" in json.loads(p_noagent.stdout))

        # pyproject console-script entry exists.
        pyproject = (REPO / "pyproject.toml").read_text(encoding="utf-8")
        check("CLI：pyproject 注册 ensoul 控制台入口",
              'ensoul = "ensoul.capture_cmd:main"' in pyproject)

        # Everything ends up in the temp KB, nothing in the real KB.
        kb_agents = Path(tmp_kb) / "agents" / "p2-cli"
        check("CLI：inbox 文件落在临时 KB 的 _inbox 下",
              (kb_agents / "_inbox" / ".consumed" / f"{item_id}.md").is_file())

        # Make sure the child process's KB is flushed from this process's
        # sqlite cache before the TemporaryDirectory cleans up (Windows).
        fts.reset_cache_for_tests()


# ---- 5b) MCP stdio + HTTP route -----------------------------------------

_EXPECTED_TOOLS = {
    "list_agents", "create_agent", "delete_agent", "agent_index",
    "wiki_search", "wiki_read", "wiki_write_concept",
    "wiki_delete_concept", "wiki_capture", "wiki_inbox", "wiki_append_log",
}


async def check_mcp_registration(check):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    with tempfile.TemporaryDirectory() as tmp_kb:
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "ensoul.server"],
            cwd=str(REPO),
            env={**os.environ, "ENSOUL_KB": tmp_kb},
        )
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                tools = await session.list_tools()
                names = {t.name for t in tools.tools}
                check("MCP：list_tools 注册 11 个工具（含 wiki_capture/wiki_inbox）",
                      names == _EXPECTED_TOOLS)

                async def call(tool, **args):
                    r = await session.call_tool(tool, args)
                    block = r.content[0]
                    return json.loads(getattr(block, "text", "{}"))

                await call("create_agent", agent_id="p2-mcp",
                           name="P2 MCP fixture")
                cap = await call("wiki_capture", agent_id="p2-mcp",
                                 text="MCP 摘录：双塔召回",
                                 source="hook", note="mcp note")
                check("MCP：wiki_capture 经 stdio 可调用，pending=1",
                      bool(cap.get("id")) and cap.get("pending") == 1)
                idx = await call("agent_index", agent_id="p2-mcp")
                check("MCP：agent_index 返回 inbox_pending=1 + items",
                      idx.get("inbox_pending") == 1
                      and (idx.get("inbox_items") or [{}])[0].get("id")
                      == cap["id"])
                lst = await call("wiki_inbox", agent_id="p2-mcp",
                                 action="list")
                check("MCP：wiki_inbox list 可见条目",
                      lst.get("pending") == 1
                      and lst["items"][0]["id"] == cap["id"])
                rd = await call("wiki_inbox", agent_id="p2-mcp",
                                action="read", id=cap["id"])
                check("MCP：wiki_inbox read 返回全文",
                      "双塔召回" in (rd.get("text") or ""))
                hits = await call("wiki_search", agent_id="p2-mcp",
                                  query="双塔召回")
                check("MCP：inbox 摘录不出现在 wiki_search",
                      all(not h["concept_id"].startswith("_inbox")
                          for h in hits))
                cons = await call("wiki_inbox", agent_id="p2-mcp",
                                  action="consume", id=cap["id"])
                check("MCP：wiki_inbox consume 成功且 pending=0",
                      cons.get("consumed") is True
                      and cons.get("pending") == 0)
                idx2 = await call("agent_index", agent_id="p2-mcp")
                check("MCP：consume 后 agent_index 不再报 inbox_pending",
                      "inbox_pending" not in idx2)
                bad = await call("wiki_inbox", agent_id="p2-mcp",
                                 action="read", id="nope")
                check("MCP：未知 id 返回 error", "error" in bad)


async def check_http_route(check):
    try:
        import uvicorn
    except ImportError:
        print("  [SKIP] uvicorn not installed — HTTP route check skipped")
        return
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client
    from ensoul import http as http_server

    token = "test-p2-token-0123456789"
    saved = {k: os.environ.get(k) for k in ("ENSOUL_KB", "ENSOUL_MCP_TOKEN")}
    with tempfile.TemporaryDirectory() as tmp_kb:
        os.environ["ENSOUL_KB"] = tmp_kb
        os.environ["ENSOUL_MCP_TOKEN"] = token
        try:
            app = http_server.create_app()
            config = uvicorn.Config(app, host="127.0.0.1", port=0,
                                    log_level="warning")
            server = uvicorn.Server(config)
            task = asyncio.create_task(server.serve())
            try:
                while not server.started:
                    await asyncio.sleep(0.05)
                port = server.servers[0].sockets[0].getsockname()[1]
                url = f"http://127.0.0.1:{port}/mcp"
                async with streamablehttp_client(
                        url, headers={
                            "Authorization": f"Bearer {token}",
                            "X-Machine-Id": "p2-http-test",
                        }) as (read, write, _sid):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        tools = await session.list_tools()
                        names = {t.name for t in tools.tools}
                        check("HTTP：tools/list 含 wiki_capture/wiki_inbox（共 11）",
                              names == _EXPECTED_TOOLS)

                        async def call(tool, **args):
                            r = await session.call_tool(tool, args)
                            block = r.content[0]
                            return json.loads(getattr(block, "text", "{}"))

                        await call("create_agent", agent_id="p2-http",
                                   name="P2 HTTP fixture")
                        cap = await call("wiki_capture", agent_id="p2-http",
                                         text="HTTP 摘录：要点", source="hook")
                        check("HTTP：wiki_capture 路由可达，pending=1",
                              bool(cap.get("id")) and cap.get("pending") == 1)
                        idx = await call("agent_index", agent_id="p2-http")
                        check("HTTP：agent_index 返回 inbox_pending=1",
                              idx.get("inbox_pending") == 1)
                        rd = await call("wiki_inbox", agent_id="p2-http",
                                        action="read", id=cap["id"])
                        check("HTTP：wiki_inbox read 返回全文",
                              "HTTP 摘录" in (rd.get("text") or ""))
                        disc = await call("wiki_inbox", agent_id="p2-http",
                                          action="discard", id=cap["id"])
                        check("HTTP：wiki_inbox discard 成功且 pending=0",
                              disc.get("discarded") is True
                              and disc.get("pending") == 0)
            finally:
                server.should_exit = True
                await task
                fts.reset_cache_for_tests()
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


# ---- 6) docs / rule consistency -----------------------------------------

def test_docs_consistency(check):
    from ensoul import http as http_server, server

    shell = (REPO / "ensoul" / "SHELL.md").read_text(encoding="utf-8")
    workflow = (REPO / "WORKFLOW.md").read_text(encoding="utf-8")
    readme_en = (REPO / "README.md").read_text(encoding="utf-8")
    readme_zh = (REPO / "README.zh-CN.md").read_text(encoding="utf-8")
    design = (REPO / "docs" / "DESIGN.md").read_text(encoding="utf-8")
    multica_shell = (REPO / "shells" / "multica" / "AGENTS.md").read_text(
        encoding="utf-8")

    check("docs：SHELL.md 含 inbox_pending 处置规则 + capture != memory",
          "inbox_pending" in shell and "wiki_inbox" in shell
          and "wiki_capture" in shell and "never concepts" in shell)
    check("docs：SHELL.md 含 wiki_capture/wiki_inbox 工具名",
          "wiki_capture" in shell and "wiki_inbox" in shell)
    check("docs：WORKFLOW.md 含 inbox_pending 规则 + consume/discard 流程",
          "inbox_pending" in workflow and "wiki_capture" in workflow
          and "wiki_inbox" in workflow
          and "consume" in workflow and "discard" in workflow
          and "capture ≠ memory" in workflow)
    check("docs：WORKFLOW 工具速查标 11 个",
          "工具速查（11 个" in workflow)
    check("docs：README 中英均列出 wiki_capture/wiki_inbox + 11 工具",
          "wiki_capture" in readme_en and "wiki_inbox" in readme_en
          and "wiki_capture" in readme_zh and "wiki_inbox" in readme_zh
          and "11 Tools" in readme_en and "11 tools" in readme_en
          and "11 个工具" in readme_zh)
    check("docs：DESIGN 工具清单含 11 工具 + capture 说明",
          "wiki_capture" in design and "wiki_inbox" in design
          and "11 个" in design and "_inbox" in design)
    check("docs：shells/multica 薄壳含 inbox_pending 规则",
          "inbox_pending" in multica_shell and "wiki_inbox" in multica_shell)

    func_names = {fn.__name__ for fn in http_server._TOOL_FUNCS}
    check("工具清单：http._TOOL_FUNCS == server 11 工具",
          func_names == _EXPECTED_TOOLS
          and all(hasattr(server, n) for n in _EXPECTED_TOOLS))
    missing_docs = [
        name for name in _EXPECTED_TOOLS
        if name not in readme_en or name not in readme_zh
        or name not in workflow
    ]
    check(f"工具清单：11 个工具名在 README(中英)/WORKFLOW 均列出 ({missing_docs})",
          not missing_docs)


# ---- runner --------------------------------------------------------------

def main():
    saved_env = {name: os.environ.get(name) for name in _ENV_NAMES}
    _clear_embedding_env()
    fts.reset_cache_for_tests()
    ok_count = 0
    fail_count = 0

    def check(label, cond):
        nonlocal ok_count, fail_count
        if cond:
            ok_count += 1
            print(f"  [OK] {label}")
        else:
            fail_count += 1
            print(f"  [FAIL] {label}")

    from tests.test_hybrid_search import FakeEmbeddingServer

    with tempfile.TemporaryDirectory() as tmp:
        os.environ["ENSOUL_KB"] = tmp
        srv = FakeEmbeddingServer()
        srv.start()
        try:
            print("=" * 60)
            print("  1) capture + agent_index inbox hint")
            print("=" * 60)
            test_capture_and_agent_index(check)

            print("\n" + "=" * 60)
            print("  2) inbox excluded from search / meta / dedup")
            print("=" * 60)
            test_inbox_excluded_from_search(check, srv)

            print("\n" + "=" * 60)
            print("  3) inbox list/read/consume/discard + errors")
            print("=" * 60)
            test_inbox_actions(check)

            print("\n" + "=" * 60)
            print("  4) rejections: traversal / empty / unknown agent")
            print("=" * 60)
            test_rejections(check)

            print("\n" + "=" * 60)
            print("  5a) CLI subprocess (capture / inbox)")
            print("=" * 60)
            test_cli_subprocess(check)

            print("\n" + "=" * 60)
            print("  5b) MCP stdio registration + HTTP route")
            print("=" * 60)
            asyncio.run(check_mcp_registration(check))
            asyncio.run(check_http_route(check))

            print("\n" + "=" * 60)
            print("  6) docs / rule consistency")
            print("=" * 60)
            test_docs_consistency(check)
        finally:
            srv.stop()
            fts.reset_cache_for_tests()
            os.environ.pop("ENSOUL_KB", None)
            for name, val in saved_env.items():
                if val is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = val

    print("\n" + "=" * 50)
    if fail_count == 0:
        print(f"  P2 CAPTURE GOOD. {ok_count} checks passed.")
    else:
        print(f"  {fail_count} FAILED, {ok_count} passed.")
    print("=" * 50)
    return fail_count == 0


if __name__ == "__main__":
    sys.exit(0 if main() else 1)
