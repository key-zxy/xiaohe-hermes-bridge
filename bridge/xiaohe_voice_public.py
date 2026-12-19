"""Small read-only voice services; no file, terminal, proxy, or caller-supplied URL."""
from datetime import datetime, timedelta, timezone
import asyncio
import json
import math
import time
from types import MappingProxyType

CHINA = timezone(timedelta(hours=8), "北京时间")
WEATHER_URL = "https://api.open-meteo.com/v1/forecast"
# Stable public city centres from the desktop's Weather.java, never device location.
CITIES = MappingProxyType({
    "苏州":"31.2989,120.5853", "上海":"31.2304,121.4737", "北京":"39.9042,116.4074",
    "杭州":"30.2741,120.1551", "南京":"32.0603,118.7969", "广州":"23.1291,113.2644",
    "深圳":"22.5431,114.0579", "成都":"30.5728,104.0668", "武汉":"30.5928,114.3055",
    "西安":"34.3416,108.9398", "重庆":"29.5630,106.5516", "天津":"39.0842,117.2010",
    "郑州":"34.7466,113.6254", "合肥":"31.8206,117.2272", "无锡":"31.4912,120.3119",
    "宁波":"29.8684,121.5440", "长沙":"28.2282,112.9388", "青岛":"36.0671,120.3826",
    "厦门":"24.4798,118.0894", "济南":"36.6512,117.1201", "昆明":"25.0389,102.7183",
    "香港":"22.3193,114.1694", "台北":"25.0330,121.5654",
})
_CONDITIONS = {c: label for codes, label in (
    ((0,), "晴"), ((1,2), "多云"), ((3,), "阴"), ((45,48), "雾"), ((51,53,55), "毛毛雨"),
    ((56,57,66,67), "冻雨"), ((61,63,65), "雨"), ((71,73,75,77,85,86), "雪"),
    ((80,81,82),"阵雨"), ((95,96,99),"雷雨"),
) for c in codes}
_CACHE = {}
class PublicReadError(Exception):
    pass


def china_clock(now=None):
    now = datetime.now(CHINA) if now is None else now.astimezone(CHINA)
    return {"timezone": "北京时间 UTC+8", "date": now.strftime("%Y-%m-%d"),
            "weekday": "星期" + "一二三四五六日"[now.weekday()], "time": now.strftime("%H:%M")}


def weather_args_schema():
    return {"type": "object", "properties": {"city": {
        "type": ["string", "null"], "enum": [None, *CITIES],
        "description": "用户明确提到的城市；没有指定就填 null，读取音箱已设的城市。"
    }}, "required": ["city"], "additionalProperties": False}


def summarize(city, payload, now):
    try:
        units, obs = payload["current_units"], payload["current"]
        temp, code, stamp = obs["temperature_2m"], obs["weather_code"], obs["time"]
        if (units["temperature_2m"] != "°C" or type(temp) not in (int, float) or
                not -90 <= temp <= 70 or type(code) is not int or code not in _CONDITIONS or
                type(stamp) is not int or not now-3600 <= stamp <= now+300):
            raise ValueError()
        return {"city": city, "condition": _CONDITIONS[code],
                "celsius": math.floor(temp + 0.5),
                "as_of_beijing": datetime.fromtimestamp(stamp, CHINA).strftime("%Y-%m-%d %H:%M"),
                "source": "Open-Meteo"}
    except (KeyError, TypeError, OverflowError, ValueError):
        raise PublicReadError("暂时没有可靠的当前天气数据。") from None


async def download(city):
    import httpx
    lat, lon = CITIES[city].split(",")
    query = {"latitude":lat, "longitude":lon, "current":"temperature_2m,weather_code", "timeformat":"unixtime"}
    # No redirects, authorization, arbitrary query text, or client-provided location/host.
    async with httpx.AsyncClient(follow_redirects=False, timeout=4, verify=True) as client:
        async with client.stream("GET", WEATHER_URL, params=query) as response:
            if response.status_code != 200:
                raise PublicReadError("天气服务暂时不可用。")
            raw = bytearray()
            async for block in response.aiter_bytes(chunk_size=8192):
                if len(raw) + len(block) > 65536:
                    raise PublicReadError("天气数据过大，暂时无法读取。")
                raw.extend(block)
            return json.loads(raw)


async def current_weather(city):
    if type(city) is not str or city not in CITIES:
        raise PublicReadError("请指定一个支持的城市，例如苏州或北京。")
    hit = _CACHE.get(city)
    now = time.time()
    if hit and 0 <= now-hit[0] < 300:
        return dict(hit[1])
    try:
        record = summarize(city, await asyncio.wait_for(download(city), timeout=5.5), time.time())
    except PublicReadError:
        raise
    except (Exception,):
        # Network, provider and malformed payload errors are never spoken as raw exceptions.
        raise PublicReadError("暂时连不上天气服务，稍后再试。") from None
    _CACHE[city] = (now, record)
    return dict(record)
