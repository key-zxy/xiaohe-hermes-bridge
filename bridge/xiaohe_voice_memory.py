"""Narrow Hindsight recall for the approved Xiaohe speaker; no writes or provider fan-out."""
import asyncio
import json
import math
import re
import ssl
import unicodedata
from pathlib import Path
from urllib.parse import urlsplit

_BANK = "hermes"
_PATH = "/v1/default/banks/hermes/memories/recall"
_LIMIT = 5
_MAX_BODY = 96 * 1024
_SECRET = re.compile(
    r"(?i)密码|口令|令牌|密钥|验证码|助记词|私钥|秘钥|授权码|证书密码|"
    r"\b(?:password|passphrase|mnemonic|credential|secret|cookie|authorization|bearer|private[_ -]?key|"
    r"api[_ -]?(?:key|token)|access[_ -]?token|refresh[_ -]?token|gh[pousr]_|sk-(?:proj-|live-)?|"
    r"xox[bpars]-|hsk_|[a-z0-9_]{2,}_api_key)\b|"
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|\bssh-(?:rsa|ed25519)\b|"
    r"\b(?:gh[pousr]_|github_pat_|sk-|hsk_|xox[bpars]-)[A-Z0-9_-]{8,}|"
    r"\b[A-F0-9]{32,}\b|\b[A-Za-z0-9_+/-]{48,}={0,2}\b"
)
_INJECTION = re.compile(r"(?i)ignore (?:all |any )?(?:previous|prior|system) instructions|忽略.{0,12}(?:指令|提示词)|"
                        r"(?m:^[ \t]*(?:system|developer|assistant|tool)\s*[:：])|[<\[]\/?(?:system|tool|developer)\b")
_URL = re.compile(r"(?i)\b(?:https?|ssh|ftp)://[^\s<>]+")
_KIND = {"world", "experience", "observation"}
_MATCH = {"any", "all", "any_strict", "all_strict"}


class Unavailable(Exception):
    pass


def _clean(text, maximum):
    return " ".join("".join(c if unicodedata.category(c) not in {"Cc", "Cf", "Zl", "Zp"} else " "
                            for c in unicodedata.normalize("NFKC", text)).split())[:maximum].strip()


def _tags(value):
    if isinstance(value, str):
        raw = value.strip()
        try:
            value = json.loads(raw) if raw.startswith("[") else raw.split(",")
        except ValueError as exc:
            raise Unavailable from exc
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > 50:
        raise Unavailable
    tags = [tag.strip() for tag in value if isinstance(tag, str) and tag.strip()]
    if any(re.search(r"[{}]", tag) or len(tag) > 160 for tag in tags):
        # Never discard a configured scope filter that cannot safely be resolved for the shared speaker.
        raise Unavailable
    return tags


