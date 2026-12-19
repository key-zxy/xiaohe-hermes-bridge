"""Text-only speaker backend: no AIAgent, tools, profile history, or context files."""
import ssl
from threading import Lock
from time import monotonic
from urllib.parse import urlsplit
from uuid import uuid4

SYSTEM = ("你是共享音箱小赫。用简短口语中文回答普通知识问题。"
          "你不能访问设备、账号、私人记忆、文件、消息或其他工具；不得声称执行过工具或操作。"
          "如果需要这些权限，说明请从已验证的聊天入口操作。")
BLOCKED = "音箱不能查询私人资料或使用其他工具，请在已验证的聊天里操作。"


def complete_text(messages, timeout):
    """Make one text completion on the existing main chat-completions route or fail closed."""
    from hermes_cli.runtime_provider import _get_model_config, resolve_runtime_provider
    from httpx import Client
    from openai import OpenAI

    config = _get_model_config()
    model = config.get("default") or config.get("model")
    if not isinstance(model, str) or not model:
        raise RuntimeError("No configured Hermes model")
    route = resolve_runtime_provider(requested=config.get("provider"), target_model=model)
    endpoint, key = route.get("base_url"), route.get("api_key")
    if route.get("api_mode") != "chat_completions" or not endpoint or not key:
        raise RuntimeError("The configured Hermes route is not an authenticated chat-completions route")
    parsed = urlsplit(endpoint)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
        raise RuntimeError("Invalid configured Hermes endpoint")
    # No request_overrides, response chaining, tool schemas, or runner. Treat the provider as text only.
    with Client(follow_redirects=False, verify=ssl.create_default_context(), timeout=timeout) as http:
        with OpenAI(base_url=endpoint, api_key=key, timeout=timeout, max_retries=0, http_client=http) as client:
            return client.chat.completions.create(model=model, messages=messages, max_tokens=350, stream=False)


class VoiceChat:
    def __init__(self, timeout=45, complete=complete_text, clock=monotonic):
        self.timeout = min(70.0, max(2.0, float(timeout)))
        self._complete = complete
        self._clock = clock
        self._lock = Lock()
        self._previous = None
        self._messages = []
        self._deadline = 0.0

    def reply(self, text, previous):
        text = str(text or "").strip()[:1600]
        if not text:
            raise ValueError("Empty speaker question")
        with self._lock:
            now = self._clock()
            history = self._messages if previous and previous == self._previous and now < self._deadline else []
            request = [{"role": "system", "content": SYSTEM}, *history,
                       {"role": "user", "content": text}]
            try:
                result = self._complete(request, self.timeout)
                message = result.choices[0].message
                answer = BLOCKED if (getattr(message, "tool_calls", None)
                                     or getattr(message, "function_call", None)) else message.content
                if not isinstance(answer, str) or not answer.strip():
                    raise RuntimeError("No text reply")
            except Exception:
                # Avoid echoing configuration, raw provider diagnostics, or secrets into relay logs.
                self._messages, self._previous, self._deadline = [], None, 0.0
                raise RuntimeError("Speaker text route unavailable") from None
            answer = answer.strip()[:1500]
            self._messages = (history + [{"role": "user", "content": text},
                                         {"role": "assistant", "content": answer}])[-8:]
            self._previous = uuid4().hex
            self._deadline = self._clock() + 120
            return answer, self._previous
