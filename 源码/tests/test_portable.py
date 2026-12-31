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
