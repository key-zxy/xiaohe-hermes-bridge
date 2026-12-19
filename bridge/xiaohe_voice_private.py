"""Only the three read sources explicitly authorized for the physical speaker."""
import asyncio
import importlib
import io
import re
import threading
import unicodedata
import wave
from pathlib import Path

from xiaohe_voice_dispatch import _arguments

PRIVATE_NAMES = {
    "xiaohe_read_tasks": ("任务", "xiaohe_voice_tasks", "search", "items"),
    "xiaohe_read_history": ("会话历史", "xiaohe_voice_history", "search", "results"),
    "xiaohe_recall_memory": ("记忆", "xiaohe_voice_memory", "recall_memory", "memories"),
}

_DESCR = {
    "xiaohe_read_tasks": "只查已授权的 Vikunja 任务。query 是主题；没有主题且想看未完成概况时传空字符串。不能创建、完成或更改任务。",
    "xiaohe_read_history": "只查已授权的本机主 Hermes 的个人历史对话。query 必须是具体主题。不能访问其他用户或通用文件。",
    "xiaohe_recall_memory": "只查已授权的主账号 Hindsight 记忆。query 必须是具体回忆主题。不会新增或修改记忆。",
}
TOOLS = [
    {"type": "function", "function": {
        "name": name, "description": _DESCR[name],
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string", "minLength": 0 if name == "xiaohe_read_tasks" else 2,
                      "maxLength": 120},
        }, "required": ["query"], "additionalProperties": False},
    }} for name in PRIVATE_NAMES
]

# Defense in depth: do not speak secrets or use the speaker as a credential oracle.
_BLOCK = re.compile(
    r"(?:api[ _-]*key|access[ _-]*token|\btoken\b|credential|authorization|bearer|pass(?:word|phrase)|secret|"
    r"(?:密钥|密码|令牌|验证码|身份证|银行卡号)|"
    r"(?:\bsk-[A-Za-z0-9_-]{8,}\b)|(?:-----BEGIN)|"
    r"(?:https?://\S+)|(?:[a-z]:[\\/]|\\\\)|"
    r"(?<!\w)[\w.+-]+@[\w.-]+\.[a-z]{2,}|"
    r"(?<!\d)(?:\d[ -]?){10,}(?!\d)|"
    r"(?<![A-Za-z0-9_-])[A-Za-z0-9_-]{26,}(?![A-Za-z0-9_-]))",
    re.I,
)
_SPACE = re.compile(r"\s+")
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}\Z")
_TTS_LOCK = threading.Lock()
_VOICE = None

def safe_text(value, size=90):
    if type(value) is not str or len(value)>4000:
        return ""
    value=unicodedata.normalize("NFKC", value)
    out=[]
    for line in value.splitlines():
        if _BLOCK.search(line):
            continue
        line=_SPACE.sub(" ", "".join(x for x in line if not unicodedata.category(x).startswith("C"))).strip()
        if line:
            out.append(line)
    return " ".join(out)[:size]

def valid_date(value):
    if type(value) is not str or not _DATE.fullmatch(value):
        return ""
    from datetime import date
    try:
        d=date.fromisoformat(value)
        return f"{d.month}月{d.day}日"
    except ValueError:
        return ""

def render(name,d):
    label, module, method, field = PRIVATE_NAMES[name]
    if type(d) is not dict or d.get("error") or d.get("history_available") is False:
        return f"暂时查不了{label}。"
    entries=d.get(field)
    if not isinstance(entries,list):
        return f"暂时查不了{label}。"
    if not entries:
        return f"没有查到匹配的{label}。"
    out=[]
    for v in entries[:3]:
        if type(v) is not dict:
            continue
        if name=="xiaohe_read_tasks":
            title=safe_text(v.get("title"),60)
            if not title:
                continue
            due=valid_date((v.get("due") or "")[:10]) if type(v.get("due")) is str else ""
            status="，已完成" if v.get("done") is True else "，未完成" if v.get("done") is False else ""
            out.append(title+(f"，截止{due}" if due else "")+status)
        else:
            line=safe_text(v.get("text"),88)
            if line:
                when=valid_date(v.get("date")) if name=="xiaohe_read_history" else ""
                out.append((when+"，" if when else "")+line)
    if not out:
        return f"查到了{label}，但没有适合播报的片段。"
    return (f"找到{len(out)}条{label}。"+"。".join(f"第{i}条，{line.rstrip('。')}" for i,line in enumerate(out,1)))[:240]+"。"

async def private_reply(name, raw):
    label,module,method,field=PRIVATE_NAMES[name]
    try:
        args=_arguments(raw)
        q=args.get("query")
        if set(args)!={"query"} or type(q) is not str or len(q)>120:
            return "没听清查询主题，请再说一次。"
        nq=unicodedata.normalize("NFKC",q)
        if any(unicodedata.category(c).startswith("C") for c in nq) or _BLOCK.search(nq):
            return "音箱不查询或播报账号凭据。"
        q=_SPACE.sub(" ",nq).strip()
        if len(q)>120 or (len(q)<2 and name!="xiaohe_read_tasks"):
            return f"请说一下想查哪方面的{label}。"
        result=await asyncio.wait_for(getattr(importlib.import_module(module),method)(q),10)
        return render(name,result)
    except Exception:
        return f"暂时查不了{label}，稍后可以再试。"

def synthesize_private(text):
    """Private result never goes through the configured cloud/chat provider."""
    global _VOICE
    if type(text) is not str or not 1<=len(text)<=260:
        raise ValueError("private speech length")
    base=Path.home()/".hermes/cache/piper-voices"
    model=base/"zh_CN-huayan-medium.onnx"
    config=Path(str(model)+".json")
    if not model.is_file() or not config.is_file():
        raise RuntimeError("offline voice not installed")
    from piper.voice import PiperVoice
    with _TTS_LOCK:
        if _VOICE is None:
            _VOICE=PiperVoice.load(str(model),config_path=str(config),use_cuda=False)
        out=io.BytesIO()
        with wave.open(out,"wb") as w:
            _VOICE.synthesize_wav(text,w)
        return out.getvalue()
