from __future__ import annotations
import importlib
import json
import os
from pathlib import Path
import sys
import tempfile
import types
import unittest
from dataclasses import dataclass
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
try:
    import sources
except ImportError:
    sources = types.ModuleType("sources")
    sources.discover_sources = lambda: ([], [])
    sources.iter_messages = lambda source: iter(())
    sys.modules["sources"] = sources
from search_index import SearchIndex


@dataclass
class Source:
    path: str
    tool: str = "WorkBuddy"
    format: str = "jsonl"
    size: int = 100
    mtime_ns: int = 1_700_000_000_000_000_000


@dataclass
class Message:
    session_id: str
    title: str
    role: str
    text: str
    timestamp: str = "2026-10-29"
    is_subagent: bool = False
    locator: str = "line:1"


class IndexTests(unittest.TestCase):
    def setUp(self):
        test_root = Path(__file__).resolve().parents[1] / "_test_temp"
        test_root.mkdir(exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=test_root)
        self.index = SearchIndex(Path(self.tmp.name) / "cache")
        self.files = [Source(str(Path(self.tmp.name) / "first.jsonl"))]
        self.content = {self.files[0].path: [
            Message("one", "营地装备排查", "user", "我想检查营地装备计算，以及补给金额。"),
            Message("one", "营地装备排查", "assistant", "已经定位到重量规则，使用完整 UID 联接。"),
            Message("two", "工作记录", "user", "搜索文件路径，包含星号 * 和百分号 %_。"),
            Message("three", "子代理任务", "assistant", "子代理也检查营地装备。", is_subagent=True),
            Message("four", "工具输出", "tool", "工具专属内容只有这里存在。"),
        ]}

    def tearDown(self):
        self.tmp.cleanup()

    def rebuild(self, **kwargs):
        with patch.object(sources, "discover_sources", return_value=(self.files, [])), \
             patch.object(sources, "iter_messages", side_effect=lambda s: iter(self.content[s.path])):
            return self.index.rebuild(**kwargs)

    def test_multi_file_paths_and_missing_file(self):
        a = self.files[0]
        b = Source(a.path + ".zst", format="jsonl-zstd")
        for f in (a,b):
            Path(f.path).touch()
        self.files.append(b)
        self.content[b.path] = [Message("one","补充","user","第二个文件", "2026-11-10")]
        self.rebuild()
        q = "装备 第二个"
        self.assertEqual(self.index.search(q)["total"],1)
        detail = self.index.get_session("WorkBuddy","one",q)
        self.assertEqual(set(detail["required_paths"]),{a.path,b.path})
        self.assertFalse(detail["unavailable"])
        self.assertEqual(sum(m["matched"] for m in detail["messages"]),2)
        Path(b.path).unlink()
        self.assertTrue(self.index.get_session("WorkBuddy","one",q)["unavailable"])

    def test_scoped_cleanup_and_purge(self):
        self.rebuild()
        with patch.object(sources,"discover_sources",return_value=([],["DSH：未找到"])):
            self.assertEqual(self.index.rebuild()["removed"],1)
        self.rebuild()
        self.assertEqual(self.index.clear_disabled("WorkBuddy"),1)
        self.assertEqual(self.index.search("营地装备")["total"],0)

    def test_late_context_and_times(self):
        self.content[self.files[0].path] = [Message("x","title","user",str(i) if i!=400 else "命中内容","2026-11-10") for i in range(500)]
        self.rebuild()
        self.assertEqual(self.index.search("命中内容")["results"][0]["mtime"],"2026-11-10")
        detail=self.index.get_session("WorkBuddy","x","命中内容",limit=21)
        self.assertEqual([m["position"] for m in detail["messages"]],list(range(390,411)))
        self.assertEqual(self.index.get_session("WorkBuddy","x",offset=300)["messages"][0]["text"],"300")

    def test_chinese_two_chars_and_trigram(self):
        self.rebuild()
        self.assertTrue(self.index.fts_available)
        self.assertEqual(self.index.search("装备")["total"], 1)
        self.assertEqual(self.index.search("营地装备")["total"], 1)
        self.assertIn("营地装备", self.index.search("营地装备")["results"][0]["preview"])

    def test_recent_sessions_are_paged_and_sorted_by_visible_message_time(self):
        record = self.content[self.files[0].path]
        record[0].timestamp = "2026-10-28T12:00:00Z"
        record[1].timestamp = "2026-10-28T12:10:00Z"
        record[2].timestamp = "2026-11-01T12:00:00Z"
        self.rebuild()
        first = self.index.search("", tools=["WorkBuddy"], limit=1)
        self.assertEqual(first["total"], 2)
        self.assertEqual(first["results"][0]["session_id"], "two")
        self.assertEqual(first["results"][0]["mtime"], record[2].timestamp)
        second = self.index.search("", tools=["WorkBuddy"], limit=1, offset=1)
        self.assertEqual(second["results"][0]["session_id"], "one")
        self.assertEqual(self.index.search("", tools=[])["total"], 0)
        self.assertEqual(self.index.search("", include_subagents=True)["total"], 3)

    def test_disabled_source_cache_is_kept_without_reading_it(self):
        self.rebuild()
        with patch.object(sources, "discover_sources", return_value=([], [])) as discover, \
             patch.object(sources, "iter_messages") as read:
            self.index.rebuild(tools={"Codex"})
        discover.assert_called_once_with({"Codex"})
        read.assert_not_called()
        self.assertEqual(self.index.search("营地", tools=["Codex"])["total"], 0)
        self.assertEqual(self.index.search("营地", tools=["WorkBuddy"])["total"], 1)

    def test_multiple_terms_across_messages_in_same_session(self):
        self.rebuild()
        result = self.index.search("补给 重量")
        self.assertEqual(result["total"], 1)
        self.assertEqual(result["results"][0]["session_id"], "one")
        self.assertEqual(self.index.search("补给 不存在")["total"], 0)

    def test_filters_and_literal_special_characters(self):
        self.rebuild()
        self.assertEqual(self.index.search("营地", include_subagents=True)["total"], 2)
        self.assertEqual(self.index.search("营地", tools=["Codex"])["total"], 0)
        self.assertEqual(self.index.search("营地", tools=[])["total"], 0)
        self.assertEqual(self.index.search("专属")["total"], 0)
        with self.index._connect(True) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM messages WHERE role NOT IN ('user','assistant')").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM message_fts WHERE message_fts MATCH '工具专属'").fetchone()[0], 0)
        self.assertEqual(self.index.search("%_")["total"], 1)
        self.assertEqual(self.index.search('"百分号 %_"')["total"], 1)
        self.assertEqual(self.index.search("'; DROP TABLE messages;--")["total"], 0)
        self.assertGreater(self.index.stats()["messages"], 0)

    def test_duplicate_source_grouping_and_preference(self):
        raw = self.files[0]
        compressed = Source(raw.path + ".zst", mtime_ns=raw.mtime_ns + 10000, format="jsonl+zstd")
        self.files.append(compressed)
        self.content[compressed.path] = self.content[raw.path]
        self.rebuild()
        result = self.index.search("营地装备")
        self.assertEqual(result["total"], 1)
        self.assertEqual(result["results"][0]["path"], raw.path)
        self.assertEqual(len(result["results"][0]["paths"]), 2)
        self.assertEqual(result["results"][0]["hit_count"], 1)
        session = self.index.get_session("WorkBuddy", "one", "重量")
        self.assertEqual(session["path"], raw.path)
        self.assertEqual(len(session["messages"]), 2)

    def test_incremental_modify_remove_and_unchanged(self):
        self.assertEqual(self.rebuild()["changed"], 1)
        self.assertEqual(self.rebuild()["skipped"], 1)
        self.files[0].mtime_ns += 1
        self.content[self.files[0].path] = [Message("new", "新增", "user", "全新的会话内容")]
        self.assertEqual(self.rebuild()["changed"], 1)
        self.assertEqual(self.index.search("装备")["total"], 0)
        self.assertEqual(self.index.search("全新的")["total"], 1)
        self.files = []
        self.assertEqual(self.rebuild()["removed"], 1)
        self.assertEqual(self.index.stats()["messages"], 0)

    def test_failed_update_preserves_last_good_content(self):
        self.rebuild()
        self.files[0].mtime_ns += 1
        def broken(source):
            yield Message("bad", "坏文件", "user", "不应提交的部分记录")
            raise ValueError("模拟中途读取失败")
        with patch.object(sources, "discover_sources", return_value=(self.files, [])), \
             patch.object(sources, "iter_messages", side_effect=broken):
            result = self.index.rebuild()
        self.assertEqual(len(result["errors"]), 1)
        self.assertEqual(self.index.search("装备")["total"], 1)
        self.assertEqual(self.index.search("不应提交")["total"], 0)
        self.assertEqual(len(self.index.stats()["errors"]), 1)

    def test_warning_does_not_purge_older_sources(self):
        self.rebuild()
        with patch.object(sources, "discover_sources", return_value=([], ["权限不足"])):
            result = self.index.rebuild()
        self.assertEqual(result["removed"], 0)
        self.assertEqual(self.index.search("装备")["total"], 1)
        self.assertTrue(self.index.stats()["warnings"])

    def test_session_preview_limit_keeps_hits_late_in_session(self):
        self.content[self.files[0].path] = [Message("many", "长会话", "user", f"普通消息 {i}", str(i)) for i in range(30)]
        self.content[self.files[0].path].append(Message("many", "长会话", "assistant", "最后消息包含独特命中关键词", "31"))
        self.rebuild()
        session = self.index.get_session("WorkBuddy", "many", "独特命中", limit=5)
        self.assertTrue(session["truncated"])
        self.assertEqual(session["message_total"], 31)
        self.assertTrue(any(m["matched"] for m in session["messages"]))
        self.assertEqual(len(session["messages"]), 5)

    def test_empty_query_and_validation(self):
        self.rebuild()
        self.assertEqual(self.index.search("")["total"], 2)
        with self.assertRaises(ValueError):
            self.index.search("x" * 513)
        with self.assertRaises(ValueError):
            self.index.search(" ".join(str(i) for i in range(17)))

    def test_windows_paths_and_sql_punctuation_are_literal(self):
        self.content[self.files[0].path] = [Message("path", "路径与 SQL", "user",
            r"记录在 C:\Demo\Camp。SQL: amount>=100; value='x_y%'。")]
        self.rebuild()
        self.assertEqual(self.index.search(r"C:\Demo\Camp")["total"], 1)
        self.assertEqual(self.index.search("amount>=100;")["total"], 1)
        self.assertEqual(self.index.search("value='x_y%'")["total"], 1)

    def test_result_snippet_surfaces_match_without_changing_message(self):
        original = ("前面的背景内容没有要找的词。\n\n" * 20) + "实际命中：营地装备计算。\n  后面的说明。"
        self.assertNotIn("营地装备", original[:100])
        self.content[self.files[0].path] = [Message("snippet", "片段", "user", original)]
        self.rebuild()
        preview = self.index.search("营地装备")["results"][0]["preview"]
        self.assertIn("营地装备", preview[:60])
        self.assertNotIn("\n", preview)
        self.assertNotIn("  ", preview)
        session = self.index.get_session("WorkBuddy", "snippet")
        self.assertEqual(session["messages"][0]["text"], original)

    def test_stats_reports_sources_without_messages(self):
        empty = Source(str(Path(self.tmp.name) / "metadata-only.jsonl"))
        self.files.append(empty)
        self.content[empty.path] = []
        self.rebuild()
        stats = self.index.stats()
        self.assertEqual(stats["no_message_files"], 1)
        self.assertEqual(stats["sources"][0]["no_message_files"], 1)

    def test_retain_missing_is_an_explicit_choice(self):
        self.assertFalse(SearchIndex(Path(self.tmp.name) / "plain").retain_missing)
        self.assertTrue(SearchIndex(Path(self.tmp.name) / "keep", retain_missing=True).retain_missing)

    def test_shorter_stable_source_replaces_previous_index(self):
        index = SearchIndex(Path(self.tmp.name) / "keep", retain_missing=True)
        path = self.files[0].path
        Path(path).touch()
        self.content[path] = [Message("one", "标题", "user", "旧消息 alpha"),
                              Message("one", "标题", "assistant", "旧回复 beta")]
        with patch.object(sources, "discover_sources", return_value=(self.files, [])), \
             patch.object(sources, "iter_messages", side_effect=lambda s: iter(self.content[s.path])):
            self.assertEqual(index.rebuild()["changed"], 1)
            self.assertEqual(index.search("alpha")["total"], 1)
            # DSH surface replace / Gemini rewind / edited file: same session, fewer messages.
            self.content[path] = [Message("one", "标题", "user", "合并后的新消息 gamma")]
            os.utime(path, (1_700_000_100, 1_700_000_100))
            result = index.rebuild()
        self.assertEqual(result["errors"], [])
        self.assertEqual(result["warnings"], [])
        self.assertEqual(result["changed"], 1)
        self.assertEqual(index.search("alpha")["total"], 0)
        self.assertEqual(index.search("gamma")["total"], 1)

    def test_shorter_source_changing_during_read_keeps_previous_index(self):
        index = SearchIndex(Path(self.tmp.name) / "busy", retain_missing=True)
        path = self.files[0].path
        Path(path).touch()
        self.content[path] = [Message("one", "标题", "user", "旧消息 alpha"),
                              Message("one", "标题", "assistant", "旧回复 beta")]
        with patch.object(sources, "discover_sources", return_value=(self.files, [])), \
             patch.object(sources, "iter_messages", side_effect=lambda s: iter(self.content[s.path])):
            index.rebuild()
        def rewriting(source):
            yield Message("one", "标题", "user", "写入中的新消息 gamma")
            Path(path).write_bytes(b"partial")  # the file is rewritten while it is read
            os.utime(path, (1_700_000_500, 1_700_000_500))
        self.files[0].mtime_ns = os.stat(path).st_mtime_ns
        with patch.object(sources, "discover_sources", return_value=(self.files, [])), \
             patch.object(sources, "iter_messages", side_effect=rewriting):
            result = index.rebuild()
        self.assertEqual(result["errors"], [])
        self.assertEqual(result["changed"], 0)
        self.assertTrue(any("读取期间发生变化" in w for w in result["warnings"]))
        self.assertEqual(index.search("alpha")["total"], 1)
        self.assertEqual(index.search("gamma")["total"], 0)
        self.assertEqual(index.stats()["errors"], [])

    def test_corrupt_source_keeps_previous_index(self):
        index = SearchIndex(Path(self.tmp.name) / "real", retain_missing=True)
        record = Path(self.tmp.name) / "real.jsonl"
        record.write_text(json.dumps({"type": "message", "sessionId": "s", "role": "user",
                                      "content": "真实消息 alpha", "timestamp": "2026-12-01T10:00:00+08:00"},
                                     ensure_ascii=False) + "\n", "utf8")
        with patch.object(sources, "discover_sources", return_value=([sources._source(record, "WorkBuddy", "jsonl")], [])):
            self.assertEqual(index.rebuild()["changed"], 1)
            self.assertEqual(index.search("alpha")["total"], 1)
            record.write_text('{"type": "message", "sessionId": "s", "role": "user", "content": "坏行 alpha", "timestamp": "x"}\n{"type": \n', "utf8")
            with patch.object(sources, "discover_sources", return_value=([sources._source(record, "WorkBuddy", "jsonl")], [])):
                result = index.rebuild()
        self.assertEqual(len(result["errors"]), 1)
        self.assertEqual(index.search("alpha")["total"], 1)
        self.assertEqual(index.search("坏行")["total"], 0)
        self.assertEqual(len(index.stats()["errors"]), 1)

    def test_exact_duplicates_are_indexed_once_real_messages_kept(self):
        index = SearchIndex(Path(self.tmp.name) / "dedupe", retain_missing=True)
        path = self.files[0].path
        Path(path).touch()
        self.content[path] = [
            Message("s1", "会话一", "user", "重复正文", "2026-12-01T10:00:00+08:00"),
            Message("s1", "会话一", "user", "重复正文", "2026-12-01T10:00:00+08:00"),
            Message("s1", "会话一", "user", "重复正文", "2026-12-01T10:00:01+08:00"),
            Message("s1", "会话一", "assistant", "重复正文", "2026-12-01T10:00:00+08:00"),
            Message("s2", "会话二", "user", "重复正文", "2026-12-01T10:00:00+08:00"),
        ]
        with patch.object(sources, "discover_sources", return_value=(self.files, [])), \
             patch.object(sources, "iter_messages", side_effect=lambda s: iter(self.content[s.path])):
            index.rebuild()
        stats = index.stats()
        self.assertEqual(stats["messages"], 4)
        self.assertEqual(stats["sessions"], 2)
        self.assertEqual(index.get_session("WorkBuddy", "s1")["message_total"], 3)
        result = index.search("重复正文")
        self.assertEqual(result["total"], 2)
        self.assertEqual(result["results"][0]["hit_count"], 3)


if __name__ == "__main__":
    unittest.main()
