"""Bounded, deterministic Xiaohe-only Mandarin commands for the shared speaker."""
import asyncio
import re
import unicodedata

QUERY = {
    "capabilities": {"你能做什么", "能做什么", "你可以做什么", "可以做什么", "你有什么权限", "有什么权限", "你有哪些权限", "有哪些权限", "你能控制什么", "能控制什么", "你能用什么工具", "能用什么工具", "你能调用哪些工具", "能调用哪些工具", "能查什么", "你能查什么"},
    "status": {"设备状态", "查询设备状态", "查看设备状态", "查看当前设备状态", "看看设备状态", "告诉我设备状态", "音箱状态", "音箱现在怎么样", "现在设备状态怎么样", "当前设备状态", "小赫设备状态"},
    "settings": {"设置是什么", "查询设置", "查看设置", "查看当前设置", "当前设置", "设备设置", "小赫设置", "查询小赫设置", "读取设置"},
    "cities": {"支持哪些天气城市", "支持哪些城市", "天气城市列表", "查询天气城市列表", "查询支持的城市", "有哪些天气城市", "天气支持哪些城市"},
    "volume": {"音量多少", "音量现在多少", "音量是多少", "媒体音量多少", "查音量", "查询媒体音量", "当前音量", "当前音量是多少", "现在音量多少"},
    "brightness": {"亮度多少", "亮度是多少", "屏幕亮度多少", "查亮度", "查询屏幕亮度", "当前亮度", "现在亮度多少"},
    "cpu": {"CPU多少", "CPU占用多少", "查询CPU", "查询CPU占用", "当前CPU使用率", "处理器占用多少", "查CPU"},
    "memory": {"内存多少", "查询内存", "查内存", "内存占用多少", "内存使用率多少", "查看内存"},
    "storage": {"存储多少", "查存储", "查询存储", "存储占用多少", "储存占用多少", "查看存储"},
    "temperature": {"设备温度多少", "芯片温度多少", "CPU温度多少", "查温度", "查询芯片温度", "查看设备温度"},
    "startup": {"默认显示什么页面", "启动页是什么", "查询启动页", "查询初始页", "当前启动页", "开机显示什么", "现在默认显示哪一页"},
    "city": {"天气城市是哪里", "天气城市是什么", "查询当前天气城市", "查当前天气城市", "当前天气城市", "现在天气城市在哪里"},
    "mic": {"麦克风静音了吗", "麦克风状态", "查询麦克风状态", "查看麦克风状态", "麦克风现在是静音吗"},
    "conversation": {"对话状态", "查询对话状态", "是不是正在对话", "现在在对话吗"},
}

DEVICE_TERMS = r"(?:音量|声音|亮度|屏幕|对话|会话|麦克风|静音|天气城市|启动页|初始页|设置|设备|音箱)"
MUTATION = r"(?:调(?:节|整|到|成|高|低|大|小|一下)|设置(?:成|为)?|设定|改(?:为|成)?|切(?:换|到)|提(?:高|升)|降(?:低)?|增(?:加|大)|减(?:小|少)|移除|删除|恢复|重置|开启|打开|取消|关闭|关掉|结束|退出|停止|终止|写入|启用|禁用)"
WRITE_LIKE = re.compile(rf"(?:{DEVICE_TERMS}.{{0,16}}{MUTATION}|{MUTATION}.{{0,16}}{DEVICE_TERMS})", re.I)
WRITE_ALIASES = {"再见", "退下吧", "大声一点", "小声一点", "声音大一点", "声音小一点", "亮一点", "暗一点", "屏幕亮一点", "屏幕暗一点", "太亮了", "太暗了", "太大声了", "太吵了", "听不清", "静音", "解除静音"}

DENY = "这台音箱的语音只允许查询小赫、结束当前对话、调整音量和小赫桌面亮度。"
OFFLINE = "小赫的设备控制未连接，暂时查不到。"
UNCONFIRMED = "小赫没返回查询结果。"
READ_OPS = {
    "status": "status", "settings": "get_settings", "cities": "weather_cities",
    "volume": "get_settings", "brightness": "get_settings", "cpu": "status",
    "memory": "status", "storage": "status", "temperature": "status",
    "startup": "get_settings", "city": "get_settings", "mic": "get_settings",
    "conversation": "get_settings",
}
READ_ONLY_OPERATIONS = frozenset({"status", "get_settings", "weather_cities"})



