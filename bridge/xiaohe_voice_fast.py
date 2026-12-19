"""Latency helpers: typed device receipts, no intent matching, no added device operations."""
import asyncio
import contextlib
import re

READ_FIELDS = {
    "xiaohe_get_settings": ("media_volume_percent","brightness_percent","startup_page","weather_city","microphone_muted","conversation_active"),
    "xiaohe_get_status": ("cpu_percent","memory_percent","storage_percent","uptime_seconds","cpu_temperature_celsius","media_volume_percent","brightness_percent","weather_city","microphone_muted"),
}
FIELD_HINT = "可用 report 列出用户实际想听的字段。询问音量时用 media_volume_percent，询问内存时用 memory_percent；概况或不确定可省略。"
STYLE = "这是说出来的回答，先直接说重点。普通问题用一两句自然的中文，只有对方要求时再展开。"
FAIL = {
 "tool_not_allowed":"我没有这项操作权限。", "invalid_arguments":"这个设置值我没听清，请再说一次。",
 "device_offline_or_not_paired":"现在连不上音箱，没能查到或更改设置。",
 "outcome_uncertain_check_status_no_retry":"我还不能确认是否生效。可以先查一下当前设置。",
 "device_query_failed":"音箱没返回结果。", "status_unavailable":"这次没查到当前设置。",
 "brightness_follows_system_ask_absolute":"现在亮度跟随系统。你想调到百分之几？",
}
FAIL.update({text:text for text in ("音箱未连接，无法确认默认城市。你可以直接说城市名。","没读到音箱设置的天气城市，请告诉我城市名。","暂时没有可靠的当前天气数据。","天气服务暂时不可用。","天气数据过大，暂时无法读取。","请指定一个支持的城市，例如苏州或北京。","暂时连不上天气服务，稍后再试。")})
FAIL.update({text:text for text in ("只支持公开网页搜索，请不要带网址、私人地址、联系方式或账号信息。","公开网页暂时搜不到，稍后可以再试。","没找到可靠的公开搜索结果。","上一次网页搜索还没结束，请稍后再试。")})
def presentation_tools(base):
    out=[]
    for spec in base:
        fn=spec["function"]; fields=READ_FIELDS.get(fn["name"])
        if not fields: out.append(spec); continue
        # Keep operation ACL unchanged: report is local presentation metadata,
        # never passed to the device.
        p=fn["parameters"]
        out.append({**spec,"function":{**fn,"description":fn["description"]+" "+FIELD_HINT,
            "parameters":{**p,"properties":{**p["properties"],"report":{
              "type":"array","items":{"type":"string","enum":list(fields)},"minItems":1,"maxItems":3,"uniqueItems":True}}}}})
    return out

def split_meta(name, raw):
    fields=READ_FIELDS.get(name)
    if not fields or '"report"' not in raw: return raw,()
    import json
    def unique(pairs):
        d={}
        for k,v in pairs:
            if k in d: raise ValueError()
            d[k]=v
        return d
    try:
        if len(raw)>512: return raw,()
        obj=json.loads(raw,object_pairs_hook=unique)
        report=obj["report"]
        if (set(obj)!={"report"} or type(report) is not list or not 1<=len(report)<=3
              or any(type(x) is not str or x not in fields for x in report)
              or len(set(report))!=len(report)): return raw,()
        return "{}",tuple(report)
    except (ValueError,TypeError,KeyError,RecursionError): return raw,()

