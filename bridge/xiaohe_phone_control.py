"""Transport and permission boundary for the generic Android desktop's owner-only MCP."""
import asyncio
import contextlib
import json
import re
import os
import stat
import unicodedata

from xiaohe_control_bridge import ControlBridge, LIMIT, digest, encoded, secure_socket_path


PAGE_LIMIT = 8
MAX_PAGE_ID = 2147483645
WEATHER_MAX = 23
REFRESH = (2, 4, 8)
COMPONENTS = ("clock", "device")
REQUEST_ID = r"[A-Za-z0-9_-]{1,48}"
PHONE_OPS = frozenset({
    "list_pages", "create_page", "delete_page", "update_page", "set_startup_page",
    "list_weather_cities", "get_settings", "update_settings", "end_conversation",
})
EMPTY_OPS = frozenset({"list_pages", "list_weather_cities", "get_settings", "end_conversation"})


def phone_socket_path(env=None):
    path = secure_socket_path(env=env, variable="XIAOHE_PHONE_CONTROL_SOCKET", directory="xiaohe-phone-mcp")
    if path.resolve() == secure_socket_path(env=env).resolve():
        raise ValueError("Phone control socket must be separate from the LX04 socket")
    return path


def derive_pairing_keys(value):
    """Derive independent wire credentials; the xh1_ pairing key itself stays off the wire."""
    if not isinstance(value, str) or not re.fullmatch(r"xh1_[a-f0-9]{64}", value):
        raise ValueError("XIAOHE_PHONE_PAIRING_KEY must be xh1_ followed by 64 lowercase hexadecimal digits")
    raw = bytes.fromhex(value[4:])
    return digest(raw, "xiaohe-phone-v1/voice"), digest(raw, "xiaohe-phone-v1/control")


def configured_pairing(env):
    pairing = env.get("XIAOHE_PHONE_PAIRING_KEY")
    if not pairing:
        return None
    keys = derive_pairing_keys(pairing)
    if pairing[4:] in (env.get("LX04_TOKEN"), env.get("LX04_CONTROL_KEY")):
        raise ValueError("Generate a fresh phone pairing key rather than reusing an LX04 credential")
    return keys


def configured_control(env, voice_token):
    pair = configured_pairing(env)
    if pair is not None and pair[0] != voice_token:
        raise ValueError("Phone control and voice must use the same pairing configuration")
    key = pair[1] if pair is not None else env.get("XIAOHE_PHONE_CONTROL_KEY")
    if not key:
        return None, None
    if not re.fullmatch(r"[a-f0-9]{64}", key) or key in (
            voice_token, env.get("LX04_TOKEN"), env.get("LX04_CONTROL_KEY")):
        raise ValueError("XIAOHE_PHONE_CONTROL_KEY must be an independent random 64-character lowercase hex key")
    return ControlBridge(key, voice_token, allowed_ops=PHONE_OPS, validate_args=validate_phone_args), phone_socket_path(env)


def _int(value, low, high):
    return type(value) is int and low <= value <= high


def _title(value, limit=18):
    return (isinstance(value, str) and bool(value.strip()) and len(value) <= limit
            and all(c >= " " and c != "\x7f" and not 0xd800 <= ord(c) <= 0xdfff for c in value))


def _written_title(value):
    return _title(value) and all(unicodedata.category(c) not in ("Cc", "Cf") for c in value)


def _parts(value):
    return (isinstance(value, list) and 1 <= len(value) <= len(COMPONENTS)
            and all(x in COMPONENTS for x in value) and len(set(value)) == len(value))


def _brightness(value):
    return value is None or _int(value, 10, 100)


def _bool(value):
    return type(value) is bool


def _page_id(value):
    return _int(value, 1, MAX_PAGE_ID) and value != 3  # fixed settings panel, not part of the configurable deck


def _startup_id(value):
    return (type(value) is int and value == 0) or _page_id(value)


