"""混合检索回归测试 (P0: optional embedding + RRF hybrid search).

Covers:
  1. unconfigured => pure FTS5, behavior unchanged (no network, no embeddings);
  2. configured endpoint => synonym / cross-language recall via hybrid ranking,
     keyword queries do not regress;
  3. endpoint timeout / 500 / 404 / invalid JSON / malformed payload =>
     silent degrade to FTS-only, no exception, identical result shape;
  4. index.db schema v1 -> v2 automatic additive migration;
  5. lazy backfill cap 8, RRF fusion / dedupe / top limit, score semantics;
  6. write-time embedding is best effort (broken endpoint still writes),
     deletion / content change cleanup;
  7. snippet locates a hit in the second half of a long body.

Uses a local fake embedding HTTP server (stdlib http.server) with a
deterministic bag-of-semantic-buckets vectorizer — no external network.

Usage: python -m tests.test_hybrid_search
"""
import contextlib
import json
import math
import os
import sqlite3
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from ensoul import fts, okf

# ---- fake OpenAI-compatible embedding server -----------------------------

_EMB_MODEL = "fake-bucket-embed"

# Deterministic "semantic" groups: any keyword hit bumps that dimension. This
# makes synonym / cross-language texts land on the same axis (e.g. 推荐/双塔
# vs "recommender", 过拟合 vs "overfitting") without any real model.
_BUCKETS = [
    ["推荐", "recommend", "recommender", "recsys", "双塔", "two-tower",
     "排序模型", "召回模型"],
    ["文本分类", "text classification", "情感分析", "sentiment", "bert", "nlp"],
    ["过拟合", "overfit", "overfitting", "正则化", "regularization",
     "早停", "early stop", "dropout"],
    ["数据库", "database", "mysql", "postgresql", "postgres", "迁移",
     "migration", "切流"],
]
_EMB_DIM = len(_BUCKETS)


def fake_vec(text: str) -> list[float]:
    low = (text or "").lower()
    return [float(sum(1 for kw in group if kw.lower() in low))
            for group in _BUCKETS]


