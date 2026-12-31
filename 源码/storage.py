"""Space accounting and maintenance confined to the active search database."""
from pathlib import Path
import shutil
import sqlite3


def size(path):
    try:
        return path.stat().st_size if path.is_file() and not path.is_symlink() else 0
    except OSError:
        return 0


def occupied(db):
    return sum(size(Path(str(db)+ext)) for ext in ("","-wal","-shm","-journal"))


def report(index):
    db = index.db_path
    with index._connect(True) as c:
        free = c.execute("PRAGMA freelist_count").fetchone()[0]*c.execute("PRAGMA page_size").fetchone()[0]
        bodies = dict(c.execute("""SELECT s.tool,sum(length(cast(m.text as blob)))
            FROM sources s JOIN messages m ON s.id=m.source_id GROUP BY s.tool"""))
        fts = sum(c.execute("SELECT coalesce(sum(length(block)),0) FROM message_fts_data").fetchone()) if index.fts_available else 0
    history = 0
    for folder in (db.parent/"历史缓存", db.parent/"快照", db.parent.parent/"_构建",db.parent.parent/"历史缓存"):
        if folder.is_dir() and not folder.is_symlink() and not folder.is_junction():
            history += sum(size(p) for p in folder.rglob("*") if p.name.endswith((".sqlite",".db",".sqlite-wal",".db-wal",".sqlite-shm",".db-shm",".bak",".jsonl",".zip")))
    return dict(database=size(db),temporary=occupied(db)-size(db),history=history,
                free=free,bodies=bodies,fts=fts)


def compact(index, auto=False):
    if not index._rebuild_lock.acquire(blocking=False):
        raise RuntimeError("正在更新，请稍后重试")
    try:
        db = index.db_path
        before = occupied(db)
        with index._connect() as c:
            free = c.execute("PRAGMA freelist_count").fetchone()[0]*c.execute("PRAGMA page_size").fetchone()[0]
            if auto and free < max(size(db)//8, 4*1024**2):
                return 0
            c.execute("PRAGMA busy_timeout=1500")
            if c.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
                raise RuntimeError("索引正在使用，稍后重试")
            if free:
                if shutil.disk_usage(db.parent).free < 3*size(db)+16*1024**2:
                    raise RuntimeError("磁盘余量不足，已跳过压缩")
                if c.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    raise RuntimeError("完整性检查失败，已跳过压缩")
                c.execute("VACUUM")
                c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return max(0,before-occupied(db))
    finally:
        index._rebuild_lock.release()
