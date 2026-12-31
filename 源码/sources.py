"""Read-only adapters for the conversation stores verified on this computer.

No source database is opened by SQLite: database and committed WAL pages are
read into memory and deserialized there. No message text is truncated here.
Image/audio attachments are not transcribed or OCRed.
"""
from __future__ import annotations

import contextlib
import contextvars
import datetime as dt
import io
import re
import json
import os
from pathlib import Path
import sqlite3
import struct
from dataclasses import dataclass
from typing import Any, Iterator

import zstandard


_partial_tail = contextvars.ContextVar("shiju_partial_tail", default=False)


def reset_read_flags() -> None:
    _partial_tail.set(False)


def incomplete_read() -> bool:
    """True when the last read skipped a trailing line that was not valid JSON yet."""
    return _partial_tail.get()


@dataclass(frozen=True)
class SourceFile:
    path: str
    tool: str
    format: str
    size: int
    mtime_ns: int


@dataclass
class Message:
    session_id: str
    title: str
    role: str
    text: str
    timestamp: str = ""
    is_subagent: bool = False
    locator: str = ""


def _source(path: Path, tool: str, format_name: str) -> SourceFile:
    stat = path.stat()
    size, stamp = stat.st_size, stat.st_mtime_ns
    if format_name == "sqlite":
        wal = _file_signature(str(path) + "-wal")
        if wal is not None:
            wal_size, wal_stamp = wal
            size += wal_size
            stamp = max(stamp, wal_stamp)
    if tool == "Antigravity":
        full = _file_signature(str(path.with_name("transcript_full.jsonl")))
        if full is not None:
            full_size, full_stamp = full
            size += full_size
            stamp = max(stamp, full_stamp)
    return SourceFile(str(path.absolute()), tool, format_name, size, stamp)


SUPPORTED_TOOLS = frozenset({"WorkBuddy", "Codex", "DSH", "ZCode", "Antigravity", "OpenCode", "Claude Code", "Cursor", "Gemini CLI", "千问办公"})


def local_path(value):
    import ctypes
    value = os.path.expandvars(value.strip().strip('"'))
    path = Path(value)
    if not path.is_absolute() or len(path.drive) != 2 or path == Path(path.anchor) or ":" in value[2:] or "\0" in value:
        raise ValueError("请输入本机绝对路径，不能使用网络地址或整盘根目录")
    if os.name == "nt" and ctypes.windll.kernel32.GetDriveTypeW(path.anchor) == 4:
        raise ValueError("不支持网络盘")
    normalized = Path(os.path.normpath(value))
    if normalized == Path(normalized.anchor):
        raise ValueError("请选择会话目录")
    for part in reversed([normalized,*normalized.parents]):
        if part.is_symlink() or part.is_junction():
            raise ValueError("请直接填写本机真实路径")
    return normalized


def validate_paths(paths):
    if not isinstance(paths, dict) or not paths.keys() <= SUPPORTED_TOOLS:
        raise ValueError("未知来源")
    result = {}
    for name, value in paths.items():
        if not isinstance(value,str):
            raise ValueError("路径格式不正确")
        if value.strip():
            path = local_path(value)
            if path in result.values():
                raise ValueError("多个来源不能共用同一路径")
            result[name] = path
    return {k:str(v) for k,v in result.items()}


def locations(paths=None):
    home = Path(os.environ.get("USERPROFILE") or Path.home())
    dsh = Path(os.path.expandvars(os.environ.get("DSH_HOME","").strip())) if os.environ.get("DSH_HOME","").strip() else home/".dsh"
    codex = Path(os.environ.get("CODEX_HOME") or home/".codex")
    if not codex.is_absolute():
        codex = home/".codex"
    defaults = {"WorkBuddy":[home/".workbuddy/projects"],
                "Codex":[codex/"sessions",codex/"archived_sessions"],
                "DSH":[dsh/"sessions"],"Antigravity":[home/".gemini/antigravity/brain"],
                "Claude Code":[Path(os.environ.get("CLAUDE_CONFIG_DIR") or home/".claude")/"projects"],
                "Cursor":[home/".cursor/projects"],"Gemini CLI":[home/".gemini/tmp"],
                "千问办公":[home/".qwenworkcn", home/".qoderworkcn"],
                "ZCode":[home/".zcode/cli/db/db.sqlite"],"OpenCode":[_opencode_path(home)]}
    for name, value in validate_paths(paths or {}).items():
        defaults[name] = [Path(value)]
    return defaults


