"""OKF (Open Knowledge Format) bundle read / write / search logic.

A knowledge base is a directory tree of markdown files, one OKF bundle per
agent under knowledge/agents/<agent_id>/. Each concept is one .md file with a
YAML frontmatter block; 'type' is the only required field (OKF SPEC 3.1/9).
Reserved filenames: index.md (directory map) and log.md (update history).

This module is pure logic and has no MCP dependency, so it can be unit-tested
on its own (see tests/test_smoke.py).

Storage model:
- OKF markdown files are the source of truth.
- A per-agent SQLite FTS5 index at <agent_dir>/.fts/index.db caches metadata
  and accelerates search/agent_index. It can be deleted and rebuilt at any time.
"""
from __future__ import annotations

import contextvars
import difflib
import math
import os
import re
import secrets
import socket
import sqlite3
import sys
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import yaml

RESERVED = {"index.md", "log.md"}  # OKF SPEC 3.1 - never concept documents.
# OKF SPEC only reserves index.md/log.md. We additionally exclude AGENT.md: it
# is the agent's persona/identity file, not a retrievable knowledge concept.
# Keeping it out of search hits + concept listings prevents persona text (e.g.
# "推荐系统" written in the identity) from crowding out real experience entries
# (H7). Persona is still surfaced via agent_index() -> persona_preview.
EXTRA_NON_CONCEPT = {"agent.md"}
# Agent-local directories that are NEVER concepts: `.trash/` (deleted concepts,
# P1) and `_inbox/` (P2 auto-capture staging). Both are excluded from the
# concept listing, the FTS index and dedup lookups: capture is not memory.
NON_CONCEPT_DIRS = {".trash", "_inbox"}
# Inbox layout: one markdown file per capture at <agent_dir>/_inbox/<id>.md.
# Consumed captures move to _inbox/.consumed/ (archived, still not a concept).
INBOX_DIRNAME = "_inbox"
INBOX_ARCHIVE_DIRNAME = ".consumed"
_INBOX_ACTIONS = ("list", "read", "consume", "discard")
_FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n?(.*)$", re.DOTALL)

# P1 write-time dedup warnings: non-blocking hints returned by write_concept.
_TITLE_SIMILARITY_THRESHOLD = 0.75
_EMBEDDING_SIMILARITY_THRESHOLD = 0.85


def _default_kb_root() -> Path:
    """Platform-appropriate default for the knowledge base, so the server is not
    bound to the repo dir (H4/H9). Precedence:
      ENSOUL_KB  ->  platform default:
        win32   ->  %LOCALAPPDATA%/ensoul/knowledge
        darwin  ->  ~/Library/Application Support/ensoul/knowledge
        else    ->  XDG_DATA_HOME/ensoul/knowledge  (default ~/.local/share/ensoul/knowledge)
      ->  ~/.ensoul/knowledge   (last-resort, works everywhere)."""
    if sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA")
        if local:
            return Path(local) / "ensoul" / "knowledge"
    elif sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "ensoul" / "knowledge"
    else:
        xdg = os.environ.get("XDG_DATA_HOME")
        if xdg:
            return Path(xdg) / "ensoul" / "knowledge"
        return Path.home() / ".local" / "share" / "ensoul" / "knowledge"
    return Path.home() / ".ensoul" / "knowledge"


def base_kb_root() -> Path:
    """The BASE knowledge root (SIL-8: the single-tenant root). ENSOUL_KB
    overrides; else a global default (NOT the repo dir) so the package is
    location-independent once installed.

    Multi-tenant (SIL-8): the base root is the owner's root and the parent of
    every tenant root (`base/tenants/<user_id>/`). The user table lives here
    too (`base/users.json`) — intentionally OUTSIDE any tenant root, so no
    tenant can read or write it."""
    env = os.environ.get("ENSOUL_KB")
    if env:
        return Path(env).expanduser().resolve()
    return _default_kb_root()


# Per-request identity, injected by the HTTP auth middleware (ensoul/http.py)
# for the duration of one request. None outside a request => kb_root() resolves
# to the base root, so stdio (sill-ensoul-mcp), the admin CLI and tests are
# byte-for-byte unaffected. The only tool-layer change SIL-8 needs (D12).
_identity_ctx: contextvars.ContextVar[str | None] = \
    contextvars.ContextVar("ensoul_identity", default=None)

# Per-request MACHINE identity: the physical machine the CLIENT runs on,
# injected by the HTTP middleware from the `X-Machine-Id` request header. A
# shared remote KB is read/written by many machines; recording the writing
# machine lets a reader tell "which machine wrote this" apart from "which
# machine am I on" — otherwise words like "本机/this machine" inside old
# entries become ambiguous across machines. None outside HTTP => falls back to
# this host's hostname (stdio / admin CLI / tests are local by definition).
_machine_ctx: contextvars.ContextVar[str | None] = \
    contextvars.ContextVar("ensoul_machine", default=None)


def current_machine() -> str:
    """Physical machine bound to the current request, or this host's hostname.

    HTTP: the value of the client's `X-Machine-Id` header (never the server's
    own hostname — a remote client's machine is the thing we want). A remote
    client that did NOT send the header reports 'unknown'. stdio / admin CLI /
    tests run on the same machine as the KB, so the hostname is the correct
    machine there."""
    m = _machine_ctx.get()
    if m is not None:
        return m
    return socket.gethostname()


@contextmanager
def request_machine(machine: str | None):
    """Bind a machine identity for the duration of a request (HTTP middleware).
    Safe to nest; the previous value is restored on exit."""
    token = _machine_ctx.set(machine)
    try:
        yield
    finally:
        _machine_ctx.reset(token)


def current_identity() -> str | None:
    """Identity bound to the current request/thread (None outside HTTP)."""
    return _identity_ctx.get()


@contextmanager
def request_identity(identity: str | None):
    """Bind an identity for the duration of a request (HTTP auth middleware).
    Safe to nest; the previous value is restored on exit."""
    token = _identity_ctx.set(identity)
    try:
        yield
    finally:
        _identity_ctx.reset(token)


