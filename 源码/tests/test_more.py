import tempfile,os,json,threading,unittest
from pathlib import Path
from unittest.mock import patch
import app,sources
from playwright.sync_api import sync_playwright,expect

class More(unittest.TestCase):
 def setUp(self):
  d=tempfile.TemporaryDirectory(dir='.')
  self.addCleanup(d.cleanup)
  self.r=Path(d.name).resolve()
  p=patch.dict(os.environ,USERPROFILE=str(self.r),CLAUDE_CONFIG_DIR=str(self.r/'.claude'),DSH_HOME=str(self.r/'dsh'),CODEX_HOME=str(self.r/'codex'),XDG_DATA_HOME=str(self.r/'xdg'))
  self.original=os.environ["USERPROFILE"]
  p.start()
  self.addCleanup(p.stop)
  self.a=app.Application(self.r/'data')
  def write(f,*rows):
   p=self.r/f
   p.parent.mkdir(parents=True,exist_ok=True)
   p.write_text('\n'.join(map(json.dumps,rows))+'\n','utf8')
  write('.claude/projects/demo/t.jsonl',dict(sessionId='test',type='user',message=dict(role='user',content='alpha')),dict(type='assistant',sessionId='test',message=dict(role='assistant',content=[dict(type='text',text='reply'),dict(type='tool_result',content='secret')])))
  write('.cursor/projects/demo/agent-transcripts/test/test.jsonl',dict(role='user',message=dict(content=[dict(type='text',text='<user_query>alpha</user_query>')])))
  write('.gemini/tmp/demo/chats/session-a.json',dict(sessionId='old',messages=[dict(type='user',content='alpha')]))
  write('.gemini/tmp/demo/chats/session-b.jsonl',dict(sessionId='new'),dict(type='user',id='1',content='old'),dict(type='gemini',id='2',content='secret'),{'$rewindTo':'2'},{'$patch':dict(updates=[dict(id='1',content=[dict(text='alpha')])])})
 def test_more(self):
  self.assertEqual(len(sources.SUPPORTED_TOOLS),10)
  tools={'Cursor','Claude Code','Gemini CLI'}
  result=self.a.index.rebuild(tools=tools)
  self.assertFalse(result['errors'])
  self.assertEqual(self.a.index.search('alpha')['total'],4)
  self.assertEqual(self.a.index.search('secret')['total'],0)
  self.assertEqual(self.a.index.rebuild(tools=tools)['skipped'],4)
 def test_auto_default(self):
  a=self.a
  self.assertTrue(a.auto_clean)
  a.settings_path.write_text(json.dumps(dict(tools=['Cursor'])),'utf8')
  self.assertTrue(app.Application(a.data_dir).auto_clean)
  a.save_settings(['Cursor'],{},False)
  self.assertFalse(app.Application(a.data_dir).auto_clean)
 def test_modal(self):
  a=self.a
  from test_qwenwork import fixture
  db, con = fixture(self.r)
  self.addCleanup(con.close)
  a.selected_tools=['Cursor','Claude Code','Gemini CLI','千问办公']
  a.index.rebuild(tools=set(a.selected_tools))
  a.indexing=True
  server=app.ThreadingHTTPServer(('127.0.0.1',0),app.Handler)
  server.app=a
  t=threading.Thread(target=server.serve_forever,daemon=True)
  t.start()
  try:
   with sync_playwright() as pw:
    b=pw.chromium.launch(env=dict(os.environ,USERPROFILE=self.original),channel='chrome',headless=True,args=['--disable-background-networking','--disable-gpu','--mute-audio'])
    p=b.new_page()
    errors=[]
    p.on('pageerror',lambda e:errors.append(str(e)))
    p.goto('http://127.0.0.1:'+str(server.server_port)+'/?token='+a.token)
    expect(p.locator('#indexPill')).to_have_text('正在更新索引')
    p.click('#storageButton')
    expect(p.locator('#clean')).to_be_disabled()
    expect(p.locator('#autoClean')).to_be_checked()
    p.uncheck('#autoClean')
    expect(p.locator('#cleanNote')).to_have_text('设置已保存')
    self.assertFalse(app.Application(a.data_dir).auto_clean)
    p.check('#autoClean')
    expect(p.locator('#cleanNote')).to_have_text('设置已保存')
    self.assertTrue(a.auto_clean)
    self.assertTrue(app.Application(a.data_dir).auto_clean)
    a.indexing=False
    expect(p.locator('#clean')).to_be_enabled(timeout=8000)
    expect(p.locator('#autoClean')).to_be_checked()
    p.click('#storeClose')
    p.click('#sourceButton')
    expect(p.locator('.location')).to_have_count(10)
    expect(p.locator('.source-candidate input:enabled')).to_have_count(4)
    p.click('#cancelSources')
    p.evaluate("Object.defineProperty(navigator,'clipboard',{value:{writeText:async t=>{window.copied=t;document.body.dataset.done='yes'}}})")
    p.fill('#query','alpha')
    p.press('#query','Enter')
    expect(p.locator('button.result')).to_have_count(6)
    paths=set()
    for row in p.locator('button.result').all():
     row.click()
     expect(p.locator('#copyAi')).to_be_enabled()
     p.evaluate('window.copied=null;delete document.body.dataset.done')
     p.click('#copyAi')
     expect(p.locator("body")).to_have_attribute("data-done","yes")
     clip=p.evaluate('window.copied')
     self.assertIn(row.get_attribute('data-agent'),clip)
     self.assertIn('读取说明',clip)
     path=Path(clip.split('记录路径：')[1].splitlines()[0])
     self.assertTrue(path.is_file() and self.r in path.parents)
     if path==db:
      self.assertIn('WAL',clip)
      self.assertIn('qdb',clip)
     if path.name=='old.jsonl':
      self.assertIn('JSONL',clip)
      self.assertIn('qold',clip)
     paths.add(path)
    self.assertIn(db,paths)
    self.assertEqual(len(paths),6)
    self.assertFalse(errors,errors)
    b.close()
  finally:
   server.shutdown()
   server.server_close()