def _qwen_locations(places, roots, files, warnings):
    # Never scan the full app profile for JSONL: it also holds non-chat data.
    tool = "千问办公"
    before = len(files), len(roots)

    def database(path):
        try:
            path = local_path(str(path))
            path.stat()
            if path.is_file():
                files.append(_source(path, tool, "sqlite"))
        except FileNotFoundError:
            pass
        except (ValueError, OSError) as exc:
            warnings.append(f"{tool}：无法读取 {path}（{exc}）")

    for base in places[tool]:
        try:
            base = local_path(str(base))
            base.stat()
            if base.is_file():
                if base.suffix.lower() not in (".db", ".sqlite", ".sqlite3"):
                    raise ValueError("请选择 qwenwork.db 或会话目录")
                database(base)
                continue
            if not base.is_dir():
                raise ValueError("请选择会话目录")
            if base.name.lower() == ".qoderworkcn":
                projects = base / "projects"
            elif base.name.lower() == ".qwenworkcn" or (base / ".harness").exists() or (base / "projects").is_dir():
                harness = local_path(str(base / ".harness"))
                if harness.is_dir():
                    for engine in harness.iterdir():
                        if not engine.is_symlink() and not engine.is_junction() and engine.is_dir():
                            database(engine / "qwenwork" / "qwenwork.db")
                projects = base / "projects"
            elif (base / "qwenwork.db").is_file():
                database(base / "qwenwork.db")
                continue
            else:
                projects = base
            if projects.is_dir():
                roots.append((projects, tool))
        except FileNotFoundError:
            continue
        except (OSError, ValueError) as exc:
            warnings.append(f"{tool}：无法读取 {base}（{exc}）")
    if before == (len(files), len(roots)):
        warnings.append(f"{tool}：未找到 qwenwork.db 或 projects 会话目录")


def discover_sources(tools=None, paths=None):
    tools = SUPPORTED_TOOLS if tools is None else tools
    places = locations(paths)
    roots = [(p,t) for t in ("WorkBuddy","Codex","DSH","Claude Code","Cursor","Gemini CLI") for p in places[t]]
    sources: list[SourceFile] = []
    warnings: list[str] = []
    seen: set[str] = set()
    if "千问办公" in tools:
        _qwen_locations(places, roots, sources, warnings)
    for root, tool in roots:
        if tool not in tools:
            continue
        try:
            local_path(str(root))
            root.stat()
            if not root.is_dir() or root.is_symlink() or root.is_junction():
                raise ValueError("请选择真实目录")
        except FileNotFoundError:
            warnings.append(f"{tool}：未找到 {root}")
            continue
        except (OSError,ValueError) as exc:
            warnings.append(f"{tool}：无法读取 {root}（{exc}）")
            continue
        def on_error(exc: OSError) -> None:
            warnings.append(f"{tool}：无法读取目录 {exc.filename}（{exc.strerror}）")
        for directory, dirs, names in os.walk(root, followlinks=False, onerror=on_error):
            dirs[:] = [name for name in dirs if not os.path.islink(os.path.join(directory, name)) and not os.path.isjunction(os.path.join(directory, name))]
            for name in names:
                plain = name.endswith(".jsonl")
                compressed = name.endswith((".jsonl.zst", ".jsonl.zstd"))
                if tool=="Cursor" and (not plain or ("agent-transcripts" not in Path(directory).parts and not (paths or {}).get(tool))):
                    continue
                if tool in ("Claude Code", "千问办公") and not plain:
                    continue
                if tool=="Gemini CLI":
                    if not name.startswith("session-") or not name.endswith((".json",".jsonl")):
                        continue
                    if "chats" not in Path(directory).parts and not (paths or {}).get(tool):
                        continue
                elif not (plain or compressed):
                    continue
                if tool == "WorkBuddy" and not plain:
                    continue
                if tool == "DSH" and not name.startswith("session"):
                    continue
                path = Path(directory) / name
                norm = os.path.normcase(str(path.absolute()))
                if norm in seen or path.is_symlink():
                    continue
                try:
                    sources.append(_source(path, tool, "jsonl-zstd" if compressed else ("json" if name.endswith(".json") else "jsonl")))
                    seen.add(norm)
                except OSError as exc:
                    warnings.append(f"{tool}：无法读取 {path}（{exc.strerror}）")
    for tool in ("ZCode","OpenCode"):
        if tool not in tools:
            continue
        path = places[tool][0]
        try:
            local_path(str(path))
            path.stat()
            if not path.is_file() or path.is_symlink():
                raise ValueError("请选择数据库文件")
            sources.append(_source(path, tool, "sqlite"))
        except FileNotFoundError:
            warnings.append(f"{tool}：未找到 {path}")
        except (OSError,ValueError) as exc:
            warnings.append(f"{tool}：无法读取 {path}（{exc}）")
    if "Antigravity" in tools:
        brain = places["Antigravity"][0]
        try:
            local_path(str(brain))
            if brain.is_symlink() or brain.is_junction():
                raise ValueError("请选择真实目录")
            for directory in brain.iterdir():
                if directory.is_symlink() or directory.is_junction():
                    continue
                path = directory / ".system_generated" / "logs" / "transcript.jsonl"
                try:
                    if path.is_file() and not path.is_symlink():
                        sources.append(_source(path, "Antigravity", "antigravity-transcript-jsonl"))
                except OSError as exc:
                    warnings.append(f"Antigravity：无法读取 {path}（{exc.strerror}）")
        except FileNotFoundError:
            warnings.append(f"Antigravity：未找到 {brain}")
        except (OSError,ValueError) as exc:
            warnings.append(f"Antigravity：无法读取目录 {brain}（{exc}）")
    sources = [source for source in sources if source.size > 0]
    return sorted(sources, key=lambda source: (source.tool != "WorkBuddy", source.tool, source.path)), warnings


