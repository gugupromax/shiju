"""Local conversation search. Source records are never opened for writing."""
from __future__ import annotations

import argparse
from collections import Counter
import ctypes
import hmac
import json
import os
from pathlib import Path
import secrets
import sqlite3
import sys
import threading
import time
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import URLError
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request, urlopen
import webbrowser

from search_index import SearchIndex
import sources
import storage

VERSION = "1.6.1"


def application_dir() -> Path:
    return Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve().parent


def resource_path(name: str) -> Path:
    return Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent)) / name


class Application:
    def __init__(self, data_dir: Path):
        self.data_dir = data_dir
        self.index = SearchIndex(data_dir, retain_missing=True)
        self.token = secrets.token_urlsafe(32)
        self.lock = threading.RLock()
        self.indexing = False
        self.progress = {}
        self.last_error = ""
        self.warnings = []
        self.cancel = threading.Event()
        self.last_activity = time.monotonic()
        self.theme_path = data_dir / "外观.txt"
        self.theme = "dark"
        try:
            if self.theme_path.read_bytes() == b"light":
                self.theme = "light"
        except OSError:
            pass
        self.settings_path = data_dir / "来源设置.json"
        self.selected_tools: list[str] | None = None
        self.auto_clean = True
        self.released = None
        self.clear_state = None
        self.index.paths = {}
        self.scan_id = ""
        self.candidates: set[str] = set()
        self.settings_warning = ""
        try:
            saved = json.loads(self.settings_path.read_text(encoding="utf-8"))
            names = saved.get("tools") if isinstance(saved, dict) else None
            if not isinstance(names, list) or any(not isinstance(name, str) for name in names):
                raise ValueError("invalid source settings")
            self.index.paths = sources.validate_paths(saved.get("paths",{}))
            self.auto_clean = saved.get("auto_clean", True) is True
            self.selected_tools = sorted(set(names) & sources.SUPPORTED_TOOLS)
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            self.settings_warning = "无法读取已保存的来源，请重新搜索本地工具并保存。"

    def save_settings(self, tools, paths, auto):
        staged = self.settings_path.with_suffix(".tmp")
        staged.write_text(json.dumps(dict(tools=tools,paths=paths,auto_clean=auto), ensure_ascii=False), encoding="utf-8")
        staged.replace(self.settings_path)

    def scan_sources(self, payload=None):
        if not isinstance(payload,dict):
            payload = {}
        paths = sources.validate_paths(payload.get("paths",self.index.paths))
        files, warnings = sources.discover_sources(paths=paths) if paths else sources.discover_sources()
        counts = Counter(file.tool for file in files)
        with self.lock:
            self.scan_id = secrets.token_urlsafe(18)
            self.scan_paths = paths
            read_errors = {r["tool"] for r in self.index.stats(summary_only=True).get("errors", [])}
            warnings.extend(f"{t}：上次读取失败，详见索引详情" for t in sorted(read_errors))
            self.candidates = set(counts) | set(self.selected_tools or [])
            return {"paths":paths,"defaults":{k:[str(p) for p in v] for k,v in sources.locations().items()},
                    "warnings":warnings,"scan_id": self.scan_id, "selected_tools": list(self.selected_tools or []),
                    "candidates": [{"tool": name, "files": counts[name]} for name in sorted(counts)]}

    def save_sources(self, payload):
        if not isinstance(payload, dict) or not isinstance(payload.get("tools"), list):
            raise ValueError("请选择要读取的来源工具。")
        names = payload["tools"]
        if any(not isinstance(name, str) for name in names):
            raise ValueError("来源设置中有无效的工具名称。")
        with self.lock:
            if self.indexing:
                raise RuntimeError("索引正在更新，请完成后再保存来源。")
            if not self.scan_id or payload.get("scan_id") != self.scan_id:
                raise RuntimeError("本次扫描已过期，请重新搜索本地工具。")
            if not set(names).issubset(self.candidates):
                raise ValueError("只能选择本次扫描找到的来源。")
            selected = sorted(set(names))
            if sources.validate_paths(payload.get("paths",self.scan_paths)) != self.scan_paths:
                raise ValueError("路径已更改，请重新扫描")
            self.save_settings(selected,self.scan_paths,self.auto_clean)
            self.index.paths = self.scan_paths
            self.selected_tools = selected
            self.settings_warning = ""
            self.scan_id = ""
            self.warnings = []
            return {"selected_tools": selected, "started": self.start_index()}

    def normalized_stats(self, selected):
        raw = self.index.stats(summary_only=True)
        by_tool = raw.get("sources", [])
        if not isinstance(by_tool, list):
            by_tool = []
        normalized = []
        for item in by_tool:
            if isinstance(item, dict) and item.get("tool") in selected:
                normalized.append({
                    "tool": item.get("tool", ""),
                    "sources": item.get("files", 0),
                    "sessions": item.get("sessions", 0),
                    "messages": item.get("messages", 0),
                })
        warnings = list(raw.get("warnings", []))
        warnings.extend(raw.get("errors", []))
        warnings.extend(self.warnings)
        unique_warnings = []
        seen = set()
        for warning in warnings:
            tool = warning.get("tool") if isinstance(warning, dict) else str(warning).split("：", 1)[0]
            if (not selected) or (tool in sources.SUPPORTED_TOOLS and tool not in selected):
                continue
            key = json.dumps(warning, ensure_ascii=False, sort_keys=True, default=str)
            if key not in seen:
                seen.add(key)
                unique_warnings.append(warning)
        scoped = [item for item in by_tool if isinstance(item, dict) and item.get("tool") in selected]
        no_message_files = sum(item.get("no_message_files", 0) for item in scoped)
        if self.settings_warning:
            unique_warnings.append(self.settings_warning)
        if no_message_files:
            unique_warnings.append(f"{no_message_files} 个文件未提取出可搜索正文（可能仅有元数据或加密摘要），未计入正文会话数。")
        return {
            "sources": sum(x["sources"] for x in normalized),
            "sessions": sum(x["sessions"] for x in normalized),
            "messages": sum(x["messages"] for x in normalized),
            "bytes": sum(x.get("bytes", 0) for x in scoped),
            "index_bytes": raw.get("index_bytes", 0),
            "no_message_files": no_message_files,
            "by_tool": normalized,
            "inactive": [x["tool"] for x in by_tool if x["tool"] not in selected],
            "last_indexed": raw.get("last_updated", ""),
            "warnings": unique_warnings,
        }

    def status(self):
        with self.lock:
            selected = list(self.selected_tools or [])
            state = {"indexing": self.indexing, "progress": dict(self.progress),
                     "auto_clean":self.auto_clean,"released":self.released,"last_error": self.last_error, "version": VERSION,
                     "selected_tools": selected, "sources_configured": self.selected_tools is not None,
                     "clear": dict(self.clear_state) if self.clear_state else None}
        state["stats"] = self.normalized_stats(selected)
        return state

    def start_index(self) -> bool:
        with self.lock:
            if self.indexing or self.selected_tools is None:
                return False
            selected = frozenset(self.selected_tools)
            self.indexing = True
            self.last_error = ""
            self.progress = {"phase": "discover", "current": 0, "total": 0,
                             "message": "正在查找本地对话文件"}

        def progress(value):
            with self.lock:
                self.progress = dict(value)

        def run():
            try:
                result = self.index.rebuild(progress_callback=progress, cancel_event=self.cancel, tools=selected)
                if isinstance(result, dict):
                    warnings = result.get("warnings", [])
                    errors = result.get("errors", [])
                    if isinstance(errors, list):
                        warnings = list(warnings) + errors
                    with self.lock:
                        self.warnings = warnings
                    if self.auto_clean and selected and not warnings and result.get("status")=="completed" and not self.cancel.is_set():
                        self.released = storage.compact(self.index,auto=True)
            except Exception as exc:
                with self.lock:
                    self.last_error = f"{type(exc).__name__}: {exc}"
            finally:
                with self.lock:
                    self.indexing = False

        threading.Thread(target=run, name="conversation-index", daemon=True).start()
        return True

    def start_clear(self, tool) -> bool:
        """Verify and remove a disabled source's index in the background.

        Reading every source file to confirm it can be rebuilt can take minutes
        (large JSONL or compressed logs), so the request only starts the job. The
        HTTP thread must not hold self.lock while files are read: /api/status and
        the rest of the UI stay responsive, and the result is polled from status().
        """
        with self.lock:
            if not isinstance(tool, str) or tool not in sources.SUPPORTED_TOOLS or tool in (self.selected_tools or []):
                raise ValueError("请先停用该来源并等待索引完成")
            if self.indexing:
                raise RuntimeError("索引正在更新，请稍后再清除")
            self.indexing = True
            self.progress = {"phase": "clearing", "current": 0, "total": 0,
                             "message": "正在核对停用索引的可重建性"}
            self.clear_state = {"tool": tool, "state": "running", "removed": 0, "released": 0,
                                "warning": "", "error": ""}

        def progress(done, total):
            with self.lock:
                self.progress = {"phase": "clearing", "current": done, "total": total,
                                 "message": "正在核对停用索引的可重建性"}

        def run():
            removed = released = 0
            warning = error = ""
            try:
                before = storage.occupied(self.index.db_path) if hasattr(self.index, "db_path") else 0
                removed = self.index.clear_disabled(tool, progress=progress)
                if removed and before:
                    try:
                        storage.compact(self.index)
                    except (OSError, RuntimeError, sqlite3.Error) as exc:
                        warning = f"索引已清除，空间回收未完成。{exc}"
                    released = max(0, before - storage.occupied(self.index.db_path))
            except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
                error = str(exc)
            finally:
                with self.lock:
                    if not error:
                        self.released = released
                    self.clear_state = {"tool": tool, "state": "error" if error else "done",
                                        "removed": removed, "released": released,
                                        "warning": warning, "error": error}
                    self.indexing = False

        threading.Thread(target=run, name="clear-disabled", daemon=True).start()
        return True