NUM = r"(?:[0-9]{1,3}|[零〇一二两三四五六七八九十百]{1,4})"
ABS = re.compile(rf"(?:把)?(?P<kind>媒体音量|音量|屏幕亮度|萤幕亮度|亮度)(?:设置为|调节到|调整到|设成|调至|调到|改成|开到|设为|调成|设到)(?P<pre>百分之)?(?P<amount>{NUM})(?P<post>%|度)?")
REL = re.compile(rf"(?:把)?(?P<kind>媒体音量|音量|屏幕亮度|萤幕亮度|亮度)(?P<verb>提高|升高|降低|增大|减小|调高|调低|调大|调小|加|减)(?:(?P<little>一点|一些)|(?P<pre>百分之)?(?P<amount>{NUM})(?P<post>%|个百分点)?)?")
REL_COLLOQUIAL = {
    "大声一点": ("volume", 10), "小声一点": ("volume", -10),
    "声音大一点": ("volume", 10), "声音小一点": ("volume", -10),
    "亮一点": ("brightness", 10), "暗一点": ("brightness", -10),
    "屏幕亮一点": ("brightness", 10), "屏幕暗一点": ("brightness", -10),
}
END = {"再见", "退下吧", "结束对话", "结束本次对话", "结束这次对话", "停止对话", "退出对话"}
RESTORE = {"亮度恢复默认", "恢复默认亮度", "恢复系统亮度", "屏幕亮度恢复默认", "取消亮度覆盖"}
DIGITS = {c:i for i,c in enumerate("零一二三四五六七八九")} | {"〇":0,"两":2}


def number(s):
    if s.isascii() and s.isdecimal():
        return int(s)
    if s in DIGITS:
        return DIGITS[s]
    if s == "一百":
        return 100
    m = re.fullmatch(r"([一二两三四五六七八九])?十([一二三四五六七八九])?", s)
    return 10 * DIGITS.get(m[1], 1) + DIGITS.get(m[2], 0) if m else None


def write_action(s):
    if s in END:
        return "end"
    if s in RESTORE:
        return ("brightness", None, False)
    if s in REL_COLLOQUIAL:
        return (*REL_COLLOQUIAL[s], True)
    m = ABS.fullmatch(s) or REL.fullmatch(s)
    if not m or (m["pre"] and m["post"]):
        return None
    kind = "volume" if "音量" in m["kind"] else "brightness"
    value = number(m["amount"]) if m["amount"] is not None else 10
    if "verb" in m.groupdict():
        if value is None or not 1 <= value <= 30:
            return None
        sign = -1 if m["verb"] in ("降低", "减小", "调低", "调小", "减") else 1
        return (kind, sign * value, True)
    floor = 0 if kind == "volume" else 10
    return (kind, value, False) if value is not None and floor <= value <= 100 else None


# Speech recognizers often add a device word, an interrogative, or a polite prefix.
# Only exact device subjects are accepted after a full match; no tool names or arbitrary speech.
READ_SUBJECTS = {
    "设备状态": "status", "音箱状态": "status", "运行状态": "status",
    "当前设置": "settings", "小赫设置": "settings", "设备设置": "settings", "设置": "settings",
    "天气城市列表": "cities", "支持的天气城市": "cities",
    "音量": "volume", "媒体音量": "volume", "播放音量": "volume", "系统媒体音量": "volume",
    "亮度": "brightness", "屏幕亮度": "brightness", "萤幕亮度": "brightness", "桌面亮度": "brightness",
    "CPU占用": "cpu", "CPU占用率": "cpu", "CPU使用率": "cpu",
    "内存": "memory", "内存占用": "memory", "内存使用率": "memory",
    "存储": "storage", "存储占用": "storage", "储存占用": "storage",
    "温度": "temperature", "芯片温度": "temperature", "CPU温度": "temperature", "设备温度": "temperature",
    "启动页": "startup", "天气城市": "city", "麦克风状态": "mic", "对话状态": "conversation",
}
_READ_KEYS = {name.casefold(): query for name, query in READ_SUBJECTS.items()}
_READ_TARGET = "|".join(re.escape(s) for s in sorted(READ_SUBJECTS, key=len, reverse=True))
_READ_PATTERN = re.compile(
    rf"(?P<ask>可以|能否|能不能|你能)?(?:帮我|给我)?"
    rf"(?P<verb>查询一下|看一下|看下|查一下|查下|查询|查看|检查一下|看看|查查|告诉我|读一下|报告一下|报一下|说一下)?"
    rf"(?:小赫桌面|小赫|这个音箱|这台音箱|音箱|这台设备|设备)?(?:的)?(?:目前|现在|当前)?(?:的)?"
    rf"(?P<subject>{_READ_TARGET})"
    rf"(?P<suffix>怎么样|是多少|有多少|还有多少|多少|是多少呢|多少呢|是什么|如何|吗|呢)?",
    re.IGNORECASE)