def _opencode_path(home: Path) -> Path:
    xdg_home = Path(os.environ.get("XDG_DATA_HOME") or "")
    data_dir = xdg_home if xdg_home.is_absolute() else home / ".local" / "share"
    return data_dir / "opencode" / "opencode.db"


def _discover_opencode(home: Path) -> list[SourceFile]:
    path = _opencode_path(home)
    return [_source(path, "OpenCode", "sqlite")] if path.is_file() else []


@contextlib.contextmanager
def _text_stream(path: str):
    with open(path, "rb") as raw:
        if path.endswith((".zst", ".zstd")):
            with zstandard.ZstdDecompressor().stream_reader(raw, read_across_frames=True) as decoded:
                with io.TextIOWrapper(decoded, encoding="utf-8-sig") as stream:
                    yield stream
        else:
            with io.TextIOWrapper(raw, encoding="utf-8-sig") as stream:
                yield stream


def _rows(path: str) -> Iterator[tuple[int, dict[str, Any]]]:
    with _text_stream(path) as stream:
        for number, line in enumerate(stream, 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError as exc:
                # A running application may not yet have finished its last row.
                if not line.endswith(("\n", "\r")):
                    _partial_tail.set(True)
                    continue
                raise ValueError(f"第 {number} 行不是有效 JSON：{exc.msg}") from exc
            if not isinstance(row, dict):
                raise ValueError(f"第 {number} 行不是 JSON 对象")
            yield number, row


def _text(value: Any) -> str:
    """Extract visible content blocks, without indexing envelope metadata."""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(part for item in value if (part := _text(item)))
    if isinstance(value, dict):
        if str(value.get("type", "")).lower().startswith(("tool", "function_call", "reasoning", "thinking", "custom_tool")):
            return ""
        for key in ("text", "content", "value"):
            if key in value:
                result = _text(value[key])
                if result:
                    return result
    return ""


def dialogue_text(tool, role, text):
    """Drop machine-generated envelopes, keeping any trailing user question."""
    if role not in ("user", "assistant"):
        return ""
    if role == "assistant":
        if tool == "Codex" and text.startswith('{"risk_level":') and '"outcome":' in text and '"user_authorization":' in text:
            return ""
        return text
    if tool == "千问办公":
        # QwenWork prepends workspace and runtime metadata to user messages.
        text = re.sub(r"<(workspace_context|runtime_environment|system[-_]reminder|skills_directory|unattended_task|host_context_checkpoint)\b[^>]*>.*?</\1>",
                      "", text, flags=re.S | re.I).strip()
        wrapped = re.match(r"<(user_message|user_query|user_request)>(.*?)</\1>\s*$", text, re.I | re.S)
        if wrapped:
            return wrapped.group(2).strip()
    if tool == "Codex" and text.lstrip().startswith((
        "The following is the Codex agent history added since your last approval assessment.",
        "The following is the Codex agent history whose request action you are assessing.",
        "# AGENTS.md instructions\n\n<INSTRUCTIONS>", "# AGENTS.md instructions for ", "# AGENTS.md instructions\n<INSTRUCTIONS>")):
        return ""
    if text.lstrip().startswith("<"):
        while text.lstrip().startswith("<"):
            rest = re.sub(r"^\s*<(system-reminder|environment_context|recommended_plugins|codex_internal_context|task-notification|cb_summary|teammate-message|conversation_history_summary|skill-preloaded|skill-bridge|deja-recall)\b[^>]*>.*?</\1>\s*",
                      "", text, flags=re.S)
            if rest == text:
                break
            text = rest
        if tool == "WorkBuddy" and text.lstrip().startswith("<user_query>"):
            questions = re.findall(r"<user_query>(.*?)</user_query>", text, re.S)
            if questions:
                return "\n".join(questions).strip()
    return text


def _role(value: Any) -> str:
    name = str(value or "").lower()
    if name in ("user", "assistant", "tool", "system"):
        return name
    return "system"


def _title(text: str) -> str:
    return " ".join(text.split())[:110]


def _timestamp(value: Any) -> str:
    if isinstance(value, (int, float)):
        try:
            seconds = value / 1000 if abs(value) > 100_000_000_000 else value
            return dt.datetime.fromtimestamp(seconds, dt.timezone.utc).astimezone().isoformat(timespec="seconds")
        except (ValueError, OverflowError, OSError):
            return str(value)
    return str(value or "")


def _workbuddy(source: SourceFile) -> Iterator[Message]:
    # Titles normally occur in the first few rows. A short prefix lookup avoids
    # buffering a huge session just to label its first message.
    titles: dict[str, str] = {}
    fallback = Path(source.path).stem
    for number, row in _rows(source.path):
        sid = str(row.get("sessionId") or fallback)
        if row.get("type") == "ai-title" and row.get("aiTitle"):
            titles[sid] = _text(row["aiTitle"]) or str(row["aiTitle"])
        if number >= 150:
            break
    child = "subagents" in (part.lower() for part in Path(source.path).parts)
    for number, row in _rows(source.path):
        sid = str(row.get("sessionId") or fallback)
        kind = row.get("type")
        if kind == "ai-title":
            value = _text(row.get("aiTitle"))
            if value:
                titles[sid] = value
            continue
        if kind == "message":
            content = _text(row.get("content")) or _text(row.get("rawContent"))
            role = _role(row.get("role"))
            content = dialogue_text("WorkBuddy", role, content)
        else:
            continue
        if not content.strip():
            continue
        if sid not in titles and role == "user":
            titles[sid] = _title(content)
        yield Message(sid, titles.get(sid, "WorkBuddy 会话"), role, content,
                      _timestamp(row.get("timestamp")), child, f"第 {number} 行")


def _codex(source: SourceFile) -> Iterator[Message]:
    sid = Path(source.path).name.removesuffix(".zst").removesuffix(".jsonl")
    title = ""
    actual_title = ""
    identified = False
    child = False
    seen_ids: set[tuple[str, str, str]] = set()

    def message(payload: dict[str, Any], stamp: Any, locator: str) -> Message | None:
        nonlocal title
        kind = payload.get("type")
        if kind == "message":
            role = _role(payload.get("role"))
            content = dialogue_text("Codex", role, _text(payload.get("content")))
        else:
            return None
        if not content.strip():
            return None
        mid = payload.get("id")
        if mid:
            key = (sid, role, str(mid))
            if key in seen_ids:
                return None
            seen_ids.add(key)
        if not title and role == "user":
            title = _title(content)
        return Message(sid, title or "Codex 会话", role, content, _timestamp(stamp), child, locator)

    for number, row in _rows(source.path):
        kind, payload = row.get("type"), row.get("payload")
        if not isinstance(payload, dict):
            continue
        if kind == "session_meta":
            identity = payload.get("id") or payload.get("session_id")
            if identified or not identity:
                continue
            identified = True
            sid = str(identity)
            origin = payload.get("source")
            child = isinstance(origin, dict) and "subagent" in origin
            child = child or payload.get("parent_thread_id") is not None
            continue
        locator = f"第 {number} 行"
        if kind == "response_item":
            parsed = message(payload, row.get("timestamp"), locator)
            if parsed:
                yield parsed
        elif kind == "event_msg" and payload.get("type") == "user_message":
            # This event carries the actual user prompt, often without injected
            # workspace instructions. It is also useful for a meaningful title.
            content = dialogue_text("Codex", "user", _text(payload.get("message")))
            if content.strip():
                if not actual_title:
                    actual_title = _title(content)
                title = actual_title
                yield Message(sid, title, "user", content, _timestamp(row.get("timestamp")), child, locator)
        elif kind == "compacted":
            for item in payload.get("replacement_history") or []:
                if isinstance(item, dict):
                    parsed = message(item, row.get("timestamp"), locator + " · 整理后的历史")
                    if parsed:
                        yield parsed


def _antigravity(source: SourceFile) -> Iterator[Message]:
    path = Path(source.path)
    sid = path.parents[2].name
    roles = {"USER_INPUT": "user", "PLANNER_RESPONSE": "assistant"}
    rows = [(number, row) for number, row in _rows(source.path) if row.get("type") in roles]

    def key(row: dict[str, Any]) -> tuple[Any, ...]:
        return row.get("step_index"), row.get("type"), row.get("created_at")

    missing = {key(row) for _, row in rows if "content" in (row.get("truncated_fields") or [])}
    full: dict[tuple[Any, ...], tuple[int, str]] = {}
    if missing:
        try:
            for number, row in _rows(str(path.with_name("transcript_full.jsonl"))):
                row_key = key(row)
                if row_key in missing and isinstance(row.get("content"), str):
                    full[row_key] = (number, row["content"])
                    missing.remove(row_key)
                    if not missing:
                        break
        except FileNotFoundError:
            pass  # A compact transcript can exist without its full companion.

    title = ""
    seen: set[tuple[Any, ...]] = set()
    for number, row in rows:
        role = roles[row["type"]]
        content = _text(row.get("content"))
        locator = f"第 {number} 行"
        if "content" in (row.get("truncated_fields") or []) and (match := full.get(key(row))):
            full_number, content = match
            locator = f"transcript_full.jsonl 第 {full_number} 行"
        if role == "user" and content.lstrip().startswith("<USER_REQUEST>"):
            body, end, _ = content.lstrip().removeprefix("<USER_REQUEST>").partition("</USER_REQUEST>")
            if end:
                content = body
        content = content.strip()
        if not content:
            continue
        step = row.get("step_index", number)
        identity = (step, role, content)
        if identity in seen:
            continue
        seen.add(identity)
        if role == "user" and not title:
            title = _title(content)
        yield Message(sid, title or "Antigravity 会话", role, content,
                      _timestamp(row.get("created_at")), locator=f"{locator} · 步骤 {step}")


def _dsh(source: SourceFile) -> Iterator[Message]:
    sid = Path(source.path).parent.name
    title = ""
    child = False
    # Surface replacements refer to inclusive event-sequence intervals.
    visible: dict[int, Message] = {}
    for number, row in _rows(source.path):
        kind = row.get("type")
        if kind == "session":
            sid = str(row.get("id") or sid)
            child = row.get("origin") == "subagent" or bool(row.get("delegationDepth", 0))
            continue
        data = row.get("data")
        if not isinstance(data, dict):
            continue
        if kind == "session/title":
            title = str(data.get("title") or title)
            continue
        if kind not in ("user/message", "assistant/message", "system/message", "developer/message", "tool/result", "tool/call"):
            continue
        wrapped = data.get("message")
        body = wrapped if isinstance(wrapped, dict) else data
        role = _role(body.get("role") or kind.split("/")[0])
        content = dialogue_text("DSH", role, _text(body.get("content"))) if kind in ("user/message", "assistant/message") else ""
        seq = row.get("seq", number)
        if not isinstance(seq, int):
            seq = number
        op = row.get("surfaceOp")
        if isinstance(op, dict) and op.get("op") == "replace":
            start, end = op.get("startSeq"), op.get("endSeq")
            if isinstance(start, int) and isinstance(end, int):
                for old in [value for value in visible if start <= value <= end]:
                    del visible[old]
        if content.strip():
            if not title and role == "user":
                title = _title(content)
            visible[seq] = Message(sid, title or "DSH 会话", role, content,
                                   _timestamp(row.get("time")), child, f"第 {number} 行 · seq {seq}")
    for seq in sorted(visible):
        message = visible[seq]
        message.title = title or message.title
        yield message


def _wal_checksum(data: bytes | bytearray | memoryview, little: bool,
                  state: tuple[int, int] = (0, 0)) -> tuple[int, int]:
    one, two = state
    order = "<II" if little else ">II"
    for offset in range(0, len(data), 8):
        a, b = struct.unpack_from(order, data, offset)
        one = (one + a + two) & 0xFFFFFFFF
        two = (two + b + one) & 0xFFFFFFFF
    return one, two


def _file_signature(path: str) -> tuple[int, int] | None:
    try:
        stat = os.stat(path)
        return stat.st_size, stat.st_mtime_ns
    except FileNotFoundError:
        return None


def _sqlite_bytes(path: str) -> bytearray:
    """Read a stable main/WAL pair, validate checksums, apply committed pages."""
    wal_path = path + "-wal"
    for _ in range(3):
        before = (_file_signature(path), _file_signature(wal_path))
        with open(path, "rb") as stream:
            if os.name == "nt":
                import ctypes
                memory = (ctypes.c_ulonglong * 8)()
                memory[0] = ctypes.sizeof(memory)
                if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(memory)):
                    required = 2 * before[0][0] + 3 * (before[1] or (0,))[0]
                    if required + 256 * 1024**2 > memory[2]:
                        raise MemoryError("可用内存不足，已跳过数据库，请释放内存后更新索引")
            database = bytearray(before[0][0])
            if stream.readinto(database) != len(database):
                continue
        try:
            with open(wal_path, "rb") as stream:
                wal = stream.read()
        except FileNotFoundError:
            wal = b""
        if before == (_file_signature(path), _file_signature(wal_path)):
            break
    else:
        raise ValueError("会话数据库正在持续更新，请稍后再次更新索引")
    if not database.startswith(b"SQLite format 3\x00") or len(database) < 100:
        raise ValueError("不是可读取的普通 SQLite 数据库")
    if len(wal) >= 32:
        magic, version, page_size = struct.unpack_from(">III", wal)
        if magic not in (0x377F0682, 0x377F0683) or version != 3007000:
            raise ValueError("不支持的 SQLite WAL 格式")
        if page_size == 1:
            page_size = 65536
        if page_size < 512 or page_size > 65536 or page_size & (page_size - 1):
            raise ValueError("SQLite WAL 页面大小无效")
        little = magic == 0x377F0682
        checksum = _wal_checksum(wal[:24], little)
        if checksum != struct.unpack_from(">II", wal, 24):
            raise ValueError("SQLite WAL 文件头校验失败，请稍后重试")
        salt = wal[16:24]
        frames: list[tuple[int, int]] = []
        commit_frames, commit_size = 0, 0
        frame_size = 24 + page_size
        for offset in range(32, len(wal) - frame_size + 1, frame_size):
            page, size = struct.unpack_from(">II", wal, offset)
            if page == 0 or wal[offset + 8:offset + 16] != salt:
                break
            checksum = _wal_checksum(wal[offset:offset + 8], little, checksum)
            checksum = _wal_checksum(memoryview(wal)[offset + 24:offset + frame_size], little, checksum)
            if checksum != struct.unpack_from(">II", wal, offset + 16):
                break
            frames.append((page, offset + 24))
            if size:
                commit_frames, commit_size = len(frames), size
        for page, offset in frames[:commit_frames]:
            start = (page - 1) * page_size
            if start + page_size > len(database):
                database.extend(b"\x00" * (start + page_size - len(database)))
            database[start:start + page_size] = wal[offset:offset + page_size]
        if commit_size:
            del database[commit_size * page_size:]
    # In-memory deserialization must not try to find an on-disk WAL/SHM.
    database[18] = database[19] = 1
    return database


