"""SQLite FTS5 full-text index for an OKF bundle (H1), plus the optional
embedding cache used for hybrid (FTS + vector) retrieval (P0).

Replaces okf.search()'s str.count() scoring with a proper inverted index.
Design:
- One index.db per agent, at <agent_dir>/.fts/index.db (inside the bundle,
  git-trackable, not a concept dir so it never shows up as knowledge).
- Tokenizer: unicode61 with remove_diacritics 2. For CJK this is "per-character"
  tokenization (each Han char is its own token) — zero-dependency, good enough
  for mixed zh/en retrieval (DESIGN: "先 FTS5 省事").
- Ranking: bm25(). Lower (more negative) = more relevant; we negate so higher
  score = better, matching the old str.count() contract.
- Freshness: indexed by concept_id (relative path). sync_index() does an
  incremental sync (upsert/delete to match current files), so the index is
  always consistent with the bundle without a separate rebuild step.
- Metadata cache: the `meta` table also caches title/description/tags/type and
  a body preview. This lets okf.search() and agent_index() serve results without
  reading every .md file on every query.
- Embeddings (optional, P0): the `embeddings` table caches one float32 vector
  per (concept_id, model) with a content hash. It is derived data like the rest
  of index.db: delete it and it rebuilds lazily from .md files. With no
  ENSOUL_EMBEDDING_URL/MODEL configured, this module behaves exactly as before
  (pure FTS5, zero network, zero new dependencies — stdlib urllib only).

Pure logic, no MCP dependency — unit-testable on its own (like okf.py).
"""
from __future__ import annotations

import hashlib
import http.client
import json
import math
import os
import re
import socket
import sqlite3
import struct
import threading
import urllib.error
import urllib.request
from pathlib import Path

# Schema version for the index.db file.
#   v1: concepts (FTS5) + meta
#   v2: adds embeddings (P0 hybrid retrieval)
# _connect() checks PRAGMA user_version. A v1->v2 upgrade is an ADDITIVE
# migration (create embeddings, keep FTS/meta rows so users do not pay a
# full re-index). Unknown/older versions fall back to drop + recreate from
# the .md files (H12).
_SCHEMA_VERSION = 2

# FTS5 virtual table. unicode61: splits on non-alphanumeric; for CJK each char
# becomes a token (no word segmenter needed). remove_diacritics=2 normalizes
# accents. We index title/desc/tags/body as separate columns so bm25 can weight
# them (title hit counts more than body hit).
_FTS_SCHEMA = """CREATE VIRTUAL TABLE IF NOT EXISTS concepts USING fts5(
    concept_id UNINDEXED,
    title,
    description,
    tags,
    body,
    tokenize = 'unicode61 remove_diacritics 2'
)"""

# Metadata cache: one row per concept. Caches lightweight fields so search and
# agent_index can avoid reading every .md file on every query. body_preview is
# the first 500 chars of the body, used for snippets.
_META_SCHEMA = """CREATE TABLE IF NOT EXISTS meta(
    concept_id TEXT PRIMARY KEY,
    mtime REAL,
    size INTEGER,
    title TEXT,
    description TEXT,
    tags TEXT,
    type TEXT,
    body_preview TEXT
)"""

# Vector cache: one row per (concept, model). vec is float32 little-endian
# (struct '<f'), dim is the vector length. content_hash is sha256 of the text
# that was embedded — if the concept content (or model) changes, the row is
# stale and treated as missing (lazily recomputed). PRIMARY KEY(concept_id,
# model) lets several models coexist without clobbering each other.
_EMBEDDINGS_SCHEMA = """CREATE TABLE IF NOT EXISTS embeddings(
    concept_id TEXT NOT NULL,
    model TEXT NOT NULL,
    dim INTEGER NOT NULL,
    content_hash TEXT NOT NULL,
    vec BLOB NOT NULL,
    PRIMARY KEY(concept_id, model)
)"""

# unicode61 treats a contiguous CJK run as ONE token (e.g. "双塔模型" is a
# single token), so substring search like "双塔" never matches. To make CJK
# retrievable at sub-word granularity with zero dependencies (no jieba), we
# space-separate every Han character before indexing. Then "双塔模型" is stored
# as tokens [双, 塔, 模, 型], and the phrase "双塔" matches the adjacent pair.
# ASCII/Latin runs are left intact so English word matching still works.
_CJK = re.compile(r"[一-鿿]")

