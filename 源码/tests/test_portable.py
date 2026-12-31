import json, os, tempfile, unittest, time, threading
from pathlib import Path
from unittest.mock import patch
from app import Application
import sources, storage


class Portable(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)
        env=patch.dict(os.environ, USERPROFILE=str(self.root), CODEX_HOME=str(self.root/'codex'), DSH_HOME=str(self.root/'dsh'), XDG_DATA_HOME=str(self.root/'xdg'))
        env.start()
        self.addCleanup(env.stop)
        self.data=self.root/'app'/'搜索数据'
        self.app=Application(self.data)
        self.idx=self.app.index
        self.folder=self.root/'手动来源'
        self.folder.mkdir()
        self.file=self.folder/'a.jsonl'
        self.write('晨间露营')
        self.paths={'WorkBuddy':str(self.folder)}
        self.idx.paths=self.paths

    def write(self,text):
        self.file.write_text(json.dumps(dict(type='message',sessionId='camp',role='user',content=text))+'\n','utf8')

    def rebuild(self):
        return self.idx.rebuild(tools={'WorkBuddy'})

    def wait(self):
        for _ in range(250):
            if not self.app.indexing:
                return
            time.sleep(.02)
        self.fail('index timeout')

    def test_paths_settings_resume(self):
        scan=self.app.scan_sources(dict(paths=self.paths))
        self.assertEqual(scan['candidates'],[dict(tool='WorkBuddy',files=1)])
        self.app.save_sources(dict(tools=['WorkBuddy'],paths=self.paths,scan_id=scan['scan_id']))
        self.wait()
        other=Application(self.data)
        self.assertEqual(other.index.paths,self.paths)
        self.assertEqual(self.rebuild()['skipped'],1)
        self.assertEqual(other.index.search('晨间露营')['total'],1)

    def test_refuse_remote_and_root(self):
        for value in [r'\\server\share','relative',str(self.root.anchor),str(self.root.anchor)+'here\\..']:
            with self.assertRaises(ValueError): sources.validate_paths({'DSH':value})
        with self.assertRaises(ValueError): sources.validate_paths({'Unknown':'test'})

    def test_missing_disabled_and_truncated(self):
        self.rebuild()
        self.file.unlink()
        self.rebuild()
        self.folder.rmdir()
        self.assertTrue(self.rebuild()['warnings'])
        self.idx.rebuild(tools=set())
        with self.assertRaises(RuntimeError): self.idx.clear_disabled('WorkBuddy')
        self.folder.mkdir()
        self.file.write_text('{"type":','utf8')
        self.assertTrue(self.rebuild()['errors'])
        self.assertEqual(self.idx.search('晨间露营')['total'],1)
        self.write('重新找回露营计划')
        self.assertEqual(self.rebuild()['changed'],1)
        self.assertEqual(self.idx.search('找回露营')['total'],1)
        self.assertEqual(self.idx.clear_disabled('WorkBuddy'),1)
        self.assertTrue(self.file.exists())

    def test_reclaim_keep_history(self):
        self.rebuild()
        d=self.data/'快照'
        d.mkdir()
        history=d/'unique.sqlite'
        history.write_bytes(b'unique')
        with self.idx._connect() as c:
            c.execute('create table scratch(x)')
            c.execute('insert into scratch values(zeroblob(6500000))')
            c.execute('drop table scratch')
        counts=storage.report(self.idx)
        self.assertEqual(counts['history'],6)
        self.assertGreater(counts['free'],5000000)
        with patch('storage.shutil.disk_usage') as use:
            use.return_value.free=0
            with self.assertRaises(RuntimeError):storage.compact(self.idx)
        before=storage.occupied(self.idx.db_path)
        released=storage.compact(self.idx,True)
        self.assertGreater(released,5000000)
        self.assertEqual(released,before-storage.occupied(self.idx.db_path))
        self.assertEqual(self.idx.search('晨间露营')['total'],1)
        self.assertEqual(history.read_bytes(),b'unique')

    def test_auto_only_on_success(self):
        self.app.selected_tools=['WorkBuddy']
        self.app.auto_clean=True
        with patch('storage.compact') as clean:
            self.app.start_index()
            self.wait()
            clean.assert_called_once()
            clean.reset_mock()
            self.file.write_text('invalid\n','utf8')
            self.app.start_index()
            self.wait()
            clean.assert_not_called()
            self.assertEqual(self.idx.search('晨间露营')['total'],1)

    def test_broken_settings(self):
        self.rebuild()
        self.app.settings_path.write_text('{"tools":','utf8')
        other=Application(self.data)
        self.assertFalse(other.start_index())
        self.assertTrue(other.settings_warning)
        self.assertEqual(other.index.search('晨间露营')['total'],1)

    def test_busy(self):
        with self.idx._rebuild_lock:
            with self.assertRaises(RuntimeError):storage.compact(self.idx)

    def test_invalid_scan(self):
        scan=self.app.scan_sources()
        with self.assertRaises(ValueError):
            self.app.save_sources(dict(scan_id=scan['scan_id'],tools=['WorkBuddy'],paths={}))
        self.assertFalse(self.app.settings_path.exists())

    def test_dsh_replace_shrinks_index_when_file_is_stable(self):
        folder=self.root/'dsh'/'sessions'/'proj'; folder.mkdir(parents=True)
        record=folder/'session-1.jsonl'
        def write(rows):
            record.write_text("".join(json.dumps(r,ensure_ascii=False)+"\n" for r in rows),'utf8')
        write([{"type":"session","id":"d1","delegationDepth":0},
               {"type":"user/message","seq":1,"data":{"content":[{"text":"第一条旧消息 alpha"}]}},
               {"type":"user/message","seq":2,"data":{"content":[{"text":"第二条旧消息 beta"}]}}])
        self.idx.paths={'DSH':str(self.root/'dsh'/'sessions')}
        self.assertEqual(self.idx.rebuild(tools={'DSH'})["errors"],[])
        self.assertEqual((self.idx.search("alpha")["total"],self.idx.search("beta")["total"]),(1,1))
        with record.open("a",encoding="utf8") as stream:
            stream.write(json.dumps({"type":"user/message","seq":3,
                "surfaceOp":{"op":"replace","startSeq":1,"endSeq":2},
                "data":{"content":[{"text":"合并后的新消息 gamma"}]}},ensure_ascii=False)+"\n")
        result=self.idx.rebuild(tools={'DSH'})
        self.assertEqual(result["errors"],[])
        self.assertEqual(result["warnings"],[])
        self.assertEqual(self.idx.search("alpha")["total"],0)
        self.assertEqual(self.idx.search("beta")["total"],0)
        self.assertEqual(self.idx.search("gamma")["total"],1)

    def test_gemini_rewind_shrinks_index_when_file_is_stable(self):
        folder=self.root/'gemini'/'proj'/'chats'; folder.mkdir(parents=True)
        record=folder/'session-1.jsonl'
        rows=[{"sessionId":"g1"},
              {"type":"user","id":"m1","content":"旧问题 alpha","timestamp":1700000000000},
              {"type":"gemini","id":"m2","content":"旧回答 beta","timestamp":1700000001000},
              {"type":"user","id":"m3","content":"旧追问 gamma","timestamp":1700000002000}]
        record.write_text("".join(json.dumps(r,ensure_ascii=False)+"\n" for r in rows),'utf8')
        self.idx.paths={'Gemini CLI':str(self.root/'gemini')}
        self.assertEqual(self.idx.rebuild(tools={'Gemini CLI'})["errors"],[])
        self.assertEqual(self.idx.search("gamma")["total"],1)
        with record.open("a",encoding="utf8") as stream:
            stream.write(json.dumps({"$rewindTo":"m2"})+"\n")
        result=self.idx.rebuild(tools={'Gemini CLI'})
        self.assertEqual(result["errors"],[])
        self.assertEqual(result["warnings"],[])
        self.assertEqual(self.idx.search("alpha")["total"],1)
        self.assertEqual(self.idx.search("beta")["total"],0)
        self.assertEqual(self.idx.search("gamma")["total"],0)

    def test_codex_repeated_history_is_stored_once(self):
        folder=self.root/'codex'/'sessions'; folder.mkdir(parents=True)
        record=folder/'rollout-2026-12-01T10-00-00-aaaa.jsonl'
        history=[{"id":f"m{i}","type":"message","role":"user","content":[{"type":"text","text":"继续执行"}]} for i in range(4)]
        rows=[{"type":"session_meta","payload":{"id":"thread-a"}},
              {"type":"compacted","payload":{"replacement_history":history}},
              {"type":"response_item","timestamp":"2026-12-01T10:00:00.000Z",
               "payload":{"id":"m9","type":"message","role":"assistant","content":[{"type":"text","text":"新的回复 delta"}]}}]
        record.write_text("".join(json.dumps(r,ensure_ascii=False)+"\n" for r in rows),'utf8')
        self.idx.paths={'Codex':str(self.root/'codex'/'sessions')}
        result=self.idx.rebuild(tools={'Codex'})
        self.assertEqual(result["errors"],[])
        self.assertEqual(self.idx.stats()["messages"],2)
        self.assertEqual(self.idx.get_session("Codex","thread-a")["message_total"],2)
        self.assertEqual(self.idx.search("继续执行")["results"][0]["hit_count"],1)
