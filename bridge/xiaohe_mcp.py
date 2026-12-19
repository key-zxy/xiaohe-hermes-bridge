#!/usr/bin/env python3
"""Hermes stdio MCP; the upstream SDK implements negotiation and transport."""
import asyncio
import json
from typing import Literal
try:
    from mcp.server.mcpserver import MCPServer  # MCP SDK 2.x
    from mcp.server.mcpserver.exceptions import ToolError
except ModuleNotFoundError as exc:
    if exc.name != 'mcp.server.mcpserver':
        raise
    from mcp.server.fastmcp import FastMCP as MCPServer  # MCP SDK 1.x
    from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from xiaohe_control_bridge import secure_socket_path

mcp = MCPServer("小赫桌面", instructions="仅控制已配对的小赫桌面。写操作只在用户意图明确时调用；不要用状态接口推断它有手机级权限。")


async def command(op, **args):
    writer = None
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_unix_connection(str(secure_socket_path()), limit=8192), 2)
        writer.write(json.dumps({"op": op, "args": args}, separators=(",", ":")).encode() + b"\n")
        await asyncio.wait_for(writer.drain(), 2)
        reply = json.loads(await asyncio.wait_for(reader.readline(), 10))
    except (OSError, ValueError, asyncio.TimeoutError):
        raise ToolError("无法连接小赫桌面控制桥。请检查 Hermes 语音桥是否启用 MCP。未确认写操作结果时，先查状态再决定是否重试。") from None
    finally:
        if writer is not None:
            writer.close()
    if not reply.get("ok"):
        code = reply.get("error")
        if code == "device_offline_or_not_paired":
            raise ToolError("小赫桌面未配对或离线。请在音箱设置里确认 MCP 配对。")
        if code == "device_reply_missing_check_status_before_retry":
            raise ToolError("小赫桌面没返回结果。先查状态，不要直接重试写操作。")
        if code in {"invalid_args", "invalid_percent", "invalid_index", "invalid_page", "unknown_op", "invalid_request"}:
            raise ToolError("小赫桌面拒绝了请求参数。请按工具定义重新提交。")
        raise ToolError("小赫桌面未能完成操作。")
    return reply["result"]


READ = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False)


@mcp.tool(annotations=READ)
async def xiaohe_get_status() -> dict:
    """查询当前对话、亮度、媒体音量和只读设备指标。读不到的指标返回 null，不会尝试 root。"""
    return await command("status")


@mcp.tool(annotations=READ)
async def xiaohe_get_settings() -> dict:
    """查询初始页、天气城市、亮度、音量和麦克风状态。不返回服务器信息或密钥。"""
    return await command("get_settings")


@mcp.tool(annotations=READ)
async def xiaohe_list_weather_cities() -> dict:
    """返回设备当前支持的天气城市；数组下标是设定城市的编号，0 表示关闭。"""
    return await command("weather_cities")


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False))
async def xiaohe_end_conversation() -> dict:
    """通知小赫结束当下的语音会话而不关闭唤醒。若返回 end_requested，代表请求已送达，小赫会结束当前会话。"""
    return await command("end_conversation")


@mcp.tool(annotations=WRITE)
async def xiaohe_set_media_volume(percent: int) -> dict:
    """设置媒体音量为 0 到 100；返回设备按硬件音量档位取整后的实际值。"""
    if not 0 <= percent <= 100:
        raise ToolError("媒体音量应为 0 到 100。")
    return await command("set_media_volume", percent=percent)


@mcp.tool(annotations=WRITE)
async def xiaohe_set_brightness(percent: int | None = None) -> dict:
    """设置小赫桌面前台窗口亮度为 10 到 100；null 恢复系统默认。不更改其他应用或系统亮度。"""
    if percent is not None and not 10 <= percent <= 100:
        raise ToolError("亮度应为 10 到 100，或 null 恢复系统默认。")
    return await command("set_brightness", percent=percent)


@mcp.tool(annotations=WRITE)
async def xiaohe_set_startup_page(page: Literal["xiaohe", "clock", "device"]) -> dict:
    """设置下次启动时显示小赫、时钟天气或设备页；不强行打断当前界面。"""
    return await command("set_startup_page", page=page)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True))
async def xiaohe_set_weather_city(index: int) -> dict:
    """按城市列表的编号设置天气。0 关闭天气；非 0 可能触发对该城市的天气查询。"""
    if not 0 <= index <= 23:
        raise ToolError("城市编号应从城市列表选择，0 表示关闭。")
    return await command("set_weather_city", index=index)


if __name__ == "__main__":
    mcp.run(transport="stdio")