def _check(obj, required, optional=None, *, discard_extra=False):
    rules = required | (optional or {})
    if (not isinstance(obj, dict) or not required.keys() <= obj.keys()
            or (not discard_extra and not obj.keys() <= rules.keys())):
        raise ValueError("invalid phone control fields")
    clean = {k: obj[k] for k in rules.keys() & obj.keys()}
    if any(not rules[k](value) for k, value in clean.items()):
        raise ValueError("invalid phone control value")
    return clean


def validate_phone_args(op, args):
    if op in EMPTY_OPS:
        return _check(args, {})
    if op == "create_page":
        clean = _check(args, {"title": _written_title, "components": _parts},
                       {"request_id": lambda v: isinstance(v, str) and re.fullmatch(REQUEST_ID, v) is not None})
        clean["title"] = clean["title"].strip()
        return clean
    if op == "delete_page":
        return _check(args, {"id": _page_id})
    if op == "set_startup_page":
        return _check(args, {"id": _startup_id})
    if op == "update_page":
        clean = _check(args, {"id": _page_id}, {
            "title": _written_title, "enabled": _bool, "components": _parts,
            "weather_city_index": lambda v: _int(v, 0, WEATHER_MAX),
            "refresh_seconds": lambda v: type(v) is int and v in REFRESH,
            "position": lambda v: _int(v, 0, PAGE_LIMIT-1),
        })
        if len(clean) == 1:
            raise ValueError("empty page update")
        if "title" in clean:
            clean["title"] = clean["title"].strip()
        return clean
    if op == "update_settings":
        clean = _check(args, {}, {
            "play_wake_response": _bool, "window_brightness_percent": _brightness,
            "media_volume_percent": lambda v: _int(v, 0, 100),
        })
        if not clean:
            raise ValueError("empty settings update")
        return clean
    raise ValueError("unknown phone control")


def _page(obj, *, catalog=False):
    row = {"id": _page_id, "title": _title, "enabled": _bool, "components": _parts}
    index = {"position": lambda v: _int(v, 0, PAGE_LIMIT-1), "removable": _bool}
    return _check(obj, row | index if catalog else row, {
        "weather_city_index": lambda v: _int(v, 0, WEATHER_MAX),
        "refresh_seconds": lambda v: type(v) is int and v in REFRESH,
        "startup_page_id": _startup_id,
    } | ({} if catalog else index), discard_extra=True)


def project_result(op, obj):
    """Return only documented fields. Never relay arbitrary keys/device errors into Hermes."""
    if op in ("create_page", "update_page"):
        return _page(obj)
    if op == "list_pages":
        clean = _check(obj, {
            "startup_page_id": _startup_id,
            "pages": lambda v: isinstance(v, list) and len(v) <= PAGE_LIMIT,
            "components": lambda v: isinstance(v, list) and len(v) <= len(COMPONENTS),
            "fixed_pages": lambda v: isinstance(v, list) and len(v) <= 4 and all(_title(x, 24) for x in v),
        }, discard_extra=True)
        clean["pages"] = [_page(p, catalog=True) for p in clean["pages"]]
        clean["components"] = [_check(c, {"id": lambda v: v in COMPONENTS, "label": lambda v: _title(v, 24)},
                                      discard_extra=True) for c in clean["components"]]
        return clean
    if op == "delete_page":
        return _check(obj, {"removed_id": _page_id, "startup_page_id": _startup_id}, discard_extra=True)
    if op == "set_startup_page":
        return _check(obj, {"startup_page_id": _startup_id}, discard_extra=True)
    if op == "list_weather_cities":
        return _check(obj, {"cities": lambda v: isinstance(v, list) and 1 <= len(v) <= WEATHER_MAX+1
                            and all(_title(x, 24) for x in v)}, discard_extra=True)
    if op in ("get_settings", "update_settings"):
        return _check(obj, {
            "play_wake_response": _bool, "window_brightness_percent": _brightness,
            "media_volume_percent": lambda v: v is None or _int(v, 0, 100),
            "wake_audio_configured": _bool, "startup_page_id": _startup_id,
            "microphone_muted": _bool, "conversation_active": _bool,
        }, discard_extra=True)
    if op == "end_conversation":
        return _check(obj, {"end_requested": _bool}, discard_extra=True)
    raise ValueError("unknown phone control")