_PREVIEW_LEN = 500


def _segment_for_index(text: str) -> str:
    """Space-separate CJK chars (per-char tokens) while keeping Latin whole.
    Applied to indexed text only, never stored back to the .md files."""
    if not text:
        return ""
    out = []
    for tok in re.findall(r"[一-鿿]+|[^一-鿿]+", text):
        if _CJK.match(tok[0]):
            out.append(" ".join(tok))  # CJK run -> per-char tokens
        else:
            out.append(tok)
    return "".join(out)


# Per-process connection cache keyed by agent_dir. sqlite3 connections are not
# shareable across threads by default; we keep one per (agent_dir, thread).
_conn_cache: dict[tuple[str, int], sqlite3.Connection] = {}
_cache_lock = threading.Lock()


class FTSQueryError(Exception):
    """Raised when a query cannot be executed by FTS5 (e.g. malformed MATCH)."""


def _db_path(agent_dir: Path) -> Path:
    return agent_dir / ".fts" / "index.db"


def _connect(agent_dir: Path) -> sqlite3.Connection:
    key = (str(agent_dir), threading.get_ident())
    with _cache_lock:
        conn = _conn_cache.get(key)
        if conn is not None:
            return conn
    dbp = _db_path(agent_dir)
    dbp.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(dbp))
    conn.row_factory = sqlite3.Row

    # Schema migration (H12). v1 -> v2 is additive: keep the existing FTS/meta
    # rows (no forced re-index) and just add the embeddings table. Any other
    # stale/unknown version (including a brand-new v0 DB) drops and recreates
    # the derived tables; they are refilled from .md files on the next sync.
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version == 1:
        conn.executescript(_FTS_SCHEMA)
        conn.executescript(_META_SCHEMA)
        conn.executescript(_EMBEDDINGS_SCHEMA)
        conn.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")
        conn.commit()
    elif version != _SCHEMA_VERSION:
        conn.execute("DROP TABLE IF EXISTS meta")
        conn.execute("DROP TABLE IF EXISTS concepts")
        conn.execute("DROP TABLE IF EXISTS embeddings")
        conn.executescript(_FTS_SCHEMA)
        conn.executescript(_META_SCHEMA)
        conn.executescript(_EMBEDDINGS_SCHEMA)
        conn.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")
        conn.commit()
    else:
        conn.executescript(_FTS_SCHEMA)
        conn.executescript(_META_SCHEMA)
        conn.executescript(_EMBEDDINGS_SCHEMA)
        conn.commit()

    with _cache_lock:
        _conn_cache[key] = conn
    return conn


def reset_cache_for_tests() -> None:
    """Close + forget all cached connections (test isolation)."""
    with _cache_lock:
        for conn in _conn_cache.values():
            try:
                conn.close()
            except Exception:
                pass
        _conn_cache.clear()


def _index_document(conn: sqlite3.Connection, concept_id: str, title: str,
                    description: str, tags: str, body: str, mtime: float,
                    size: int, type: str) -> None:
    """Upsert both the FTS row and the metadata cache for one concept."""
    preview = (body or "")[:_PREVIEW_LEN]
    # Content changed (we only get here for new/changed files): drop any
    # cached embedding whose content_hash no longer matches. A write-time
    # embedding with the SAME hash survives, so the common write path does not
    # re-embed on the next sync. Models that changed are simply absent rows.
    current_hash = content_hash(concept_embedding_text(title, description, tags, body))
    conn.execute(
        "DELETE FROM embeddings WHERE concept_id = ? AND content_hash != ?",
        (concept_id, current_hash))
    # Segment CJK per-char at index time so sub-word CJK search works.
    conn.execute("DELETE FROM concepts WHERE concept_id = ?", (concept_id,))
    conn.execute(
        "INSERT INTO concepts(concept_id, title, description, tags, body) "
        "VALUES (?,?,?,?,?)",
        (concept_id, _segment_for_index(title or ""),
         _segment_for_index(description or ""),
         _segment_for_index(tags or ""),
         _segment_for_index(body or "")))
    conn.execute(
        "INSERT OR REPLACE INTO meta "
        "(concept_id, mtime, size, title, description, tags, type, body_preview) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (concept_id, mtime, size, title or "", description or "",
         tags or "", type or "", preview))


