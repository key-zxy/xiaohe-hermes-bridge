"""Enforce the shared Xiaohe speaker's tool boundary independently of its model."""
from dataclasses import dataclass
import asyncio
import json
import re

import xiaohe_voice_public as public
import xiaohe_voice_web as web

TOOL_OPS = {
    "xiaohe_web_search": "web_search",
    "xiaohe_public_clock": "clock",
    "xiaohe_public_weather": "current_weather",
    "xiaohe_get_connection": "connection",
    "xiaohe_get_status": "status",
    "xiaohe_get_settings": "get_settings",
    "xiaohe_list_weather_cities": "weather_cities",
    "xiaohe_end_conversation": "end",
    "xiaohe_set_media_volume": "set_media_volume",
    "xiaohe_set_brightness": "set_brightness",
}

TOOL_DESCRIPTIONS = {
    "xiaohe_web_search": "当用户明确说想上网查，或查询需要新近来源的公开信息时，使用 Hermes 的公开网页搜索；不读取网页原文、私有账户、室内信息或内网。",
    "xiaohe_public_clock": "查询当前北京时间、日期和星期。",
    "xiaohe_public_weather": "查询指定城市的当前天气，不是天气预报。未指定则读取音箱已设置的城市。",
    "xiaohe_get_connection": "查询语音桥和本机设备控制连接是否在线；不代表其他家庭服务状态。",
    "xiaohe_get_status": "读取当前这台小赫音箱的状态、CPU、内存、储存和温度。部分指标可能不可用。",
    "xiaohe_get_settings": "读取当前这台小赫的设置：媒体音量、桌面亮度、天气城市、开机页、麦克风静音和对话状态。",
    "xiaohe_list_weather_cities": "读取小赫支持的天气城市，不会更改设置。",
    "xiaohe_end_conversation": "仅结束用户明确要求结束的当前小赫语音对话。不要把提问、否定、引用或假设当成指令。",
    "xiaohe_set_media_volume": "仅当用户明确要求调整时修改媒体音量。percent 为 0–100；relative_points 为非零的 -30 到 30 个百分点。二选一，另一个字段填 null。提高 10 个百分点用 relative_points: 10。",
    "xiaohe_set_brightness": "仅当用户明确要求调整时修改小赫窗口亮度，不改系统亮度。percent 为 10–100 或 null（恢复跟随系统）；relative_points 为非零的 -30 到 30 个百分点。相对调整时 percent 必须为 null。两值都为 null 仅用于用户要求恢复默认。",
}
NO_ARGS = {"type": "object", "properties": {}, "required": [], "additionalProperties": False}


def parameters(op):
    if op == "web_search":
        return web.schema()
    if op == "current_weather":
        return public.weather_args_schema()
    if op not in ("set_media_volume", "set_brightness"):
        return dict(NO_ARGS)
    return {
        "type": "object",
        "properties": {
            "percent": {"type": ["integer", "null"], "minimum": 10 if op == "set_brightness" else 0, "maximum": 100},
            "relative_points": {"type": ["integer", "null"], "minimum": -30, "maximum": 30},
        },
        "required": ["percent", "relative_points"],
        "additionalProperties": False,
    }


TOOLS = [
    {"type": "function", "function": {"name": name, "description": TOOL_DESCRIPTIONS[name], "parameters": parameters(op)}}
    for name, op in TOOL_OPS.items()
]


@dataclass(frozen=True)
class DispatchResult:
    ok: bool
    end: bool = False
    data: dict | None = None
    error: str | None = None

    def as_tool_content(self):
        obj = {"ok": self.ok}
        if self.ok:
            obj.update(self.data or {})
        else:
            obj["error"] = self.error
        return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def error(code):
    return DispatchResult(False, error=code)


def _unique(pairs):
    obj = {}
    for k, v in pairs:
        if k in obj:
            raise ValueError("duplicate")
        obj[k] = v
    return obj


def _no_constant(_):
    raise ValueError("unexpected numeric constant")


def _arguments(raw):
    if type(raw) is not str or len(raw) > 512:
        raise ValueError("arguments must be a small JSON object")
    data = json.loads(raw, object_pairs_hook=_unique, parse_constant=_no_constant)
    if type(data) is not dict:
        raise ValueError("arguments must be an object")
    return data


def _int(value, low=0, high=100):
    return type(value) is int and low <= value <= high


def _label(value):
    return value if type(value) is str and re.fullmatch(r"[\u4e00-\u9fff]{1,12}", value) else None


def _read(data, keys, low=0, high=100):
    return {key: data[key] if _int(data.get(key), low, high) else None for key in keys}


def _settings(data):
    retain = _read(data, ("media_volume_percent",))
    retain["brightness_percent"] = data["brightness_percent"] if _int(data.get("brightness_percent"), 10) else None
    retain["brightness_follows_system"] = "brightness_percent" in data and data["brightness_percent"] is None
    retain["brightness_scope"] = "app_window"
    for k in ("microphone_muted", "conversation_active", "brightness_active"):
        v = data.get(k)
        retain[k] = v if type(v) is bool else None
    v = data.get("startup_page")
    retain["startup_page"] = v if type(v) is str and v in ("xiaohe", "clock", "device") else None
    retain["weather_city"] = _label(data.get("weather_city"))
    return retain


