"""Per-stage, explicit OpenAI-compatible audio over the existing Hermes relay.

The selected STT endpoint receives final speech only. The selected TTS endpoint
receives public reply text only; private synthesis always uses Hermes' offline
adapter. An override never silently sends input to a second provider.
"""
import asyncio
import contextlib
import ipaddress
import io
import json
import math
import os
import re
import urllib.parse
import uuid
import wave
from collections.abc import Mapping
from dataclasses import dataclass, field

# The bridge entry point historically loads bridge modules directly. Also
# support package imports for tests and standalone tooling.
if __package__:
    from .device_relay import post
    from .xiaohe_native_audio import NativeAudioError, PCM_LIMIT, SPEAK_LIMIT, WAV_LIMIT, _normalize_pcm, _wav
else:
    from device_relay import post
    from xiaohe_native_audio import NativeAudioError, PCM_LIMIT, SPEAK_LIMIT, WAV_LIMIT, _normalize_pcm, _wav


_TRANSCRIPT_LIMIT = 48 * 1024
_CHUNK = 4800   # 100 ms, aligned PCM16 mono 24 kHz
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")
_WAV_TYPES = {"audio/wav", "audio/wave", "audio/x-wav", "audio/vnd.wave", "application/octet-stream"}
_OPERATIONS = {"stt": "transcriptions", "tts": "speech"}


@dataclass(frozen=True)
class _Stage:
    name: str
    url: str
    model: str
    key: str | None = field(repr=False)
    timeout: float
    voice: str | None


def _base_url(value, name):
    # urllib strips some whitespace/control input before parsing. Reject that
    # ambiguity up front, along with credentials and query-based API keys.
    message = f"Invalid {name} base_url: use HTTPS or explicit loopback HTTP"
    if (type(value) is not str or not value or len(value) > 2048
            or any(not 33 <= ord(c) <= 126 for c in value)
            or any(c in value for c in "\\?#")):
        raise NativeAudioError(message)
    try:
        parsed = urllib.parse.urlsplit(value)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname or not parsed.netloc
                or parsed.username is not None or parsed.password is not None or "%" in parsed.netloc
                or (parsed.port is not None and not 1 <= parsed.port <= 65535)):
            raise ValueError
        if parsed.scheme == "http":
            if parsed.hostname == "localhost":
                # Resolve this exact local convenience spelling ourselves. The
                # cleartext connection never depends on arbitrary DNS/hosts overrides.
                host = "127.0.0.1" + (f":{parsed.port}" if parsed.port is not None else "")
                parsed = parsed._replace(netloc=host)
            elif not ipaddress.ip_address(parsed.hostname).is_loopback:
                raise ValueError
    except ValueError:
        raise NativeAudioError(message) from None
    return urllib.parse.urlunsplit(parsed).rstrip("/")


def _option_text(value, what, maximum):
    if (type(value) is not str or not 1 <= len(value) <= maximum or value != value.strip()
            or not value.isprintable()):
        raise NativeAudioError(f"Invalid or missing {what}")
    return value


def _stage(name, config, environ):
    if not isinstance(config, Mapping):
        raise NativeAudioError(f"Invalid {name} configuration")
    kind = config.get("backend", "inherit")
    if kind == "inherit":
        return None
    if kind != "openai":
        raise NativeAudioError(f"Unsupported {name} backend")
    base = _base_url(config.get("base_url"), name)
    model = _option_text(config.get("model"), f"{name} model", 256)
    timeout = config.get("timeout", 25 if name == "stt" else 30)
    if type(timeout) not in {int, float} or not 1 <= timeout <= 90 or not math.isfinite(timeout):
        raise NativeAudioError(f"Invalid {name} timeout: must be 1–90 seconds")
    key = None
    var = config.get("api_key_env")
    if var is not None and var != "":
        if type(var) is not str or not _ENV_NAME.fullmatch(var):
            raise NativeAudioError(f"Invalid {name} api_key_env name")
        key = environ.get(var)
        if (type(key) is not str or not 1 <= len(key) <= 4096
                or any(not 33 <= ord(c) <= 126 for c in key)):
            raise NativeAudioError(f"Missing or invalid {name} API key environment value")
    voice = None
    if name == "tts":
        candidate = config.get("voice")
        voice = "alloy" if candidate is None or candidate == "" else _option_text(candidate, "tts voice", 128)
    return _Stage(name, f"{base}/audio/{_OPERATIONS[name]}", model, key, timeout, voice)


def _post_stage(stage, body, media):
    # The relay helper disables proxies and redirects. The caller's configured
    # origin is the only recipient of this stage's Authorization header.
    headers = {"Authorization": "Bearer " + stage.key} if stage.key else {}
    headers["Accept"] = "application/json" if stage.name == "stt" else "audio/wav, application/octet-stream"
    try:
        return post(stage.url, body, media, headers, stage.timeout)
    except Exception as error:
        # Preserve a status code from the bounded transport helper, but not
        # request bodies, provider response messages, configured URLs or keys.
        status = re.fullmatch(r"HTTP ([1-5][0-9]{2})", str(error)) if type(error) is RuntimeError else None
        raise NativeAudioError(f"{stage.name} provider HTTP {status[1]}" if status
                               else f"{stage.name} provider request failed") from None