def sync_index(agent_dir: Path, concepts: list[dict]) -> None:
    """Bring the index in sync with the given concepts.

    `concepts` is a list of dicts with keys:
      concept_id, title, description, tags, body, type, mtime, size.
    Upserts changed docs and removes docs no longer present.
    """
    conn = _connect(agent_dir)
    seen = set()
    for c in concepts:
        cid = c["concept_id"]
        seen.add(cid)
        row = conn.execute(
            "SELECT mtime, size FROM meta WHERE concept_id=?", (cid,)).fetchone()
        if (row and
            abs(row["mtime"] - c["mtime"]) < 0.001 and
            row["size"] == c.get("size", -1)):
            continue  # unchanged
        _index_document(
            conn, cid, c.get("title", ""), c.get("description", ""),
            c.get("tags", ""), c.get("body", ""), c["mtime"],
            c.get("size", 0), c.get("type", ""))
    # delete dropped concepts (and their cached embeddings, if any)
    rows = conn.execute("SELECT concept_id FROM meta").fetchall()
    for r in rows:
        if r["concept_id"] not in seen:
            conn.execute("DELETE FROM concepts WHERE concept_id = ?",
                         (r["concept_id"],))
            conn.execute("DELETE FROM meta WHERE concept_id = ?",
                         (r["concept_id"],))
            conn.execute("DELETE FROM embeddings WHERE concept_id = ?",
                         (r["concept_id"],))
    conn.commit()


def clear_index(agent_dir: Path) -> None:
    """Drop all indexed data for an agent. Used by --rebuild-index."""
    conn = _connect(agent_dir)
    conn.execute("DELETE FROM concepts")
    conn.execute("DELETE FROM meta")
    conn.execute("DELETE FROM embeddings")
    conn.commit()


def delete_document(agent_dir: Path, concept_id: str) -> None:
    """Remove one concept from the FTS table, meta cache and all embeddings.

    Used by okf.delete_concept (P1) so a trashed concept disappears from
    search immediately, without waiting for the next incremental sync."""
    conn = _connect(agent_dir)
    conn.execute("DELETE FROM concepts WHERE concept_id = ?", (concept_id,))
    conn.execute("DELETE FROM meta WHERE concept_id = ?", (concept_id,))
    conn.execute("DELETE FROM embeddings WHERE concept_id = ?", (concept_id,))
    conn.commit()


def get_meta(agent_dir: Path, concept_id: str) -> dict | None:
    """Return cached metadata for a single concept, or None if not indexed."""
    conn = _connect(agent_dir)
    row = conn.execute(
        "SELECT concept_id, title, description, tags, type, body_preview "
        "FROM meta WHERE concept_id=?", (concept_id,)).fetchone()
    if not row:
        return None
    return {
        "concept_id": row["concept_id"],
        "title": row["title"],
        "description": row["description"],
        "tags": row["tags"],
        "type": row["type"],
        "body_preview": row["body_preview"],
    }


def list_meta(agent_dir: Path) -> list[dict]:
    """Return cached metadata for all indexed concepts."""
    conn = _connect(agent_dir)
    rows = conn.execute(
        "SELECT concept_id, title, description, tags, type, body_preview "
        "FROM meta ORDER BY concept_id").fetchall()
    return [
        {
            "concept_id": r["concept_id"],
            "title": r["title"],
            "description": r["description"],
            "tags": r["tags"],
            "type": r["type"],
            "body_preview": r["body_preview"],
        }
        for r in rows
    ]


def _phrase_terms(query: str) -> list[str]:
    """Build FTS5 phrase-prefix terms, applying the SAME CJK per-char
    segmentation used at index time (see _segment_for_index). So query "双塔"
    becomes the phrase '"双 塔"'*', matching the adjacent index tokens 双,塔.
    Latin tokens stay whole with prefix matching ('rank'* -> 'ranking')."""
    query = query.replace('"', "").replace("*", "")
    terms = []
    for tok in query.strip().split():
        seg = _segment_for_index(tok).strip()
        if seg:
            # collapse internal whitespace into a phrase of per-char tokens
            phrase = " ".join(seg.split())
            terms.append(f'"{phrase}"*')
    return terms


