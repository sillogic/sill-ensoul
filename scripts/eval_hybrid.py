"""Optional Recall@5 evaluation script for P0 hybrid retrieval.

Loads scripts/hybrid_eval_set.json (12 concepts, 48 queries across
同义改写 / 跨语言 / 关键词 / CJK), builds an isolated temp KB, and compares
pure-FTS retrieval against hybrid retrieval (FTS + embeddings + RRF).

If ENSOUL_EMBEDDING_URL + ENSOUL_EMBEDDING_MODEL are configured, the hybrid
column is measured against that REAL endpoint; otherwise only the pure-FTS
baseline runs and the script plainly says 未做真端点评估 (no numbers invented).

Usage:
    python scripts/eval_hybrid.py
    python scripts/eval_hybrid.py --json scripts/hybrid_eval_set.json --limit 5
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from ensoul import fts, okf  # noqa: E402

_EMB_ENV = ("ENSOUL_EMBEDDING_URL", "ENSOUL_EMBEDDING_MODEL",
            "ENSOUL_EMBEDDING_KEY", "ENSOUL_EMBEDDING_TIMEOUT")
_AGENT = "hybrid-eval-fixture"
_CATEGORY_LABELS = {
    "paraphrase": "同义改写",
    "cross_lang": "跨语言",
    "keyword": "关键词",
    "cjk": "CJK",
}


def _load_dataset(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not data.get("concepts") or not data.get("queries"):
        raise SystemExit(f"invalid eval set: {path}")
    return data


def _run_queries(agent: str, queries: list[dict], limit: int) -> dict:
    """Return {query_id: {"hit": bool, "results": [concept_id...]}}."""
    out = {}
    for q in queries:
        hits = okf.search(agent, q["query"], limit=limit)
        ids = [h["concept_id"] for h in hits[:limit]]
        expected = set(q["expected"])
        out[q["id"]] = {
            "hit": bool(expected & set(ids)),
            "results": ids,
            "category": q["category"],
        }
    return out


def _summarize(results: dict, queries: list[dict]) -> dict:
    cats: dict[str, list[int]] = {}
    for q in queries:
        cat = q["category"]
        cats.setdefault(cat, []).append(1 if results[q["id"]]["hit"] else 0)
    per_cat = {c: (sum(v), len(v)) for c, v in cats.items()}
    total_hits = sum(1 for r in results.values() if r["hit"])
    return {"total": (total_hits, len(queries)), "per_category": per_cat}


def _print_summary(title: str, summary: dict) -> None:
    hits, total = summary["total"]
    pct = 100.0 * hits / total if total else 0.0
    print(f"  {title}: Recall@K = {hits}/{total} = {pct:.1f}%")
    for cat, (h, n) in summary["per_category"].items():
        label = _CATEGORY_LABELS.get(cat, cat)
        print(f"    - {label:<8} {h}/{n} = {100.0 * h / n if n else 0.0:.1f}%")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Recall@5 eval: pure FTS vs hybrid (embeddings + RRF).")
    parser.add_argument(
        "--json",
        default=str(Path(__file__).resolve().parent / "hybrid_eval_set.json"),
        help="eval set JSON (default: scripts/hybrid_eval_set.json)")
    parser.add_argument("--limit", type=int, default=5,
                        help="top-K for Recall@K (default: 5)")
    args = parser.parse_args()

    data = _load_dataset(Path(args.json))
    concepts = data["concepts"]
    queries = data["queries"]

    # Snapshot + temporarily clear the embedding env so concepts are seeded
    # and the FTS baseline is measured without any provider calls.
    saved_env = {name: os.environ.get(name) for name in _EMB_ENV}
    for name in _EMB_ENV:
        os.environ.pop(name, None)
    fts.reset_cache_for_tests()

    fts.reset_cache_for_tests()
    try:
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["ENSOUL_KB"] = tmp
            try:
                okf.create_agent(_AGENT, name="hybrid eval fixture")
                for c in concepts:
                    okf.write_concept(
                        _AGENT, c["concept_id"], c["type"],
                        title=c.get("title", ""),
                        description=c.get("description", ""),
                        body=c.get("body", ""), tags=c.get("tags") or [])
                fts.reset_cache_for_tests()

                print("=" * 64)
                print(f"  hybrid eval set: {len(concepts)} concepts, "
                      f"{len(queries)} queries, Recall@{args.limit}")
                print("=" * 64)

                fts_results = _run_queries(_AGENT, queries, args.limit)
                fts_summary = _summarize(fts_results, queries)
                _print_summary("pure FTS (no embedding)", fts_summary)

                # Restore embedding env for the hybrid run.
                for name in _EMB_ENV:
                    saved_val = saved_env[name]
                    if saved_val is not None:
                        os.environ[name] = saved_val
                cfg = fts.embedding_config()
                if cfg is None:
                    print()
                    print("  未配置 ENSOUL_EMBEDDING_URL/ENSOUL_EMBEDDING_MODEL：")
                    print("  未做真端点评估（hybrid 列未测；仅上面的纯 FTS 基线）。")
                    print("  配置真实端点（OpenAI-compatible 或本地 Ollama）后重跑本脚本。")
                else:
                    rebuilt = okf.rebuild_index(_AGENT)
                    print()
                    print(f"  embedding endpoint: {cfg['url']} "
                          f"(model={cfg['model']}, "
                          f"embedded={rebuilt.get('embedded_concepts')}/"
                          f"{rebuilt.get('indexed_concepts')})")
                    hyb_results = _run_queries(_AGENT, queries, args.limit)
                    hyb_summary = _summarize(hyb_results, queries)
                    _print_summary("hybrid (FTS + embeddings + RRF)",
                                   hyb_summary)
                    print()
                    for cat in ("paraphrase", "cross_lang", "keyword", "cjk"):
                        label = _CATEGORY_LABELS.get(cat, cat)
                        fh, fn = fts_summary["per_category"].get(cat, (0, 0))
                        hh, hn = hyb_summary["per_category"].get(cat, (0, 0))
                        print(f"  delta {label:<8}: FTS {fh}/{fn} -> "
                              f"hybrid {hh}/{hn}")
                    # Show hybrid misses (if any) for human inspection.
                    misses = [q for q in queries
                              if not hyb_results[q["id"]]["hit"]]
                    if misses:
                        print(f"  hybrid misses ({len(misses)}):")
                        for q in misses:
                            got = hyb_results[q["id"]]["results"]
                            print(f"    - [{q['category']}] {q['query']!r} "
                                  f"expected={q['expected']} got={got}")
            finally:
                fts.reset_cache_for_tests()
                os.environ.pop("ENSOUL_KB", None)
    finally:
        for name, val in saved_env.items():
            if val is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = val
    return 0


if __name__ == "__main__":
    sys.exit(main())