class Handler(BaseHTTPRequestHandler):
    server_version = "ConversationSearch"
    sys_version = ""

    @property
    def app(self) -> Application:
        return self.server.app

    def log_message(self, *_args):
        # URLs can contain private search terms; do not log requests.
        pass

    def send_payload(self, status, body, content_type="application/json; charset=utf-8", extra=None):
        if not isinstance(body, bytes):
            body = json.dumps(body, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; connect-src 'self'; img-src 'self' data:; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def authenticate(self):
        expected = f"127.0.0.1:{self.server.server_port}"
        if self.headers.get("Host") != expected:
            self.send_payload(403, {"error": "只允许通过本机启动地址访问"})
            return False
        origin = self.headers.get("Origin")
        if origin and origin != f"http://{expected}":
            self.send_payload(403, {"error": "不允许其他网页访问本地记录"})
            return False
        cookie = SimpleCookie()
        try:
            cookie.load(self.headers.get("Cookie", ""))
            supplied = cookie.get(f"conversation_rc_{self.server.server_port}")
            supplied = supplied.value if supplied else ""
        except Exception:
            supplied = ""
        supplied = self.headers.get("X-Session-Token", supplied)
        if not hmac.compare_digest(supplied, self.app.token):
            self.send_payload(403, {"error": "请双击“会话搜索.exe”打开工具"})
            return False
        self.app.last_activity = time.monotonic()
        return True

    def do_GET(self):
        parsed = urlsplit(self.path)
        params = parse_qs(parsed.query)
        expected = f"127.0.0.1:{self.server.server_port}"
        initial_token = params.get("token", [""])[0]
        if (parsed.path == "/" and self.headers.get("Host") == expected
                and initial_token and hmac.compare_digest(initial_token, self.app.token)):
            self.send_payload(303, b"", extra={
                "Location": "/",
                "Set-Cookie": f"conversation_rc_{self.server.server_port}={self.app.token}; HttpOnly; SameSite=Strict; Path=/",
            })
            return
        if not self.authenticate():
            return
        try:
            if parsed.path == "/":
                page = resource_path("ui.html").read_bytes()
                if self.app.theme == "light":
                    page = page.replace(b'data-theme="dark"', b'data-theme="light"', 1)
                self.send_payload(200, page, "text/html; charset=utf-8")
            elif parsed.path == "/api/storage":
                self.send_payload(200,storage.report(self.app.index))
            elif parsed.path == "/api/status":
                self.send_payload(200, self.app.status())
            elif parsed.path == "/api/search":
                query = params.get("q", [""])[0].strip()
                if len(query) > 200:
                    self.send_payload(400, {"error": "关键词最多输入 200 个字符"})
                    return
                tool_names = params.get("tools", [""])[0]
                allowed = list(self.app.selected_tools or [])
                selected_tools = [name for name in allowed if name in tool_names.split(",")] if tool_names else allowed
                if tool_names and not selected_tools:
                    self.send_payload(400, {"error": "请选择有效的来源工具"})
                    return
                result = self.app.index.search(
                    query, tools=selected_tools,
                    include_subagents=params.get("subagents", ["0"])[0] == "1",
                    limit=min(100, max(1, int(params.get("limit", ["100"])[0]))),
                    offset=max(0, int(params.get("offset", ["0"])[0])),
                )
                self.send_payload(200, result)
            elif parsed.path == "/api/session":
                tool = params.get("tool", [""])[0]
                session_id = params.get("id", [""])[0]
                if tool not in (self.app.selected_tools or []) or not session_id or len(session_id) > 300:
                    self.send_payload(400, {"error": "会话标识无效"})
                    return
                result = self.app.index.get_session(
                    tool, session_id, query=params.get("q", [""])[0][:200],
                    include_subagents=params.get("subagents", ["0"])[0] == "1",
                    offset=int(params["offset"][0]) if "offset" in params else None,
                    limit=min(1000, max(1, int(params.get("limit", ["300"])[0]))),
                )
                self.send_payload(200, result)
            elif parsed.path == "/favicon.ico":
                self.send_payload(204, b"", "image/x-icon")
            else:
                self.send_payload(404, {"error": "地址不存在"})
        except (ValueError, TypeError) as exc:
            self.send_payload(400, {"error": str(exc)})
        except Exception as exc:
            self.send_payload(500, {"error": f"读取失败：{type(exc).__name__}: {exc}"})

    def do_POST(self):
        if not self.authenticate():
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self.send_payload(400, {"error": "请求长度无效"})
            return
        if not 0 <= length <= 32768:
            self.send_payload(413, {"error": "请求过大"})
            return
        path = urlsplit(self.path).path
        if path == "/api/theme":
            try:
                value = json.loads(self.rfile.read(length))
                if value not in ("light","dark"):
                    raise ValueError
                with self.app.lock:
                    target = self.app.theme_path
                    temp = target.with_suffix(".tmp")
                    temp.write_bytes(value.encode("ascii"))
                    temp.replace(target)
                    self.app.theme = value
                self.send_payload(200, {"theme": value})
            except ValueError:
                self.send_payload(400, {"error": "外观设置无效"})
            except OSError:
                self.send_payload(500, {"error": "无法保存外观，请检查搜索数据目录权限"})
        elif path == "/api/clear-disabled":
            try:
                payload = json.loads(self.rfile.read(length))
                tool = payload.get("tool") if isinstance(payload,dict) else None
                self.send_payload(202, {"started": self.app.start_clear(tool)})
            except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
                self.send_payload(409, {"error":str(exc)})
        elif path == "/api/discover":
            try:
                self.send_payload(200, self.app.scan_sources(json.loads(self.rfile.read(length) or b"{}")))
            except (OSError, ValueError) as exc:
                self.send_payload(400, {"error": str(exc)})
        elif path in ("/api/compact","/api/auto-clean"):
            try:
                with self.app.lock:
                    if self.app.indexing and path == "/api/compact":
                        raise RuntimeError("请等待索引更新完成")
                    if path == "/api/auto-clean":
                        data = json.loads(self.rfile.read(length))
                        if not isinstance(data,dict) or type(data.get("enabled")) is not bool or self.app.selected_tools is None:
                            raise ValueError("请先保存来源")
                        self.app.save_settings(self.app.selected_tools,self.app.index.paths,data["enabled"])
                        self.app.auto_clean = data["enabled"]
                    else:
                        self.app.released = storage.compact(self.app.index)
                    self.send_payload(200,dict(released=self.app.released,auto_clean=self.app.auto_clean))
            except (RuntimeError,ValueError,OSError,sqlite3.Error) as exc:
                self.send_payload(409, {"error":str(exc)})
        elif path == "/api/sources":
            try:
                result = self.app.save_sources(json.loads(self.rfile.read(length)))
            except (ValueError, UnicodeError) as exc:
                self.send_payload(400, {"error": str(exc)})
            except RuntimeError as exc:
                self.send_payload(409, {"error": str(exc)})
            except OSError:
                self.send_payload(500, {"error": "无法保存来源设置，请检查搜索数据目录的写入权限。"})
            else:
                self.send_payload(200, result)
        elif path == "/api/reindex":
            if not self.app.selected_tools:
                self.send_payload(409, {"error": "请先搜索本地工具并保存要读取的来源。"})
                return
            started = self.app.start_index()
            self.send_payload(202, {"started": started, "indexing": self.app.indexing})
        elif path == "/api/shutdown":
            self.send_payload(200, {"stopped": True})
            self.app.cancel.set()
            threading.Thread(target=self.server.shutdown, daemon=True).start()
        else:
            self.send_payload(404, {"error": "地址不存在"})


def try_existing(runtime_path: Path, launch_browser: bool) -> tuple[str, str]:
    """Ask the instance that already holds the data directory what to do next.

    Returns ("opened", "") when the same version answered and the browser was
    pointed at it, ("version", running_version) when another version owns the
    data directory (waiting will never help), and ("waiting", "") when nothing
    answered yet (still starting, or busy with another request).
    """
    try:
        state = json.loads(runtime_path.read_text(encoding="utf-8"))
        port = int(state["port"])
        if not 1 <= port <= 65535:
            return "waiting", ""
        base = f"http://127.0.0.1:{port}"
        request = Request(base + "/api/status", headers={"X-Session-Token": state["token"]})
        with urlopen(request, timeout=1.5) as response:
            current = json.load(response)
        if current.get("version") != VERSION:
            return "version", str(current.get("version") or "其他版本")
        if launch_browser:
            webbrowser.open(base + "/?token=" + state["token"])
        return "opened", ""
    except (OSError, ValueError, KeyError, URLError):
        return "waiting", ""


def main():
    parser = argparse.ArgumentParser(description="本地会话内容搜索")
    parser.add_argument("--data-dir", type=Path, default=application_dir() / "搜索数据")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--no-auto-index", action="store_true")
    parser.add_argument("--check", action="store_true")
    options = parser.parse_args()
    if options.check:
        connection = sqlite3.connect(":memory:")
        connection.execute("CREATE VIRTUAL TABLE probe USING fts5(body, tokenize='trigram')")
        resource_path("ui.html").read_bytes()
        import zstandard  # noqa: F401
        connection.close()
        print("ConversationSearch " + VERSION + " OK")
        return
    options.data_dir.mkdir(parents=True, exist_ok=True)
    runtime_path = options.data_dir / "运行状态.json"
    import msvcrt
    instance_lock = (options.data_dir / "instance.lock").open("a+b")
    try:
        msvcrt.locking(instance_lock.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        for _ in range(12):
            status, version = try_existing(runtime_path, not options.no_browser)
            if status == "opened":
                return
            if status == "version":
                raise RuntimeError(f"搜索数据目录正被拾句 {version} 使用，请先退出该版本再重新打开。")
            time.sleep(.25)
        raise RuntimeError("会话搜索正在启动或忙碌中，请稍后重新打开。")
    # Keep the file handle alive for the lifetime of the server.
    application = Application(options.data_dir)
    server = ThreadingHTTPServer(("127.0.0.1", options.port), Handler)
    server.daemon_threads = True
    server.app = application
    runtime_path.write_text(json.dumps({"port": server.server_port, "token": application.token,
                                        "pid": os.getpid(), "version": VERSION}, ensure_ascii=False), encoding="utf-8")
    if not options.no_auto_index:
        application.start_index()
    url = f"http://127.0.0.1:{server.server_port}/?token={application.token}"
    if not options.no_browser:
        webbrowser.open(url)
    if not getattr(sys, "frozen", False):
        print(f"会话搜索已启动：127.0.0.1:{server.server_port}", flush=True)

    def idle_shutdown():
        while not application.cancel.wait(30):
            if not application.indexing and time.monotonic() - application.last_activity > 1200:
                application.cancel.set()
                server.shutdown()
                return

    threading.Thread(target=idle_shutdown, name="idle-exit", daemon=True).start()
    try:
        server.serve_forever(poll_interval=0.4)
    except KeyboardInterrupt:
        application.cancel.set()
    finally:
        application.cancel.set()
        server.server_close()
        instance_lock.close()


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        if getattr(sys, "frozen", False):
            ctypes.windll.user32.MessageBoxW(0, f"启动失败：{error}\n\n请把工具放在可写入的普通文件夹后重试。", "会话搜索", 0x10)
        else:
            raise