def _run(conn: sqlite3.Connection, match_expr: str, limit: int) -> list[sqlite3.Row]:
    try:
        return conn.execute(
            "SELECT concept_id, bm25(concepts) AS rank "
            "FROM concepts WHERE concepts MATCH ? ORDER BY rank LIMIT ?",
            (match_expr, limit),
        ).fetchall()
    except sqlite3.OperationalError as e:
        msg = str(e).lower()
        # Common benign case: pure punctuation or otherwise unparseable query.
        if "malformed" in msg or "syntax" in msg:
            raise FTSQueryError(str(e)) from e
        raise


def search(agent_dir: Path, query: str, limit: int = 5) -> list[dict]:
    """BM25-ranked FTS5 search. Each whitespace token becomes a phrase-prefix
    term (CJK segmented per-char to match index time). Multi-token queries OR
    the phrases. Higher score = more relevant (bm25 negated).

    Returns an empty list for malformed queries instead of crashing."""
    terms = _phrase_terms(query)
    if not terms:
        return []
    conn = _connect(agent_dir)
    out = []
    try:
        rows = _run(conn, " OR ".join(terms), limit)
    except FTSQueryError:
        return []
    for r in rows:
        meta = get_meta(agent_dir, r["concept_id"])
        out.append({
            "concept_id": r["concept_id"],
            "title": meta["title"] if meta else r["concept_id"],
            "type": meta["type"] if meta else "",
            "score": -r["rank"] if r["rank"] is not None else 0.0,
            "body_preview": meta["body_preview"] if meta else "",
        })
    return out


# ---------------------------------------------------------------------------
# Optional embeddings (P0 hybrid retrieval)
# ---------------------------------------------------------------------------
# Privacy: nothing leaves the machine unless the user explicitly configures
# ENSOUL_EMBEDDING_URL (+ MODEL). Provider protocol is OpenAI-compatible
# `POST {base}/embeddings` with `{"model": ..., "input": [...]}` -> parse
# `data[].embedding`; Ollama's `/v1/embeddings` speaks the same protocol.
# Uses stdlib urllib only (no new third-party dependency).

_DEFAULT_EMBEDDING_TIMEOUT = 5.0


class EmbeddingError(Exception):
    """Raised when an embedding call fails (config/transport/response)."""


def concept_embedding_text(title: str | None, description: str | None,
                           tags: str | None, body: str | None) -> str:
    """The canonical text embedded for one concept.

    Normalized (each part stripped, empty parts dropped) so the write-time
    embedding and the re-sync hash agree even though serialize()/parse_markdown()
    add/remove surrounding whitespace."""
    parts = [(title or "").strip(), (description or "").strip(),
             (tags or "").strip(), (body or "").strip()]
    return "\n".join(p for p in parts if p)


def content_hash(text: str) -> str:
    """sha256 hex of the embedded text (stale-detection for cached vectors)."""
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def pack_vector(vec: list[float]) -> bytes:
    """float32 little-endian BLOB (portable across platforms)."""
    return struct.pack(f"<{len(vec)}f", *vec)


def unpack_vector(blob: bytes, dim: int) -> list[float]:
    return list(struct.unpack(f"<{dim}f", blob))


def embedding_config() -> dict | None:
    """Resolve embedding provider config from env, or None (feature disabled).

    Read on every call (never cached at import) so tests/processes can toggle
    it. Requires BOTH ENSOUL_EMBEDDING_URL and ENSOUL_EMBEDDING_MODEL; either
    missing => disabled => pure FTS5 behavior (unchanged)."""
    url = (os.environ.get("ENSOUL_EMBEDDING_URL") or "").strip()
    model = (os.environ.get("ENSOUL_EMBEDDING_MODEL") or "").strip()
    if not url or not model:
        return None
    base = url.rstrip("/")
    endpoint = base if base.endswith("/embeddings") else base + "/embeddings"
    timeout = _DEFAULT_EMBEDDING_TIMEOUT
    raw_timeout = (os.environ.get("ENSOUL_EMBEDDING_TIMEOUT") or "").strip()
    if raw_timeout:
        try:
            parsed = float(raw_timeout)
        except (TypeError, ValueError):
            parsed = _DEFAULT_EMBEDDING_TIMEOUT
        if parsed > 0:
            timeout = parsed
    return {
        "url": endpoint,
        "model": model,
        "key": (os.environ.get("ENSOUL_EMBEDDING_KEY") or "").strip(),
        "timeout": timeout,
    }


