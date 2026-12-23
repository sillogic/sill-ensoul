"""P1 lifecycle regression tests: write-time dedup warnings + superseded
lifecycle + wiki_delete_concept.

Covers:
  1. wiki_write_concept returns non-blocking `warnings` only when similar
     concepts exist (title normalization / SequenceMatcher / embedding cosine),
     and the no-warning result shape is byte-for-byte the old shape;
  2. superseded concepts are demoted after active ones (after fusion) in BOTH
     pure-FTS and hybrid paths, with status/superseded_by annotations;
     wiki_read / agent_index annotate superseded entries only;
  3. wiki_delete_concept moves files to .trash/<concept_id>.<UTC ts>.md,
     clears FTS/meta/embeddings, refuses reserved/persona files and path
     traversal, errors clearly on missing concepts; MCP stdio registration and
     the HTTP transport route are reachable;
  4. rule/doc consistency: SHELL.md + WORKFLOW.md carry the two superseded
     rules, README (en/zh) lists the current tool set including
     wiki_delete_concept (P2 added wiki_capture/wiki_inbox on top: 11 tools).

Hybrid checks use the stdlib fake embedding server from test_hybrid_search
(no real embedding endpoint exists on this machine).

Usage: python -m tests.test_p1_lifecycle
"""
import asyncio
import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

from ensoul import fts, okf

REPO = Path(__file__).resolve().parent.parent


# ---- env helpers ---------------------------------------------------------

_ENV_NAMES = ("ENSOUL_EMBEDDING_URL", "ENSOUL_EMBEDDING_MODEL",
              "ENSOUL_EMBEDDING_KEY", "ENSOUL_EMBEDDING_TIMEOUT")


def _clear_embedding_env():
    for name in _ENV_NAMES:
        os.environ.pop(name, None)


def _emb_rows(agent_dir: Path) -> list[dict]:
    conn = fts._connect(agent_dir)
    rows = conn.execute(
        "SELECT concept_id, model, dim, content_hash, vec FROM embeddings"
    ).fetchall()
    return [dict(r) for r in rows]


def _find_warning(warnings, **want) -> bool:
    return any(isinstance(w, dict) and all(w.get(k) == v for k, v in want.items())
               for w in (warnings or []))


# ---- 1) write-time dedup warnings ---------------------------------------

