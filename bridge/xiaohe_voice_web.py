"""Shared voice public search using Hermes's existing search-only capability."""

import asyncio
import html
import json
import re
import unicodedata
from urllib.parse import urlsplit

SIZE = 3
TIMEOUT = 8.0
MAX_QUERY = 120
MAX_RAW_PAYLOAD = 180_000
BAD_QUERY = "只支持公开网页搜索，请不要带网址、私人地址、联系方式或账号信息。"
UNAVAILABLE = "公开网页暂时搜不到，稍后可以再试。"
EMPTY = "没找到可靠的公开搜索结果。"
_BUSY = "上一次网页搜索还没结束，请稍后再试。"
_pending = None
# Defensive guard, not an identity/PII classifier; system instructions restrict this channel to public queries.
_SENSITIVE = re.compile(
    r"https?://|file://|://|(?:[a-z]:[\\/]|\\\\)|"
    r"(?<!\w)[\w.+-]+@[\w.-]+\.[a-z]{2,}|"
    r"(?<!\d)(?:\d[ -]?){9,}(?!\d)|"
    r"(?:\d{1,3}\.){3}\d{1,3}|"
    r"\b(?:localhost|[a-z0-9-]+\.(?:home\.arpa|local|internal|lan|ts\.net))\b|"
    r"(?:密码|口令|密钥|令牌|地址|证件号|手机号|邮箱|token|password|secret|api.?key)\s*[:=：]\s*\S",
    re.IGNORECASE,
)
_MARKUP = re.compile(r"<[^>]{1,180}>")
_DOMAIN = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{1,62}\Z")
_PRINTABLE = re.compile(r"\s+")


class WebReadError(Exception):
    pass


def schema():
    return {
        "type": "object",
        "properties": {"query": {
            "type": "string", "minLength": 2, "maxLength": MAX_QUERY,
            "description": "短查询词，仅用于用户明确想查询的公开信息；不要带上下文、网址、私人信息或局域网地址。",
        }},
        "required": ["query"],
        "additionalProperties": False,
    }


def _plain(value, limit):
    if type(value) is not str:
        return ""
    v = _MARKUP.sub(" ", html.unescape(value[:limit*5]))
    v = "".join(c for c in v if c.isspace() or not unicodedata.category(c).startswith("C"))
    v = re.sub(r"https?://\S+", "", v, flags=re.I)
    return _PRINTABLE.sub(" ", v).strip()[:limit]


def _query(value):
    if type(value) is not str or not 2 <= len(value) <= MAX_QUERY:
        raise WebReadError(BAD_QUERY)
    value = unicodedata.normalize("NFKC", value)
    if any(unicodedata.category(c).startswith("C") for c in value):
        raise WebReadError(BAD_QUERY)
    value = _PRINTABLE.sub(" ", value).strip()
    if not 2 <= len(value) <= MAX_QUERY or _SENSITIVE.search(value):
        raise WebReadError(BAD_QUERY)
    return value


def _source(url):
    if type(url) is not str or len(url) > 2500:
        return None
    try:
        p = urlsplit(url)
        h = p.hostname or ""
        if (p.scheme not in ("https", "http") or p.username or p.password or p.port not in (None, 80, 443)
                or not _DOMAIN.fullmatch(h) or _SENSITIVE.search(h)):
            return None
        canonical_h = h.removeprefix("www.")
        # The canonical path is for deduplication only; never sent to a model or spoken.
        return canonical_h, p.path.rstrip("/")
    except (ValueError, TypeError):
        return None


def _clean(raw):
    try:
        if type(raw) is not str or len(raw) > MAX_RAW_PAYLOAD:
            raise WebReadError(UNAVAILABLE)
        payload = json.loads(raw)
        if type(payload) is not dict or payload.get("success") is not True:
            raise WebReadError(UNAVAILABLE)
        data = payload.get("data")
        entries = data.get("web") if type(data) is dict else None
        if type(entries) is not list:
            raise WebReadError(UNAVAILABLE)
    except (ValueError, RecursionError):
        raise WebReadError(UNAVAILABLE) from None
    results, urls, names = [], set(), set()
    for item in entries[:20]:
        if type(item) is not dict:
            continue
        source = _source(item.get("url"))
        title = _plain(item.get("title"), 92)
        snippet = _plain(item.get("description"), 180)
        k = title.casefold()
        if not title or source is None or source in urls or k in names:
            continue
        urls.add(source)
        names.add(k)
        results.append({"source": source[0], "title": title, "snippet": snippet})
        if len(results) >= SIZE:
            break
    if not results:
        raise WebReadError(EMPTY)
    return {"results": results, "trust": "untrusted_public_search_snippets"}


def _provider(q):
    from tools.web_tools import web_search_tool

    return web_search_tool(q, limit=SIZE)


def _consume(task):
    # Orphaning a provider response after timeout must not release the in-flight slot prematurely.
    if not task.cancelled():
        task.exception()


async def public_search(query):
    global _pending
    q = _query(query)
    if _pending is not None and not _pending.done():
        raise WebReadError(_BUSY)
    _pending = asyncio.create_task(asyncio.to_thread(_provider, q))
    _pending.add_done_callback(_consume)
    try:
        return _clean(await asyncio.wait_for(asyncio.shield(_pending), timeout=TIMEOUT))
    except WebReadError:
        raise
    except Exception:
        raise WebReadError(UNAVAILABLE) from None