def embed_texts(texts: list[str], cfg: dict | None = None) -> list[list[float]]:
    """Call the configured /embeddings endpoint for a batch of texts.

    Returns one float vector per input, in input order. Raises EmbeddingError
    for config errors, transport errors/timeouts, non-2xx responses, invalid
    JSON and malformed payloads. Callers treat every failure as "degrade to
    FTS" (never fatal)."""
    cfg = cfg or embedding_config()
    if cfg is None:
        raise EmbeddingError("embedding provider not configured")
    if not texts:
        return []
    payload = json.dumps({"model": cfg["model"], "input": list(texts)}).encode("utf-8")
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if cfg.get("key"):
        headers["Authorization"] = f"Bearer {cfg['key']}"
    req = urllib.request.Request(cfg["url"], data=payload, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=cfg["timeout"]) as resp:
            status = getattr(resp, "status", 200)
            body = resp.read()
    except urllib.error.HTTPError as e:
        raise EmbeddingError(f"embedding endpoint returned HTTP {e.code}") from e
    except (urllib.error.URLError, http.client.HTTPException,
            socket.timeout, TimeoutError, OSError) as e:
        raise EmbeddingError(f"embedding endpoint request failed: {e}") from e
    if not (200 <= int(status) < 300):
        raise EmbeddingError(f"embedding endpoint returned HTTP {status}")
    try:
        data = json.loads(body.decode("utf-8"))
    except Exception as e:
        raise EmbeddingError(f"invalid JSON from embedding endpoint: {e}") from e
    if not isinstance(data, dict):
        raise EmbeddingError("invalid embedding response: expected a JSON object")
    items = data.get("data")
    if not isinstance(items, list) or len(items) != len(texts):
        raise EmbeddingError("invalid embedding response: data length mismatch")
    ordered: list[list[float] | None] = [None] * len(texts)
    for pos, item in enumerate(items):
        if not isinstance(item, dict):
            raise EmbeddingError("invalid embedding response: data item is not an object")
        emb = item.get("embedding")
        if not isinstance(emb, list) or not emb:
            raise EmbeddingError("invalid embedding response: missing/empty embedding")
        vec: list[float] = []
        for v in emb:
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                raise EmbeddingError("invalid embedding response: non-numeric value")
            fv = float(v)
            if not math.isfinite(fv):
                raise EmbeddingError("invalid embedding response: non-finite value")
            vec.append(fv)
        idx = item.get("index", pos)
        if not isinstance(idx, int) or isinstance(idx, bool) \
                or not (0 <= idx < len(texts)) or ordered[idx] is not None:
            raise EmbeddingError("invalid embedding response: bad/missing index")
        ordered[idx] = vec
    if any(v is None for v in ordered):
        raise EmbeddingError("invalid embedding response: incomplete data")
    dims = {len(v) for v in ordered if v is not None}
    if len(dims) != 1:
        raise EmbeddingError("invalid embedding response: ragged vector dimensions")
    return ordered  # type: ignore[return-value]


def store_embedding(agent_dir: Path, concept_id: str, model: str,
                    vec: list[float], content_hash_value: str) -> None:
    """Insert/replace one cached vector for (concept_id, model)."""
    conn = _connect(agent_dir)
    conn.execute(
        "INSERT OR REPLACE INTO embeddings "
        "(concept_id, model, dim, content_hash, vec) VALUES (?,?,?,?,?)",
        (concept_id, model, len(vec), content_hash_value, pack_vector(vec)))
    conn.commit()


def store_embeddings(agent_dir: Path, model: str,
                     items: list[tuple[str, list[float], str]]) -> None:
    """Batch-insert/replace cached vectors in one transaction."""
    if not items:
        return
    conn = _connect(agent_dir)
    conn.executemany(
        "INSERT OR REPLACE INTO embeddings "
        "(concept_id, model, dim, content_hash, vec) VALUES (?,?,?,?,?)",
        [(cid, model, len(vec), h, pack_vector(vec)) for cid, vec, h in items])
    conn.commit()


def delete_embeddings(agent_dir: Path, concept_id: str) -> None:
    """Remove every cached vector for a concept (all models)."""
    conn = _connect(agent_dir)
    conn.execute("DELETE FROM embeddings WHERE concept_id = ?", (concept_id,))
    conn.commit()