def _verify_socket(path):
    uid = os.getuid()
    for folder in (path.parent, path.parent.parent):
        info = folder.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != uid or info.st_mode & 0o077:
            raise PermissionError("Phone MCP requires private, owned runtime directories")
    info = path.lstat()
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != uid or info.st_mode & 0o077:
        raise PermissionError("Phone MCP requires a private, owned Unix socket")


async def local_rpc(op, args):
    path = phone_socket_path()
    _verify_socket(path)
    writer = None
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_unix_connection(str(path), limit=LIMIT), 2)
        writer.write(encoded({"op": op, "args": args}) + b"\n")
        await asyncio.wait_for(writer.drain(), 2)
        return json.loads(await asyncio.wait_for(reader.readline(), 10))
    finally:
        if writer is not None:
            writer.close()
            with contextlib.suppress(OSError, asyncio.TimeoutError):
                await asyncio.wait_for(writer.wait_closed(), 2)


ERRORS = {
    "invalid_request": "请求不在手机桌面工具范围内，或字段不符合定义。",
    "invalid_args": "手机拒绝了无效的字段值。请重新读取页面和组件列表。",
    "device_offline_or_not_paired": "手机未在线或未配对。请打开小赫桌面并检查连接设置中的配对。",
    "device_reply_missing_check_status_before_retry": "设备没有确认结果。先读取页面或设置核对实际状态，不要直接重试写入。",
    "bridge_unavailable": "手机 MCP 中继不可用。请检查本机私有 socket 与中继。写入如未确认，恢复连接后先读状态。",
    "built_in_use_hide": "这个页面是内置的，不能删除；可将它设为不启用。",
    "page_not_found": "页面不存在。请先重新读取页面清单。",
    "page_limit": "页面数量达到上限。可以先删除一个自建页。",
    "page_disabled": "页面未启用。请先启用再设为启动页。",
    "invalid_page": "页面不存在或未启用。请重新读取页面清单。",
    "invalid_position": "位置超出实际页面数。请按页面清单重新选择。",
    "built_in_components_locked": "不能修改内置页的标题或组件；可以新建自定义页。",
    "page_has_no_clock": "这个页面没有时间天气组件，不能配置城市。",
    "invalid_refresh_seconds": "设备刷新仅用于设备状态组件，可设为 2、4 或 8 秒。",
    "volume_unavailable": "此设备的媒体音量不能由小赫调整。",
    "device_action_failed": "手机没有完成操作，请先读取最新状态。",
}


async def call_phone_tool(op, args, *, send=None):
    """Return structured data or a bounded user-facing error; never echo raw device errors."""
    try:
        clean = validate_phone_args(op, args)
    except (ValueError, TypeError):
        return {"ok": False, "error": "invalid_request", "message": ERRORS["invalid_request"]}
    try:
        reply = await (local_rpc if send is None else send)(op, clean)
    except (AttributeError, ValueError, OSError, RuntimeError, asyncio.TimeoutError):
        code = "bridge_unavailable"
    else:
        if not isinstance(reply, dict) or type(reply.get("ok")) is not bool:
            code = "device_reply_missing_check_status_before_retry"
        elif reply["ok"]:
            try:
                return {"ok": True, "result": project_result(op, reply.get("result"))}
            except (TypeError, ValueError):
                code = "device_reply_missing_check_status_before_retry"
        else:
            error = reply.get("error")
            code = error if isinstance(error, str) and error in ERRORS else "device_action_failed"
    return {"ok": False, "error": code, "message": ERRORS[code]}