def _open_sqlite_snapshot(path: str) -> sqlite3.Connection:
    database = _sqlite_bytes(path)
    con = sqlite3.connect(":memory:")
    try:
        con.deserialize(database)
        con.execute("PRAGMA query_only=ON")
        con.execute("PRAGMA temp_store=MEMORY")
        con.row_factory = sqlite3.Row
        return con
    except Exception:
        con.close()
        raise


def _zcode(source: SourceFile) -> Iterator[Message]:
    con = _open_sqlite_snapshot(source.path)
    try:
        sessions = {str(row["id"]): row for row in con.execute("SELECT id,title,parent_id FROM session")}
        query = """SELECT m.id mid,m.session_id sid,m.data message_data,
                   m.time_created stamp,p.data part_data
                   FROM message m LEFT JOIN part p ON p.message_id=m.id
                   ORDER BY m.session_id,COALESCE(m.sequence,m.time_created),m.id,
                            COALESCE(p.sequence,p.time_created),p.id"""
        current: str | None = None
        sid = role = stamp = ""
        text_parts: list[str] = []

        def emit():
            session = sessions.get(sid)
            title = str(session["title"] or "ZCode 会话") if session else "ZCode 会话"
            child = bool(session["parent_id"]) if session else False
            if text_parts:
                yield Message(sid, title, role, "\n".join(text_parts), stamp,
                              child, f"会话 {sid} · message {current}")

        for row in con.execute(query):
            if row["mid"] != current:
                if current is not None:
                    yield from emit()
                current, sid = str(row["mid"]), str(row["sid"])
                metadata = json.loads(row["message_data"])
                role, stamp = _role(metadata.get("role")), _timestamp(row["stamp"])
                text_parts = []
            if not row["part_data"]:
                continue
            part = json.loads(row["part_data"])
            kind = part.get("type")
            if kind in ("text", None) and isinstance(part.get("text"), str):
                text_parts.append(part["text"])
        if current is not None:
            yield from emit()
    finally:
        con.close()