PCT={"media_volume_percent":"音量","brightness_percent":"小赫页面亮度","memory_percent":"内存使用率","storage_percent":"存储使用率","cpu_percent":"CPU 使用率"}
def field(k,d):
    v=d.get(k)
    if k in PCT:
        if type(v) is int and 0<=v<=100:
            n=PCT[k]
            if k=="cpu_percent": n="小赫应用 CPU 使用率" if d.get("cpu_scope")=="app" else ("整机 CPU 使用率" if d.get("cpu_scope")=="device" else n)
            return f"{n}百分之{v}"
        if k=="brightness_percent" and d.get("brightness_follows_system") is True: return "小赫页面亮度跟随系统"
        return PCT[k]+"暂时读不到"
    if k=="startup_page": return {"xiaohe":"启动页是小赫","clock":"启动页是时钟","device":"启动页是设备信息"}.get(v,"没读到启动页")
    if k=="weather_city": return "天气城市是"+v if type(v) is str and re.fullmatch(r"[\u4e00-\u9fff]{1,12}",v) else "没读到天气城市"
    if k=="microphone_muted": return ("麦克风已静音" if v else "麦克风没有静音") if type(v) is bool else "没读到麦克风状态"
    if k=="conversation_active": return ("正在对话" if v else "不在对话中") if type(v) is bool else "没读到对话状态"
    if k=="cpu_temperature_celsius": return f"温度{v}摄氏度" if type(v) is int and -20<=v<=125 else "温度暂时读不到"
    if k=="uptime_seconds": return f"已开机{v//3600}小时{v%3600//60}分钟" if type(v) is int and 0<=v<=10000000000 else "没读到开机时间"
    return ""
def receipt(name,report,data):
    d=data if type(data) is dict else {}
    if name=="xiaohe_public_clock":
        from datetime import date
        try:
            dt=date.fromisoformat(d["date"])
            hhmm=d["time"]
            if (d.get("timezone")!="北京时间 UTC+8" or d.get("weekday")!="星期"+"一二三四五六日"[dt.weekday()]
                  or type(hhmm) is not str or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]",hhmm)): raise ValueError()
            hh,mm=map(int,hhmm.split(":"))
            clock=f"{hh}点"+("整" if mm==0 else (("零" if mm<10 else "")+f"{mm}分"))
            return f"北京时间{clock}，{dt.year}年{dt.month}月{dt.day}日，{d['weekday']}。"
        except (KeyError,TypeError,ValueError): return "这次没有读到可靠的时间。"
    if name=="xiaohe_public_weather":
        from datetime import datetime
        c,cond,temp,stamp=(d.get(k) for k in ("city","condition","celsius","as_of_beijing"))
        try:
            if (type(c) is not str or not re.fullmatch(r"[\u4e00-\u9fff]{1,12}",c) or
                 cond not in ("晴","多云","阴","雾","毛毛雨","冻雨","雨","雪","阵雨","雷雨") or
                 type(temp) is not int or not -90<=temp<=70 or type(stamp) is not str or len(stamp)!=16): raise ValueError()
            datetime.strptime(stamp,"%Y-%m-%d %H:%M")
        except (ValueError,TypeError): return "这次没有读到可靠的当前天气。"
        return f"{c}现在{cond}，{temp}摄氏度。"
    if name=="xiaohe_get_connection":
        if d.get("voice_relay_running") is not True or type(d.get("device_control_connected")) is not bool: return "没有读到完整的连接状态。"
        return "语音中继在运行，音箱控制已连接。" if d["device_control_connected"] else "语音中继在运行，但音箱控制未连接。"
    if name=="xiaohe_set_media_volume": report=("media_volume_percent",)
    if name=="xiaohe_set_brightness": report=("brightness_percent",)
    if not report: return ""
    return "，".join(field(k,d) for k in report)+"。"

def spoken_parts(text):
    """Bounded number of TTS jobs; never start with a partial word/clause."""
    text=text.strip()
    if len(text)<42: return [text] if text else []
    for m in re.finditer(r"[。！？，；\n]|[.!?;](?:\s|$)",text):
        pos=m.end()
        if 8<=pos<=72 and len(text)-pos>=12:
            return [text[:pos].strip(),text[pos:].strip()]
        if pos>72: break
    return [text]

async def audio_parts(text,speak):
    """Yield a synthesized opener before the rest is ready; at most one pending TTS."""
    parts=spoken_parts(text)
    if not parts: raise ValueError("empty reply")
    first=await asyncio.to_thread(speak,parts[0])
    if not first: raise ValueError("empty synthesis")
    tail=asyncio.create_task(asyncio.to_thread(speak,parts[1])) if len(parts)>1 else None
    try:
        yield first
        if tail is not None:
            more=await tail
            if not more: raise ValueError("empty synthesis")
            yield more
    finally:
        if tail is not None:
            tail.cancel()
            with contextlib.suppress(asyncio.CancelledError,Exception): await tail