def test_write_dedup_warnings(check, srv):
    from tests.test_hybrid_search import emb_env, _EMB_MODEL

    agent = "p1-dedup"
    with emb_env():
        okf.create_agent(agent, name="p1 dedup")
        base = okf.kb_root() / "agents" / agent

        r_first = okf.write_concept(
            agent, "projects/recsys", "Project", title="推荐系统重构",
            body="召回双塔，精排 GBDT", tags=["recsys"])
        check("写入：无近似条目时不带 warnings key", "warnings" not in r_first)
        check("写入：无警告时返回形状与旧一致",
              set(r_first.keys()) == {"agent_id", "concept_id",
                                      "frontmatter", "body"})

        # Normalized-equal title (case/whitespace/punctuation stripped).
        r_sim = okf.write_concept(
            agent, "projects/recsys-copy", "Project",
            title="  推荐系统 重构!  ", body="another body")
        check("查重：近似标题写入仍成功",
              r_sim["concept_id"] == "projects/recsys-copy"
              and (base / "projects" / "recsys-copy.md").exists())
        check("查重：近似标题返回 similar_exists warning",
              _find_warning(r_sim.get("warnings"), kind="similar_exists",
                            concept_id="projects/recsys"))
        w = next(w for w in r_sim.get("warnings", [])
                 if w.get("kind") == "similar_exists")
        check("查重：warning 带人类可读 reason 与原 title",
              w.get("title") == "推荐系统重构"
              and isinstance(w.get("reason"), str) and w["reason"])

        # English case/punctuation normalization + SequenceMatcher near match.
        okf.write_concept(agent, "expertise/overfit", "Reference",
                          title="Overfitting Prevention",
                          body="dropout early stop")
        r_en = okf.write_concept(agent, "expertise/overfit-v2", "Reference",
                                 title="overfitting  prevention!!",
                                 body="different text")
        check("查重：英文大小写/标点归一后命中",
              _find_warning(r_en.get("warnings"), kind="similar_exists",
                            concept_id="expertise/overfit"))
        r_ratio = okf.write_concept(
            agent, "expertise/overfit-v3", "Reference",
            title="Overfitting Preventio", body="typo near duplicate")
        check("查重：SequenceMatcher >= 0.75 命中",
              _find_warning(r_ratio.get("warnings"), kind="similar_exists",
                            concept_id="expertise/overfit"))

        # Unrelated title => no warnings key at all, exact old shape.
        r_unrel = okf.write_concept(
            agent, "expertise/quantum", "Reference",
            title="量子纠缠退相干机制", body="完全不同的主题")
        check("查重：无关标题无 warnings key", "warnings" not in r_unrel)
        check("查重：无关标题返回形状与旧一致",
              set(r_unrel.keys()) == {"agent_id", "concept_id",
                                      "frontmatter", "body"})

        # Updating the same concept must not warn about itself (it may still
        # warn about the copy written above, but never about its own id).
        r_self = okf.write_concept(
            agent, "projects/recsys", "Project", title="推荐系统重构",
            body="更新后的正文")
        check("查重：更新自身不与自己比较（warnings 无 self）",
              not _find_warning(r_self.get("warnings"),
                                concept_id="projects/recsys"))
        r_self_clean = okf.write_concept(
            agent, "expertise/quantum", "Reference",
            title="量子纠缠退相干机制", body="更新后的无关条目")
        check("查重：无近似条目时更新自身也无 warnings",
              "warnings" not in r_self_clean)

        # Superseded lifecycle without hard validation + soft warning.
        r_old = okf.write_concept(
            agent, "projects/legacy-note", "Project",
            title="Legacy Unique Finding", body="old conclusion",
            extra={"status": "superseded",
                   "superseded_by": "projects/not-yet-written"})
        check("superseded：写入成功（不校验目标存在）",
              (base / "projects" / "legacy-note.md").exists()
              and r_old["frontmatter"].get("status") == "superseded")
        check("superseded：superseded_by 未写目标给 warning",
              _find_warning(r_old.get("warnings"),
                            kind="superseded_by_missing",
                            concept_id="projects/legacy-note",
                            superseded_by="projects/not-yet-written"))
        check("superseded：read_concept 顶层标注 status/superseded_by",
              r_old.get("status") == "superseded"
              and r_old.get("superseded_by") == "projects/not-yet-written")

        # Write the replacement (unrelated title so no dedup noise), then
        # re-write the old entry: target exists => no superseded_by warning.
        okf.write_concept(agent, "projects/not-yet-written", "Project",
                          title="Replacement Conclusion", body="new conclusion")
        r_old2 = okf.write_concept(
            agent, "projects/legacy-note", "Project",
            title="Legacy Unique Finding", body="old conclusion updated",
            extra={"status": "superseded",
                   "superseded_by": "projects/not-yet-written"})
        check("superseded：目标已存在后不再报 superseded_by_missing",
              not _find_warning(r_old2.get("warnings"),
                                kind="superseded_by_missing"))

        # wiki_read: active keeps old shape; superseded exposes status fields.
        read_active = okf.read_concept(agent, "projects/recsys")
        check("wiki_read：active 原形状（无 status/superseded_by）",
              "status" not in read_active and "superseded_by" not in read_active
              and set(read_active.keys()) == {"agent_id", "concept_id",
                                              "frontmatter", "body"})
        read_sup = okf.read_concept(agent, "projects/legacy-note")
        check("wiki_read：superseded 顶层带 status/superseded_by",
              read_sup.get("status") == "superseded"
              and read_sup.get("superseded_by") == "projects/not-yet-written"
              and read_sup["frontmatter"].get("status") == "superseded")

        # agent_index: superseded concept row annotated, active row unchanged.
        idx = okf.agent_index(agent)
        rows = {c["concept_id"]: c for c in idx["concepts"]}
        check("agent_index：active 行形状不变",
              set(rows["projects/recsys"].keys()) ==
              {"concept_id", "title", "type"})
        sup_row = rows.get("projects/legacy-note") or {}
        check("agent_index：superseded 行带 status/superseded_by",
              sup_row.get("status") == "superseded"
              and sup_row.get("superseded_by") == "projects/not-yet-written"
              and sup_row.get("title") == "Legacy Unique Finding"
              and sup_row.get("type") == "Project")

    # Embedding similarity path (fake server): same semantic bucket but
    # unrelated titles => cosine >= 0.85 warning.
    with emb_env(url=srv.base + "/v1", model=_EMB_MODEL, timeout="2"):
        agent_e = "p1-dedup-embed"
        okf.create_agent(agent_e, name="p1 dedup embedding")
        okf.write_concept(
            agent_e, "projects/emb-a", "Project", title="甲条目",
            body="双塔召回 推荐 排序", tags=["recsys"])
        r_emb = okf.write_concept(
            agent_e, "projects/emb-b", "Project", title="Two Tower Notes",
            body="双塔召回 推荐 排序", tags=["recsys"])
        check("查重(embedding)：cosine >= 0.85 命中",
              _find_warning(r_emb.get("warnings"), kind="similar_exists",
                            concept_id="projects/emb-a"))
        emb_w = next((w for w in r_emb.get("warnings", [])
                      if w.get("kind") == "similar_exists"), {})
        check("查重(embedding)：reason 说明 embedding 相似度",
              "embedding" in (emb_w.get("reason") or "").lower()
              and "cosine" in (emb_w.get("reason") or "").lower())

        # Different semantic bucket + unrelated title => no warnings.
        r_other = okf.write_concept(
            agent_e, "projects/emb-c", "Project", title="Gamma Topic",
            body="文本分类 情感分析 BERT", tags=["nlp"])
        check("查重(embedding)：不同语义桶不误报",
              "warnings" not in r_other)

    # Broken endpoint: detection never blocks or raises; title dedup still
    # works if applicable, unrelated write stays clean.
    with emb_env(url=srv.base + "/fail500", model=_EMB_MODEL, timeout="0.3"):
        r_broken = okf.write_concept(
            agent, "expertise/broken-endpoint-note", "Reference",
            title="Completely Independent Topic", body="write must succeed")
        check("查重：embedding 端点坏时写入成功且无 warnings",
              r_broken["concept_id"] == "expertise/broken-endpoint-note"
              and "warnings" not in r_broken)