class _EmbeddingHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer with typed request/input counters for assertions."""

    daemon_threads = True

    def __init__(self, addr, handler):
        super().__init__(addr, handler)
        self.requests: list[dict] = []
        self.input_counts: list[int] = []
        self.models: list = []
        self.lock = threading.Lock()


class _Handler(BaseHTTPRequestHandler):
    server_version = "FakeEmbedding/1.0"

    def log_message(self, format, *args):  # silence request logs
        return

    def _send(self, status: int, body: bytes):
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            pass  # client timed out / closed the connection (e.g. /slow test)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length)
        path = self.path
        srv = self.server
        assert isinstance(srv, _EmbeddingHTTPServer)
        with srv.lock:
            srv.requests.append({
                "path": path,
                "auth": self.headers.get("Authorization"),
                "raw": raw,
            })
        if path.startswith("/slow"):
            time.sleep(1.0)
        if path.startswith("/fail500"):
            self._send(500, b'{"error":"boom"}')
            return
        if path.startswith("/notfound"):
            self._send(404, b'{"error":"nope"}')
            return
        if path.startswith("/badjson"):
            self._send(200, b"{not valid json")
            return
        if path.startswith("/baddata"):
            self._send(200, json.dumps(
                {"data": [{"index": 0, "embedding": ["oops"]}]}).encode())
            return
        if path.startswith("/wrongcount"):
            self._send(200, json.dumps({"data": []}).encode())
            return
        try:
            payload = json.loads(raw.decode("utf-8"))
            model = payload.get("model")
            inputs = payload.get("input")
            if isinstance(inputs, str):
                inputs = [inputs]
            with srv.lock:
                srv.models.append(model)
                srv.input_counts.append(len(inputs))
            data = [{"object": "embedding", "index": i,
                     "embedding": fake_vec(t)} for i, t in enumerate(inputs)]
            self._send(200, json.dumps(
                {"object": "list", "data": data, "model": model}).encode())
        except Exception as e:  # malformed client request
            self._send(400, json.dumps({"error": str(e)}).encode())


class FakeEmbeddingServer:
    def __init__(self):
        self.httpd = _EmbeddingHTTPServer(("127.0.0.1", 0), _Handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       daemon=True)

    @property
    def base(self) -> str:
        host, port = self.httpd.server_address[:2]
        return f"http://{host}:{port}"

    def start(self):
        self.thread.start()

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=3)

    def reset(self):
        with self.httpd.lock:
            self.httpd.requests.clear()
            self.httpd.input_counts.clear()
            self.httpd.models.clear()


# ---- env / db helpers ----------------------------------------------------

_ENV_NAMES = {
    "url": "ENSOUL_EMBEDDING_URL",
    "model": "ENSOUL_EMBEDDING_MODEL",
    "key": "ENSOUL_EMBEDDING_KEY",
    "timeout": "ENSOUL_EMBEDDING_TIMEOUT",
}


@contextlib.contextmanager
def emb_env(url=None, model=None, key=None, timeout=None):
    """Set/clear the embedding env vars for one block, then restore."""
    old = {k: os.environ.get(name) for k, name in _ENV_NAMES.items()}
    try:
        for k, val in (("url", url), ("model", model),
                       ("key", key), ("timeout", timeout)):
            name = _ENV_NAMES[k]
            if val is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = str(val)
        yield
    finally:
        for k, name in _ENV_NAMES.items():
            old_val = old[k]
            if old_val is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = old_val


def emb_rows(agent_dir: Path) -> list[dict]:
    conn = fts._connect(agent_dir)
    rows = conn.execute(
        "SELECT concept_id, model, dim, content_hash, vec FROM embeddings"
    ).fetchall()
    return [dict(r) for r in rows]


def seed_base_docs(agent_id: str) -> None:
    """Create 4 distinct concepts with embeddings DISABLED (no network)."""
    okf.create_agent(agent_id, name="hybrid fixture")
    okf.write_concept(
        agent_id, "projects/recsys", "Project", title="推荐系统重构",
        description="召回与精排",
        body="召回用双塔模型，精排用 GBDT。负采样比例 1:4，AUC 提升明显。",
        tags=["recsys"])
    okf.write_concept(
        agent_id, "projects/nlp", "Project", title="NLP 文本分类",
        description="情感分类实践",
        body="用 BERT 做情感分类，数据增强提升准确率。", tags=["nlp", "bert"])
    okf.write_concept(
        agent_id, "expertise/overfitting", "Reference", title="过拟合防治",
        description="训练稳定性",
        body="Dropout 加早停加正则化三件套。验证集 loss 反弹就停。",
        tags=["training"])
    okf.write_concept(
        agent_id, "projects/db-migration", "Project", title="数据库迁移经验",
        description="迁移演练",
        body="从 MySQL 迁到 PostgreSQL，双写校验后切流，回滚脚本先演练。",
        tags=["database"])


def _ids(results):
    return [r["concept_id"] for r in results]


# ---- test groups ---------------------------------------------------------

def test_unconfigured_is_pure_fts(check, srv):
    """1) 未配置 = 纯 FTS（不发网络请求、不写 embedding 表、返回形状不变）。"""
    agent = "hybrid-unconfigured"
    with emb_env():
        srv.reset()
        seed_base_docs(agent)
        base = okf.kb_root() / "agents" / agent

        check("未配置：写入不触发任何 embedding 请求", len(srv.httpd.requests) == 0)
        check("未配置：embeddings 表为空", emb_rows(base) == [])

        hits = okf.search(agent, "双塔")
        check("未配置：关键词检索正常", _ids(hits)[:1] == ["projects/recsys"])
        check("未配置：返回字段形状不变",
              hits and set(hits[0].keys()) == {
                  "agent_id", "concept_id", "title", "type", "score", "snippet"})
        check("未配置：score 仍是 BM25 取反 (>0)", hits[0]["score"] > 0)
        check("未配置：无关查询返回空", okf.search(agent, "量子计算") == [])
        check("未配置：搜索后仍无 embedding 行", emb_rows(base) == [])
        check("未配置：搜索不发请求", len(srv.httpd.requests) == 0)

        # Only URL set (no MODEL) => disabled; only MODEL (no URL) => disabled.
        with emb_env(url=srv.base + "/v1"):
            okf.search(agent, "双塔")
            okf.write_concept(agent, "projects/extra", "Project",
                              title="extra", body="only-url-set")
        with emb_env(model=_EMB_MODEL):
            okf.search(agent, "双塔")
        check("未配置：只设 URL 或只设 MODEL 都不发请求",
              len(srv.httpd.requests) == 0)
        check("未配置：只设一半也不写 embedding 行", emb_rows(base) == [])


def test_hybrid_recall_and_keyword_no_regression(check, srv):
    """2) 配置有效端点 => 同义/跨语言召回；关键词 query 不回归。"""
    agent = "hybrid-recall"
    with emb_env():
        seed_base_docs(agent)
        base = okf.kb_root() / "agents" / agent
        # Baselines computed under pure FTS.
        base_syn = okf.search(agent, "how build recommender system")
        base_cross = okf.search(agent, "prevent overfitting strategy")
        base_zh_syn = okf.search(agent, "排序模型")
        base_keyword = {
            q: okf.search(agent, q) for q in ("双塔", "BERT", "Dropout")
        }
        check("基線：纯 FTS 检索不到同义改写 query", base_syn == [])
        check("基線：纯 FTS 检索不到跨语言 query", base_cross == [])
        check("基線：纯 FTS 检索不到中文同义改写 query", base_zh_syn == [])

    with emb_env(url=srv.base + "/v1", model=_EMB_MODEL,
                 key="test-key", timeout="2"):
        srv.reset()
        syn = okf.search(agent, "how build recommender system")
        check("同义改写：混合检索召回推荐条目",
              syn and syn[0]["concept_id"] == "projects/recsys")
        cross = okf.search(agent, "prevent overfitting strategy")
        check("跨语言：混合检索召回过拟合条目",
              cross and cross[0]["concept_id"] == "expertise/overfitting")
        zh_syn = okf.search(agent, "排序模型")
        check("中文同义改写：混合检索召回推荐条目",
              zh_syn and zh_syn[0]["concept_id"] == "projects/recsys")

        for q, expected in (("双塔", "projects/recsys"),
                            ("BERT", "projects/nlp"),
                            ("Dropout", "expertise/overfitting")):
            hyb = okf.search(agent, q)
            check(f"关键词不回归 ({q})：FTS 第一命中保持第一",
                  _ids(hyb)[:1] == _ids(base_keyword[q])[:1] == [expected])

        # Shape unchanged, no duplicates, limit respected.
        hyb = okf.search(agent, "双塔", limit=2)
        check("混合结果字段形状不变",
              hyb and set(hyb[0].keys()) == {
                  "agent_id", "concept_id", "title", "type", "score", "snippet"})
        check("混合结果去重", len(_ids(hyb)) == len(set(_ids(hyb))))
        check("混合结果遵守 limit", len(hyb) <= 2)
        check("混合 score > 0", all(h["score"] > 0 for h in hyb))

        # RRF(k=60) verified through the search path: recsys is rank 1 in both
        # lists for query "双塔" => score = 1/61 + 1/61.
        top = okf.search(agent, "双塔")[0]
        expected_rrf = round(1 / 61 + 1 / 61, 4)
        check(f"RRF(k=60) 分数语义正确 (top score={top['score']} == {expected_rrf})",
              math.isclose(top["score"], expected_rrf, abs_tol=1e-4))

        # Provider config: bearer key forwarded, base URL + /embeddings.
        check("配置：model 字段按 ENSOUL_EMBEDDING_MODEL 发送",
              srv.httpd.models and all(m == _EMB_MODEL
                                       for m in srv.httpd.models))
        check("配置：Bearer key 已转发",
              all(r["auth"] == "Bearer test-key" for r in srv.httpd.requests))

        # URL already ending with /embeddings is used as-is (no double append).
        srv.reset()
        with emb_env(url=srv.base + "/v1/embeddings", model=_EMB_MODEL):
            okf.search(agent, "双塔")
        check("URL 已以 /embeddings 结尾则直接使用",
              srv.httpd.requests
              and all(r["path"] == "/v1/embeddings" for r in srv.httpd.requests))

        # backfill stored embeddings for the 4 seeded docs, with model+hash+dim.
        rows = emb_rows(base)
        check("懒补：4 条 concept 均已写入 embedding",
              len(rows) == 4 and all(r["model"] == _EMB_MODEL for r in rows))
        check("懒补：dim/vec/hash 结构正确",
              all(r["dim"] == _EMB_DIM and len(r["vec"]) == _EMB_DIM * 4
                  and len(r["content_hash"]) == 64 for r in rows))


def test_degrade_on_provider_failure(check, srv):
    """3) 超时 / 500 / 404 / 非法 JSON / 畸形 payload => 降级 FTS，不抛错。"""
    agent = "hybrid-degrade"
    with emb_env():
        seed_base_docs(agent)
        baseline = okf.search(agent, "双塔")

    cases = [
        ("/fail500", "500"),
        ("/notfound", "404 (非 2xx)"),
        ("/badjson", "非法 JSON"),
        ("/baddata", "非法响应值"),
        ("/wrongcount", "data 条数不符"),
        ("/slow", "超时"),
    ]
    for path, label in cases:
        with emb_env(url=srv.base + path, model=_EMB_MODEL, timeout="0.2"):
            start = time.monotonic()
            try:
                got = okf.search(agent, "双塔")
                elapsed = time.monotonic() - start
                check(f"降级 ({label})：不抛错且结果与纯 FTS 完全一致",
                      got == baseline)
                if path == "/slow":
                    check(f"降级 (超时)：短超时生效 ({elapsed:.2f}s)",
                          elapsed < 0.9)
            except Exception as e:  # noqa: BLE001 - test asserts no raise
                check(f"降级 ({label})：不抛错 (raised {type(e).__name__}: {e})",
                      False)

    # Also invalid JSON body from a 200 with wrong data type / ragged dims.
    check("降级：embed_texts 对 500 抛 EmbeddingError（内部契约）",
          _embed_raises(srv, "/fail500"))


def _embed_raises(srv, path: str) -> bool:
    with emb_env(url=srv.base + path, model=_EMB_MODEL, timeout="0.5"):
        try:
            fts.embed_texts(["hello"])
            return False
        except fts.EmbeddingError:
            return True


def test_schema_v1_to_v2_migration(check):
    """4) 旧 v1 index.db 打开时自动升级到 v2（保留已有行 + 新增 embeddings 表）。"""
    with emb_env():
        agent = "hybrid-migrate-v1"
        okf.create_agent(agent)
        base = okf.kb_root() / "agents" / agent
        fts_dir = base / ".fts"
        fts_dir.mkdir(parents=True, exist_ok=True)
        dbp = fts_dir / "index.db"

        # Hand-build a v1 database exactly like pre-P0 fts.py.
        conn = sqlite3.connect(str(dbp))
        conn.executescript(
            "CREATE VIRTUAL TABLE concepts USING fts5("
            "concept_id UNINDEXED, title, description, tags, body, "
            "tokenize = 'unicode61 remove_diacritics 2');"
            "CREATE TABLE meta(concept_id TEXT PRIMARY KEY, mtime REAL, "
            "size INTEGER, title TEXT, description TEXT, tags TEXT, "
            "type TEXT, body_preview TEXT);"
            "INSERT INTO concepts(concept_id, title, description, tags, body) "
            "VALUES ('projects/legacy', 'Legacy Concept', '', '', "
            "'legacy concept alpha beta');"
            "INSERT INTO meta(concept_id, mtime, size, title, description, "
            "tags, type, body_preview) VALUES "
            "('projects/legacy', 1.0, 10, 'Legacy Concept', '', '', "
            "'Project', 'legacy concept alpha beta');"
            "PRAGMA user_version = 1;")
        conn.commit()
        conn.close()

        fts.reset_cache_for_tests()
        conn = fts._connect(base)
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        check(f"迁移：user_version 1 -> {version}", version == 2)
        cols = [r["name"] for r in conn.execute(
            "PRAGMA table_info(embeddings)").fetchall()]
        check("迁移：embeddings 表列正确",
              cols == ["concept_id", "model", "dim", "content_hash", "vec"])
        pk = [r["name"] for r in conn.execute(
            "PRAGMA table_info(embeddings)").fetchall() if r["pk"]]
        check("迁移：embeddings 主键为 (concept_id, model)",
              pk == ["concept_id", "model"])
        check("迁移：v1 的 meta 行保留",
              any(m["concept_id"] == "projects/legacy"
                  for m in fts.list_meta(base)))
        hits = fts.search(base, "alpha")
        check("迁移：v1 的 FTS 行保留且可检索",
              any(h["concept_id"] == "projects/legacy" for h in hits))

        # New embeddings table is usable after migration.
        fts.store_embedding(base, "projects/legacy", _EMB_MODEL,
                            [1.0, 0.0, 0.0, 0.0], "a" * 64)
        check("迁移：迁移后可直接写入 embedding",
              len(emb_rows(base)) == 1)
        fts.reset_cache_for_tests()

        # Brand-new / unknown-version DBs land on v2 too.
        agent2 = "hybrid-migrate-new"
        okf.create_agent(agent2)
        base2 = okf.kb_root() / "agents" / agent2
        conn2 = fts._connect(base2)
        check("新库：user_version = 2",
              conn2.execute("PRAGMA user_version").fetchone()[0] == 2)
        fts.reset_cache_for_tests()


def test_lazy_backfill_cap_and_rrf(check, srv):
    """5) 每次搜索最多懒补 8 条；RRF 融合/去重/top limit。"""
    agent = "hybrid-backfill"
    with emb_env():
        okf.create_agent(agent)
        for i in range(15):
            okf.write_concept(
                agent, f"notes/item-{i:02d}", "Reference",
                title=f"Note {i:02d}", body=f"filler text number {i:02d}")
        base = okf.kb_root() / "agents" / agent
        check("懒补：写入时未配置 endpoint，embeddings 表为空",
              emb_rows(base) == [])

    with emb_env(url=srv.base + "/v1", model=_EMB_MODEL, timeout="2"):
        srv.reset()
        okf.search(agent, "needle-not-present")
        counts1 = list(srv.httpd.input_counts)
        stored1 = len(emb_rows(base))
        check("懒补：第一次搜索 query(1) + 懒补最多 8",
              counts1 == [1, 8] and stored1 == 8)

        okf.search(agent, "needle-not-present")
        counts2 = list(srv.httpd.input_counts)
        stored2 = len(emb_rows(base))
        check("懒补：第二次搜索补剩余 7 条",
              counts2 == [1, 8, 1, 7] and stored2 == 15)

        okf.search(agent, "needle-not-present")
        counts3 = list(srv.httpd.input_counts)
        check("懒补：补齐后不再补 (只嵌入 query)",
              counts3 == [1, 8, 1, 7, 1] and len(emb_rows(base)) == 15)

        rebuilt = okf.rebuild_index(agent)
        check("rebuild-index：已配置时批量补嵌入全部 concept",
              rebuilt["indexed_concepts"] == 15
              and rebuilt.get("embedded_concepts") == 15
              and len(emb_rows(base)) == 15)

    # RRF fusion / dedupe / top limit / tie-break (unit).
    fused = okf._rrf_fuse(["a", "b", "c"], ["b", "a", "d"], limit=10)
    ids = [cid for cid, _ in fused]
    check("RRF：去重（a/b 各只出现一次）",
          ids == ["a", "b", "c", "d"] and len(ids) == 4)
    scores = dict(fused)
    expected_two_lists = 1 / 61 + 1 / 62
    check("RRF：两榜都中的融合分 = 1/61 + 1/62",
          math.isclose(scores["a"], expected_two_lists, rel_tol=1e-9)
          and math.isclose(scores["b"], expected_two_lists, rel_tol=1e-9))
    check("RRF：同分时 FTS 命中优先（a 的 FTS rank 更高）",
          ids.index("a") < ids.index("b"))
    check("RRF：单榜分数 = 1/(k+rank)",
          math.isclose(scores["c"], 1 / 63, rel_tol=1e-9)
          and math.isclose(scores["d"], 1 / 63, rel_tol=1e-9))
    check("RRF：遵守 top limit",
          [cid for cid, _ in okf._rrf_fuse(["a", "b", "c"],
                                           ["b", "a", "d"], limit=2)]
          == ["a", "b"])


def test_write_best_effort_and_delete_cleanup(check, srv):
    """6) 写入嵌入 best-effort（端点坏仍写入）；内容变更/删除会清理旧嵌入。"""
    agent = "hybrid-write"
    with emb_env():
        okf.create_agent(agent)
        base = okf.kb_root() / "agents" / agent

    # Broken endpoint: write still succeeds, nothing cached, no exception.
    with emb_env(url=srv.base + "/fail500", model=_EMB_MODEL, timeout="0.3"):
        r = okf.write_concept(agent, "projects/broken-write", "Project",
                              title="写入仍成功", body="provider is down")
        check("写入 best-effort：端点 500 时写入仍成功",
              r["concept_id"] == "projects/broken-write"
              and (base / "projects" / "broken-write.md").exists())
        check("写入 best-effort：失败不写 embedding 行", emb_rows(base) == [])

    # Timeout endpoint: write still succeeds quickly.
    with emb_env(url=srv.base + "/slow", model=_EMB_MODEL, timeout="0.2"):
        start = time.monotonic()
        r = okf.write_concept(agent, "projects/slow-write", "Project",
                              title="慢端点写入", body="timeout on embed")
        elapsed = time.monotonic() - start
        check("写入 best-effort：端点超时仍写入且短超时生效",
              r["concept_id"] == "projects/slow-write" and elapsed < 0.9)

    # Working endpoint: write stores a valid embedding.
    with emb_env(url=srv.base + "/v1", model=_EMB_MODEL, timeout="2"):
        okf.write_concept(agent, "projects/good-write", "Project",
                          title="好端点写入", body="写入时同步嵌入")
        rows = {r["concept_id"]: r for r in emb_rows(base)}
        row = rows.get("projects/good-write")
        expected_hash = fts.content_hash(fts.concept_embedding_text(
            "好端点写入", "", "", "写入时同步嵌入"))
        check("写入 best-effort：有效端点同步写入 embedding",
              row is not None and row["model"] == _EMB_MODEL
              and row["dim"] == _EMB_DIM and row["content_hash"] == expected_hash)

        # Next sync (search triggers it) must NOT drop the write-time embedding
        # when the content hash still matches.
        okf.search(agent, "写入时同步嵌入")
        rows2 = {r["concept_id"]: r for r in emb_rows(base)}
        check("写入 best-effort：同步后同 hash 的嵌入保留",
              "projects/good-write" in rows2
              and rows2["projects/good-write"]["content_hash"] == expected_hash)

        # Content changed OUTSIDE write_concept: sync invalidates stale row.
        p = base / "projects" / "good-write.md"
        p.write_text(p.read_text(encoding="utf-8").replace(
            "写入时同步嵌入", "内容已被手工改掉完全不同的文本"), encoding="utf-8")
        okf.agent_index(agent)  # triggers _sync_agent_index
        rows3 = {r["concept_id"]: r for r in emb_rows(base)}
        check("内容 hash 变化：旧 embedding 视为缺失被清理",
              "projects/good-write" not in rows3)
        okf.search(agent, "内容已被手工改掉完全不同的文本")
        rows4 = {r["concept_id"]: r for r in emb_rows(base)}
        new_hash = fts.content_hash(fts.concept_embedding_text(
            "好端点写入", "", "", "内容已被手工改掉完全不同的文本"))
        check("内容 hash 变化：下次搜索惰性重算新 embedding",
              "projects/good-write" in rows4
              and rows4["projects/good-write"]["content_hash"] == new_hash)

        # Deleted concept file: sync removes its embedding row.
        (base / "projects" / "good-write.md").unlink()
        okf.agent_index(agent)
        rows5 = {r["concept_id"]: r for r in emb_rows(base)}
        check("删除概念：同步后 embedding 被清理",
              "projects/good-write" not in rows5)

        # Model change: old-model row does not satisfy the new model => lazily
        # recomputed under the new model key.
        with emb_env(url=srv.base + "/v1", model="fake-model-v2", timeout="2"):
            okf.write_concept(agent, "projects/model-swap", "Project",
                              title="模型切换", body="推荐系统模型切换")
            okf.search(agent, "推荐系统")
            models = {r["model"] for r in emb_rows(base)
                      if r["concept_id"] == "projects/model-swap"}
            check("模型变化：按新 model 懒补出独立 embedding 行",
                  "fake-model-v2" in models)

        # clear_index (rebuild) clears embeddings too.
        fts.clear_index(base)
        check("clear_index：连带清空 embeddings", emb_rows(base) == [])


def test_snippet_locates_hit_in_late_body(check, srv):
    """7) snippet 命中定位：命中在正文后半段时返回含命中片段。"""
    agent = "hybrid-snippet"
    with emb_env():
        okf.create_agent(agent)
    filler = "开头填充内容，用于把命中推到正文后面。" * 32  # > 500 chars
    needle_en = "unique-needle-omega"
    needle_zh = "深层秘钥甲"
    body = filler + f"正文中后段藏着 {needle_en} 与 {needle_zh} 两个记号。" + filler
    check("fixture：命中词确实在 500 字符 preview 之外",
          len(filler) > 500 and needle_en not in body[:500]
          and needle_zh not in body[:500])

    with emb_env():
        okf.write_concept(agent, "projects/long-body", "Project",
                          title="推荐排序长文", body=body)
        hits = okf.search(agent, needle_en)
        check("snippet：英文命中在正文后半段也能定位",
              hits and needle_en in hits[0]["snippet"]
              and hits[0]["snippet"].startswith("..."))
        hits_zh = okf.search(agent, "秘钥")
        check("snippet：CJK 命中在正文后半段也能定位",
              hits_zh and "秘钥" in hits_zh[0]["snippet"])

    # Vector-only hit (no literal query term in body) still yields a sensible
    # snippet (start of body) and doesn't crash.
    with emb_env(url=srv.base + "/v1", model=_EMB_MODEL, timeout="2"):
        vec_hits = okf.search(agent, "recommender")
        check("snippet：向量命中路径 snippet 合理（非空、取开头）",
              vec_hits and vec_hits[0]["concept_id"] == "projects/long-body"
              and vec_hits[0]["snippet"]
              and "开头填充内容" in vec_hits[0]["snippet"])


def main():
    saved_env = {name: os.environ.pop(name, None)
                 for name in _ENV_NAMES.values()}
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

    with tempfile.TemporaryDirectory() as tmp:
        os.environ["ENSOUL_KB"] = tmp
        srv = FakeEmbeddingServer()
        srv.start()
        try:
            print("=" * 60)
            print("  1) 未配置 = 纯 FTS")
            print("=" * 60)
            test_unconfigured_is_pure_fts(check, srv)

            print("\n" + "=" * 60)
            print("  2) 混合检索召回 + 关键词不回归")
            print("=" * 60)
            test_hybrid_recall_and_keyword_no_regression(check, srv)

            print("\n" + "=" * 60)
            print("  3) 端点失败降级 FTS")
            print("=" * 60)
            test_degrade_on_provider_failure(check, srv)

            print("\n" + "=" * 60)
            print("  4) schema v1 -> v2 自动迁移")
            print("=" * 60)
            test_schema_v1_to_v2_migration(check)

            print("\n" + "=" * 60)
            print("  5) 懒补上限 8 / RRF 融合")
            print("=" * 60)
            test_lazy_backfill_cap_and_rrf(check, srv)

            print("\n" + "=" * 60)
            print("  6) 写入 best-effort / 删除清理")
            print("=" * 60)
            test_write_best_effort_and_delete_cleanup(check, srv)

            print("\n" + "=" * 60)
            print("  7) snippet 后半段命中定位")
            print("=" * 60)
            test_snippet_locates_hit_in_late_body(check, srv)
        finally:
            srv.stop()
            # Close cached sqlite connections BEFORE TemporaryDirectory tries
            # to delete index.db (Windows holds an exclusive lock while open).
            fts.reset_cache_for_tests()
            os.environ.pop("ENSOUL_KB", None)
            for name, val in saved_env.items():
                if val is not None:
                    os.environ[name] = val

    print("\n" + "=" * 50)
    if fail_count == 0:
        print(f"  HYBRID SEARCH GOOD. {ok_count} checks passed.")
    else:
        print(f"  {fail_count} FAILED, {ok_count} passed.")
    print("=" * 50)
    return fail_count == 0


if __name__ == "__main__":
    import sys
    sys.exit(0 if main() else 1)
