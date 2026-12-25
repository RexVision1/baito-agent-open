"""index パッケージ（チャンク分割・FTS5・ベクトル・ハイブリッド検索・API連携）の自動テスト。

実行（リポジトリのルートで）:
  python3 -m unittest discover -s index/tests -t .
"""
from __future__ import annotations

import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from agent.server import App, FakeLLM
from data.schema import connect, ensure_schema
from data.service import SQLiteServices
from index.chunker import chunk_markdown
from index.embeddings import LocalVectorEmbedder
from index.store import HybridIndex


class IndexUnitTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "idx.db"
        self.con = connect(self.db_path)
        ensure_schema(self.con)
        self.idx = HybridIndex(self.con, embedder=LocalVectorEmbedder())

    def tearDown(self):
        self.con.close()
        self.tmp.cleanup()

    def test_chunk_markdown_splits_headings_and_long_body(self):
        long_para = "これはテストの文章です。" * 60
        md = f"# タイトル\n\n## 第1節\n短い説明。\n\n## 第2節\n{long_para}\n"
        chunks = chunk_markdown(md, max_chars=200)
        self.assertGreaterEqual(len(chunks), 3)
        self.assertTrue(any("第1節" in c["text"] for c in chunks))
        self.assertTrue(all(len(c["text"]) <= 220 for c in chunks))

    def test_document_upsert_update_delete_reproducibility(self):
        r1 = self.idx.index_document("勤務ルール", "連続勤務は6日まで。18歳未満は22時以降禁止。")
        self.assertEqual(r1["status"], "inserted")
        # 同じ内容の再登録は unchanged
        r2 = self.idx.index_document("勤務ルール", "連続勤務は6日まで。18歳未満は22時以降禁止。")
        self.assertEqual(r2["status"], "unchanged")

        hits = self.idx.search("れんきん 何日まで", mode="hybrid")
        self.assertTrue(hits)
        self.assertEqual(hits[0]["title"], "勤務ルール")
        self.assertEqual(hits[0]["doc_id"], r1["doc_id"])
        self.assertEqual(hits[0]["source"], "document")

        # 更新後に新しい内容が検索に反映され、古い語は消える
        r3 = self.idx.index_document("勤務ルール", "連続勤務は5日までに見直しました。")
        self.assertEqual(r3["status"], "updated")
        hits_after = self.idx.search("5日まで 見直し", mode="hybrid")
        self.assertIn("5日まで", hits_after[0]["text"])
        self.assertNotIn("22時以降", hits_after[0]["text"])

        # 削除後は検索に出ない
        self.assertTrue(self.idx.delete_document(doc_id=r1["doc_id"]))
        self.assertEqual(self.idx.search("連続勤務", mode="hybrid"), [])

    def test_hybrid_search_provenance_and_voice_tolerance(self):
        docs_dir = Path(__file__).resolve().parent.parent / "store_docs"
        stats = self.idx.index_docs_dir(docs_dir)
        self.assertGreaterEqual(stats["inserted"], 4)

        # 音声認識のひらがな化・方言クエリでも正しい文書が上位に来る
        hits = self.idx.search("えーっと、ねつが出たら出勤どうなるんやっけ", mode="hybrid", top_k=3)
        self.assertTrue(hits)
        self.assertIn("体調チェック", hits[0]["title"])
        for key in ("doc_id", "chunk_id", "source", "ref_date", "title", "text", "score", "matched_by"):
            self.assertIn(key, hits[0])

    def test_server_index_routes_with_sqlite_services(self):
        sv = SQLiteServices(self.db_path)
        try:
            app = App(lambda clock: FakeLLM(clock), now=datetime(2026, 12, 4, 9, 11), sv=sv)
            code, res = app.route(
                "POST",
                "/api/admin/index/docs",
                {},
                {"title": "店長メモ", "text": "土曜日の夕方はレジを3人体制にする。"},
            )
            self.assertEqual(code, 200)
            doc_id = res["doc_id"]

            code, listed = app.route("GET", "/api/admin/index/docs", {}, None)
            self.assertEqual(code, 200)
            self.assertEqual(len(listed["docs"]), 1)

            code, searched = app.route("GET", "/api/admin/index/search", {"q": ["土曜 夕方 レジ"]}, None)
            self.assertEqual(code, 200)
            self.assertEqual(searched["hits"][0]["title"], "店長メモ")

            code, deleted = app.route("DELETE", f"/api/admin/index/docs/{doc_id}", {}, None)
            self.assertEqual(code, 200)
            self.assertEqual(deleted["deleted"], doc_id)
        finally:
            sv.close()


if __name__ == "__main__":
    unittest.main()