# ---- 2) superseded ordering in pure FTS + hybrid ------------------------

def test_superseded_search_ordering(check, srv):
    from tests.test_hybrid_search import emb_env, _EMB_MODEL

    agent = "p1-superseded-search"
    with emb_env():
        okf.create_agent(agent, name="p1 superseded search")
        base = okf.kb_root() / "agents" / agent
        okf.write_concept(
            agent, "projects/current", "Project", title="Current Dual Tower",
            body="双塔 文本分类 情感分析 BERT NLP", tags=["retrieval"])
        okf.write_concept(
            agent, "projects/legacy", "Project", title="Legacy Dual Tower",
            body="双塔 双塔 双塔 推荐 双塔", tags=["retrieval"],
            extra={"status": "superseded",
                   "superseded_by": "projects/current"})

        # Fixture sanity: sync index, then raw FTS (BM25) puts the superseded
        # doc first, so the active-first partition is doing real work below.
        okf.agent_index(agent)
        raw_ids = [h["concept_id"] for h in fts.search(base, "双塔", limit=10)]
        check("fixture：原始 FTS 排序 superseded 在前",
              raw_ids[:2] == ["projects/legacy", "projects/current"])

        hits = okf.search(agent, "双塔", limit=5)
        ids = [h["concept_id"] for h in hits]
        check("pure-FTS：superseded 稳定降级排后",
              ids[:2] == ["projects/current", "projects/legacy"])
        active_row, sup_row = hits[0], hits[1]
        check("pure-FTS：superseded 行带 status/superseded_by",
              sup_row.get("status") == "superseded"
              and sup_row.get("superseded_by") == "projects/current")
        check("pure-FTS：active 行形状不变（无多余字段）",
              set(active_row.keys()) == {"agent_id", "concept_id", "title",
                                         "type", "score", "snippet"}
              and "status" not in active_row
              and "superseded_by" not in active_row)
        check("pure-FTS：superseded 也带原 6 字段",
              {"agent_id", "concept_id", "title", "type", "score",
               "snippet"} <= set(sup_row.keys()))

        # limit=1 must still return the active hit (not crowded out).
        one = okf.search(agent, "双塔", limit=1)
        check("pure-FTS：limit=1 仍优先 active",
              [h["concept_id"] for h in one] == ["projects/current"])

    # Hybrid path (fake embedding server): the superseded doc is both a
    # stronger FTS match and a closer vector match; partition must still put
    # the active doc first after RRF fusion.
    with emb_env(url=srv.base + "/v1", model=_EMB_MODEL, timeout="2"):
        hits_h = okf.search(agent, "双塔", limit=5)
        ids_h = [h["concept_id"] for h in hits_h]
        check("hybrid：两条都被召回且 active 排第一",
              ids_h[:2] == ["projects/current", "projects/legacy"])
        h_active, h_sup = hits_h[0], hits_h[1]
        check("hybrid：superseded 行带 status/superseded_by",
              h_sup.get("status") == "superseded"
              and h_sup.get("superseded_by") == "projects/current")
        check("hybrid：active 行形状不变（无多余字段）",
              set(h_active.keys()) == {"agent_id", "concept_id", "title",
                                       "type", "score", "snippet"}
              and "status" not in h_active
              and "superseded_by" not in h_active)
        check("hybrid：superseded 排后但分数仍是 RRF 正分",
              h_sup.get("score", 0) > 0
              and h_active.get("score", 0) > 0)

    # Stable partition unit check: order within each group preserved.
    rows = [{"concept_id": "s1", "status": "superseded"},
            {"concept_id": "a1"},
            {"concept_id": "s2", "status": "superseded"},
            {"concept_id": "a2"}]
    part = okf._partition_superseded(rows, limit=10)
    check("分区：active 在前、superseded 在后且组内顺序稳定",
          [r["concept_id"] for r in part] == ["a1", "a2", "s1", "s2"])
    check("分区：遵守 limit",
          [r["concept_id"] for r in okf._partition_superseded(rows, 2)]
          == ["a1", "a2"])