def _qwenwork(source):
    if source.format == "jsonl":
        yield from _transcript(source)
        return
    with contextlib.closing(_open_sqlite_snapshot(source.path)) as con:
        tables = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if {"session", "message", "part"} <= tables:
            session, message, part = "session", "message", "part"
        elif {"session_v2", "session_message", "session_part"} <= tables:
            session, message, part = "session_v2", "session_message", "session_part"
        else:
            raise ValueError("暂不支持此千问办公数据库结构，已保留原索引")

        def columns(table):
            return {r["name"] for r in con.execute(f"PRAGMA table_info({table})")}

        mc, pc, sc = columns(message), columns(part), columns(session)
        # All identifiers below are fixed constants, not values supplied by the DB.
        role = "m.type" if "type" in mc else "NULL"
        parent = "s.parent_id" if "parent_id" in sc else "NULL"
        order = "m.seq" if "seq" in mc else "m.time_created"
        piece = "p.ordinal" if "ordinal" in pc else "p.id"
        query = f"""SELECT m.id mid, m.session_id sid, m.time_created stamp,
                    m.data meta, {role} kind, s.title title, {parent} parent, p.data body
                    FROM {message} m JOIN {session} s ON m.session_id=s.id
                    LEFT JOIN {part} p ON p.message_id=m.id
                    ORDER BY m.session_id, {order}, m.id, {piece}"""
        import itertools
        for mid, group in itertools.groupby(con.execute(query), key=lambda r: r["mid"]):
            row = next(group)
            meta = json.loads(row["meta"])
            who = _role(meta.get("role") or row["kind"])
            if who not in ("user", "assistant"):
                continue
            chunks = []
            for entry in itertools.chain([row], group):
                if entry["body"] is None:
                    continue
                block = json.loads(entry["body"])
                if block.get("type") == "text" and not block.get("synthetic") and not block.get("ignored"):
                    chunks.append(_visible_text(block))
            text = "\n".join(chunks) if row["body"] is not None else _visible_text(meta.get("text") or meta.get("content"))
            if text.strip():
                sid = str(row["sid"])
                yield Message(sid, row["title"] or "千问办公会话", who, text,
                              _timestamp(row["stamp"]), bool(row["parent"]), f"会话 {sid} · message {mid}")