def _multipart(stage, pcm):
    boundary = "Xiaohe" + uuid.uuid4().hex
    def field_part(key, value):
        return (f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n'
                f"{value}\r\n").encode("utf-8")
    prefix = (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; '
              'filename="speech.wav"\r\nContent-Type: audio/wav\r\n\r\n').encode("ascii")
    payload = field_part("model", stage.model) + field_part("response_format", "json")
    payload += prefix + _wav(pcm) + f"\r\n--{boundary}--\r\n".encode("ascii")
    return payload, f"multipart/form-data; boundary={boundary}"


def _speech_pcm(body, media):
    # We request WAV and verify the bounded mono/stereo PCM WAV before decoding.
    # Unexpected provider bytes do not reach a generic media demuxer or FFmpeg.
    if (media not in _WAV_TYPES or not 12 <= len(body) <= WAV_LIMIT
            or body[:4] != b"RIFF" or body[8:12] != b"WAVE"):
        raise NativeAudioError("tts provider did not return bounded WAV audio")
    try:
        with wave.open(io.BytesIO(body), "rb") as wav:
            if (wav.getsampwidth() != 2 or wav.getnchannels() not in (1, 2)
                     or not 8000 <= wav.getframerate() <= 96000
                     or not 0 < wav.getnframes() <= 90 * wav.getframerate()):
                raise ValueError
            # A partial or unaligned WAVE data chunk must not masquerade as a valid reply.
            if len(wav.readframes(wav.getnframes() + 1)) != wav.getnframes() * wav.getnchannels() * 2:
                raise ValueError
    except (OSError, ValueError, EOFError, wave.Error):
        raise NativeAudioError("tts provider returned invalid PCM16 WAV audio") from None
    return _normalize_pcm(body, "ffmpeg", "wav")


class ConfiguredAudio:
    def __init__(self, inherited, stt: dict, tts: dict, environ=os.environ):
        self._inherited = inherited
        self._stt = _stage("stt", stt, environ)
        self._tts = _stage("tts", tts, environ)

    def transcribe(self, pcm):
        if self._stt is None:
            return self._inherited.transcribe(pcm)
        payload, media = _multipart(self._stt, pcm)
        body, received = _post_stage(self._stt, payload, media)
        if (not 0 < len(body) <= _TRANSCRIPT_LIMIT
                or not (received == "application/json" or received.endswith("+json"))):
            raise NativeAudioError("stt provider did not return bounded JSON")
        try:
            obj = json.loads(body)
        except (ValueError, RecursionError):
            raise NativeAudioError("stt provider returned invalid JSON") from None
        if type(obj) is not dict or ("error" in obj and obj["error"]) or type(obj.get("text")) is not str:
            raise NativeAudioError("stt provider returned no transcript")
        return obj["text"].strip()[:1600]

    def open_caption_preview(self, on_partial):
        if self._stt is not None:
            return None
        preview = getattr(self._inherited, "open_caption_preview", None)
        return preview(on_partial) if callable(preview) else None

    def speak(self, text):
        if self._tts is None:
            return self._inherited.speak(text)
        if type(text) is not str or not 1 <= len(text.strip()) <= SPEAK_LIMIT or len(text) > SPEAK_LIMIT:
            raise NativeAudioError("Invalid synthesis text")
        payload = {"model": self._tts.model, "input": text,
                   "voice": self._tts.voice, "response_format": "wav"}
        body, media = _post_stage(self._tts, json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                                  "application/json")
        return _speech_pcm(body, media)

    def speak_private(self, text):
        offline = getattr(self._inherited, "speak_private", None)
        if not callable(offline):
            raise NativeAudioError("Offline private synthesis unavailable")
        # No fallback to either public provider, even on a transient failure.
        return offline(text)

    async def stream_speech(self, text, *, fallback=True):
        if self._tts is None:
            stream = getattr(self._inherited, "stream_speech", None)
            if callable(stream):
                async with contextlib.aclosing(stream(text, fallback=fallback)) as chunks:
                    async for block in chunks:
                        yield block
                return
        if not fallback:
            raise NativeAudioError("Configured provider has no native streaming PCM")
        # The OpenAI-compatible API is requested as WAV rather than claiming
        # streaming support across arbitrary providers. Publish normalized PCM
        # in bounded chunks; the single remote request is off the event loop.
        pcm = await asyncio.to_thread(self.speak, text)
        if type(pcm) is not bytes or not 0 < len(pcm) <= PCM_LIMIT or len(pcm) % 2:
            raise NativeAudioError("Speech PCM exceeded limits")
        for offset in range(0, len(pcm), _CHUNK):
            yield pcm[offset:offset + _CHUNK]