# ---- 3) wiki_delete_concept ---------------------------------------------

def test_delete_concept_okf(check, srv):
    from tests.test_hybrid_search import emb_env, _EMB_MODEL

    agent = "p1-delete"
    with emb_env():
        okf.create_agent(agent, name="p1 delete")
        base = okf.kb_root() / "agents" / agent

    with emb_env(url=srv.base + "/v1", model=_EMB_MODEL, timeout="2"):
        okf.write_concept(agent, "projects/trash-me", "Project",
                          title="Trash Me", body="unique-delete-needle")
        okf.write_concept(agent, "projects/keep-me", "Project",
                          title="Keep Me", body="keep-this-needle")
        # Trigger index sync + embeddings so all three stores are populated.
        okf.search(agent, "unique-delete-needle")
        okf.agent_index(agent)
        check("delete fixture：meta/FTS/embeddings 均有该条",
              fts.get_meta(base, "projects/trash-me") is not None
              and any(h["concept_id"] == "projects/trash-me"
                      for h in fts.search(base, "unique-delete-needle", 10))
              and "projects/trash-me" in fts.cached_embeddings(
                  base, _EMB_MODEL))

        res = okf.delete_concept(agent, "projects/trash-me")
        trashed = Path(res["trashed"])
        check("delete：返回 deleted + trashed 路径",
              res.get("deleted") is True
              and res.get("concept_id") == "projects/trash-me"
              and trashed.exists())
        check("delete：移入 <agent_dir>/.trash，带 UTC 时间戳",
              ".trash" in trashed.parts
              and trashed.name.startswith("trash-me.")
              and trashed.name.endswith(".md"))
        check("delete：原文件已不在原位",
              not (base / "projects" / "trash-me.md").exists())
        check("delete：内容可从 .trash 恢复（未真正删除）",
              "unique-delete-needle" in trashed.read_text(encoding="utf-8"))
        check("delete：meta 行已清除",
              fts.get_meta(base, "projects/trash-me") is None)
        check("delete：FTS 检索不到",
              all(h["concept_id"] != "projects/trash-me"
                  for h in fts.search(base, "unique-delete-needle", 10)))
        check("delete：embeddings 行已清除",
              "projects/trash-me" not in fts.cached_embeddings(
                  base, _EMB_MODEL))
        check("delete：其它 concept 不受影响",
              fts.get_meta(base, "projects/keep-me") is not None
              and any(h["concept_id"] == "projects/keep-me"
                      for h in fts.search(base, "keep-this-needle", 10)))

        # Next sync / search must not re-index the .trash file.
        okf.search(agent, "unique-delete-needle")
        okf.agent_index(agent)
        check("delete：.trash 不会在下次同步被重新索引",
              fts.get_meta(base, "projects/trash-me") is None
              and all(h["concept_id"] != "projects/trash-me"
                      for h in fts.search(base, "unique-delete-needle", 10)))

        # Reserved OKF files + persona are refused (and left untouched).
        for bad in ("AGENT", "index", "log"):
            try:
                okf.delete_concept(agent, bad)
                check(f"delete：拒绝保留文件 {bad}.md", False)
            except ValueError as e:
                check(f"delete：拒绝保留文件 {bad}.md ({e})", True)
        check("delete：保留文件仍存在",
              all((base / n).exists()
                  for n in ("AGENT.md", "index.md", "log.md")))

        # Path traversal / malformed concept_ids are refused.
        outside = base.parent / "outside-secret.md"
        outside.write_text("---\ntype: Project\n---\nsecret", encoding="utf-8")
        for bad in ("../outside-secret", "..\\outside-secret",
                    "/etc/passwd", "projects/../../outside-secret",
                    "projects//double", "./relative", "", "projects/./x"):
            try:
                okf.delete_concept(agent, bad)
                check(f"delete：拒绝非法 concept_id {bad!r}", False)
            except ValueError:
                check(f"delete：拒绝非法 concept_id {bad!r}", True)
        check("delete：路径穿越未触碰外部文件", outside.exists())
        outside.unlink()

        # Missing concept -> clear FileNotFoundError.
        try:
            okf.delete_concept(agent, "projects/does-not-exist")
            check("delete：不存在时报错", False)
        except FileNotFoundError as e:
            check(f"delete：不存在时报错清晰 ({e})",
                  "not found" in str(e).lower())

        # Server tool pass-through returns the existing {"error": ...} style.
        from ensoul import server
        missing = json.loads(server.wiki_delete_concept(
            agent, "projects/does-not-exist"))
        check("delete：MCP 工具 error 风格一致", "error" in missing)