def _opencode(source: SourceFile) -> Iterator[Message]:
    with contextlib.closing(_open_sqlite_snapshot(source.path)) as con:
        query = """SELECT m.id, m.session_id, m.type, m.time_created, m.data,
                          s.title, s.parent_id
                   FROM session_message m JOIN session_v2 s ON s.id=m.session_id
                   WHERE m.type IN ('user', 'assistant')
                   ORDER BY m.session_id, m.seq, m.id"""
        for row in con.execute(query):
            data = json.loads(row["data"])
            if not isinstance(data, dict):
                continue
            role = row["type"]
            if role == "user":
                content = data.get("text")
            elif isinstance(parts := data.get("content"), list):
                content = "\n".join(
                    part["text"] for part in parts
                    if isinstance(part, dict) and part.get("type") == "text"
                    and isinstance(part.get("text"), str) and part["text"].strip()
                )
            else:
                continue
            if not isinstance(content, str) or not content.strip():
                continue
            sid = row["session_id"]
            yield Message(sid, row["title"] or "OpenCode 会话", role, content,
                          _timestamp(row["time_created"]), bool(row["parent_id"]),
                          f"会话 {sid} · message {row['id']}")


def _visible_text(content):
    if isinstance(content,str):
        return content
    if isinstance(content,dict):
        content=[content]
    return "\n".join(part["text"] for part in content
        if isinstance(part,dict) and part.get("type","text")=="text"
        and isinstance(part.get("text"),str) and not part.get("thought")) if isinstance(content,list) else ""


