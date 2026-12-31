import tempfile,json,io,time,unittest
from pathlib import Path
from unittest.mock import patch
import app, storage, sources


class Release(unittest.TestCase):
    def test_io_error_report(self):
        self.check_partial(OSError("low space"))

    def test_partial_success_report(self):
        self.check_partial(RuntimeError("low space"))

    def check_partial(self, error):
        with tempfile.TemporaryDirectory(dir='.') as t:
            root=Path(t).resolve()
            a=app.Application(root/'cache')
            work=root/'virtual'
            work.mkdir()
            record=work/'camp.jsonl'
            record.write_text(json.dumps(dict(type='message',sessionId='virtual',role='user',content='camping'))+'\n')
            a.index.paths={'WorkBuddy':str(work)}
            a.index.rebuild(tools={'WorkBuddy'})
            self.assertEqual(a.index.search('camping')['total'],1)
            a.selected_tools=[]
            body=b'{"tool":"WorkBuddy"}'
            h=object.__new__(app.Handler)
            h.server=type("Local",(),{"app":a})()
            h.authenticate=lambda:True
            h.path='/api/clear-disabled'
            h.headers={'Content-Length':len(body)}
            h.rfile=io.BytesIO(body)
            responses=[]
            h.send_payload=lambda code,data:responses.append((code,data))
            with patch.object(storage,'compact',side_effect=error):
                h.do_POST()
                self.assertEqual(responses[0][0],202)
                self.assertTrue(responses[0][1]['started'])
                for _ in range(300):
                    if not a.indexing:
                        break
                    time.sleep(.01)
            self.assertFalse(a.indexing)
            self.assertEqual(a.index.search('camping')['total'],0)
            self.assertTrue(record.exists())
            self.assertEqual((a.clear_state['tool'],a.clear_state['state'],a.clear_state['removed']),('WorkBuddy','done',1))
            self.assertIn('low space',a.clear_state['warning'])

    def test_automatic_no_cleanup_with_failed_scan(self):
        with tempfile.TemporaryDirectory(dir='.') as t:
            a=app.Application(Path(t).resolve()/'cache')
            a.selected_tools=['WorkBuddy']
            a.auto_clean=True
            with patch.object(a.index,'rebuild',return_value={'status':'completed','warnings':['WorkBuddy：无法读取目录']}),patch.object(storage,'compact') as compact:
                import time
                a.start_index()
                for _ in range(100):
                    if not a.indexing:break
                    time.sleep(.01)
                self.assertFalse(a.indexing)
                compact.assert_not_called()
