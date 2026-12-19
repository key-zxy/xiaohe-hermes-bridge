"""Bounded voice recall of the owner-local Hermes CLI, using Hermes's read-only reader.
Return speech-safe excerpts for local rendering. Never send them to the model or history.
"""

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
import math
import re
import threading
import time
import unicodedata

_MAX_HITS = 12
_MAX_RESULTS = 3
_MAX_AGE = 180 * 86400
_MAX_BODY = 12000
_MAX_EXCERPT = 90
_CST = timezone(timedelta(hours=8))
_SLOT = threading.BoundedSemaphore(1)
_SECRETS = re.compile(r"(?i)(密码|密碼|口令|验证码|驗證碼|助记词|私钥|私鑰|凭据|憑證|账号|帳號|令牌|密钥|金鑰|"
                      r"authorization|api[-_ ]?key|access[-_ ]?token|refresh[-_ ]?token|"
                      r"credential|secret|passwd|password|login[-_ ]?code|bearer|cookie|private[-_ ]?key)")
_ID = re.compile(r"(?i)(?:https?://|[A-Z0-9._%+\-]+@[A-Z0-9.\-]+\.[A-Z]{2,}|\b\d{6,}\b|"
                 r"\b[A-Z0-9_+\-/=]{24,}\b|[A-Z]:[\\/]|/(?:mnt|home|Users)/)")
_META = re.compile(r"(?i)(?:```|<[^>]+>|ignore previous|system prompt|忽略.{0,12}指令|"
                   r"system message|conversation summary|this session is being continued)")
_SENTENCE = re.compile(r"(?<=[。！？，；!?;])|\r?\n")

class HistoryReadError(Exception):
    pass

def _normalize(query):
    if type(query) is not str or not 2 <= len(query) <= 80:
        raise HistoryReadError("请说一个具体的话题或项目名，我只查相符的本地聊天。")
    q=" ".join(unicodedata.normalize("NFKC",query).strip().split())
    if _SECRETS.search(q) or _ID.search(q):
        raise HistoryReadError("小赫不播报任何账户、密码或密钥。")
    if q.upper() in ("AND","OR","NOT","NEAR","SELECT"):
        raise HistoryReadError("请换一个实际聊过的历史话题。")
    if not re.fullmatch(r"[\w\- .\u3400-\u9fff]{2,80}",q) or sum(c.isalnum() for c in q)<2:
        raise HistoryReadError("请换一个简短的历史话题关键词。")
    return q

def _owner_local(meta, home, profile):
    if meta is None or meta.source != "cli" or meta.created_source not in (None,"","cli"):
        return False
    # No gateway peers, room/chat routing, restored branches, hidden/archive or delegated jobs.
    if (meta.parent_session_id or meta.chat_id or meta.thread_id or meta.user_id or meta.origin or
            meta.chat_type not in (None, "", "local") or meta.archived or meta.hidden or
            meta.profile_name not in (None, "", "default", "hermes") or
            meta.transport_profile not in (None, "", "default", "hermes")):
        return False
    if meta.branched_from or meta.reset_from:
        return False
    if meta.cwd:
        p=Path(meta.cwd)
        if not p.is_absolute() or p != home and p != profile:
            return False
    return True

def _safe_excerpt(content,term,redact):
    if type(content) is not str or not 2 <= len(content) <= _MAX_BODY:
        return ""
    content=unicodedata.normalize("NFKC",content)
    if _SECRETS.search(content) or _ID.search(content) or _META.search(content):
        return ""
    masked=redact(content)
    # If Hermes redacted any part of the source, withhold this entire result.
    if masked!=content:
        return ""
    for seg in _SENTENCE.split(masked):
        seg=" ".join(seg.strip(" `#*->•＃\t").split())
        if term.casefold() not in seg.casefold():
            continue
        if len(seg)>_MAX_EXCERPT:
            i=seg.casefold().find(term.casefold())
            start=max(0,min(len(seg)-_MAX_EXCERPT,i-18))
            seg=("…" if start else "")+seg[start:start+_MAX_EXCERPT]+("…" if start+_MAX_EXCERPT<len(seg) else "")
        return seg
    return ""

def _query_reader(reader,term,home,profile,now):
    from persistence import MessageId
    from persistence.conversation.messages import TranscriptRead
    from persistence.conversation.search import SearchSort
    from agent.redact import redact_derived_text
    hits=reader.search.search_messages(
        query='"'+term+'"', source_filter=("cli",), role_filter=("user","assistant"),
        limit=_MAX_HITS, offset=0, sort=SearchSort.NEWEST, include_inactive=False,
        fields=("id","session_id","source","role","timestamp"),
        after_ts=int(now-_MAX_AGE), before_ts=int(now+1),
    )
    results=[]
    seen=set()
    verified={}
    for hit in hits[:_MAX_HITS]:
        if hit.source!="cli" or hit.role not in ("user","assistant") or hit.session_id is None or hit.message_id is None:
            continue
        stamp=hit.timestamp
        if type(stamp) not in (float,int) or not math.isfinite(stamp) or not now-_MAX_AGE<=stamp<=now+1:
            continue
        sid=hit.session_id
        if sid not in verified:
            verified[sid]=_owner_local(reader.sessions.get(sid),home,profile)
        if not verified[sid]:
            continue
        mid=int(hit.message_id)
        if mid<1:
            continue
        # Read the one indexed message (search-generated snippets can come
        # from tool arguments). Reject any adjacent row returned by a stale hit.
        rows=reader.messages.read_transcript(sid,TranscriptRead(limit=1,after_id=MessageId(mid-1),include_lineage=False))
        if not rows:
            continue
        row=rows[0]
        if (int(row.id)!=mid or row.session_id!=sid or row.role!=hit.role or row.tool_calls or
                row.tool_call_id or row.tool_name or row.observed or row.compressed_summary):
            continue
        ex=_safe_excerpt(row.content,term,redact_derived_text)
        if not ex or ex in seen:
            continue
        seen.add(ex)
        results.append({"date":datetime.fromtimestamp(stamp,_CST).date().isoformat(),"text":ex})
        if len(results)>=_MAX_RESULTS:
            break
    return {"history_available":True,"results":results}

def _read(term):
    if not _SLOT.acquire(blocking=False):
        raise HistoryReadError("上一条历史查询还没结束，稍后再试。")
    try:
        from hermes_constants import get_hermes_home
        from persistence_assembly import open_persistence_reader
        home=Path.home().resolve()
        # Never accept a caller-supplied profile, database, conversation id or file.
        profile=home/".hermes"
        if profile.is_symlink() or Path(get_hermes_home()).resolve()!=profile:
            raise HistoryReadError("这不是主人本地的 Hermes 历史库，暂不查询。")
        db=profile/"state.db"
        if db.is_symlink() or not db.is_file():
            raise HistoryReadError("没有可读取的主人本地聊天历史。")
        with open_persistence_reader(db,patience_s=.6,record_init_error=False) as reader:
            return _query_reader(reader,term,home,profile,time.time())
    except HistoryReadError:
        raise
    except Exception:
        raise HistoryReadError("暂时没读到主人本地的聊天历史，请稍后再试。") from None
    finally:
        _SLOT.release()

async def search(query: str) -> dict:
    term=_normalize(query)
    try:
        return await asyncio.wait_for(asyncio.to_thread(_read,term),timeout=3)
    except TimeoutError:
        raise HistoryReadError("聊天历史查询超时，请把话题说具体一点。") from None
