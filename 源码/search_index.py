"""Local, incremental conversation search. Only the cache directory is writable.

Source readers live in sources.py. An update is committed one source at a time;
an unreadable/partially-written source leaves its previous searchable copy intact.
A source that parses cleanly and is unchanged while it is read replaces the old
copy even when it is shorter (DSH surface replace, Gemini rewind, edited files).
A file that changes during the read is kept as the previous copy and retried.
"""
from __future__ import annotations

import hashlib
from contextlib import contextmanager
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
from datetime import datetime, timezone
from typing import Any

import sources


SCHEMA_VERSION = "1"


class SourceBusy(RuntimeError):
    """The source file changed while it was read. Keep the previous copy and retry later."""


def _source_stamp(source, path) -> tuple[int, int] | None:
    """Signature (size, mtime_ns) of the source file as it is on disk right now."""
    try:
        current = sources._source(Path(path), source.tool, source.format)
    except OSError:
        return None
    return current.size, current.mtime_ns


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _terms(query: str) -> list[str]:
    query = str(query or "").strip()
    if len(query) > 512:
        raise ValueError("搜索内容最多 512 个字符。")
    # Quotes group a phrase; backslashes are literal Windows path characters.
    tokens = [m.group(1) if m.group(1) is not None else m.group(2)
              for m in re.finditer(r'"([^"]*)"|(\S+)', query)]
    tokens = list(dict.fromkeys(t.lower() for t in tokens if t))
    if len(tokens) > 16:
        raise ValueError("一次最多搜索 16 个关键词。")
    return tokens


def _preview(text: str, terms: list[str], width: int = 360) -> str:
    # List snippets have limited lines: keep the match close to the beginning.
    # This is presentation-only; stored messages and session previews stay intact.
    text = re.sub(r"\s+", " ", text).strip()
    low = text.lower()
    starts = [low.find(t) for t in terms if t in low]
    start = max(0, min(starts) - 36) if starts else 0
    end = min(len(text), start + width)
    return ("…" if start else "") + text[start:end] + ("…" if end < len(text) else "")


def _compressed(path: str, fmt: str = "") -> bool:
    return path.lower().endswith((".zst", ".zstd", ".gz")) or "zstd" in fmt.lower()


