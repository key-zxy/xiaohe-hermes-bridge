"""Read-only Vikunja lookups for the paired, owner-authorized shared speaker."""

import asyncio
from datetime import date, datetime, timedelta, timezone
import html
import re
import unicodedata

SERVER = "vikunja"
TOOL = "tasks_list"
ORIGIN = "https://tasks.example.invalid/api/v2/mcp"
LIMIT = 4
FIELDS = ("title", "due_date", "done", "project.title")
DEADLINE = 9.0
READY = "任务服务暂时没有返回结果。"
BAD_QUERY = "任务关键词太长或格式不对，请简短地再说一次。"
BUSY = "上一次任务查找还没结束，请稍后再试。"
CHINA = timezone(timedelta(hours=8))
_SPACE = re.compile(r"\s+")
_HTML = re.compile(r"<[^>]{1,200}>")
_LINK = re.compile(r"(?:https?|file)://\S+", re.I)
_SECRET = re.compile(r"(?:密码|口令|密钥|令牌|token|password|secret|api.?key)\s*[:=：]\s*\S+", re.I)
_pending = None


class TaskReadError(Exception):
    """Fixed, speakable error; never contains connector exception text or a key."""


def _query(value):
    if type(value) is not str or len(value) > 72:
        raise TaskReadError(BAD_QUERY)
    text = unicodedata.normalize("NFKC", value)
    if len(text) > 72 or any(unicodedata.category(c).startswith("C") for c in text):
        raise TaskReadError(BAD_QUERY)
    if _LINK.search(text) or _SECRET.search(text):
        raise TaskReadError(BAD_QUERY)
    return _SPACE.sub(" ", text).strip()


def _args(query):
    args = {"fields": list(FIELDS), "page": 1, "per_page": LIMIT}
    if query:
        # Structured plain search value, never interpolated into Vikunja's query DSL.
        args["q"] = query
    else:
        args.update({"filter": "done = false", "sort_by": ["id"], "order_by": ["desc"]})
    return args


def _text(value, keep):
    if type(value) is not str:
        return None
    text = html.unescape(value[:keep * 6])
    text = _HTML.sub(" ", text)
    text = _LINK.sub(" ", text)
    text = _SECRET.sub(" [已隐藏] ", text)
    text = "".join(c if not unicodedata.category(c).startswith("C") else " " for c in text)
    return _SPACE.sub(" ", text).strip()[:keep] or None


def _due(value):
    if type(value) is not str or not 10 <= len(value) <= 38:
        return None
    try:
        if len(value) == 10:
            result = date.fromisoformat(value)
        else:
            stamp = datetime.fromisoformat(value)
            if stamp.tzinfo is None:
                return None
            result = stamp.astimezone(CHINA).date()
        return result.isoformat() if 1970 <= result.year <= 2200 else None
    except (ValueError, OverflowError):
        return None


def _clean(raw, *, pending):
    if type(raw) is not dict or type(raw.get("items")) is not list:
        raise TaskReadError(READY)
    items = []
    for value in raw["items"][:LIMIT]:
        if type(value) is not dict:
            continue
        title = _text(value.get("title"), 64)
        done = value.get("done")
        if not title or pending and done is not False:
            continue
        project = value.get("project")
        items.append({
            "title": title,
            "due": _due(value.get("due_date")),
            "done": done if type(done) is bool else None,
            "project": _text(project.get("title"), 40) if type(project) is dict else None,
        })
    return {"items": items}


def _provider(query):
    from hermes_cli.mcp_config import _get_mcp_servers, _resolve_mcp_server_config
    from tools.mcp.manager import _connect_server
    from tools.mcp.runtime import (
        _ensure_mcp_loop, _run_on_mcp_loop, _stop_mcp_loop_if_idle, capture_connected_servers,
    )

    configured = _get_mcp_servers().get(SERVER)
    if (type(configured) is not dict or configured.get("enabled", True) is not True
            or configured.get("command") or configured.get("oauth")):
        raise TaskReadError(READY)
    cfg = _resolve_mcp_server_config(configured)
    if cfg.get("url") != ORIGIN:
        raise TaskReadError(READY)
    # Only this already configured, strict HTTPS-only, non-interactive connector is used.
    cfg = dict(cfg, connect_timeout=4)
    args = _args(query)

    async def call():
        claimed = []
        server = None
        try:
            with capture_connected_servers(claimed):
                server = await asyncio.wait_for(_connect_server(SERVER, cfg), timeout=4)
            tool = next((item for item in server._tools if item.name == TOOL), None)
            schema = getattr(tool, "input_schema", None) or getattr(tool, "inputSchema", None)
            if (type(schema) is not dict or type(schema.get("properties")) is not dict
                    or not args.keys() <= schema["properties"].keys()):
                raise TaskReadError(READY)
            reply = await server.session.call_tool(TOOL, args, read_timeout_seconds=4)
            if getattr(reply, "is_error", None) is not False:
                raise TaskReadError(READY)
            raw = getattr(reply, "structured_content", None)
            return _clean(raw, pending=not query)
        finally:
            for surface in (claimed or ([server] if server is not None else [])):
                await surface.shutdown()

    _ensure_mcp_loop()
    try:
        return _run_on_mcp_loop(call(), timeout=DEADLINE)
    finally:
        _stop_mcp_loop_if_idle()


def _consume(task):
    if not task.cancelled():
        task.exception()


async def search(query: str) -> dict:
    """Keyword search, or most recent pending tasks for ''; never creates or edits a task."""
    global _pending
    keyword = _query(query)
    if _pending is not None and not _pending.done():
        raise TaskReadError(BUSY)
    _pending = asyncio.create_task(asyncio.to_thread(_provider, keyword))
    _pending.add_done_callback(_consume)
    try:
        return await asyncio.wait_for(asyncio.shield(_pending), timeout=DEADLINE)
    except TaskReadError:
        raise
    except Exception:
        raise TaskReadError(READY) from None
