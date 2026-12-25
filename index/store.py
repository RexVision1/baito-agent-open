"""SQLite FTS5 全文検索 ＋ ベクトル検索のハイブリッドインデックス（詳細設計書 12.3 準拠）。

主な機能：
- 文書（お店のルール・マニュアル・店長メモ）の見出し／500文字チャンク登録・差分更新・削除
- 日次営業記録（シフト・勤怠・体温・売上）の一括／増分インデックス構築
- 全文検索（FTS5 BM25）・ベクトル検索（コサイン類似度）・ハイブリッド検索（RRF統合）の切替と評価
- すべての検索結果に記録ID（doc_id）・対象日（ref_date）・出典（source / title / path）を付与
"""
from __future__ import annotations

import array
import hashlib
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

from data.schema import ensure_schema, get_setting

from .chunker import build_daily_summaries, chunk_markdown
from .embeddings import (
    Embedder,
    LocalVectorEmbedder,
    dot_similarity,
    pack_vector,
    unpack_vector,
)
from .tokenizer import extract_dates, fts_text, normalize_text, tokenize_for_query


class HybridIndex:
    """FTS5 と埋め込みベクトルを統合したローカル検索インデックス。"""

    def __init__(
        self,
        con: sqlite3.Connection,
        embedder: Embedder | None = None,
    ) -> None:
        self.con = con
        ensure_schema(self.con)
        self.embedder: Embedder = embedder if embedder is not None else LocalVectorEmbedder()
        self._vec_cache: list[tuple[int, dict[str, Any], array.array]] | None = None
        self._cache_signature: tuple[int, str] | None = None

    def _invalidate_cache(self) -> None:
        self._vec_cache = None
        self._cache_signature = None

    def _content_hash(self, text: str) -> str:
        raw = f"{self.embedder.model_name}\n{text}".encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    # ---------------- 登録・更新・削除 ----------------
    def index_document(
        self,
        title: str,
        text: str,
        source: str = "document",
        ref_date: str | None = None,
        path: str | None = None,
        max_chars: int | None = None,
        commit: bool = True,
    ) -> dict[str, Any]:
        """1文書をチャンク分割・埋め込み・FTS5 登録する（内容が同じならスキップ）。"""
        c_hash = self._content_hash(text)
        existing = self.con.execute(
            """
            SELECT id, content_hash FROM index_doc
            WHERE source = ? AND COALESCE(ref_date, '') = COALESCE(?, '') AND title = ?
            """,
            (source, ref_date, title),
        ).fetchone()
        if existing and existing["content_hash"] == c_hash:
            return {"doc_id": existing["id"], "status": "unchanged"}

        now = datetime.now().isoformat(timespec="seconds")
        if existing:
            doc_id = existing["id"]
            self._delete_chunks_for_doc(doc_id)
            self.con.execute(
                "UPDATE index_doc SET path = ?, content_hash = ?, updated_at = ? WHERE id = ?",
                (path, c_hash, now, doc_id),
            )
            status = "updated"
        else:
            cur = self.con.execute(
                """
                INSERT INTO index_doc(source, ref_date, title, path, content_hash, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (source, ref_date, title, path, c_hash, now),
            )
            doc_id = int(cur.lastrowid)
            status = "inserted"

        chunk_chars = max_chars or int(get_setting(self.con, "index.chunk_chars", 500))
        if source == "record":
            chunks = [{"heading": "", "text": text.strip()}]
        else:
            chunks = chunk_markdown(text, max_chars=chunk_chars)

        chunk_texts = [c["text"] for c in chunks]
        embed_inputs = [f"{title}\n{t}" for t in chunk_texts]
        vectors = self.embedder.embed(embed_inputs)
        title_fts = fts_text(title)

        for idx, (ctext, vec) in enumerate(zip(chunk_texts, vectors)):
            toks = fts_text(f"{title} {ctext}")
            blob = pack_vector(vec)
            cur = self.con.execute(
                """
                INSERT INTO index_chunk(doc_id, chunk_index, text, tokens, embedding, embedding_model, embedding_dim)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (doc_id, idx, ctext, toks, blob, self.embedder.model_name, len(vec)),
            )
            chunk_id = int(cur.lastrowid)
            self.con.execute(
                "INSERT INTO index_fts(chunk_id, title, tokens) VALUES (?, ?, ?)",
                (chunk_id, title_fts, toks),
            )

        if commit:
            self.con.commit()
        self._invalidate_cache()
        return {"doc_id": doc_id, "status": status, "chunks": len(chunks)}

    def _delete_chunks_for_doc(self, doc_id: int) -> None:
        chunk_ids = [
            r["id"]
            for r in self.con.execute("SELECT id FROM index_chunk WHERE doc_id = ?", (doc_id,))
        ]
        for cid in chunk_ids:
            self.con.execute("DELETE FROM index_fts WHERE chunk_id = ?", (cid,))
        self.con.execute("DELETE FROM index_chunk WHERE doc_id = ?", (doc_id,))

    def delete_document(self, doc_id: int | None = None, title: str | None = None) -> bool:
        """文書と紐づくチャンク・FTS5 エントリを削除する。"""
        if doc_id is None and title is not None:
            row = self.con.execute("SELECT id FROM index_doc WHERE title = ?", (title,)).fetchone()
            if not row:
                return False
            doc_id = int(row["id"])
        if doc_id is None:
            return False
        exists = self.con.execute("SELECT id FROM index_doc WHERE id = ?", (doc_id,)).fetchone()
        if not exists:
            return False
        self._delete_chunks_for_doc(doc_id)
        self.con.execute("DELETE FROM index_doc WHERE id = ?", (doc_id,))
        self.con.commit()
        self._invalidate_cache()
        return True

    def list_documents(self, source: str | None = None) -> list[dict[str, Any]]:
        params: list[Any] = []
        where = ""
        if source:
            where = "WHERE d.source = ?"
            params.append(source)
        rows = self.con.execute(
            f"""
            SELECT d.id, d.source, d.ref_date, d.title, d.path, d.updated_at,
                   COUNT(c.id) AS chunk_count
            FROM index_doc d
            LEFT JOIN index_chunk c ON c.doc_id = d.id
            {where}
            GROUP BY d.id
            ORDER BY d.source, COALESCE(d.ref_date, '') DESC, d.id
            """,
            params,
        ).fetchall()
        return [dict(r) for r in rows]

    def index_docs_dir(self, docs_dir: str | Path, prune: bool = False) -> dict[str, int]:
        """ディレクトリ内の .md / .txt 文書を一括登録・差分更新する。"""
        root = Path(docs_dir)
        counts = {"inserted": 0, "updated": 0, "unchanged": 0, "deleted": 0}
        if not root.exists():
            return counts

        seen_paths: set[str] = set()
        for fp in sorted(root.glob("*")):
            if fp.suffix.lower() not in (".md", ".txt") or not fp.is_file():
                continue
            raw = fp.read_text(encoding="utf-8")
            # 最初の # 見出しをタイトルにし、無ければファイル名を使う
            title = fp.stem
            for line in raw.splitlines():
                if line.startswith("# "):
                    title = line[2:].strip()
                    break
            rel_path = str(fp)
            seen_paths.add(rel_path)
            res = self.index_document(
                title=title,
                text=raw,
                source="document",
                ref_date=None,
                path=rel_path,
                commit=False,
            )
            counts[res["status"]] += 1

        if prune:
            for r in self.con.execute(
                "SELECT id, path FROM index_doc WHERE source = 'document' AND path IS NOT NULL"
            ).fetchall():
                if r["path"] not in seen_paths:
                    self.delete_document(doc_id=int(r["id"]))
                    counts["deleted"] += 1

        self.con.commit()
        self._invalidate_cache()
        return counts

    def index_daily_records(
        self,
        from_date: str | None = None,
        to_date: str | None = None,
        batch_size: int = 128,
    ) -> dict[str, int]:
        """日別営業記録サマリーを生成してインデックスへ一括または増分登録する。"""
        late_grace = int(get_setting(self.con, "attendance.late_grace_min", 1))
        summaries = build_daily_summaries(self.con, from_date=from_date, to_date=to_date, late_grace_min=late_grace)
        counts = {"inserted": 0, "updated": 0, "unchanged": 0}
        if not summaries:
            return counts

        # 既存ハッシュと照合して変更分だけをまとめて埋め込む
        existing_map: dict[tuple[str, str], tuple[int, str]] = {}
        for r in self.con.execute(
            "SELECT id, ref_date, title, content_hash FROM index_doc WHERE source = 'record'"
        ):
            existing_map[(r["ref_date"] or "", r["title"])] = (int(r["id"]), r["content_hash"])

        to_write: list[tuple[dict[str, Any], int | None, str]] = []
        for s in summaries:
            c_hash = self._content_hash(s["text"])
            hit = existing_map.get((s["ref_date"], s["title"]))
            if hit and hit[1] == c_hash:
                counts["unchanged"] += 1
            else:
                to_write.append((s, hit[0] if hit else None, c_hash))

        now = datetime.now().isoformat(timespec="seconds")
        for start in range(0, len(to_write), batch_size):
            batch = to_write[start : start + batch_size]
            embed_inputs = [f"{s['title']}\n{s['text']}" for s, _, _ in batch]
            vectors = self.embedder.embed(embed_inputs)
            for (s, existing_id, c_hash), vec in zip(batch, vectors):
                if existing_id is not None:
                    doc_id = existing_id
                    self._delete_chunks_for_doc(doc_id)
                    self.con.execute(
                        "UPDATE index_doc SET content_hash = ?, updated_at = ? WHERE id = ?",
                        (c_hash, now, doc_id),
                    )
                    counts["updated"] += 1
                else:
                    cur = self.con.execute(
                        """
                        INSERT INTO index_doc(source, ref_date, title, path, content_hash, updated_at)
                        VALUES ('record', ?, ?, NULL, ?, ?)
                        """,
                        (s["ref_date"], s["title"], c_hash, now),
                    )
                    doc_id = int(cur.lastrowid)
                    counts["inserted"] += 1

                title_fts = fts_text(s["title"])
                toks = fts_text(f"{s['title']} {s['text']}")
                cur = self.con.execute(
                    """
                    INSERT INTO index_chunk(doc_id, chunk_index, text, tokens, embedding, embedding_model, embedding_dim)
                    VALUES (?, 0, ?, ?, ?, ?, ?)
                    """,
                    (doc_id, s["text"], toks, pack_vector(vec), self.embedder.model_name, len(vec)),
                )
                chunk_id = int(cur.lastrowid)
                self.con.execute(
                    "INSERT INTO index_fts(chunk_id, title, tokens) VALUES (?, ?, ?)",
                    (chunk_id, title_fts, toks),
                )
        self.con.commit()
        self._invalidate_cache()
        return counts

    # ---------------- 検索（FTS5 / ベクトル / ハイブリッド） ----------------
    def _ensure_vec_cache(self) -> list[tuple[int, dict[str, Any], array.array]]:
        cnt = self.con.execute("SELECT COUNT(*) FROM index_chunk").fetchone()[0]
        sig = (int(cnt), self.embedder.model_name)
        if self._vec_cache is not None and self._cache_signature == sig:
            return self._vec_cache

        rows = self.con.execute(
            """
            SELECT c.id AS chunk_id, c.doc_id, d.source, d.ref_date, d.title, d.path,
                   c.text, c.embedding, c.embedding_model
            FROM index_chunk c
            JOIN index_doc d ON d.id = c.doc_id
            WHERE c.embedding IS NOT NULL
            """
        ).fetchall()
        cache: list[tuple[int, dict[str, Any], array.array]] = []
        for r in rows:
            if r["embedding_model"] and r["embedding_model"] != self.embedder.model_name:
                continue
            meta = {
                "doc_id": r["doc_id"],
                "chunk_id": r["chunk_id"],
                "source": r["source"],
                "ref_date": r["ref_date"],
                "title": r["title"],
                "path": r["path"],
                "text": r["text"],
            }
            cache.append((int(r["chunk_id"]), meta, unpack_vector(r["embedding"])))
        self._vec_cache = cache
        self._cache_signature = sig
        return cache

    def search_fts(self, query: str, top_k: int = 5, use_synonyms: bool = True) -> list[dict[str, Any]]:
        """FTS5（BM25）による全文検索。"""
        base, expanded = tokenize_for_query(query)
        terms = expanded if use_synonyms else base
        if not terms:
            return []
        # FTS5 構文エラーを避けるため各トークンを安全に引用符で囲む
        safe_terms = ['"' + t.replace('"', "") + '"' for t in terms[:32] if t.replace('"', "")]
        if not safe_terms:
            return []
        match_expr = " OR ".join(safe_terms)

        rows = self.con.execute(
            """
            SELECT c.id AS chunk_id, c.doc_id, d.source, d.ref_date, d.title, d.path, c.text,
                   bm25(index_fts, 1.5, 1.0) AS rank_score
            FROM index_fts
            JOIN index_chunk c ON c.id = index_fts.chunk_id
            JOIN index_doc d ON d.id = c.doc_id
            WHERE index_fts MATCH ?
            ORDER BY rank_score ASC
            LIMIT ?
            """,
            (match_expr, max(top_k * 5, 25)),
        ).fetchall()

        results: list[dict[str, Any]] = []
        seen_docs: set[int] = set()
        for r in rows:
            # 同一文書から重複チャンクが上位を埋めないよう、文書単位で最良チャンクを採用
            if r["doc_id"] in seen_docs:
                continue
            seen_docs.add(r["doc_id"])
            score = 1.0 / (1.0 + max(0.0, -float(r["rank_score"]))) if r["rank_score"] > 0 else float(-r["rank_score"])
            results.append({
                "doc_id": int(r["doc_id"]),
                "chunk_id": int(r["chunk_id"]),
                "source": r["source"],
                "ref_date": r["ref_date"],
                "title": r["title"],
                "path": r["path"],
                "text": r["text"],
                "score": round(score, 4),
                "matched_by": ["fts"],
            })
            if len(results) >= top_k:
                break
        return results

    def search_vector(self, query: str, top_k: int = 5) -> list[dict[str, Any]]:
        """埋め込みベクトルのコサイン類似度による意味検索。"""
        cache = self._ensure_vec_cache()
        if not cache:
            return []
        q_vec = array.array("f", self.embedder.embed([query])[0])
        q_dim = len(q_vec)

        scored: list[tuple[float, dict[str, Any]]] = []
        for _, meta, vec in cache:
            if len(vec) != q_dim:
                continue
            sim = dot_similarity(q_vec, vec)
            if sim > 0.01:
                scored.append((sim, meta))

        scored.sort(key=lambda x: x[0], reverse=True)
        results: list[dict[str, Any]] = []
        seen_docs: set[int] = set()
        for sim, meta in scored:
            if meta["doc_id"] in seen_docs:
                continue
            seen_docs.add(meta["doc_id"])
            results.append({
                **meta,
                "score": round(sim, 4),
                "matched_by": ["vector"],
            })
            if len(results) >= top_k:
                break
        return results

    def search(
        self,
        query: str,
        top_k: int = 5,
        mode: str = "hybrid",
        fts_weight: float = 1.0,
        vector_weight: float = 1.0,
        rrf_k: int = 20,
    ) -> list[dict[str, Any]]:
        """全文検索・ベクトル検索・ハイブリッド検索（RRF）を実行し、出どころ付きで返す。"""
        if not (query or "").strip():
            return []
        if mode == "fts":
            return self.search_fts(query, top_k=top_k, use_synonyms=False)
        if mode == "fts_expanded":
            return self.search_fts(query, top_k=top_k, use_synonyms=True)
        if mode == "vector":
            return self.search_vector(query, top_k=top_k)

        pool = max(top_k * 6, 30)
        fts_hits = self.search_fts(query, top_k=pool, use_synonyms=True)
        vec_hits = self.search_vector(query, top_k=pool)

        dates = extract_dates(query)
        q_norm = normalize_text(query)

        merged: dict[int, dict[str, Any]] = {}
        for rank, item in enumerate(fts_hits, 1):
            did = item["doc_id"]
            entry = merged.setdefault(did, {**item, "score": 0.0, "matched_by": []})
            entry["score"] += fts_weight / (rrf_k + rank)
            entry["matched_by"].append("fts")

        for rank, item in enumerate(vec_hits, 1):
            did = item["doc_id"]
            entry = merged.setdefault(did, {**item, "score": 0.0, "matched_by": []})
            entry["score"] += vector_weight / (rrf_k + rank)
            if "vector" not in entry["matched_by"]:
                entry["matched_by"].append("vector")

        # 明示的な日付一致・ルール文書への軽いブースト
        for entry in merged.values():
            ref = entry.get("ref_date") or ""
            if dates and ref:
                if any(d == ref for d in dates):
                    entry["score"] += 0.08
                elif any(ref.startswith(d) or ref.endswith(d) for d in dates):
                    entry["score"] += 0.03
            elif not dates and entry["source"] == "document":
                # 日付指定がないルール・運用質問では店舗文書をわずかに優先
                if any(k in q_norm for k in ("ルール", "決まり", "規定", "何日", "何時", "℃", "何度", "どう", "方法", "手順", "割合", "倍", "値引き")):
                    entry["score"] += 0.015

        ranked = sorted(merged.values(), key=lambda x: x["score"], reverse=True)
        out = []
        for item in ranked[:top_k]:
            out.append({**item, "score": round(item["score"], 4)})
        return out