def tenant_root(identity: str | None) -> Path:
    """KB root for an identity: owner/None => base root; a tenant user_id =>
    `base/tenants/<user_id>/`. Every tenant gets its own isolated tree; two
    tenants may even own same-named agents (both `ensoul-dev`) without
    clashing, because the split happens at this root level (D12)."""
    base = base_kb_root()
    if not identity or identity == "owner":
        return base
    return base / "tenants" / identity


def kb_root() -> Path:
    """KB root for the CURRENT request identity (SIL-8 tenant-aware).
    Outside an HTTP request this equals base_kb_root() — unchanged behavior."""
    return tenant_root(_identity_ctx.get())


def _agents_dir() -> Path:
    return kb_root() / "agents"


def _agent_dir(agent_id: str) -> Path:
    return _agents_dir() / agent_id


def parse_markdown(text: str) -> tuple[dict, str]:
    """Split a concept file into (frontmatter dict, body string).

    If the file has no frontmatter, returns ({}, text). If frontmatter exists
    but is not valid YAML, raises yaml.YAMLError so the caller can surface the
    problem instead of silently working with an empty dict.
    """
    m = _FRONTMATTER_RE.match(text)
    if not m:
        return ({}, text)
    fm = yaml.safe_load(m.group(1)) or {}
    if not isinstance(fm, dict):
        raise yaml.YAMLError("OKF frontmatter must be a YAML mapping")
    return (fm, m.group(2))


def serialize(frontmatter: dict, body: str) -> str:
    fm = {k: v for k, v in frontmatter.items() if v is not None}
    head = yaml.safe_dump(fm, allow_unicode=True, sort_keys=False).strip()
    return f"---\n{head}\n---\n\n{body.strip()}\n"