_SPEAKER_NAMES = ("小赫小赫", "小贺小贺", "小何小何", "小赫")


def conversational_read(s):
    m = _READ_PATTERN.fullmatch(s)
    if m and (m["verb"] or m["suffix"]):
        return _READ_KEYS[m["subject"].casefold()]
    return None


# ASR emits a mixture of simplified and traditional. Normalize only the closed voice-command vocabulary.
VOICE_SCRIPT_VARIANTS = str.maketrans({"權":"权","設":"设","備":"备","狀":"状","態":"态","詢":"询","讀":"读","查":"查","麼":"么","嗎":"吗","這":"这","個":"个","當":"当","現":"现","況":"况","媒":"媒","體":"体","響":"响","聲":"声","頻":"频","調":"调","為":"为","開":"开","啟":"启","閉":"闭","關":"关","復":"复","預":"预","覽":"览","顯":"显","頁":"页","儲":"储","記":"记","憶":"忆","處":"处","內":"内","腦":"脑","機":"机","麥":"麦","風":"风","溫":"温","對":"对","話":"话","會":"会","結":"结","束":"束","暫":"暂","停":"停","轉":"转","離":"离","線":"线","支":"支","氣":"气","區":"区","縣":"县","號":"号","幫":"帮","請":"请","給":"给","告":"告","訴":"诉","說":"说","講":"讲","報":"报","該":"该","應":"应","螢":"萤","幕":"幕","臺":"台","歸":"归","還":"还","較":"较","點":"点","種":"种","兩":"两","寫":"写","刪":"删","減":"减","變":"变","換":"换","軟":"软","動":"动","節":"节","級":"级","檔":"档","賀":"贺","時":"时","間":"间","確":"确","斷":"断","繼":"继","續":"续","聯":"联","統":"统","認":"认","僅":"仅","聽":"听","亂":"乱","鬧":"闹"})

def classify(raw):
    if not isinstance(raw, str) or len(raw) > 64:
        return "deny" if isinstance(raw, str) and WRITE_LIKE.search(raw) else None
    s = unicodedata.normalize("NFKC", raw).translate(VOICE_SCRIPT_VARIANTS).strip(" ").rstrip("。！？!?.").strip(" ")
    for group in (_SPEAKER_NAMES, ("请帮我", "帮我", "请")):
        for prefix in group:
            if s.startswith(prefix):
                s = s[len(prefix):].lstrip(" ,")
                break
    if any(unicodedata.category(c) in ("Cc", "Cf", "Zl", "Zp") for c in s):
        return "deny" if WRITE_LIKE.search(s) else None
    for key, accepted in QUERY.items():
        if s.casefold() in {phrase.casefold() for phrase in accepted}:
            return key
    read = conversational_read(s)
    if read is not None:
        return read
    write = write_action(s)
    if write is not None:
        return write
    if s in WRITE_ALIASES or WRITE_LIKE.search(s):
        return "deny"
    return None


def percent(value):
    return value if type(value) is int and 0 <= value <= 100 else None


def percent_text(value):
    n = percent(value)
    return f"百分之{n}" if n is not None else "无法读取"


def temperature(value):
    if isinstance(value, str):
        m = re.fullmatch(r"(-?[0-9]{1,3})\s*°C", value)
        if m and -20 <= int(m[1]) <= 125:
            return f"{int(m[1])}摄氏度"
    return "无法读取"


def cpu(data):
    source = data.get("cpu_source")
    if not isinstance(source, str) or percent(data.get("cpu_percent")) is None:
        return "CPU 占用无法读取"
    label = "整机 CPU 占用" if source.startswith("系统负载") else "小赫进程 CPU 占用"
    return label + percent_text(data.get("cpu_percent"))


def brightness(data):
    n = data.get("brightness_percent")
    if "brightness_percent" in data and n is None:
        return "小赫桌面亮度跟随系统"
    return "小赫桌面亮度" + percent_text(n)


def city_name(value):
    return value if isinstance(value, str) and re.fullmatch(r"[\u4e00-\u9fff]{1,12}", value) else None