# ---- 3b) MCP stdio + HTTP route reachability ----------------------------

_EXPECTED_TOOLS = {
    "list_agents", "create_agent", "delete_agent", "agent_index",
    "wiki_search", "wiki_read", "wiki_write_concept",
    "wiki_delete_concept", "wiki_capture", "wiki_inbox",
    "wiki_append_log",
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
                check("MCP：list_tools 注册 11 个工具（含 wiki_delete_concept）",
                      names == _EXPECTED_TOOLS)

                async def call(tool, **args):
                    r = await session.call_tool(tool, args)
                    block = r.content[0]
                    return json.loads(getattr(block, "text", "{}"))

                await call("create_agent", agent_id="p1-mcp",
                           name="P1 MCP fixture")
                await call("wiki_write_concept", agent_id="p1-mcp",
                           concept_id="projects/temp", type="Project",
                           title="Temp Concept", body="delete via mcp")
                res = await call("wiki_delete_concept", agent_id="p1-mcp",
                                 concept_id="projects/temp")
                check("MCP：wiki_delete_concept 经 stdio 可调用且返回 trashed",
                      res.get("deleted") is True
                      and Path(res.get("trashed", "")).exists())
                missing = await call("wiki_delete_concept", agent_id="p1-mcp",
                                     concept_id="projects/missing")
                check("MCP：不存在 concept 返回 error", "error" in missing)


async def check_http_route(check):
    try:
        import uvicorn
    except ImportError:
        print("  [SKIP] uvicorn not installed — HTTP route check skipped")
        return
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client
    from ensoul import http as http_server

    token = "test-p1-token-0123456789"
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
                            "X-Machine-Id": "p1-http-test",
                        }) as (read, write, _sid):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        tools = await session.list_tools()
                        names = {t.name for t in tools.tools}
                        check("HTTP：tools/list 含 wiki_delete_concept（共 11）",
                              names == _EXPECTED_TOOLS)

                        async def call(tool, **args):
                            r = await session.call_tool(tool, args)
                            block = r.content[0]
                            return json.loads(getattr(block, "text", "{}"))

                        await call("create_agent", agent_id="p1-http",
                                   name="P1 HTTP fixture")
                        await call("wiki_write_concept", agent_id="p1-http",
                                   concept_id="projects/temp", type="Project",
                                   title="Temp Concept", body="delete via http")
                        res = await call("wiki_delete_concept",
                                         agent_id="p1-http",
                                         concept_id="projects/temp")
                        check("HTTP：wiki_delete_concept 路由可达并返回 trashed",
                              res.get("deleted") is True
                              and Path(res.get("trashed", "")).exists())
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