def _atomic_write_text(path: Path, text: str, encoding: str = "utf-8") -> None:
    """Write text to path atomically: create a temp file in the same directory,
    then os.replace() it into place. This prevents half-written files on crash.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=f".{path.name}.tmp_", suffix=".md"
    )
    try:
        with os.fdopen(fd, "w", encoding=encoding, newline="") as f:
            f.write(text)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


@contextmanager
def _agent_lock(agent_id: str, timeout: float = 10.0):
    """Per-agent cross-process mutex via SQLite's single-writer semantics.

    Same code runs on win/linux/mac: sqlite3 is stdlib everywhere, so there is
    no fcntl/msvcrt platform branch (ROADMAP #12 / D9). BEGIN IMMEDIATE takes
    SQLite's RESERVED lock, which is a cross-process mutex on all platforms;
    `timeout` makes contending writers wait instead of failing immediately. A
    crash inside the critical section is rolled back by SQLite and the file
    lock released by the OS, so the mutex can never go stale.

    The lock file <agent_dir>/.lock.db is DEDICATED and never os.replace'd.
    Locking the file being written would be broken: append_log/write_concept
    replace the target inode, so a second process would lock the NEW inode
    while the first still holds the OLD one — two locks, no exclusion.

    NOT reentrant: acquiring the same agent's lock from inside its own critical
    section would self-deadlock (2nd BEGIN IMMEDIATE blocks until the 10s
    timeout). No okf code path nests, and the MCP shell calls tools
    sequentially — keep it that way.
    """
    agent_dir = _agent_dir(agent_id)
    agent_dir.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(agent_dir / ".lock.db"), timeout=timeout)
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def list_agents() -> list[dict]:
    d = _agents_dir()
    if not d.exists():
        return []
    out = []
    for p in sorted(d.iterdir()):
        if p.is_dir():
            out.append({"agent_id": p.name, "has_persona": (p / "AGENT.md").exists()})
    return out


def create_agent(agent_id: str, name: str | None = None,
                 persona: str | None = None) -> dict:
    """Create a new agent bundle: directory + AGENT.md (persona) + index.md +
    log.md. Fails if the agent already exists (avoid clobbering).
    `name` is the display name; `persona` is free-text identity/strengths."""
    if not agent_id or "/" in agent_id or ".." in agent_id:
        raise ValueError("invalid agent_id (must be a simple directory name)")
    d = _agent_dir(agent_id)
    if d.exists():
        raise FileExistsError(f"agent '{agent_id}' already exists")
    d.mkdir(parents=True, exist_ok=False)

    # AGENT.md — persona (type: Profile). The body is user-provided identity,
    # or a template they fill in later.
    display = name or agent_id
    persona_body = persona or (
        f"# 身份\n\n我是 {display}。强项：\n\n- （待补充）\n\n# 工作方式\n\n"
        "进新项目时，先读自己的 index.md 和最相关的经验条目，带着历史项目的"
        "教训开工。任务中遇到非平凡的坑、关键决策、可复用模式或纠正了旧认知时，"
        "自动提炼并写入 wiki，写完后告诉你。原文不进记忆。")
    agent_md = serialize(
        {"type": "Profile", "title": display,
         "description": f"{display} Agent"},
        persona_body)
    _atomic_write_text(d / "AGENT.md", agent_md)

    # index.md — knowledge map (OKF reserved file, no frontmatter)
    _atomic_write_text(
        d / "index.md",
        f"# {display} · 知识地图\n\n"
        "# 核心文件\n* [Playbook](playbook.md) - SOP 和检查清单（最高频复用）\n\n"
        "# 通用经验\n* [expertise](expertise/) - 跨项目沉淀的方法论\n\n"
        "# 项目经验\n* [projects](projects/) - 每个历史项目的提炼后经验\n")

    # log.md — update history (OKF reserved file)
    _atomic_write_text(d / "log.md", "# Directory Update Log\n")

    return {"agent_id": agent_id, "name": display,
            "created": [str(p.name) for p in sorted(d.iterdir())]}


def delete_agent(agent_id: str) -> dict:
    """Delete an agent's entire bundle. Irreversible — caller must confirm.
    Refuses to delete paths that escape the agents dir (safety)."""
    if not agent_id or ".." in agent_id:
        raise ValueError("invalid agent_id")
    d = _agent_dir(agent_id)
    if not d.exists():
        raise FileNotFoundError(f"agent '{agent_id}' not found")
    # Safety: only delete if it's actually under the agents dir.
    agents_root = _agents_dir().resolve()
    if not d.resolve().is_relative_to(agents_root):
        raise ValueError("refusing to delete: path escapes agents dir")
    import shutil
    shutil.rmtree(d)
    return {"agent_id": agent_id, "deleted": True}


def _read_persona(agent_id: str) -> dict | None:
    f = _agent_dir(agent_id) / "AGENT.md"
    if not f.exists():
        return None
    fm, body = parse_markdown(f.read_text(encoding="utf-8"))
    return {"frontmatter": fm, "preview": body[:600]}


def _iter_concepts(agent_id: str):
    base = _agent_dir(agent_id)
    if not base.exists():
        return
    for p in sorted(base.rglob("*.md")):
        # RESERVED (index.md/log.md) are OKF-internal; EXTRA_NON_CONCEPT
        # (agent.md) is persona. Neither is a retrievable knowledge concept.
        if p.name.lower() in RESERVED or p.name.lower() in EXTRA_NON_CONCEPT:
            continue
        # Deleted concepts live under .trash/ (P1) and pending captures live
        # under _inbox/ (P2): neither may re-enter the concept listing / FTS
        # index / dedup lookups / agent_index concept rows.
        if NON_CONCEPT_DIRS & set(p.relative_to(base).parts):
            continue
        yield p


def _concept_id_from_path(base: Path, path: Path) -> str:
    return path.relative_to(base).with_suffix("").as_posix()


def _concept_path(agent_id: str, concept_id: str) -> Path:
    """Resolve a concept_id under the agent dir, rejecting traversal.

    Aligned across read/write/delete: '/' is the only separator, no absolute
    paths, no empty/'.'/'..' segments, and both '/' and '\\' are treated as
    separators on Windows (so '..\\evil' cannot escape either). The resolved
    path must stay inside the agent bundle."""
    if not isinstance(concept_id, str) or not concept_id.strip():
        raise ValueError("invalid concept id")
    if "\\" in concept_id or concept_id.startswith("/") or ":" in concept_id:
        raise ValueError("invalid concept id")
    parts = concept_id.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError("invalid concept id")
    # Non-concept trees (_inbox/ captures, .trash/ deleted concepts) are not
    # addressable as concepts through read/write/delete.
    if NON_CONCEPT_DIRS & set(parts):
        raise ValueError("invalid concept id")
    base = _agent_dir(agent_id)
    path = base / f"{concept_id}.md"
    try:
        if not path.resolve().is_relative_to(base.resolve()):
            raise ValueError("invalid concept id")
    except OSError as e:
        raise ValueError("invalid concept id") from e
    return path


def _superseded_fields(fm: dict) -> dict | None:
    """Return {status, superseded_by} for a superseded concept, else None.

    `status` / `superseded_by` are optional frontmatter fields (default =
    active). Old concepts have no `status` and keep their exact prior shape."""
    if not isinstance(fm, dict):
        return None
    status = fm.get("status")
    if isinstance(status, str) and status.strip().lower() == "superseded":
        by = fm.get("superseded_by")
        return {"status": "superseded",
                "superseded_by": str(by) if by is not None else None}
    return None


def read_concept(agent_id: str, concept_id: str) -> dict:
    """concept_id uses '/' separators, no .md suffix (e.g. 'projects/recsys').

    A superseded concept (frontmatter `status: superseded`) additionally
    exposes top-level `status` and `superseded_by`; active concepts keep the
    original shape."""
    f = _concept_path(agent_id, concept_id)
    if not f.exists():
        raise FileNotFoundError(f"{agent_id}/{concept_id}")
    fm, body = parse_markdown(f.read_text(encoding="utf-8"))
    result = {"agent_id": agent_id, "concept_id": concept_id,
              "frontmatter": fm, "body": body}
    superseded = _superseded_fields(fm)
    if superseded:
        result.update(superseded)
    return result


def _sync_agent_index(agent_id: str) -> None:
    """Scan the agent's OKF files and update the SQLite index incrementally.

    Only reads files that are new or changed (by mtime + size). Files with
    malformed frontmatter are skipped with a warning. Serialized by
    _agent_lock: two processes syncing the same index.db concurrently would
    otherwise hit SQLite's default busy_timeout=0 and raise
    "database is locked" (ROADMAP #12).
    """
    from . import fts

    base = _agent_dir(agent_id)
    if not base.exists():
        return

    with _agent_lock(agent_id):
        concepts: list[dict] = []
        for p in _iter_concepts(agent_id):
            rel = _concept_id_from_path(base, p)
            stat = p.stat()
            # Try the lightweight cache first; only read+parse if changed.
            cached = fts.get_meta(base, rel)
            if (cached and
                abs(cached.get("mtime", 0) - stat.st_mtime) < 0.001 and
                cached.get("size", -1) == stat.st_size):
                concepts.append({
                    "concept_id": rel,
                    "title": cached["title"],
                    "description": cached["description"],
                    "tags": cached["tags"],
                    "type": cached["type"],
                    "body": cached.get("body_preview", ""),
                    "mtime": stat.st_mtime,
                    "size": stat.st_size,
                })
                continue

            try:
                text = p.read_text(encoding="utf-8")
                fm, body = parse_markdown(text)
            except yaml.YAMLError as e:
                import warnings
                warnings.warn(f"skipping malformed OKF frontmatter in {p}: {e}")
                continue
            tags = fm.get("tags") or []
            concepts.append({
                "concept_id": rel,
                "title": str(fm.get("title", "")),
                "description": str(fm.get("description", "")),
                "tags": " ".join(str(t) for t in tags),
                "body": body,
                "mtime": stat.st_mtime,
                "size": stat.st_size,
                "type": str(fm.get("type", "")),
            })

        fts.sync_index(base, concepts)


def search(agent_id: str, query: str, limit: int = 5) -> list[dict]:
    """Search an agent's wiki. FTS5 BM25 by default; when an embedding
    provider is configured (ENSOUL_EMBEDDING_URL + ENSOUL_EMBEDDING_MODEL),
    hybrid retrieval adds a vector candidate list and fuses with Reciprocal
    Rank Fusion (k=60, P0).

    The index at <agent_dir>/.fts/index.db is synced incrementally before each
    query, so it is always consistent with the OKF bundle. Only new or changed
    concept files are read from disk. Persona (AGENT.md) and OKF reserved files
    are excluded (H7).

    Output shape: agent_id / concept_id / title / type / score / snippet (top
    `limit`, deduped). Superseded results (frontmatter `status: superseded`)
    are demoted after active results in a stable partition applied AFTER
    fusion, and carry extra `status` / `superseded_by` fields; active rows keep
    the original shape (P1).

    Score semantics (IMPORTANT — the two modes are not comparable):
      - FTS-only (default, or when the embedding call fails): `score` is the
        negated BM25 score (higher = better, unbounded, >= 0).
      - Hybrid: `score` is the RRF fused score, sum(1/(60+rank)) over the FTS
        and vector candidate lists (higher = better, typically 0.01–0.03).
        RRF scores are dimensionless rank-fusion values; do not compare them
        numerically with BM25 scores or across modes — they only order results
        within one response.
    """
    base = _agent_dir(agent_id)
    if not base.exists():
        return []
    if limit <= 0 or not (query or "").strip():
        return []

    _sync_agent_index(agent_id)

    from . import fts
    candidate_limit = max(4 * limit, 20)
    cfg = fts.embedding_config()
    if cfg is None:
        # Default: pure FTS5, byte-for-byte the pre-P0 behavior (plus the
        # snippet fix, which is independent of embeddings). Fetch a candidate
        # pool so superseded rows demoted after active ones do not crowd out
        # active hits within `limit` (P1).
        hits = fts.search(base, query, limit=candidate_limit)
        rows = [_format_hit(agent_id, base, h["concept_id"], h["score"], query)
                for h in hits]
        return _partition_superseded(rows, limit)

    # Hybrid path (P0): FTS top max(4*limit, 20) + vector top same size,
    # fused with RRF (k=60) and deduped. Fuse a candidate pool, then apply the
    # P1 active-first stable partition before slicing to `limit`.
    fts_hits = fts.search(base, query, limit=candidate_limit)

    # Embed the query. Any failure (not configured stays above; timeout /
    # non-2xx / invalid JSON / bad shape) silently degrades to the exact
    # FTS-only result — never raises, never changes the response shape.
    try:
        query_vec = fts.embed_texts([query], cfg)[0]
    except Exception:
        rows = [_format_hit(agent_id, base, h["concept_id"], h["score"], query)
                for h in fts_hits]
        return _partition_superseded(rows, limit)

    # Lazily embed at most 8 missing concepts per search (best effort).
    _backfill_embeddings(agent_id, base, cfg, expected_dim=len(query_vec),
                         max_count=_BACKFILL_LIMIT)

    vec_hits = fts.rank_by_vector(base, cfg["model"], query_vec, candidate_limit)
    fused = _rrf_fuse([h["concept_id"] for h in fts_hits],
                      [v["concept_id"] for v in vec_hits], candidate_limit)
    rows = [_format_hit(agent_id, base, cid, score, query)
            for cid, score in fused]
    return _partition_superseded(rows, limit)


def _partition_superseded(rows: list[dict], limit: int) -> list[dict]:
    """Stable active-first partition: superseded results are demoted after
    active ones (preserving each group's original order), then sliced to
    `limit`. Applied after RRF fusion so vectors/FTS cannot push a superseded
    entry ahead of an active one. Active rows are untouched."""
    active = [r for r in rows if r.get("status") != "superseded"]
    superseded = [r for r in rows if r.get("status") == "superseded"]
    return (active + superseded)[:limit]


# RRF constant (Cormack et al. 2009): score = sum(1/(k+rank)). Larger k =
# flatter fusion; 60 is the standard default.
_RRF_K = 60
# Per-search cap on lazy embedding backfill (cost control: a cold index of N
# concepts must not turn one search into N embedding requests).
_BACKFILL_LIMIT = 8


def _rrf_fuse(fts_ids: list[str], vec_ids: list[str],
              limit: int) -> list[tuple[str, float]]:
    """Reciprocal Rank Fusion over two ranked id lists, deduped to top `limit`.

    Each candidate gets sum(1/(_RRF_K + rank)) over the lists it appears in
    (rank is 1-based; at most one contribution per list). Ties are broken in
    favour of FTS hits (then better FTS rank, then concept_id), so adding a
    vector list never demotes an unambiguous keyword hit."""
    scores: dict[str, float] = {}
    fts_rank: dict[str, int] = {}
    for rank, cid in enumerate(fts_ids, start=1):
        if cid in fts_rank:  # defensive dedupe within the FTS list
            continue
        fts_rank[cid] = rank
        scores[cid] = scores.get(cid, 0.0) + 1.0 / (_RRF_K + rank)
    seen_vec: set[str] = set()
    for rank, cid in enumerate(vec_ids, start=1):
        if cid in seen_vec:
            continue
        seen_vec.add(cid)
        scores[cid] = scores.get(cid, 0.0) + 1.0 / (_RRF_K + rank)
    ordered = sorted(
        scores.items(),
        key=lambda kv: (-kv[1], fts_rank.get(kv[0], len(fts_ids) + 1), kv[0]))
    return ordered[:limit]


def _backfill_embeddings(agent_id: str, base: Path, cfg: dict,
                         expected_dim: int | None = None,
                         max_count: int = _BACKFILL_LIMIT) -> int:
    """Lazily embed up to `max_count` indexed concepts missing a usable vector.

    Best effort: any read/parse/provider failure is swallowed and the search
    continues with whatever vectors are already cached. Returns how many
    vectors were stored. Reads the .md source of truth directly because the
    meta cache only stores a 500-char preview."""
    from . import fts
    try:
        missing = fts.missing_embedding_ids(
            base, cfg["model"], expected_dim=expected_dim)
    except Exception:
        return 0
    if not missing:
        return 0
    texts: list[str] = []
    ids: list[str] = []
    hashes: list[str] = []
    for cid in missing[:max_count]:
        try:
            fm, body = parse_markdown(
                (base / f"{cid}.md").read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError):
            continue
        tags = " ".join(str(t) for t in (fm.get("tags") or []))
        text = fts.concept_embedding_text(
            str(fm.get("title", "")), str(fm.get("description", "")),
            tags, body)
        if not text:
            continue
        texts.append(text)
        ids.append(cid)
        hashes.append(fts.content_hash(text))
    if not texts:
        return 0
    try:
        vecs = fts.embed_texts(texts, cfg)
        fts.store_embeddings(base, cfg["model"], list(zip(ids, vecs, hashes)))
    except Exception:
        return 0
    return len(ids)


def _format_hit(agent_id: str, base: Path, concept_id: str, score: float,
                query: str) -> dict:
    """Build one result row in the stable wiki_search shape.

    Snippet is located on the FULL body (read from the .md source of truth),
    not the 500-char cached preview — so a hit in the second half of a long
    body still shows an excerpt around the match. Title/type come from the
    meta cache (H1: never the CJK-segmented FTS table). Vector-only hits (no
    literal query term in the body) fall back to the start of the body."""
    from . import fts
    meta = fts.get_meta(base, concept_id) or {}
    fm: dict = {}
    try:
        concept = read_concept(agent_id, concept_id)
        body = concept["body"]
        fm = concept.get("frontmatter") or {}
    except Exception:
        body = meta.get("body_preview", "") or ""
    row = {
        "agent_id": agent_id,
        "concept_id": concept_id,
        "title": meta.get("title") or concept_id,
        "type": meta.get("type", ""),
        "score": round(score, 4),
        "snippet": _snippet(body, query.split()),
    }
    superseded = _superseded_fields(fm)
    if superseded:
        row.update(superseded)
    return row


def _embed_concept_best_effort(agent_id: str, concept_id: str, title,
                               description, tags_text: str, body: str):
    """Embed one concept synchronously, best effort (P0 write path).

    No-op when embeddings are not configured (zero-dependency default).
    Swallows every error: writes must succeed even if the provider is down or
    times out. A missing vector is lazily backfilled by the next search.
    Returns the stored vector on success (P1 dedup reuses it), else None."""
    from . import fts
    cfg = fts.embedding_config()
    if cfg is None:
        return None
    text = fts.concept_embedding_text(title, description, tags_text, body)
    if not text:
        return None
    base = _agent_dir(agent_id)
    try:
        vec = fts.embed_texts([text], cfg)[0]
        fts.store_embedding(base, concept_id, cfg["model"], vec,
                            fts.content_hash(text))
        return vec
    except Exception:
        return None


def write_concept(agent_id: str, concept_id: str, type: str,
                  title: str | None = None, description: str | None = None,
                  body: str = "", tags: list[str] | None = None,
                  extra: dict | None = None) -> dict:
    """Create or update a concept file. 'type' is required by OKF.
    Writes atomically so a crash mid-write never leaves a half-written file."""
    if not type:
        raise ValueError("OKF requires a 'type' field")
    f = _concept_path(agent_id, concept_id)
    name = concept_id.rsplit("/", 1)[-1] + ".md"
    if name.lower() in RESERVED:
        raise ValueError(f"{name} is a reserved OKF filename")
    if name.lower() in EXTRA_NON_CONCEPT:
        raise ValueError(f"{name} is the persona file; write concepts, not persona, via this tool")

    fm = {
        "type": type, "title": title, "description": description,
        "tags": tags or [],
        "timestamp": datetime.now().astimezone().strftime("%Y-%m-%dT%H:%M:%S%z"),
    }
    if extra:
        fm.update(extra)
    # The writing machine is auto-stamped and authoritative (after extra, so a
    # caller can never forge/override it). Readers of a shared remote KB use
    # this to tell "which machine wrote this" from "which machine am I on".
    fm["machine"] = current_machine()

    tags_text = " ".join(str(t) for t in (tags or []))
    # Lock serializes concurrent writers to the same concept (last-writer-wins
    # deterministically); the atomic write below still guards against torn
    # files on crash. Two layers, two jobs (ROADMAP #12/D9).
    with _agent_lock(agent_id):
        _atomic_write_text(f, serialize(fm, body))
        result = read_concept(agent_id, concept_id)
    # Best-effort embedding AFTER the atomic write and OUTSIDE the lock: a
    # down/slow provider must never block or fail the write (P0).
    new_vec = _embed_concept_best_effort(agent_id, concept_id, title,
                                          description, tags_text, body)
    # P1: non-blocking dedup / lifecycle warnings. Detection failure is
    # swallowed; a write always succeeds, and no warning => no extra key.
    try:
        warnings = _post_write_warnings(agent_id, concept_id, result, new_vec)
    except Exception:
        warnings = []
    if warnings:
        result["warnings"] = warnings
    return result


def _normalize_title(title: str) -> str:
    """Lowercase + strip whitespace/punctuation/symbols (keep letters/digits/
    CJK) so '推荐系统 重构!' and '推荐系统重构' normalize equal."""
    return "".join(ch for ch in (title or "").lower() if ch.isalnum())


def _title_similarity(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    return difflib.SequenceMatcher(None, a, b).ratio()


def _cosine_similarity(a: list[float], b: list[float]) -> float | None:
    if not a or not b or len(a) != len(b):
        return None
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na <= 0 or nb <= 0:
        return None
    return dot / (na * nb)


def _post_write_warnings(agent_id: str, concept_id: str, result: dict,
                         new_vec: list[float] | None) -> list[dict]:
    """Build non-blocking warnings after a successful write (P1).

    1. similar existing concept (title normalized-equality / SequenceMatcher
       >= 0.75, or embedding cosine >= 0.85 when both vectors are available);
    2. `status: superseded` with a `superseded_by` target that does not exist
       yet (soft hint only — the target may be written later).
    Never raises for detection problems (caller also guards)."""
    from . import fts
    base = _agent_dir(agent_id)
    fm_new = result.get("frontmatter") or {}
    new_title_norm = _normalize_title(str(fm_new.get("title") or ""))

    others: dict[str, dict] = {}
    for p in _iter_concepts(agent_id):
        rel = _concept_id_from_path(base, p)
        if rel == concept_id:
            continue
        try:
            fm_o, body_o = parse_markdown(p.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError):
            continue
        title_o = str(fm_o.get("title") or "")
        others[rel] = {"title": title_o, "norm": _normalize_title(title_o),
                       "fm": fm_o, "body": body_o}

    details: dict[str, dict] = {}
    if new_title_norm:
        for cid, info in others.items():
            if not info["norm"]:
                continue
            sim = _title_similarity(new_title_norm, info["norm"])
            if sim >= _TITLE_SIMILARITY_THRESHOLD:
                details[cid] = {
                    "title": info["title"] or cid,
                    "reasons": [f"title similarity {sim:.2f} >= "
                                f"{_TITLE_SIMILARITY_THRESHOLD}"],
                }

    cfg = fts.embedding_config()
    if cfg is not None and new_vec is not None:
        cached = fts.cached_embeddings(base, cfg["model"])
        for cid, info in others.items():
            row = cached.get(cid)
            if not row:
                continue
            fm_o = info["fm"]
            tags_o = " ".join(str(t) for t in (fm_o.get("tags") or []))
            expected_hash = fts.content_hash(fts.concept_embedding_text(
                str(fm_o.get("title", "")), str(fm_o.get("description", "")),
                tags_o, info["body"]))
            if row.get("content_hash") != expected_hash:
                continue
            cos = _cosine_similarity(new_vec, row.get("vec") or [])
            if cos is not None and cos >= _EMBEDDING_SIMILARITY_THRESHOLD:
                entry = details.setdefault(
                    cid, {"title": info["title"] or cid, "reasons": []})
                entry["reasons"].append(
                    f"embedding cosine {cos:.2f} >= "
                    f"{_EMBEDDING_SIMILARITY_THRESHOLD}")

    warnings = [
        {"kind": "similar_exists", "concept_id": cid,
         "title": details[cid]["title"],
         "reason": "; ".join(details[cid]["reasons"])}
        for cid in sorted(details)
    ]

    superseded = _superseded_fields(fm_new)
    if superseded and superseded.get("superseded_by"):
        target = superseded["superseded_by"]
        exists = False
        try:
            exists = _concept_path(agent_id, target).exists()
        except ValueError:
            exists = False
        if not exists:
            warnings.append({
                "kind": "superseded_by_missing",
                "concept_id": concept_id,
                "superseded_by": target,
                "reason": f"superseded_by '{target}' does not exist yet",
            })
    return warnings


def delete_concept(agent_id: str, concept_id: str) -> dict:
    """Move a concept file to <agent_dir>/.trash/<concept_id>.<UTC ts>.md and
    drop it from the derived index (FTS/meta/embeddings).

    Recoverable (not an unlink); refuses reserved OKF files, the persona file,
    and any path traversal. Raises FileNotFoundError when the concept does not
    exist (same error style as read_concept)."""
    path = _concept_path(agent_id, concept_id)
    name = concept_id.rsplit("/", 1)[-1] + ".md"
    if name.lower() in RESERVED:
        raise ValueError(f"{name} is a reserved OKF filename")
    if name.lower() in EXTRA_NON_CONCEPT:
        raise ValueError(f"{name} is the persona file; cannot delete it as a concept")
    agent_dir = _agent_dir(agent_id)
    if not path.exists():
        raise FileNotFoundError(f"concept '{agent_id}/{concept_id}' not found")

    trash_dir = agent_dir / ".trash"
    with _agent_lock(agent_id):
        if not path.exists():
            raise FileNotFoundError(f"concept '{agent_id}/{concept_id}' not found")
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        target = trash_dir / f"{concept_id}.{ts}.md"
        n = 1
        while target.exists():
            target = trash_dir / f"{concept_id}.{ts}.{n}.md"
            n += 1
        target.parent.mkdir(parents=True, exist_ok=True)
        path.replace(target)

    # Index cleanup is derived data: if it somehow fails, the next sync still
    # removes the row because .trash/ is excluded from _iter_concepts.
    try:
        from . import fts
        fts.delete_document(agent_dir, concept_id)
    except Exception:
        pass
    return {"agent_id": agent_id, "concept_id": concept_id,
            "deleted": True, "trashed": str(target)}


# ---- P2: auto-capture inbox (capture != memory) -------------------------
#
# A capture is a session excerpt parked in <agent_dir>/_inbox/<id>.md. It is
# NOT a concept: it never enters the OKF concept listing, the FTS index, hybrid
# search or dedup lookups (all of them go through _iter_concepts, which skips
# NON_CONCEPT_DIRS). The agent reviews pending captures via agent_index ->
# inbox_pending / wiki_inbox, distills what is worth keeping with
# wiki_write_concept, then explicitly consumes (archives) or discards the item.


def _inbox_dir(agent_dir: Path) -> Path:
    return agent_dir / INBOX_DIRNAME


def _inbox_pending_paths(agent_id: str) -> list[Path]:
    """Pending capture files, oldest first (ids embed a UTC timestamp)."""
    inbox = _inbox_dir(_agent_dir(agent_id))
    if not inbox.is_dir():
        return []
    out = []
    for p in inbox.iterdir():
        # skip dotfiles (atomic-write temp files, the .consumed/ archive dir)
        if not p.is_file() or p.suffix.lower() != ".md" or p.name.startswith("."):
            continue
        out.append(p)
    return sorted(out, key=lambda p: p.name)


def _inbox_item_path(agent_id: str, item_id: str) -> Path:
    """Resolve an inbox item id to <agent_dir>/_inbox/<id>.md, rejecting
    traversal (same strictness as _concept_path: no separators/colons/'..')."""
    if not isinstance(item_id, str) or not item_id.strip():
        raise ValueError("invalid inbox id")
    if ("\n" in item_id or "/" in item_id or "\\" in item_id
            or ":" in item_id or ".." in item_id or item_id.startswith(".")):
        raise ValueError("invalid inbox id")
    inbox = _inbox_dir(_agent_dir(agent_id)).resolve()
    path = (inbox / f"{item_id}.md").resolve()
    if path.parent != inbox:
        raise ValueError("invalid inbox id")
    return path


def _as_text(value) -> str:
    """Normalize a frontmatter value to a string (YAML may parse timestamps
    into datetime objects — H6)."""
    if value is None:
        return ""
    if hasattr(value, "isoformat"):
        try:
            return value.isoformat()
        except Exception:
            pass
    return str(value)


def _read_inbox_item(path: Path) -> dict:
    """Parse one inbox file into {id, captured_at, source, note, status,
    length, preview, text}."""
    fm, body = parse_markdown(path.read_text(encoding="utf-8"))
    text = body.strip()
    preview = " ".join(text.split())[:120]
    return {
        "id": path.stem,
        "captured_at": _as_text(fm.get("captured_at")),
        "source": _as_text(fm.get("source")) or "session",
        "note": _as_text(fm.get("note")),
        "status": _as_text(fm.get("status")) or "pending",
        "length": len(text),
        "preview": preview,
        "text": text,
    }


def capture(agent_id: str, text: str, source: str = "session",
            note: str = "") -> dict:
    """Park a session excerpt in the agent's inbox (capture != memory).

    Writes <agent_dir>/_inbox/<UTC ts>-<short id>.md with frontmatter
    type: Capture / captured_at / source / status: pending / machine and the
    excerpt as body. Does NOT touch concept files or the FTS index.
    Raises FileNotFoundError for an unknown agent and ValueError for empty
    text or an invalid agent id."""
    if not isinstance(agent_id, str) or not agent_id.strip() or \
            "/" in agent_id or "\\" in agent_id or ".." in agent_id:
        raise ValueError("invalid agent_id")
    agent_dir = _agent_dir(agent_id)
    if not agent_dir.is_dir():
        raise FileNotFoundError(f"agent '{agent_id}' not found")
    if not isinstance(text, str) or not text.strip():
        raise ValueError("capture text must be a non-empty string")
    source = _as_text(source).strip() or "session"
    note_text = _as_text(note).strip()

    now = datetime.now(timezone.utc)
    ts = now.strftime("%Y%m%dT%H%M%SZ")
    captured_at = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    inbox = _inbox_dir(agent_dir)
    inbox.mkdir(parents=True, exist_ok=True)
    fm = {
        "type": "Capture",
        "captured_at": captured_at,
        "source": source,
        "status": "pending",
    }
    if note_text:
        fm["note"] = note_text
    fm["machine"] = current_machine()
    with _agent_lock(agent_id):
        item_id = ""
        for _ in range(20):
            candidate = f"{ts}-{secrets.token_hex(3)}"
            if not (inbox / f"{candidate}.md").exists():
                item_id = candidate
                break
        if not item_id:  # pragma: no cover - 160 bits of entropy
            raise RuntimeError("could not allocate a unique inbox id")
        _atomic_write_text(inbox / f"{item_id}.md", serialize(fm, text))
    return {"agent_id": agent_id, "id": item_id, "captured_at": captured_at,
            "source": source, "status": "pending",
            "path": f"{INBOX_DIRNAME}/{item_id}.md",
            "pending": len(_inbox_pending_paths(agent_id))}


def inbox(agent_id: str, action: str, id: str = "") -> dict:
    """Manage one agent's capture inbox. action in list|read|consume|discard.

    list    -> {pending: N, items: [{id, captured_at, source, note, length,
               preview}]}
    read    -> full item (adds text/status/action/pending)
    consume -> move the item to _inbox/.consumed/ (archived, recoverable) and
               drop it from pending; used after the excerpt was distilled
    discard -> delete the item

    Raises FileNotFoundError for an unknown agent or unknown id, ValueError
    for an invalid action or a traversal-looking id."""
    if not isinstance(agent_id, str) or not agent_id.strip() or \
            "/" in agent_id or "\\" in agent_id or ".." in agent_id:
        raise ValueError("invalid agent_id")
    agent_dir = _agent_dir(agent_id)
    if not agent_dir.is_dir():
        raise FileNotFoundError(f"agent '{agent_id}' not found")
    act = (action or "").strip().lower() if isinstance(action, str) else ""
    if act not in _INBOX_ACTIONS:
        raise ValueError(
            f"invalid inbox action '{action}' "
            f"(expected one of: {'|'.join(_INBOX_ACTIONS)})")
    if act == "list":
        items = [_read_inbox_item(p) for p in _inbox_pending_paths(agent_id)]
        pending = len(items)
        for it in items:
            it.pop("text", None)
        return {"agent_id": agent_id, "action": "list", "pending": pending,
                "items": items}

    path = _inbox_item_path(agent_id, id)
    if not path.is_file():
        raise FileNotFoundError(f"inbox item '{id}' not found")
    if act == "read":
        item = _read_inbox_item(path)
        item.update({"agent_id": agent_id, "action": "read",
                     "pending": len(_inbox_pending_paths(agent_id))})
        return item
    if act == "consume":
        archive_dir = _inbox_dir(agent_dir) / INBOX_ARCHIVE_DIRNAME
        with _agent_lock(agent_id):
            if not path.is_file():
                raise FileNotFoundError(f"inbox item '{id}' not found")
            archive_dir.mkdir(parents=True, exist_ok=True)
            target = archive_dir / path.name
            n = 1
            while target.exists():
                target = archive_dir / f"{path.stem}.{n}.md"
                n += 1
            path.replace(target)
        return {"agent_id": agent_id, "id": id, "action": "consume",
                "consumed": True,
                "archived": f"{INBOX_DIRNAME}/{INBOX_ARCHIVE_DIRNAME}/{target.name}",
                "pending": len(_inbox_pending_paths(agent_id))}
    # discard
    with _agent_lock(agent_id):
        if not path.is_file():
            raise FileNotFoundError(f"inbox item '{id}' not found")
        path.unlink()
    return {"agent_id": agent_id, "id": id, "action": "discard",
            "discarded": True,
            "pending": len(_inbox_pending_paths(agent_id))}


def append_log(agent_id: str, action: str, detail: str) -> dict:
    """Append one entry to the agent's log.md under today's ISO date group.
    The read-modify-write runs under _agent_lock so concurrent callers cannot
    lose an entry (ROADMAP #12); the atomic write still guards torn files on
    crash. Two layers, two jobs."""
    f = _agent_dir(agent_id) / "log.md"
    today = datetime.now().astimezone().strftime("%Y-%m-%d")
    entry = f"* **{action}**: {detail} (machine: {current_machine()})"
    with _agent_lock(agent_id):
        text = f.read_text(encoding="utf-8") if f.exists() else "# Directory Update Log\n"
        if "# Directory Update Log" not in text:
            text = "# Directory Update Log\n\n" + text
        marker = f"## {today}"
        if marker in text:
            text = text.replace(marker, f"{marker}\n{entry}", 1)
        else:
            text = text.replace("# Directory Update Log\n",
                                f"# Directory Update Log\n\n{marker}\n{entry}\n", 1)
        _atomic_write_text(f, text)
    return {"agent_id": agent_id, "date": today, "entry": entry}


def agent_index(agent_id: str) -> dict:
    """Progressive-disclosure entry: persona preview + index.md + concept list.

    Raises FileNotFoundError if the agent bundle does not exist, so callers
    can distinguish "empty agent" from "missing agent" (bug fix).
    """
    base = _agent_dir(agent_id)
    if not base.exists():
        raise FileNotFoundError(f"agent '{agent_id}' not found")
    persona = _read_persona(agent_id)
    idx_file = _agent_dir(agent_id) / "index.md"
    index_text = idx_file.read_text(encoding="utf-8") if idx_file.exists() else ""

    _sync_agent_index(agent_id)

    from . import fts
    concepts = []
    for c in fts.list_meta(base):
        row = {"concept_id": c["concept_id"],
               "title": c["title"] or c["concept_id"],
               "type": c["type"]}
        try:
            fm_c, _ = parse_markdown(
                (base / f"{c['concept_id']}.md").read_text(encoding="utf-8"))
            superseded = _superseded_fields(fm_c)
            if superseded:
                row.update(superseded)
        except (OSError, yaml.YAMLError):
            pass
        concepts.append(row)

    result = {"agent_id": agent_id,
              "persona_preview": persona["preview"] if persona else None,
              "index_md": index_text, "concepts": concepts}
    # P2: surface pending captures ONLY when there are any, so the default
    # response shape for agents that never capture stays byte-for-byte the same.
    pending_paths = _inbox_pending_paths(agent_id)
    if pending_paths:
        result["inbox_pending"] = len(pending_paths)
        items = []
        for p in pending_paths[:5]:
            try:
                it = _read_inbox_item(p)
            except Exception:
                continue
            it.pop("text", None)
            items.append(it)
        result["inbox_items"] = items
    return result


def rebuild_index(agent_id: str) -> dict:
    """Force a full rebuild of the SQLite index for an agent.

    Reads every concept file and re-indexes it. Use when the index is suspected
    to be out of sync (e.g. after manual bulk edits outside the MCP tools).
    """
    base = _agent_dir(agent_id)
    if not base.exists():
        raise FileNotFoundError(f"agent '{agent_id}' not found")

    from . import fts
    fts.clear_index(base)

    concepts: list[dict] = []
    for p in _iter_concepts(agent_id):
        rel = _concept_id_from_path(base, p)
        stat = p.stat()
        try:
            text = p.read_text(encoding="utf-8")
            fm, body = parse_markdown(text)
        except yaml.YAMLError:
            continue
        tags = fm.get("tags") or []
        concepts.append({
            "concept_id": rel,
            "title": str(fm.get("title", "")),
            "description": str(fm.get("description", "")),
            "tags": " ".join(str(t) for t in tags),
            "body": body,
            "mtime": stat.st_mtime,
            "size": stat.st_size,
            "type": str(fm.get("type", "")),
        })

    fts.sync_index(base, concepts)

    # P0: when embeddings are configured, batch-fill them here (the index was
    # just cleared, so nothing is cached yet). Best effort: if the provider is
    # down we stop and leave the rest to lazy backfill on search. Unconfigured
    # => FTS-only rebuild, exactly as before.
    embedded = 0
    cfg = fts.embedding_config()
    if cfg is not None and concepts:
        batch_size = 32
        pairs = []
        for c in concepts:
            text = fts.concept_embedding_text(
                c["title"], c["description"], c["tags"], c["body"])
            if text:
                pairs.append((c["concept_id"], text))
        for i in range(0, len(pairs), batch_size):
            chunk = pairs[i:i + batch_size]
            try:
                vecs = fts.embed_texts([t for _, t in chunk], cfg)
            except Exception:
                break
            fts.store_embeddings(
                base, cfg["model"],
                [(cid, vec, fts.content_hash(text))
                 for (cid, text), vec in zip(chunk, vecs)])
            embedded += len(chunk)
    return {"agent_id": agent_id, "indexed_concepts": len(concepts),
            "embedded_concepts": embedded}


def _snippet(body: str, words: list[str], width: int = 160) -> str:
    low = body.lower()
    pos = min((low.find(w) for w in words if low.find(w) >= 0), default=0)
    start = max(0, pos - 40)
    s = body[start:start + width].replace("\n", " ").strip()
    return ("..." + s + "...") if start > 0 else (s + "...")
