import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

import zstandard

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from sources import SourceFile, _discover_opencode, _source, iter_messages


class SourceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def write_rows(self, name, rows, compressed=False):
        p = self.root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        data = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows).encode()
        p.write_bytes(zstandard.ZstdCompressor().compress(data) if compressed else data)
        return p

    def test_antigravity_visible_messages_and_full_transcript(self):
        base = "conversation-id/.system_generated/logs/"
        user = {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-11-30T00:00:00Z",
                "content": "<USER_REQUEST>\n搜索中文\n</USER_REQUEST>\nmetadata"}
        reply = {"step_index": 2, "type": "PLANNER_RESPONSE", "created_at": "2026-11-30T00:00:01Z",
                 "content": "截断", "truncated_fields": ["content"], "thinking": "不应索引"}
        p = self.write_rows(base + "transcript.jsonl", [
            user, dict(user, created_at="2026-11-30T00:00:01Z"),
            {"type": "GENERIC", "content": "工具输出"}, reply,
        ])
        before = _source(p, "Antigravity", "antigravity-transcript-jsonl")
        self.assertEqual(list(iter_messages(before))[-1].text, "截断")
        self.write_rows(base + "transcript_full.jsonl", [
            {"step_index": 2, "type": "GENERIC", "content": "错误的记录"},
            dict(reply, content="完整回复", truncated_fields=[]),
        ])
        after = _source(p, "Antigravity", "antigravity-transcript-jsonl")
        self.assertNotEqual(before, after)
        rows = list(iter_messages(after))
        self.assertEqual([(r.role, r.text) for r in rows], [("user", "搜索中文"), ("assistant", "完整回复")])
        self.assertTrue(all(r.session_id == "conversation-id" and r.title == "搜索中文" for r in rows))
        self.assertIn("transcript_full.jsonl 第 2 行", rows[-1].locator)

    def test_workbuddy_context(self):
        p = self.write_rows("a.jsonl",[{"type":"message","role":"user","content":"<system-reminder>背景</system-reminder><user_query>正文</user_query>"}])
        self.assertEqual([(m.role,m.text) for m in iter_messages(_source(p,"WorkBuddy","jsonl")) if m.role=="user"],[("user","正文")])

    def test_workbuddy_title_raw_content_and_tool(self):
        p = self.write_rows("subagents/a.jsonl", [
            {"type": "message", "role": "user", "sessionId": "s", "rawContent": [{"type": "text", "text": "寻找中文会话"}]},
            {"type": "ai-title", "sessionId": "s", "aiTitle": "真实标题"},
            {"type": "function_call_result", "sessionId": "s", "output": [{"text": "工具中文输出"}]},
        ])
        rows = list(iter_messages(_source(p, "WorkBuddy", "jsonl")))
        self.assertEqual(rows[0].title, "真实标题")
        self.assertEqual(rows[0].text, "寻找中文会话")
        self.assertTrue(rows[0].is_subagent)
        self.assertEqual(len(rows), 1)

    def test_only_dialogue(self):
        payloads = [{"type":"message", "role":"assistant", "content":[{"type":"output_text","text":"正文"},{"type":"tool_result","text":"隐藏"}]},
                    {"type":"message","role":"user","content":"The following is the Codex agent history whose request action you are assessing. log"},
                    {"type":"message","role":"user","content":"# AGENTS.md instructions\n\n<INSTRUCTIONS>背景</INSTRUCTIONS>"},
                    {"type":"reasoning","summary":"推理"}, {"type":"function_call_output","output":"输出"},
                    {"type":"message","role":"developer","content":"背景"},
                    {"type":"message","role":"user","content":"The following is the Codex agent history added since your last approval assessment. log"}]
        p = self.write_rows("only.jsonl", [{"type":"response_item","payload":x} for x in payloads])
        self.assertEqual([m.text for m in iter_messages(_source(p,"Codex","jsonl"))], ["正文"])

    def test_codex_messages_and_replacement_history(self):
        p = self.write_rows("rollout.jsonl.zst", [
            {"type": "session_meta", "payload": {"id": "session-one", "source": {"subagent": {}}}},
            {"type":"session_meta","payload":{"id":"parent","source":"vscode"}},
            {"type": "response_item", "payload": {"id": "message-one", "type": "message", "role": "user", "content": [{"type": "input_text", "text": "关键词装备"}]}},
            {"type": "compacted", "payload": {"replacement_history": [{"id": "message-one", "type": "message", "role": "user", "content": [{"text": "关键词装备"}]}, {"type": "message", "role": "assistant", "content": [{"text": "补充历史"}]}]}},
        ], compressed=True)
        rows = list(iter_messages(_source(p, "Codex", "jsonl-zstd")))
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1].text, "补充历史")
        self.assertTrue(all(row.is_subagent and row.session_id=="session-one" for row in rows))

    def test_dsh_concatenated_frames_and_surface_replace(self):
        p = self.write_rows("session.v4.jsonl.zstd", [
            {"type": "session", "id": "dsh-one", "delegationDepth": 0},
            {"type": "user/message", "seq": 1, "data": {"content": [{"text": "旧内容"}]}},
        ], compressed=True)
        extra = [
            {"type": "user/message", "seq": 2, "surfaceOp": {"op": "replace", "startSeq": 1, "endSeq": 1}, "data": {"content": [{"text": "替换后的内容"}]}},
            {"type": "assistant/message", "seq": 3, "data": {"message": {"role": "assistant", "content": [{"text": "嵌套助手回答"}]}}},
            {"type": "session/title", "seq": 4, "data": {"title": "最终标题"}},
        ]
        with p.open("ab") as stream:
            stream.write(zstandard.ZstdCompressor().compress("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in extra).encode()))
        rows = list(iter_messages(_source(p, "DSH", "jsonl-zstd")))
        self.assertEqual([row.text for row in rows], ["替换后的内容", "嵌套助手回答"])
        self.assertEqual(rows[0].title, "最终标题")

    def test_sqlite_committed_wal_and_no_source_writes(self):
        p = self.root / "db.sqlite"
        con = sqlite3.connect(p)
        con.executescript("""
          PRAGMA journal_mode=WAL;
          PRAGMA wal_autocheckpoint=0;
          CREATE TABLE session(id TEXT,title TEXT,parent_id TEXT);
          CREATE TABLE message(id TEXT,session_id TEXT,time_created INTEGER,data TEXT,sequence INTEGER);
          CREATE TABLE part(id TEXT,message_id TEXT,session_id TEXT,time_created INTEGER,data TEXT,sequence INTEGER);
        """)
        con.execute("INSERT INTO session VALUES('s','SQLite标题',NULL)")
        con.execute("INSERT INTO message VALUES('m','s',1700000000000,?,1)", (json.dumps({"role": "assistant"}),))
        con.execute("INSERT INTO part VALUES('p','m','s',1700000000000,?,1)", (json.dumps({"type": "text", "text": "尚在WAL里的中文"}),))
        con.commit()
        def snapshot():
            return {item.name: (item.stat().st_mtime_ns, hashlib.sha256(item.read_bytes()).hexdigest()) for item in self.root.iterdir() if item.is_file()}
        before = snapshot()
        try:
            rows = list(iter_messages(_source(p, "ZCode", "sqlite")))
            self.assertEqual([row.text for row in rows], ["尚在WAL里的中文"])
            self.assertEqual(snapshot(), before)
        finally:
            con.close()

    def test_opencode_discovers_default_and_xdg_data_locations(self):
        default = self.root / ".local" / "share" / "opencode" / "opencode.db"
        xdg = self.root / "xdg"
        custom = xdg / "opencode" / "opencode.db"
        for path in (default, custom):
            path.parent.mkdir(parents=True)
            path.touch()
        for setting, expected in (("", default), ("relative", default), (str(xdg), custom)):
            with self.subTest(setting=setting), patch.dict(os.environ, {"XDG_DATA_HOME": setting}):
                self.assertEqual(_discover_opencode(self.root), [_source(expected, "OpenCode", "sqlite")])

    def test_opencode_sequence_visible_text_and_read_only_wal(self):
        path = self.root / "opencode.db"
        con = sqlite3.connect(path)
        try:
            con.executescript("""
                PRAGMA journal_mode=WAL;
                PRAGMA wal_autocheckpoint=0;
                CREATE TABLE session_v2(id TEXT PRIMARY KEY, title TEXT, parent_id TEXT);
                CREATE TABLE session_message(id TEXT PRIMARY KEY, session_id TEXT, type TEXT,
                                             seq INTEGER, time_created INTEGER, data TEXT);
                INSERT INTO session_v2 VALUES('s', '实际会话标题', 'parent');
                INSERT INTO session_v2 VALUES('untitled', NULL, NULL);
            """)
            before = _source(path, "OpenCode", "sqlite")
            stamp = 1700000000000
            entries = [
                ("reply", "s", "assistant", 2, stamp, {"content": [
                    {"type": "text", "text": "中文回复一"},
                    {"type": "tool", "text": "工具输出"},
                    {"type": "reasoning", "text": "隐藏推理"},
                    {"type": "text", "text": "中文回复二"},
                ]}),
                ("prompt", "s", "user", 1, stamp + 1000, {"text": "中文提问", "files": ["附件"]}),
                ("system", "s", "system", 0, stamp, {"text": "系统消息"}),
                ("tool-only", "s", "assistant", 3, stamp, {"content": [{"type": "tool"}]}),
                ("other", "untitled", "user", 1, stamp, {"text": "新会话"}),
            ]
            con.executemany("INSERT INTO session_message VALUES(?,?,?,?,?,?)", [
                (*entry[:-1], json.dumps(entry[-1], ensure_ascii=False)) for entry in entries
            ])
            con.commit()
            source = _source(path, "OpenCode", "sqlite")
            self.assertGreater(source.size, before.size)
            self.assertEqual(source.size, path.stat().st_size + path.with_name("opencode.db-wal").stat().st_size)

            def snapshot():
                return {
                    item.name: (item.stat().st_mtime_ns, hashlib.sha256(item.read_bytes()).hexdigest())
                    for item in self.root.iterdir() if item.is_file()
                }

            original = snapshot()
            rows = list(iter_messages(source))
            self.assertEqual(snapshot(), original)
            self.assertEqual([(row.role, row.text) for row in rows], [
                ("user", "中文提问"), ("assistant", "中文回复一\n中文回复二"), ("user", "新会话"),
            ])
            self.assertEqual([row.session_id for row in rows], ["s", "s", "untitled"])
            self.assertEqual([row.title for row in rows], ["实际会话标题", "实际会话标题", "OpenCode 会话"])
            self.assertEqual([row.is_subagent for row in rows], [True, True, False])
            self.assertGreater(rows[0].timestamp, rows[1].timestamp)
            self.assertIn("message reply", rows[1].locator)
        finally:
            con.close()

    def test_live_partial_last_row_is_ignored(self):
        p = self.write_rows("live.jsonl", [{"type": "message", "role": "user", "sessionId": "s", "content": "完整消息"}])
        with p.open("ab") as stream:
            stream.write(b'{"type":')
        rows = list(iter_messages(_source(p, "WorkBuddy", "jsonl")))
        self.assertEqual(len(rows), 1)

    def test_zcode_session_without_title_uses_default_name(self):
        path = self.root / "zcode.db"
        con = sqlite3.connect(path)
        try:
            con.executescript("""
              CREATE TABLE session(id TEXT,title TEXT,parent_id TEXT);
              CREATE TABLE message(id TEXT,session_id TEXT,time_created INTEGER,data TEXT,sequence INTEGER);
              CREATE TABLE part(id TEXT,message_id TEXT,session_id TEXT,time_created INTEGER,data TEXT,sequence INTEGER);
              INSERT INTO session VALUES('s',NULL,NULL);
              INSERT INTO message VALUES('m','s',1700000000000,'{"role":"user"}',1);
              INSERT INTO part VALUES('p','m','s',1700000000000,'{"type":"text","text":"无标题会话正文"}',1);
            """)
            con.commit()
        finally:
            con.close()
        rows = list(iter_messages(_source(path, "ZCode", "sqlite")))
        self.assertEqual([(row.title, row.text) for row in rows], [("ZCode 会话", "无标题会话正文")])


if __name__ == "__main__":
    unittest.main()
