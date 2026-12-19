# 小赫 Hermes 桥接插件

这是小赫桌面的 **Hermes 服务端**，与 Android 客户端分开维护。插件加载时只注册命令，不监听端口或启动后台进程。显式运行时提供私网音频中继、独立 Hermes 语音会话和可选的桌面管理 MCP。

- 手机和 LX04 使用相同的基础音频协议，但独立配对。
- model、stt、tts 分别配置；可以继承 Hermes，也可以指定不同的兼容服务。
- 语音会话没有任何工具。桌面 MCP 单独运行，不暴露连接密钥、系统权限或任意代码执行。

## 安装

~~~sh
hermes plugins doctor /path/to/xiaohe-hermes-bridge
hermes plugins install /path/to/xiaohe-hermes-bridge
hermes plugins enable xiaohe-hermes-bridge
~~~

在 Linux Hermes 主机上，拷贝 config.example.json 到自己的配置目录，填实际私有地址、设备 IPv4 和端口。配对码及 API 密钥放在用户私有的环境文件，不写进 JSON 或仓库。不要绑定公网或转发端口。

~~~sh
hermes xiaohe-bridge doctor --config /path/to/config.json
hermes xiaohe-bridge run --config /path/to/config.json
~~~

doctor 不监听端口、不调用模型或语音服务。附带 --check-credentials 可同时检查环境变量。正式部署可以用 examples/xiaohe-bridge.service。先换一个端口试运行，不直接覆盖旧服务。

## 独立配置模型、STT、TTS

以下是配置块示例，完整文件还需要 schema 和 relay：

~~~json
{
  "model": {"backend":"hermes","provider":"your-hermes-provider","model":"your-chat-model"},
  "stt": {"backend":"openai","base_url":"https://stt.example.com/v1","model":"your-stt-model","api_key_env":"XIAOHE_STT_KEY","timeout":25},
  "tts": {"backend":"openai","base_url":"https://tts.example.com/v1","model":"your-tts-model","voice":"alloy","api_key_env":"XIAOHE_TTS_KEY","timeout":30}
}
~~~

任一段写成 {"backend":"inherit"} 就沿用当前 Hermes 的对应配置。也可以给 model 选 OpenAI 兼容 Chat Completions：

~~~json
{"backend":"openai","base_url":"https://model.example.com/v1","model":"your-chat-model","api_key_env":"XIAOHE_MODEL_KEY"}
~~~

自定义 STT 使用兼容的 multipart 转录接口；自定义 TTS 使用兼容的 WAV 合成接口。远端语音服务会收到本轮音频或待播报文本。需要本地处理时，选 Hermes 本地提供方或回环端点。非回环端点要求 HTTPS。模型配置只用于独立会话，不读取主 WebApp 登录票据。调整后只重启插件中继，不必重启主 Hermes。

## 配对和桌面 MCP

- **通用手机**：配置独立 XIAOHE_PHONE_PAIRING_KEY，格式是 xh1_ 加 64 个小写十六进制字符。手机只填一次。语音和 MCP 使用独立派生凭据，中继只接受配置中的那台手机的私有 IPv4。
- **LX04**：relay.mode 改为 lx04，使用旧格式 LX04_TOKEN。启用设备控制时再提供独立 LX04_CONTROL_KEY。它不要求在音箱上安装手机版。
- **MCP**：使用 Linux 当前用户私有 Unix socket。新手机模式可管理页面、组件、顺序、启动页和受限应用设置，不会给语音模型开放工具。

~~~sh
hermes mcp add xiaohe-desktop -- /path/to/hermes xiaohe-bridge mcp --config /path/to/config.json
hermes mcp test xiaohe-desktop
~~~

## 迁移边界

先保留原桥接服务，过渡端口验证新插件，再迁移客户端配置。未切换到新服务前，旧音箱和手机中继不受影响。仓库不包含 APK、语音模型、私有配置或凭据。第三方协议实现说明见 THIRD_PARTY.md。