def settings_text(query, data):
    city = city_name(data.get("weather_city")) or "无法读取"
    page = {"xiaohe": "小赫", "clock": "时钟天气", "device": "设备"}.get(data.get("startup_page"), "无法读取")
    mic = {True: "已静音", False: "未静音"}.get(data.get("microphone_muted"), "无法读取")
    volume = "媒体音量" + percent_text(data.get("media_volume_percent"))
    fields = {
        "city": "天气城市：" + city, "startup": "启动页：" + page, "mic": "麦克风：" + mic,
        "volume": volume, "brightness": brightness(data), "cpu": cpu(data),
        "memory": "内存使用" + percent_text(data.get("memory_percent")),
        "storage": "存储使用" + percent_text(data.get("storage_percent")),
        "temperature": "芯片温度：" + temperature(data.get("temperature")),
        "conversation": "当前正在对话" if data.get("conversation_active") is True else ("当前没有活动对话" if data.get("conversation_active") is False else "对话状态无法读取"),
    }
    if query == "status":
        return "，".join(fields[k] for k in ("volume", "brightness", "cpu", "memory", "storage", "temperature")) + "。"
    if query == "settings":
        return "，".join(fields[k] for k in ("volume", "brightness", "startup", "city", "mic")) + "。"
    if query == "cities":
        cities = data.get("cities")
        if not isinstance(cities, list):
            return UNCONFIRMED
        names = [city_name(c) for c in cities[1:25]]
        names = [c for c in names if c is not None]
        return "支持：" + "、".join(names) + "。" if names else UNCONFIRMED
    return fields[query] + "。"


async def answer(bridge, query):
    if query == "capabilities":
        return "我能查询音箱状态和设置、报告音量和亮度，也能调整媒体音量、小赫桌面亮度或结束当前对话。其他 Hermes 工具不向音箱语音开放。"
    if query == "deny":
        return DENY
    op = READ_OPS.get(query)
    if op not in READ_ONLY_OPERATIONS:
        raise ValueError("not a read query")
    device = bridge.device if bridge is not None else None
    if device is None or device.done.is_set():
        return OFFLINE
    try:
        reply = await asyncio.wait_for(device.call(op, {}), timeout=7)
        result = reply.get("result")
        return settings_text(query, result) if reply.get("ok") is True and isinstance(result, dict) else UNCONFIRMED
    except (OSError, ValueError, AttributeError, TypeError, asyncio.TimeoutError, asyncio.IncompleteReadError):
        return UNCONFIRMED




async def adjust(bridge, action):
    """Only two known write commands are reachable; settings/weather never written here."""
    try:
        kind, value, relative = action
    except (TypeError, ValueError):
        return DENY
    if kind not in ("volume", "brightness") or type(relative) is not bool:
        return DENY
    is_volume = kind == "volume"
    key = "media_volume_percent" if is_volume else "brightness_percent"
    label = "媒体音量" if is_volume else "小赫桌面亮度"
    floor = 0 if is_volume else 10
    if relative and (type(value) is not int or not 1 <= abs(value) <= 30):
        return DENY
    if not relative and ((value is None and is_volume) or (value is not None and (percent(value) is None or value < floor))):
        return DENY
    device = bridge.device if bridge is not None else None
    if device is None or device.done.is_set():
        return OFFLINE
    async def call(op, args):
        response = await asyncio.wait_for(device.call(op, args), timeout=7)
        result = response.get("result")
        return result if response.get("ok") is True and isinstance(result, dict) else None
    try:
        if relative:
            prior = await call("get_settings", {})
            if prior is None:
                return UNCONFIRMED
            current = percent(prior.get(key))
            if current is None:
                return UNCONFIRMED if is_volume else "亮度跟随系统，请先说一个目标值，例如把亮度调到百分之五十。"
            value = min(100, max(floor, current + value))
        op = "set_media_volume" if is_volume else "set_brightness"
        result = await call(op, {"percent": value})
        if result is None:
            return "设备未确认调整结果，请先查询状态。"
        if value is None and key in result and result[key] is None:
            return "小赫桌面亮度已恢复为跟随系统。"
        actual = percent(result.get(key))
        return label + "为百分之" + str(actual) + "。" if actual is not None else UNCONFIRMED
    except (OSError, ValueError, AttributeError, TypeError, asyncio.TimeoutError, asyncio.IncompleteReadError):
        return "设备未确认调整结果，请先查询状态。"