def _sanitize(op, data):
    if op == "weather_cities":
        cities = data.get("cities")
        if type(cities) is not list:
            return {"cities": []}
        return {"cities": [v for c in cities[1:25] if (v := _label(c)) is not None]}
    if op == "get_settings":
        return _settings(data)
    if op == "status":
        keep = _settings(data)
        keep.update(_read(data, ("cpu_percent", "memory_percent", "storage_percent")))
        keep.update(_read(data, ("uptime_seconds",), high=10_000_000_000))
        src = data.get("cpu_source")
        keep["cpu_scope"] = ("device" if src.startswith("系统负载") else "app") if type(src) is str and keep["cpu_percent"] is not None else None
        t = data.get("temperature")
        m = re.fullmatch(r"(-?[0-9]{1,3})\s*°C", t) if type(t) is str else None
        keep["cpu_temperature_celsius"] = int(m[1]) if m and -20 <= int(m[1]) <= 125 else None
        return keep
    if op == "set_media_volume":
        return _read(data, ("media_volume_percent",))
    if op == "set_brightness":
        return {k: v for k, v in _settings(data).items() if k.startswith("brightness_")}
    raise ValueError("unexpected op")


async def _request(device, op, args):
    reply = await asyncio.wait_for(device.call(op, args), timeout=7.5)
    if type(reply) is dict and reply.get("ok") is True and type(reply.get("result")) is dict:
        return reply["result"]
    return None


async def dispatch(bridge, name, raw_arguments):
    """Models may propose only one tool per turn; this dispatch never authorizes another tool."""
    op = TOOL_OPS.get(name) if type(name) is str else None
    if op is None:
        return error("tool_not_allowed")
    try:
        args = _arguments(raw_arguments)
    except (ValueError, RecursionError):
        return error("invalid_arguments")
    if op == "web_search":
        if set(args) != {"query"}:
            return error("invalid_arguments")
        try:
            return DispatchResult(True, data=await web.public_search(args["query"]))
        except web.WebReadError as exc:
            return error(str(exc))
    if op in ("clock", "connection", "current_weather"):
        if op == "clock" and not args:
            return DispatchResult(True, data=public.china_clock())
        device = getattr(bridge, "device", None)
        connected = device is not None and not device.done.is_set()
        if op == "connection" and not args:
            return DispatchResult(True, data={"voice_relay_running": True, "device_control_connected": connected})
        if op != "current_weather" or not set(args) <= {"city"}:
            return error("invalid_arguments")
        city = args.get("city")
        if city is None:
            if not connected:
                return error("音箱未连接，无法确认默认城市。你可以直接说城市名。")
            try:
                current = await _request(device, "get_settings", {})
            except (OSError, ValueError, AttributeError, TypeError, asyncio.TimeoutError, asyncio.IncompleteReadError):
                current = None
            city = (current or {}).get("weather_city")
            if type(city) is not str or city not in public.CITIES:
                return error("没读到音箱设置的天气城市，请告诉我城市名。")
        try:
            return DispatchResult(True, data=await public.current_weather(city))
        except public.PublicReadError as e:
            return error(str(e))
    write = op in ("set_media_volume", "set_brightness")
    value = relative = None
    if write:
        # Accept canonical schema and a percent-only form, handy for providers omitting optional nulls.
        if set(args) not in ({"percent"}, {"percent", "relative_points"}, {"relative_points"}):
            return error("invalid_arguments")
        value, relative = args.get("percent"), args.get("relative_points")
        floor = 10 if op == "set_brightness" else 0
        if relative is not None:
            if value is not None or not _int(relative, -30, 30) or relative == 0:
                return error("invalid_arguments")
        elif value is None:
            if op != "set_brightness" or "percent" not in args:
                return error("invalid_arguments")
        elif not _int(value, floor):
            return error("invalid_arguments")
    elif args:
        return error("invalid_arguments")
    if op == "end":
        return DispatchResult(True, end=True, data={"end_current_conversation": True})
    device = bridge.device if bridge is not None else None
    if device is None or device.done.is_set():
        return error("device_offline_or_not_paired")
    attempted_write = False
    try:
        if relative is not None:
            current = await _request(device, "get_settings", {})
            if current is None:
                return error("status_unavailable")
            key = "media_volume_percent" if op == "set_media_volume" else "brightness_percent"
            if not _int(current.get(key), floor):
                return error("brightness_follows_system_ask_absolute" if key == "brightness_percent" else "status_unavailable")
            value = max(floor, min(100, current[key] + relative))
        attempted_write = write
        data = await _request(device, op, {"percent": value} if write else {})
        if data is None:
            return error("outcome_uncertain_check_status_no_retry" if write else "device_query_failed")
        result = _sanitize(op, data)
        if op == "set_media_volume" and result["media_volume_percent"] is None:
            return error("outcome_uncertain_check_status_no_retry")
        if op == "set_brightness" and not (result["brightness_percent"] is not None or (value is None and result["brightness_follows_system"])):
            return error("outcome_uncertain_check_status_no_retry")
        return DispatchResult(True, data=result)
    except (OSError, ValueError, AttributeError, TypeError, asyncio.TimeoutError, asyncio.IncompleteReadError):
        return error("outcome_uncertain_check_status_no_retry" if attempted_write else "device_query_failed")
