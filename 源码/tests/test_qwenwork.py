import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import app
import sources

TOOL = "千问办公"


def fixture(home, v2=False):
    root = home / ".qwenworkcn"
    db = root / ".harness/flash-cli/qwenwork/qwenwork.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA wal_autocheckpoint=0")
    s, m, p = ("session_v2","session_message","session_part") if v2 else ("session","message","part")
    con.executescript(f"""
        CREATE TABLE {s}(id TEXT PRIMARY KEY, title TEXT, parent_id TEXT);
        CREATE TABLE {m}(id TEXT PRIMARY KEY, session_id TEXT, data TEXT, time_created INTEGER{', seq INTEGER, type TEXT' if v2 else ''});
        CREATE TABLE {p}(id TEXT PRIMARY KEY, message_id TEXT, data TEXT{', ordinal INTEGER' if v2 else ''});
        INSERT INTO {s} VALUES('qdb','交接演示',NULL);
    """)
    for i, role in enumerate(("user", "assistant")):
        values = [str(i), "qdb", json.dumps({} if v2 else {"role":role}), 1700000000000+i]
        if v2:
            values += [i, role]
        con.execute(f"INSERT INTO {m} VALUES("+",".join("?"*len(values))+")", values)
        for j, part in enumerate([dict(type="text",text="alpha 请求" if not i else "alpha 回复"),
                 dict(type="reasoning",text="secret"),dict(type="tool",text="secret"),
                 dict(type="text",text="secret",synthetic=True),dict(type="text",text="secret",ignored=True)]):
            values = [f"{i}-{j}", str(i), json.dumps(part)] + ([j] if v2 else [])
            con.execute(f"INSERT INTO {p} VALUES("+",".join("?"*len(values))+")",values)
    con.commit()
    for profile in (".qwenworkcn", ".qoderworkcn"):
        f = home/profile/"projects/demo/old.jsonl"
        f.parent.mkdir(parents=True,exist_ok=True)
        f.write_text(json.dumps(dict(sessionId="qold",type="user",message=dict(content=[
            dict(type="text",text="<workspace_context>secret</workspace_context><system-reminder>secret</system-reminder><user_query>alpha 旧版</user_query>"),
            dict(type="tool_result",content="secret")])) )+"\n","utf8")
    return db, con


class QwenWork(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=".")
        self.addCleanup(temp.cleanup)
        self.home=Path(temp.name).resolve()
        env=patch.dict(os.environ, USERPROFILE=str(self.home))
        env.start()
        self.addCleanup(env.stop)
        self.index=app.Application(self.home/"index").index

    def test_discovery_wal_and_recovery(self):
        self.assertFalse(sources.discover_sources({TOOL})[0])
        db, con=fixture(self.home)
        self.addCleanup(con.close)
        def hashes():
            return [hashlib.sha256(Path(str(db)+e).read_bytes()).digest() for e in ("","-wal","-shm")]
        before=hashes()
        def update():
            return self.index.rebuild(tools={TOOL})
        result=update()
        self.assertFalse(result["errors"])
        self.assertEqual(before,hashes())
        self.assertEqual(result["changed"],3)
        self.assertEqual(self.index.search("alpha")["total"],2)
        self.assertEqual(self.index.search("secret")["total"],0)
        self.assertEqual(update()["skipped"],3)
        con.execute("UPDATE part SET data=? WHERE id='1-0'",(json.dumps(dict(type="text",text="walonly")),))
        con.commit()
        self.assertEqual(update()["changed"],1)
        self.assertEqual(self.index.search("walonly")["total"],1)
        con.execute("ALTER TABLE part RENAME TO unknown_parts")
        con.commit()
        self.assertTrue(update()["errors"])
        self.assertEqual(self.index.search("walonly")["total"],1)
        con.execute("ALTER TABLE unknown_parts RENAME TO part")
        con.commit()
        self.assertFalse(update()["errors"])

    def test_manual_and_v2(self):
        db, con=fixture(self.home,True)
        self.addCleanup(con.close)
        for path in (db,db.parent,self.home/".qwenworkcn/projects"):
            files, warnings=sources.discover_sources({TOOL},{TOOL:str(path)})
            self.assertFalse(warnings)
            self.assertEqual(len(files),1)
            messages=list(sources.iter_messages(files[0]))
            self.assertEqual([m.text for m in messages],["alpha 旧版"] if path.name=="projects" else ["alpha 请求","alpha 回复"])