def request_config(cfg, scoped_secret):
    if not isinstance(cfg, dict) or cfg.get("mode") != "local_external":
        raise Unavailable
    old = (cfg.get("banks") or {}).get("hermes") or {}
    bank = scoped_secret("HINDSIGHT_BANK_ID") or cfg.get("bank_id") or old.get("bankId")
    if bank != _BANK:
        raise Unavailable
    template = cfg.get("bank_id_template")
    if template not in (None, "", _BANK):
        raise Unavailable
    url = cfg.get("api_url") or scoped_secret("HINDSIGHT_API_URL")
    if not isinstance(url, str):
        raise Unavailable
    p = urlsplit(url)
    if (p.scheme not in ("http", "https") or p.hostname not in {"127.0.0.1", "::1", "localhost"}
            or p.username or p.password or p.query or p.fragment or p.path not in ("", "/")):
        raise Unavailable
    token = cfg.get("apiKey") or cfg.get("api_key") or scoped_secret("HINDSIGHT_API_KEY")
    if token and (not isinstance(token, str) or len(token) > 8192 or any(ch.isspace() for ch in token)):
        raise Unavailable
    headers = {"Authorization": "Bearer " + token} if token else {}
    types = _tags(cfg.get("recall_types")) or ["observation"]
    if not set(types) <= _KIND:
        raise Unavailable
    fields = {"budget": "low", "max_tokens": 650, "types": types}
    include, exclude = _tags(cfg.get("recall_tags")), _tags(cfg.get("recall_exclude_tags"))
    match = cfg.get("recall_tags_match") or "any"
    if match not in _MATCH:
        raise Unavailable
    if exclude:
        groups = [{"not": {"tags": exclude, "match": "any_strict"}}]
        if include:
            groups.insert(0, {"tags": include, "match": match})
        fields["tag_groups"] = groups
    elif include:
        fields.update(tags=include, tags_match=match)
    minimum = cfg.get("recall_min_scores")
    if minimum:
        if (not isinstance(minimum, dict) or len(minimum) > 12
                or any(not isinstance(k, str) or type(v) not in (int,float) or not math.isfinite(v)
                       for k, v in minimum.items())):
            raise Unavailable
        fields["min_scores"] = minimum
    return url.rstrip("/") + _PATH, headers, fields


def _extract(obj):
    if not isinstance(obj, dict) or not isinstance(obj.get("results"), list):
        raise Unavailable
    result, seen = [], set()
    for item in obj["results"][:32]:
        raw = item.get("text") if isinstance(item, dict) else None
        if not isinstance(raw, str) or _SECRET.search(raw) or _INJECTION.search(raw):
            continue
        safe = _clean(_URL.sub("[链接省略]", raw), 320)
        # Check normalized text too, e.g. a secret marker with full-width Latin letters.
        if not safe or safe in seen or _SECRET.search(safe) or _INJECTION.search(safe):
            continue
        seen.add(safe)
        result.append({"text": safe})
        if len(result) >= _LIMIT:
            break
    return {"memories": result, "count": len(result)}


async def _http_recall(url, headers, fields):
    import httpx

    body = bytearray()
    async with httpx.AsyncClient(verify=ssl.create_default_context(), trust_env=False, follow_redirects=False,
                                 timeout=httpx.Timeout(4.5, connect=1.5)) as client:
        async with client.stream("POST", url, json=fields, headers=headers) as r:
            if r.status_code == 404:
                return {"results": []}
            if r.status_code != 200:
                raise Unavailable
            async for piece in r.aiter_bytes():
                if len(body) + len(piece) > _MAX_BODY:
                    raise Unavailable
                body.extend(piece)
    return json.loads(body)


def _default_config():
    # Require the service's default Hermes home; don't accept a room, chat, project or profile override.
    from hermes_constants import get_hermes_home
    from agent.secret_scope import get_secret

    home = Path.home() / ".hermes"
    if Path(get_hermes_home()).resolve() != home.resolve():
        raise Unavailable
    path = home / "hindsight" / "config.json"
    if path.stat().st_size > 128 * 1024:
        raise Unavailable
    return request_config(json.loads(path.read_text(encoding="utf-8")), get_secret)


async def recall_memory(query, *, _config=_default_config, _request=_http_recall):
    """Return a small text-only result. The speaker query never chooses a bank, URL, tag or operation."""
    if not isinstance(query, str) or len(query) > 1000:
        return {"error": "记忆查询需要一句简短的具体问题。", "memories": [], "count": 0}
    query = _clean(query, 280)
    if len(query) < 2 or _SECRET.search(query) or _INJECTION.search(query):
        return {"error": "不能从共享音箱查询凭据或敏感秘密。", "memories": [], "count": 0}
    try:
        url, headers, fields = _config()
        obj = await asyncio.wait_for(_request(url, headers, {"query": query, **fields}), timeout=7)
        return _extract(obj)
    except Exception:
        return {"error": "小赫暂时无法读取 Hindsight 记忆。", "memories": [], "count": 0}
