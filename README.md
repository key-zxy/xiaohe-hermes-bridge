# Xiaohe Hermes Bridge

通用 Android / 带屏设备的 Hermes WebApp Voice Mode 桥接服务。设备差异只由 profile、capabilities 和音频参数描述，核心不识别厂商或型号。

## 安装与运行

```sh
hermes plugins doctor /path/to/xiaohe-hermes-bridge
hermes plugins install /path/to/xiaohe-hermes-bridge
hermes plugins enable xiaohe-hermes-bridge
hermes xiaohe-bridge doctor --config /path/to/config.json
hermes xiaohe-bridge run --config /path/to/config.json
```

公开配置模板使用 schema 2：

```json
{
  "schema": 2,
  "relay": {
    "name": "home-device",
    "transport": "tcp",
    "profile": "android",
    "bind": "192.168.1.10",
    "peer": "192.168.1.20",
    "port": 18879,
    "pairing_key_env": "XIAOHE_PAIRING_KEY",
    "auth_scheme": "derived",
    "allow_control": true
  },
  "model": {"backend": "inherit"},
  "stt": {"backend": "inherit"},
  "tts": {"backend": "inherit"},
  "audio": {"profile": "android", "gain": 2, "end_silence_ms": 650},
  "dialogue": {"exit_instruction": ""}
}
```

LX04 使用同一套协议，只需选择 `profile: lx04` 并提供对应的音频采集参数；它不是独立协议或独立启动器。

## 设备协议 v2

HELLO 必须包含 `version: 2`、`rate`、`channels`、`device_id`、`wake_id`、`wake_confidence`、`profile` 和 `capabilities`。缺字段或非法值返回 `PROTOCOL_ERROR`，不按 IP 猜测设备身份。

## 多设备共享会话

启用 `XIAOHE_MULTI_DEVICE=1` 后，协调器在短窗口内选择一个设备获得 response lease。其他设备收到 `OTHER_DEVICE_RESPONDED` 后停止收音并显示对应状态。所有设备复用同一个 `session_id`，主设备断线后才允许租约转移。

核心实现：`bridge/multi_device_session.py`、`bridge/device_relay.py`、`bridge/entry.py`。

## 桌面 MCP

```sh
hermes mcp add xiaohe-desktop -- /path/to/hermes xiaohe-bridge mcp --config /path/to/config.json
hermes mcp test xiaohe-desktop
```

MCP 只管理已配对设备的桌面页面、设置和当前对话，不提供任意 shell、文件或系统账户权限。

## 测试

```sh
python -m unittest discover -s tests -p 'test_*.py'
```

测试使用合成音频和协议夹具，不调用真实账号或真实设备。