# ---- 4) docs / rule consistency -----------------------------------------

def test_docs_consistency(check):
    from ensoul import http as http_server, server

    shell = (REPO / "ensoul" / "SHELL.md").read_text(encoding="utf-8")
    workflow = (REPO / "WORKFLOW.md").read_text(encoding="utf-8")
    readme_en = (REPO / "README.md").read_text(encoding="utf-8")
    readme_zh = (REPO / "README.zh-CN.md").read_text(encoding="utf-8")

    check("docs：SHELL.md 含 superseded 不引用 + superseded_by 规则",
          "status: superseded" in shell and "superseded_by" in shell)
    check("docs：WORKFLOW.md 含两条 superseded 规则",
          "status: superseded" in workflow
          and "superseded_by" in workflow
          and "wiki_delete_concept" in workflow)
    check("docs：WORKFLOW 工具速查标 11 个",
          "工具速查（11 个" in workflow)
    check("docs：README 中英均列出 wiki_delete_concept + 11 工具",
          "wiki_delete_concept" in readme_en
          and "wiki_delete_concept" in readme_zh
          and "11 Tools" in readme_en and "11 tools" in readme_en
          and "11 个工具" in readme_zh)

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
            print("  1) write-time dedup warnings")
            print("=" * 60)
            test_write_dedup_warnings(check, srv)

            print("\n" + "=" * 60)
            print("  2) superseded lifecycle + search ordering")
            print("=" * 60)
            test_superseded_search_ordering(check, srv)

            print("\n" + "=" * 60)
            print("  3) wiki_delete_concept (okf)")
            print("=" * 60)
            test_delete_concept_okf(check, srv)

            print("\n" + "=" * 60)
            print("  3b) MCP stdio registration + HTTP route")
            print("=" * 60)
            asyncio.run(check_mcp_registration(check))
            asyncio.run(check_http_route(check))

            print("\n" + "=" * 60)
            print("  4) docs / rule consistency")
            print("=" * 60)
            test_docs_consistency(check)
        finally:
            srv.stop()
            # Close cached sqlite connections BEFORE TemporaryDirectory tries
            # to delete index.db (Windows holds an exclusive lock while open).
            fts.reset_cache_for_tests()
            os.environ.pop("ENSOUL_KB", None)
            for name, val in saved_env.items():
                if val is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = val

    print("\n" + "=" * 50)
    if fail_count == 0:
        print(f"  P1 LIFECYCLE GOOD. {ok_count} checks passed.")
    else:
        print(f"  {fail_count} FAILED, {ok_count} passed.")
    print("=" * 50)
    return fail_count == 0


if __name__ == "__main__":
    sys.exit(0 if main() else 1)