class SearchIndex:
    def __init__(self, data_dir: Path, *, retain_missing: bool = False):
        """retain_missing=True keeps indexed rows for sources that are missing from
        disk, were disabled or failed to read. The desktop app always enables it and
        only removes a disabled source's rows through clear_disabled(), after the
        source files were verified to rebuild them. Without it, rebuild() deletes
        rows whose file no longer exists in a complete scan."""
        self.data_dir = Path(data_dir).resolve()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / "conversations.sqlite"
        self._rebuild_lock = threading.Lock()
        self.fts_available = False
        self.retain_missing = bool(retain_missing)
        self._init_schema()

    @contextmanager
    def _connect(self, readonly: bool = False):
        conn = sqlite3.connect(self.db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.execute("PRAGMA cache_size=-32768")
        conn.execute("PRAGMA foreign_keys=ON")
        if readonly:
            conn.execute("PRAGMA query_only=ON")
        try:
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS sources (
                    id INTEGER PRIMARY KEY,
                    path TEXT NOT NULL UNIQUE,
                    tool TEXT NOT NULL,
                    format TEXT NOT NULL,
                    size INTEGER NOT NULL,
                    mtime_ns INTEGER NOT NULL,
                    compressed INTEGER NOT NULL DEFAULT 0,
                    indexed_at TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'ok',
                    error TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS source_sessions (
                    source_id INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
                    session_id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    is_subagent INTEGER NOT NULL,
                    message_count INTEGER NOT NULL,
                    PRIMARY KEY(source_id,session_id)
                );
                CREATE INDEX IF NOT EXISTS ss_session ON source_sessions(session_id,source_id);
                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY,
                    source_id INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
                    session_id TEXT NOT NULL,
                    role TEXT NOT NULL CHECK(role IN ('user','assistant')),
                    text TEXT NOT NULL,
                    timestamp TEXT NOT NULL,
                    is_subagent INTEGER NOT NULL,
                    locator TEXT NOT NULL,
                    fingerprint TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS messages_source ON messages(source_id);
                CREATE INDEX IF NOT EXISTS messages_session ON messages(session_id,source_id,id);
            """)
            version = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
            if version and version[0] != SCHEMA_VERSION:
                raise RuntimeError("搜索索引版本不兼容，请使用与索引相同版本的工具。")
            try:
                conn.execute("""CREATE VIRTUAL TABLE IF NOT EXISTS message_fts USING fts5(
                    text, content='messages', content_rowid='id', tokenize='trigram'
                )""")
                self.fts_available = True
            except sqlite3.OperationalError:
                self.fts_available = False
            conn.execute("INSERT OR REPLACE INTO meta VALUES('schema_version',?)", (SCHEMA_VERSION,))

    def _remove_messages(self, conn: sqlite3.Connection, source_id: int) -> None:
        if self.fts_available:
            conn.execute("""INSERT INTO message_fts(message_fts,rowid,text)
                SELECT 'delete',id,text FROM messages WHERE source_id=?""", (source_id,))
        conn.execute("DELETE FROM messages WHERE source_id=?", (source_id,))
        conn.execute("DELETE FROM source_sessions WHERE source_id=?", (source_id,))

    def _index_source(self, source, path, old, cancel_event):
        # Text sources are stamped before and after the read. A shorter snapshot
        # is only accepted when the file stayed exactly the same during the read;
        # otherwise a file being rewritten could look like a shorter conversation.
        # SQLite snapshots are already consistent (validated committed WAL pages).
        before = _source_stamp(source, path) if source.format != "sqlite" else None
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if old:
                source_id = old["id"]
                previous_counts = conn.execute("SELECT session_id,message_count FROM source_sessions WHERE source_id=?", (source_id,)).fetchall() if self.retain_missing else []
                self._remove_messages(conn, source_id)
                conn.execute("UPDATE sources SET tool=?,format=?,status='ok',error='' WHERE id=?",
                    (source.tool, source.format, source_id))
            else:
                previous_counts = []
                cursor = conn.execute("""INSERT INTO sources(path,tool,format,size,mtime_ns,
                    compressed,indexed_at) VALUES(?,?,?,?,?,?,?)""",
                    (path, source.tool, source.format, source.size, source.mtime_ns,
                     int(_compressed(path, source.format)), _now()))
                source_id = cursor.lastrowid
            session_meta: dict[str, dict[str, Any]] = {}
            seen: set[str] = set()
            batch = []
            if source.format != "sqlite":
                sources.reset_read_flags()
            for message in sources.iter_messages(source):
                if cancel_event is not None and cancel_event.is_set():
                    raise InterruptedError("已停止更新")
                text = str(message.text or "")
                sid = str(message.session_id or "")
                if not text.strip() or not sid:
                    continue
                role = str(message.role or "").lower()
                if role not in ("user", "assistant"):
                    continue
                stamp = str(message.timestamp or "")
                fingerprint = hashlib.sha256((sid + "\0" + role + "\0" + stamp + "\0" + text).encode("utf-8", "replace")).hexdigest()
                if fingerprint in seen:
                    continue  # Exact repeat within this file: same session, role, time and text.
                seen.add(fingerprint)
                title = str(message.title or "").strip()[:160]
                meta = session_meta.setdefault(sid, {"title": title, "is_subagent": False, "count": 0})
                if title and title != sid:
                    meta["title"] = title
                meta["is_subagent"] |= bool(message.is_subagent)
                meta["count"] += 1
                batch.append((source_id, sid, role, text, stamp, int(bool(message.is_subagent)), str(message.locator or ""), fingerprint))
                if len(batch) >= 500:
                    conn.executemany("""INSERT INTO messages(source_id,session_id,role,text,
                        timestamp,is_subagent,locator,fingerprint) VALUES(?,?,?,?,?,?,?,?)""", batch)
                    batch.clear()
            if batch:
                conn.executemany("""INSERT INTO messages(source_id,session_id,role,text,
                    timestamp,is_subagent,locator,fingerprint) VALUES(?,?,?,?,?,?,?,?)""", batch)
            after = _source_stamp(source, path) if source.format != "sqlite" else None
            stable = before is not None and before == after
            partial = source.format != "sqlite" and sources.incomplete_read()
            if old and self.retain_missing:
                shorter = any(sid not in session_meta or session_meta[sid]["count"] < count for sid,count in previous_counts)
                if shorter and not stable:
                    raise SourceBusy("文件在读取期间发生变化，已保留上次索引，稍后重试")
                if shorter and partial:
                    raise ValueError("文件末尾不完整，保留上次索引，请检查来源")
            size, mtime_ns = before if stable else (source.size, source.mtime_ns)
            conn.execute("""UPDATE sources SET size=?,mtime_ns=?,compressed=?,indexed_at=?,status='ok',error='' WHERE id=?""",
                (size, mtime_ns, int(_compressed(path, source.format)), _now(), source_id))
            conn.executemany("""INSERT INTO source_sessions(source_id,session_id,title,
                is_subagent,message_count) VALUES(?,?,?,?,?)""",
                [(source_id, sid, meta["title"] or sid, int(meta["is_subagent"]), meta["count"])
                 for sid, meta in session_meta.items()])
            if self.fts_available:
                conn.execute("INSERT INTO message_fts(rowid,text) SELECT id,text FROM messages WHERE source_id=?", (source_id,))

    def clear_disabled(self, tool, progress=None):
        if not self._rebuild_lock.acquire(blocking=False):
            raise RuntimeError("索引更新中，稍后再清除")
        try:
            with self._connect() as conn:
                conn.execute("PRAGMA secure_delete=ON")
                rows = conn.execute("SELECT * FROM sources WHERE tool=?", (tool,)).fetchall()
                ids = [row["id"] for row in rows]
                if self.retain_missing:
                    import collections
                    for number, item in enumerate(rows, 1):
                        if progress:
                            try:
                                progress(number, len(rows))
                            except Exception:
                                pass
                        try:
                            source = sources._source(Path(item["path"]),tool,item["format"])
                            if (source.size,source.mtime_ns)!=(item["size"],item["mtime_ns"]) or item["status"]!="ok":
                                raise ValueError
                            saved = collections.Counter(r[0] for r in conn.execute("SELECT fingerprint FROM messages WHERE source_id=?",(item["id"],)))
                            for msg in sources.iter_messages(source):
                                key = "\0".join((str(msg.session_id),msg.role,str(msg.timestamp or ""),msg.text))
                                saved[hashlib.sha256(key.encode("utf8","replace")).hexdigest()] -= 1
                            if any(n>0 for n in saved.values()):
                                raise ValueError
                        except Exception as exc:
                            raise RuntimeError("无法确认全部正文可从原文件重建，已保留停用索引") from exc
                for source_id in ids:
                    self._remove_messages(conn, source_id)
                conn.execute("DELETE FROM sources WHERE tool=?", (tool,))
                if ids and self.fts_available:
                    conn.execute("INSERT INTO message_fts(message_fts) VALUES('optimize')")
                return len(ids)
        finally:
            self._rebuild_lock.release()

    def rebuild(self, progress_callback=None, cancel_event=None, *, tools=None) -> dict[str, Any]:
        if not self._rebuild_lock.acquire(blocking=False):
            return {"status": "busy", "message": "正在更新索引。", "warnings": []}
        started = time.perf_counter()
        changed = skipped = removed = 0
        errors: list[dict[str, str]] = []
        warnings: list[str] = []
        cancelled = False

        def emit(phase: str, current=0, total=0, path="", tool="", message=""):
            if progress_callback:
                try:
                    progress_callback({"phase": phase, "current": current, "total": total,
                        "path": path, "tool": tool, "changed": changed, "skipped": skipped,
                        "errors": len(errors), "message": message})
                except Exception:
                    pass  # A disconnected UI must not corrupt an index update.

        try:
            emit("discovering", message="正在查找本地对话文件…")
            if getattr(self, "paths", None):
                discovered, discovery_warnings = sources.discover_sources(tools,self.paths)
            elif tools is None:
                discovered, discovery_warnings = sources.discover_sources()
            else:
                discovered, discovery_warnings = sources.discover_sources(tools)
            warnings.extend(str(w) for w in discovery_warnings)
            source_files = sorted(discovered, key=lambda s: (s.tool != "WorkBuddy", s.tool, s.path))
            current_paths = {os.path.abspath(s.path) for s in source_files}
            with self._connect() as conn:
                existing = {row["path"]: dict(row) for row in conn.execute("SELECT * FROM sources")}
            for number, source in enumerate(source_files, 1):
                if cancel_event is not None and cancel_event.is_set():
                    cancelled = True
                    break
                path = os.path.abspath(source.path)
                old = existing.get(path)
                if old and old["tool"] != source.tool:
                    errors.append({"tool":source.tool,"path":path,"error":"路径已用于其他来源，请检查配置"})
                    continue
                if old and old["status"] == "ok" and old["size"] == source.size and old["mtime_ns"] == source.mtime_ns and old["format"] == source.format:
                    skipped += 1
                    emit("indexing", number, len(source_files), path, source.tool, "文件未变化")
                    continue
                emit("indexing", number, len(source_files), path, source.tool, "正在读取对话内容…")
                try:
                    self._index_source(source, path, old, cancel_event)
                    changed += 1
                    emit("indexing", number, len(source_files), path, source.tool, "已加入搜索")
                except InterruptedError:
                    cancelled = True
                    break
                except SourceBusy as exc:
                    # The file changed while it was read. Nothing was committed:
                    # the previous copy (if any) stays searchable and the next
                    # update reads the file again.
                    warnings.append(f"{source.tool}：{exc}")
                    emit("indexing", number, len(source_files), path, source.tool, "文件正在变化，稍后重试")
                except Exception as exc:
                    error = f"{type(exc).__name__}: {exc}"
                    errors.append({"path": path, "error": error})
                    with self._connect() as conn:
                        if old:
                            conn.execute("UPDATE sources SET status='error',error=? WHERE id=?", (error, old["id"]))
                        else:
                            conn.execute("""INSERT OR IGNORE INTO sources(path,tool,format,size,mtime_ns,
                                compressed,indexed_at,status,error) VALUES(?,?,?,?,?,?,?,'error',?)""",
                                (path, source.tool, source.format, source.size, source.mtime_ns,
                                 int(_compressed(path, source.format)), _now(), error))
                    emit("indexing", number, len(source_files), path, source.tool, "读取失败，保留上次可用内容")
            failed = {str(w).partition("：")[0] for w in discovery_warnings}
            unknown = failed - sources.SUPPORTED_TOOLS
            if not cancelled and not unknown and not self.retain_missing:
                stale = [old for path, old in existing.items()
                         if path not in current_paths and old["tool"] not in failed and (tools is None or old["tool"] in tools)]
                for old in stale:
                    with self._connect() as conn:
                        self._remove_messages(conn, old["id"])
                        conn.execute("DELETE FROM sources WHERE id=?", (old["id"],))
                    removed += 1
            if discovery_warnings:
                warnings.append("扫描异常的来源保留旧索引，复制前会核对原文件。")
            with self._connect() as conn:
                conn.execute("INSERT OR REPLACE INTO meta VALUES('last_updated',?)", (_now(),))
                conn.execute("INSERT OR REPLACE INTO meta VALUES('warnings',?)", (__import__('json').dumps(warnings, ensure_ascii=False),))
            status = "cancelled" if cancelled else "completed"
            result = {"status": status, "changed": changed, "skipped": skipped,
                "removed": removed, "errors": errors, "warnings": warnings,
                "elapsed_ms": round((time.perf_counter() - started) * 1000, 1)}
            emit(status, len(source_files) if not cancelled else 0, len(source_files),
                message="已停止更新，之前完成的内容仍可搜索" if cancelled else "索引更新完成")
            return result
        finally:
            self._rebuild_lock.release()

    def stats(self, *, summary_only=False) -> dict[str, Any]:
        with self._connect(True) as conn:
            file_stats = conn.execute("SELECT count(*),coalesce(sum(size),0) FROM sources").fetchone()
            if summary_only:
                message_stats = (conn.execute("SELECT coalesce(sum(message_count),0) FROM source_sessions").fetchone()[0], 0)
            else:
                message_stats = conn.execute("SELECT count(*),sum(role IN ('user','assistant')) FROM messages").fetchone()
            session_stats = conn.execute("""SELECT count(*),sum(is_subagent) FROM (
                SELECT s.tool,ss.session_id,max(ss.is_subagent) is_subagent
                FROM source_sessions ss JOIN sources s ON s.id=ss.source_id GROUP BY s.tool,ss.session_id
            )""").fetchone()
            no_message_counts = {row["tool"]: row["no_message_files"] for row in conn.execute("""
                SELECT s.tool,count(*) no_message_files FROM sources s
                WHERE NOT EXISTS (SELECT 1 FROM source_sessions ss WHERE ss.source_id=s.id)
                GROUP BY s.tool
            """)}
            tools = []
            for row in conn.execute("SELECT tool,count(*) files,sum(size) bytes FROM sources GROUP BY tool ORDER BY tool"):
                tool = dict(row)
                tool["sessions"] = conn.execute("""SELECT count(DISTINCT ss.session_id) FROM source_sessions ss
                    JOIN sources s ON s.id=ss.source_id WHERE s.tool=?""", (tool["tool"],)).fetchone()[0]
                tool["messages"] = conn.execute("""SELECT coalesce(sum(ss.message_count),0) FROM source_sessions ss
                    JOIN sources s ON s.id=ss.source_id WHERE s.tool=?""", (tool["tool"],)).fetchone()[0]
                tool["no_message_files"] = no_message_counts.get(tool["tool"], 0)
                tools.append(tool)
            errors = [dict(r) for r in conn.execute("SELECT path,tool,error FROM sources WHERE status='error' ORDER BY path")]
            last = conn.execute("SELECT value FROM meta WHERE key='last_updated'").fetchone()
            warning_row = conn.execute("SELECT value FROM meta WHERE key='warnings'").fetchone()
        index_bytes = sum(p.stat().st_size for p in self.data_dir.glob("conversations.sqlite*") if p.is_file())
        return {"indexed_files": file_stats[0], "source_bytes": file_stats[1],
            "no_message_files": sum(no_message_counts.values()),
            "sessions": session_stats[0], "subagent_sessions": session_stats[1] or 0,
            "messages": message_stats[0], "conversation_messages": message_stats[1] or 0,
            "sources": tools, "index_bytes": index_bytes, "last_updated": last[0] if last else None,
            "fts_available": self.fts_available, "errors": errors,
            "warnings": __import__('json').loads(warning_row[0]) if warning_row else []}

    @staticmethod
    def _filter_sql(tools, include_subagents):
        clauses = ["m.role IN ('user','assistant')"]
        params = []
        if not include_subagents:
            clauses.append("m.is_subagent=0")
        if tools is not None:
            if not tools:
                clauses.append("0")
            else:
                clauses.append("s.tool IN (" + ",".join("?" for _ in tools) + ")")
                params.extend(str(t) for t in tools)
        return " AND ".join(clauses), params

    def recent_sessions(self, tools, include_subagents, limit, offset):
        started = time.perf_counter()
        conditions, params = self._filter_sql(tools, include_subagents)
        # Use indexed point lookups per session. A keyword-free browse should
        # not group into or sort the whole message corpus on each page.
        visible = f"""WITH candidates AS (
            SELECT s.id source_id,s.tool,s.path,s.format,s.mtime_ns,s.compressed,
                   ss.session_id,ss.title,ss.is_subagent,
                   (SELECT m.id FROM messages m
                    WHERE m.source_id=s.id AND m.session_id=ss.session_id AND {conditions}
                    ORDER BY m.id LIMIT 1) first_message,
                   (SELECT m.timestamp FROM messages m
                    WHERE m.source_id=s.id AND m.session_id=ss.session_id AND {conditions}
                    ORDER BY unixepoch(m.timestamp) DESC,m.id DESC LIMIT 1) last_timestamp
            FROM source_sessions ss JOIN sources s ON s.id=ss.source_id
        ), ranked AS (
            SELECT *,row_number() OVER(PARTITION BY tool,session_id ORDER BY
                coalesce(unixepoch(last_timestamp),mtime_ns/1e9) DESC,compressed,mtime_ns DESC,path) rank
            FROM candidates WHERE first_message IS NOT NULL
        ) """
        params = params * 2
        with self._connect(True) as conn:
            total = conn.execute(visible + "SELECT count(*) FROM ranked WHERE rank=1", params).fetchone()[0]
            rows = conn.execute(visible + """SELECT r.tool,r.path,r.format,r.mtime_ns,r.session_id,r.title,
                       r.is_subagent,r.last_timestamp,substr(m.text,1,500) text
                FROM ranked r JOIN messages m ON m.id=r.first_message WHERE rank=1
                ORDER BY coalesce(unixepoch(r.last_timestamp),r.mtime_ns / 1000000000.0) DESC,
                         r.tool,r.session_id LIMIT ? OFFSET ?""", params + [limit, offset]).fetchall()
            results = []
            for row in rows:
                result = dict(row)
                result["preview"] = _preview(result.pop("text"), [])
                stamp = result.pop("last_timestamp")
                fallback = datetime.fromtimestamp(result.pop("mtime_ns") / 1e9, timezone.utc).isoformat()
                result["mtime"] = stamp or fallback
                result["is_subagent"] = bool(result["is_subagent"])
                results.append(result)
        return {"results": results, "total": total, "offset": offset, "limit": limit,
                "query": "", "terms": [], "elapsed_ms": round((time.perf_counter() - started) * 1000, 1)}

    def search(self, query: str, tools: list[str] | None = None,
               include_subagents: bool = False,
               limit: int = 100, offset: int = 0) -> dict[str, Any]:
        started = time.perf_counter()
        terms = _terms(query)
        limit = max(1, min(int(limit), 300))
        offset = max(0, int(offset))
        if not terms:
            return self.recent_sessions(tools, include_subagents, limit, offset)
        filter_sql, filter_params = self._filter_sql(tools, include_subagents)
        parts, parameters = [], []
        for number, term in enumerate(terms):
            if self.fts_available and len(term) >= 3:
                match = '"' + term.replace('"', '""') + '"'
                condition = "m.id IN (SELECT rowid FROM message_fts WHERE message_fts MATCH ?) AND instr(lower(m.text),?)>0"
                term_params = [match, term]
            else:
                condition = "instr(lower(m.text),?)>0"
                term_params = [term]
            if term.isascii() is False and term.lower() == term.upper():
                condition = condition.replace("lower(m.text)", "m.text")
            parts.append(f"SELECT m.id,s.tool,m.session_id,{number} term_number FROM messages m JOIN sources s ON s.id=m.source_id WHERE {filter_sql} AND {condition}")
            parameters.extend(filter_params + term_params)
        cte = """WITH hits AS (""" + " UNION ALL ".join(parts) + """),
            matched AS (
                SELECT h.tool,h.session_id,count(DISTINCT m.fingerprint) hit_count
                FROM hits h JOIN messages m ON m.id=h.id
                GROUP BY h.tool,h.session_id
                HAVING count(DISTINCT h.term_number)=?
            ), hit_messages AS (
                SELECT h.id,h.tool,h.session_id,count(*) term_count
                FROM hits h JOIN matched x ON x.tool=h.tool AND x.session_id=h.session_id
                GROUP BY h.id,h.tool,h.session_id
            ) """
        parameters.append(len(terms))
        with self._connect(True) as conn:
            rows = conn.execute(cte + """, ranked AS (
                SELECT m.id message_id,s.tool,m.session_id,ss.title,s.path,s.format,
                    s.mtime_ns,m.is_subagent,m.role,x.hit_count,
                    row_number() OVER(PARTITION BY s.tool,m.session_id ORDER BY
                        hm.term_count DESC,s.compressed ASC,s.mtime_ns DESC,
                        CASE m.role WHEN 'user' THEN 0 WHEN 'assistant' THEN 1 ELSE 2 END,m.id ASC) rn
                FROM hit_messages hm JOIN messages m ON m.id=hm.id
                JOIN sources s ON s.id=m.source_id
                JOIN source_sessions ss ON ss.source_id=s.id AND ss.session_id=m.session_id
                JOIN matched x ON x.tool=s.tool AND x.session_id=m.session_id
            ), page AS (
                SELECT r.*,count(*) OVER() total,
                    (SELECT m.timestamp FROM messages m JOIN sources s ON s.id=m.source_id
                     WHERE m.session_id=r.session_id AND s.tool=r.tool AND """ + filter_sql + """
                     ORDER BY unixepoch(m.timestamp) DESC,m.id DESC LIMIT 1) last_timestamp
                FROM ranked r WHERE rn=1
                ORDER BY coalesce(unixepoch(last_timestamp),mtime_ns/1e9) DESC,tool,session_id LIMIT ? OFFSET ?
            ) SELECT page.*,m.text FROM page JOIN messages m ON m.id=page.message_id
              ORDER BY coalesce(unixepoch(last_timestamp),mtime_ns/1e9) DESC,tool,page.session_id""",
                parameters + filter_params + [limit, offset]).fetchall()
            total = rows[0]["total"] if rows else (conn.execute(cte+"SELECT count(*) FROM matched",parameters).fetchone()[0] if offset else 0)
            results = []
            for row in rows:
                result = dict(row)
                result["preview"] = _preview(result.pop("text"), terms)
                result.pop("total")
                fallback = datetime.fromtimestamp(result.pop("mtime_ns") / 1e9, timezone.utc).isoformat()
                result["mtime"] = result.pop("last_timestamp") or fallback
                result["is_subagent"] = bool(result["is_subagent"])
                result["paths"] = [r[0] for r in conn.execute("""SELECT s.path FROM source_sessions ss JOIN sources s ON s.id=ss.source_id
                    WHERE s.tool=? AND ss.session_id=? ORDER BY s.compressed,s.mtime_ns DESC,s.path""", (result["tool"], result["session_id"]))]
                result.pop("rn", None)
                results.append(result)
        return {"results": results, "total": total, "offset": offset, "limit": limit,
            "query": query, "terms": terms, "elapsed_ms": round((time.perf_counter() - started) * 1000, 1)}

    def get_session(self, tool, session_id, query="", limit=300,
                    include_subagents=True, offset=None):
        terms = _terms(query)
        limit = max(1, min(int(limit), 1000))
        roles, _ = self._filter_sql(None, include_subagents)
        with self._connect(True) as conn:
            conn.execute("BEGIN")
            candidates = conn.execute("""SELECT s.*,ss.title,ss.is_subagent FROM source_sessions ss
                JOIN sources s ON s.id=ss.source_id WHERE s.tool=? AND ss.session_id=?
                ORDER BY s.compressed,s.mtime_ns DESC,s.path""", (tool, session_id)).fetchall()
            if not candidates:
                return {"tool":tool,"session_id":session_id,"title":"未找到会话","messages":[],"paths":[],"truncated":False,"required_paths":[]}
            mask = "+".join(f"({1<<i} * (instr(lower(m.text),?)>0))" for i in range(len(terms))) or "0"
            rows = conn.execute(f"""SELECT m.id,m.source_id,m.fingerprint,m.timestamp,{mask} AS hits
                FROM messages m JOIN sources s ON s.id=m.source_id
                WHERE s.tool=? AND m.session_id=? AND {roles}
                ORDER BY unixepoch(m.timestamp),m.id""",[ *terms,tool,session_id]).fetchall()
            coverage = {}
            for row in rows:
                key = row["source_id"]
                coverage[key] = coverage.get(key,0) | row["hits"]
            available = [c for c in candidates if c["id"] in coverage]
            needed = (1 << len(terms))-1
            chosen = []
            while available and (needed or not chosen):
                best = max(available,key=lambda c: ((coverage[c["id"]] & needed).bit_count(),Path(c["path"]).is_file()))
                if chosen and not coverage[best["id"]] & needed:
                    break
                chosen.append(best)
                needed &= ~coverage[best["id"]]
                available.remove(best)
            if not terms and rows:
                last = rows[-1]["source_id"]
                chosen = [next(c for c in candidates if c["id"]==last)]
            if not chosen:
                chosen = [candidates[0]]
            selected = chosen[0]
            files = {c["id"]:c["path"] for c in chosen}
            seen = {}
            visible = []
            for row in rows:
                if row["source_id"] not in files:
                    continue
                if seen.setdefault(row["fingerprint"],row["source_id"]) == row["source_id"]:
                    visible.append(row)
            hits = [i for i,row in enumerate(visible) if row["hits"]]
            total = len(visible)
            start = max(0,min(total-1,int(offset))) if offset is not None else max(0,min(total-limit,(hits or [0])[0]-10))
            indexes = set(range(start,min(total,start+limit)))
            if offset is None and hits:
                # Keep at least one hit per term, then fill with nearby context.
                seeds,missing = [],(1<<len(terms))-1
                for i in hits:
                    if visible[i]["hits"] & missing:
                        seeds.append(i)
                        missing &= ~visible[i]["hits"]
                anchors = list(dict.fromkeys(seeds+hits))[:limit]
                indexes = set(anchors)
                for distance in range(1,11):
                    for i in anchors:
                        for j in (i-distance,i+distance):
                            if len(indexes)<limit and 0<=j<total:
                                indexes.add(j)
                    if len(indexes)>=limit:
                        break
                if len(indexes)<limit:
                    indexes.update(range(start,min(total,start+limit)))
                    indexes = set(sorted(indexes,key=lambda i:(i not in anchors,abs(i-hits[0])))[:limit])
            positions = {visible[i]["id"]:i for i in sorted(indexes)}
            messages = []
            if positions:
                placeholders = ",".join("?" for _ in positions)
                for row in conn.execute(f"SELECT id,role,text,timestamp,locator FROM messages WHERE id IN ({placeholders})",list(positions)):
                    i = positions[row["id"]]
                    messages.append(dict(row,position=i,path=files[visible[i]["source_id"]],matched=bool(visible[i]["hits"])))
                messages.sort(key=lambda m:m["position"])
        required = list(files.values())
        return {"tool":tool,"session_id":session_id,"title":selected["title"],
            "path":selected["path"],"format":selected["format"],"required_paths":required,
            "unavailable":bool(needed or not visible or any(not Path(p).is_file() for p in required)),
            "is_subagent":bool(selected["is_subagent"]),"messages":messages,
            "paths":[s["path"] for s in candidates],"truncated":total>len(messages),
            "message_total":total,"shown":len(messages),"offset":start}