def _transcript(source):
    path=Path(source.path)
    child="subagents" in path.parts or path.stem.startswith("agent-")
    title=""
    for number,row in _rows(source.path):
        body=row.get("message")
        if not isinstance(body,dict) or row.get("isMeta"):
            continue
        role=body.get("role") or row.get("role") or row.get("type")
        if role not in ("assistant","user"):
            continue
        text=_visible_text(body.get("content"))
        if source.tool == "千问办公":
            text = dialogue_text(source.tool, role, text)
            if not text.strip():
                continue
        if role=="user" and source.tool=="Cursor":
            queries=re.findall(r"<user_query>(.*?)</user_query>",text,re.S)
            if queries:
                text="\n".join(queries).strip()
        if not text.strip():
            continue
        side=child or bool(row.get("isSidechain"))
        sid=str(row.get("sessionId") or path.stem)
        if side:
            sid=str(row.get("agentId") or path.stem)
        if role=="user" and not title:
            title=_title(text)
        yield Message(sid,title or source.tool+" 会话",role,text,_timestamp(row.get("timestamp")),side,f"第 {number} 行")


def _gemini(source):
    path=Path(source.path)
    sid=path.stem
    child="chats" in path.parent.parts and path.parent.name!="chats"
    messages={}
    if path.suffix==".json":
        data=json.loads(path.read_text("utf-8-sig"))
        sid=data.get("sessionId") or sid
        rows=enumerate(data["messages"],1)
    else:
        rows=_rows(source.path)
    for n,row in rows:
        if not isinstance(row,dict):
            continue
        if "$rewindTo" in row:
            ids=list(messages)
            if row["$rewindTo"] in messages:
                for mid in ids[ids.index(row["$rewindTo"]):]:
                    del messages[mid]
            continue
        if "$patch" in row:
            patch=row["$patch"]
            for change in patch.get("updates",[]):
                mid=change.get("id")
                if mid in messages and "content" in change:
                    messages[mid]["text"]=_visible_text(change["content"])
            for mid in patch.get("removeIds",[]):
                messages.pop(mid,None)
            if "orderIds" in patch:
                messages={mid:messages[mid] for mid in patch["orderIds"] if mid in messages}
            continue
        meta=row.get("$set",row)
        sid=meta.get("sessionId") or sid
        child=child or meta.get("kind")=="subagent"
        if row.get("type") not in ("gemini","user"):
            continue
        messages[row.get("id") or n]=dict(role="user" if row["type"]=="user" else "assistant",
            text=_visible_text(row.get("content")),timestamp=_timestamp(row.get("timestamp")),
            locator=f"messages[{n-1}]" if path.suffix==".json" else f"第 {n} 行")
    title=next((_title(m["text"]) for m in messages.values() if m["role"]=="user" and m["text"].strip()),"Gemini CLI 会话")
    for m in messages.values():
        if m["text"].strip():
            yield Message(str(sid),title,is_subagent=child,**m)


def iter_messages(source: SourceFile) -> Iterator[Message]:
    """Yield conversation text only."""
    adapters = {
        "千问办公": _qwenwork, "Claude Code": _transcript, "Cursor": _transcript, "Gemini CLI": _gemini,
        "WorkBuddy": _workbuddy, "Codex": _codex, "DSH": _dsh,
        "ZCode": _zcode, "Antigravity": _antigravity, "OpenCode": _opencode,
    }
    try:
        adapter = adapters[source.tool]
    except KeyError as exc:
        raise ValueError(f"不支持的来源：{source.tool}") from exc
    for message in adapter(source):
        if message.role in ("user", "assistant"):
            if source.tool in ("ZCode", "OpenCode") or (source.tool == "千问办公" and source.format == "sqlite"):
                message.text = dialogue_text(source.tool, message.role, message.text)
            if message.text.strip():
                yield message