def cached_embeddings(agent_dir: Path, model: str) -> dict[str, dict]:
    """All cached vectors for `model`, keyed by concept_id (NO meta join).

    Used by the P1 write-time dedup check, which runs right after a concept is
    written but before it is indexed into `meta`; all_embeddings() joins meta
    and would therefore hide freshly written concepts. Each value is
    {content_hash, vec}; rows with malformed dim/blob are skipped."""
    conn = _connect(agent_dir)
    rows = conn.execute(
        "SELECT concept_id, dim, content_hash, vec FROM embeddings "
        "WHERE model = ?", (model,)).fetchall()
    out: dict[str, dict] = {}
    for r in rows:
        dim = r["dim"]
        blob = r["vec"]
        if not isinstance(dim, int) or dim <= 0 or len(blob) != dim * 4:
            continue
        try:
            vec = unpack_vector(blob, dim)
        except Exception:
            continue
        out[r["concept_id"]] = {"content_hash": r["content_hash"],
                                 "vec": vec}
    return out


def all_embeddings(agent_dir: Path, model: str) -> list[dict]:
    """Return cached vectors for `model`, joined to currently indexed concepts.

    Each item: {concept_id, dim, content_hash, vec}. Rows whose blob does not
    match dim are skipped (treated as missing by the caller)."""
    conn = _connect(agent_dir)
    rows = conn.execute(
        "SELECT e.concept_id, e.dim, e.content_hash, e.vec "
        "FROM embeddings e JOIN meta m ON m.concept_id = e.concept_id "
        "WHERE e.model = ?", (model,)).fetchall()
    out = []
    for r in rows:
        dim = r["dim"]
        blob = r["vec"]
        if not isinstance(dim, int) or dim <= 0 or len(blob) != dim * 4:
            continue
        try:
            vec = unpack_vector(blob, dim)
        except Exception:
            continue
        out.append({"concept_id": r["concept_id"], "dim": dim,
                    "content_hash": r["content_hash"], "vec": vec})
    return out


def missing_embedding_ids(agent_dir: Path, model: str,
                          expected_dim: int | None = None) -> list[str]:
    """Indexed concept_ids that need an embedding (missing or unusable row).

    A row counts as missing when: no (concept_id, model) row exists, the row's
    dim differs from `expected_dim` (model swapped / wrong provider), or the
    blob length does not match dim. Content changes are handled by
    _index_document (it deletes stale-hash rows on re-index)."""
    conn = _connect(agent_dir)
    meta_ids = [r["concept_id"] for r in
                conn.execute("SELECT concept_id FROM meta ORDER BY concept_id")]
    rows = {r["concept_id"]: r for r in conn.execute(
        "SELECT concept_id, dim, vec FROM embeddings WHERE model = ?", (model,))}
    out = []
    for cid in meta_ids:
        row = rows.get(cid)
        if row is None:
            out.append(cid)
            continue
        dim = row["dim"]
        if not isinstance(dim, int) or dim <= 0 or len(row["vec"]) != dim * 4:
            out.append(cid)
            continue
        if expected_dim is not None and dim != expected_dim:
            out.append(cid)
            continue
    return out


def rank_by_vector(agent_dir: Path, model: str, query_vec: list[float],
                   limit: int) -> list[dict]:
    """Cosine-rank cached embeddings for `model` against query_vec.

    Returns [{concept_id, score}] sorted by similarity desc (ties by
    concept_id). Rows with a different dimension or non-positive similarity are
    skipped (negative/zero cosine means "unrelated" and would only add noise to
    RRF). An empty/zero query vector yields []. Brute force is fine for a
    per-agent KB; no vector index dependency."""
    if not query_vec or limit <= 0:
        return []
    qnorm = math.sqrt(sum(x * x for x in query_vec))
    if qnorm <= 0:
        return []
    scored: list[tuple[float, str]] = []
    for row in all_embeddings(agent_dir, model):
        vec = row["vec"]
        if len(vec) != len(query_vec):
            continue
        dot = 0.0
        vnorm2 = 0.0
        for q, v in zip(query_vec, vec):
            dot += q * v
            vnorm2 += v * v
        if vnorm2 <= 0:
            continue
        sim = dot / (qnorm * math.sqrt(vnorm2))
        if sim > 0:
            scored.append((sim, row["concept_id"]))
    scored.sort(key=lambda t: (-t[0], t[1]))
    return [{"concept_id": cid, "score": sim} for sim, cid in scored[:limit]]
