"""Xiaohe PCM <-> installed Hermes WebApp audio routes (loopback only).

Only caller-selected public synthesis uses the WebApp provider. Private result
speech remains offline through the existing Piper callback.
"""
import asyncio
import base64
import binascii
import http.client
import io
import json
import queue
import re
import struct
import subprocess
import threading
import wave
from array import array
from contextlib import closing, nullcontext
from itertools import chain
from pathlib import Path
from urllib.parse import urlsplit

STT_LIMIT = 16000 * 2 * 45
SPEAK_LIMIT = 1500
WAV_LIMIT = 6 * 1024 * 1024
JSON_LIMIT = 8 * 1024 * 1024
PCM_LIMIT = 24000 * 2 * 90
_ALLOWED_TYPES = {
    "wav", "wave", "x-wav", "mpeg", "mp3", "x-mp3", "ogg", "opus", "webm",
    "mp4", "m4a", "x-m4a", "aac", "flac", "x-flac",
}


class NativeAudioError(RuntimeError):
    """Failure safe to show in logs; never includes inputs, response bodies or credentials."""


def _wav(pcm):
    if type(pcm) is not bytes or not 0 < len(pcm) <= STT_LIMIT or len(pcm) % 2:
        raise NativeAudioError("Expected bounded PCM16 mono speech")
    stream = io.BytesIO()
    with wave.open(stream, "wb") as out:
        out.setparams((1, 2, 16000, 0, "NONE", ""))
        out.writeframes(pcm)
    return stream.getvalue()


def _data_audio(obj):
    encoded = obj.get("data_url")
    if type(encoded) is not str or len(encoded) > JSON_LIMIT:
        raise NativeAudioError("WebApp did not return valid speech audio")
    head, sep, content = encoded.partition(",")
    if not (sep and head.startswith("data:audio/") and head.endswith(";base64")
            and head[11:-7].lower() in _ALLOWED_TYPES):
        raise NativeAudioError("WebApp speech format not supported")
    try:
        data = base64.b64decode(content, validate=True)
    except (ValueError, binascii.Error):
        raise NativeAudioError("Invalid WebApp speech audio") from None
    if not 0 < len(data) <= WAV_LIMIT:
        raise NativeAudioError("WebApp speech audio exceeded limits")
    return data, head[11:-7].lower()


def _decode_existing_mp3(data):
    # Faster Whisper already supplies PyAV inside the installed Hermes venv.
    # Explicit MP3 demuxer + in-memory IO: provider bytes cannot name URLs or play lists.
    try:
        import av
    except ImportError:
        return None
    try:
        output = bytearray()
        with av.open(io.BytesIO(data), mode="r", format="mp3") as container:
            if len(container.streams.audio) != 1:
                raise NativeAudioError("Invalid MP3 speech stream")
            resample = av.AudioResampler(format="s16", layout="mono", rate=24000)
            def append(frames):
                for frame in frames:
                    count = frame.samples * 2
                    if count < 0 or len(output) + count > PCM_LIMIT:
                        raise NativeAudioError("Speech PCM exceeded limits")
                    output.extend(bytes(frame.planes[0])[:count])
            for frame in container.decode(audio=0):
                append(resample.resample(frame))
            append(resample.resample(None))
        if not output or len(output) % 2:
            raise NativeAudioError("Invalid MP3 speech output")
        return bytes(output)
    except Exception:
        raise NativeAudioError("Could not decode WebApp MP3") from None


def _normalize_pcm(data, ffmpeg, declared=None):
    if type(data) is not bytes or not 0 < len(data) <= WAV_LIMIT:
        raise NativeAudioError("Invalid speech data")
    try:
        with wave.open(io.BytesIO(data), "rb") as src:
            channels, width, rate = src.getnchannels(), src.getsampwidth(), src.getframerate()
            if channels in (1, 2) and width == 2 and 8000 <= rate <= 96000:
                pcm = src.readframes(rate * 90 + 1)
                frame_bytes = channels * 2
                if not 0 < len(pcm) <= rate * 90 * frame_bytes or len(pcm) % frame_bytes:
                    raise NativeAudioError("Invalid speech PCM")
                if channels == 1 and rate == 24000:
                    return pcm
                fmt = "<h" if channels == 1 else "<hh"
                values = array("h", (parts[0] if channels == 1 else (parts[0] + parts[1]) // 2
                                     for parts in struct.iter_unpack(fmt, pcm)))
                # Match the relay's fixed 24k wire. Piper WAV is commonly 22.05k; no FFmpeg needed.
                frames = max(1, len(values) * 24000 // rate)
                result = bytearray(frames * 2)
                for i in range(frames):
                    start, blend = divmod(i * rate, 24000)
                    left, right = values[start], values[min(start + 1, len(values) - 1)]
                    struct.pack_into("<h", result, i * 2, (left * (24000-blend) + right * blend) // 24000)
                return bytes(result)
    except (wave.Error, EOFError):
        pass
    if declared in {"mpeg", "mp3", "x-mp3"}:
        decoded = _decode_existing_mp3(data)
        if decoded is not None:
            return decoded
    try:
        wrote = subprocess.run(
            [ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error",
             "-protocol_whitelist", "pipe", "-i", "pipe:0", "-t", "90",
             "-ac", "1", "-ar", "24000", "-f", "s16le", "pipe:1"],
            input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=12, check=True,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        raise NativeAudioError("Could not decode speech audio") from None
    if not 0 < len(wrote) <= PCM_LIMIT or len(wrote) % 2:
        raise NativeAudioError("Invalid speech PCM")
    return wrote


class _StreamPCM24:
    """Convert live int16 mono while preserving block alignment and per-sentence phase."""
    def __init__(self, rate, channels):
        if type(rate) is not int or not 8000 <= rate <= 96000 or channels != 1:
            raise NativeAudioError("Unsupported native streaming PCM format")
        self.rate = rate
        self.carry = b""
        self.prev = None
        self.i = 0
        self.next_sample = 0
        self.sent = 0

    def feed(self, data):
        if type(data) is not bytes or len(data) > WAV_LIMIT:
            raise NativeAudioError("Invalid native PCM chunk")
        data = self.carry + data
        end = len(data) & ~1
        self.carry = data[end:]
        block = data[:end]
        if self.rate == 24000:
            return self._bounded(block)
        out = bytearray()
        for (value,) in struct.iter_unpack("<h", block):
            if self.prev is not None:
                while self.next_sample < self.i * 24000:
                    blend = self.next_sample - (self.i - 1) * 24000
                    out.extend(struct.pack("<h", (self.prev * (24000-blend) + value * blend) // 24000))
                    self.next_sample += self.rate
            self.prev = value
            self.i += 1
        return self._bounded(bytes(out))

    def _bounded(self, data):
        self.sent += len(data)
        if self.sent > PCM_LIMIT:
            raise NativeAudioError("Native streaming PCM exceeded limits")
        return data

    def finish(self):
        if self.carry:
            raise NativeAudioError("Native PCM contains an incomplete sample")
        if self.rate == 24000 or self.prev is None:
            return b""
        count = max(0, self.i * 24000 // self.rate - self.sent // 2)
        return self._bounded(struct.pack("<h", self.prev) * count)


STT_ROUTE = "/api/audio/transcribe"
TTS_ROUTE = "/api/audio/speak"
TICKET_HEADER = "X-Hermes-Gateway-Ticket"


class _AudioAdapter:
    def __init__(self, *, stt_timeout=25, tts_timeout=30, ffmpeg="ffmpeg", private_wav=None):
        if not (1 <= stt_timeout <= 90 and 1 <= tts_timeout <= 90):
            raise NativeAudioError("Invalid WebApp audio timeout")
        self.stt_timeout, self.tts_timeout = stt_timeout, tts_timeout
        self.ffmpeg, self.private_wav = ffmpeg, private_wav

    def transcribe(self, pcm):
        wav = _wav(pcm)
        obj = self._post(STT_ROUTE, {
            "data_url": "data:audio/wav;base64," + base64.b64encode(wav).decode("ascii"),
            "mime_type": "audio/wav",
        }, self.stt_timeout, 48 * 1024)
        result = obj.get("transcript", obj.get("text"))
        if type(result) is not str:
            raise NativeAudioError("WebApp speech recognition returned no text")
        return result.strip()[:1600]

    def speak(self, text):
        if type(text) is not str or not 1 <= len(text.strip()) <= SPEAK_LIMIT:
            raise NativeAudioError("Invalid synthesis text")
        obj = self._post(TTS_ROUTE, {"text": text}, self.tts_timeout, JSON_LIMIT)
        data, audio_type = _data_audio(obj)
        return _normalize_pcm(data, self.ffmpeg, audio_type)

    def speak_private(self, text):
        # Do not fall back to public TTS if the offline voice is unavailable.
        callback = self.private_wav
        if callback is None:
            from xiaohe_voice_private import synthesize_private
            callback = synthesize_private
        return _normalize_pcm(callback(text), self.ffmpeg)


class NativeAudio(_AudioAdapter):
    """Use official local, fresh one-use native-HTTP tickets, not dashboard or browser tokens."""
    def __init__(self, port, ticket_issuer, **audio):
        super().__init__(**audio)
        if type(port) is not int or not 1 <= port <= 65535:
            raise NativeAudioError("Invalid local WebApp port")
        if not callable(ticket_issuer):
            raise NativeAudioError("A scoped Hermes ticket issuer is required")
        self.port, self.ticket_issuer = port, ticket_issuer

    @classmethod
    def for_profile(cls, home, endpoint, **audio):
        """Attach to an already running Hermes secondary. This never starts a gateway."""
        from hermes_constants import get_default_hermes_root, hermes_home_key
        from hermes_cli.gateway_client import _session_ticket
        path = Path(home).resolve(strict=True)
        if path.parent != (get_default_hermes_root() / "profiles").resolve() or path.name in {"default", "hermes"}:
            raise NativeAudioError("A dedicated voice profile is required for native HTTP")
        if endpoint.profile_id != hermes_home_key(path):
            raise NativeAudioError("Hermes did not attach to the dedicated voice profile")
        parsed = urlsplit(endpoint.api_origin)
        if (parsed.scheme != "http" or parsed.hostname != "127.0.0.1" or not parsed.port
                or parsed.username or parsed.password or parsed.path not in {"", "/"}
                or parsed.query or parsed.fragment):
            raise NativeAudioError("Hermes native audio must use its local advertised endpoint")
        return cls(parsed.port, lambda: _session_ticket(path, endpoint, purpose="native-http"), **audio)

    def _post(self, endpoint, payload, timeout, response_limit):
        req = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf8")
        try:
            ticket = self.ticket_issuer()
        except Exception:
            raise NativeAudioError("Could not issue a scoped local Hermes audio ticket") from None
        if type(ticket) is not str or not re.fullmatch(r"[A-Za-z0-9_.~+/=-]{12,2048}", ticket):
            raise NativeAudioError("Invalid scoped local Hermes audio ticket")
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        try:
            conn.request("POST", endpoint, req, headers={
                TICKET_HEADER: ticket, "Content-Type": "application/json", "Accept": "application/json",
            })
            res = conn.getresponse()
            # No redirects, external host, credential fallback or retries.
            if res.status != 200:
                raise NativeAudioError("Local WebApp audio HTTP " + str(res.status))
            if res.headers.get_content_type() != "application/json":
                raise NativeAudioError("Unexpected WebApp audio response")
            data = res.read(response_limit + 1)
            if len(data) > response_limit:
                raise NativeAudioError("WebApp audio response too large")
            obj = json.loads(data)
        except (OSError, http.client.HTTPException, ValueError, RecursionError):
            raise NativeAudioError("Local WebApp audio request failed") from None
        finally:
            conn.close()
        if type(obj) is not dict or obj.get("ok") is not True:
            raise NativeAudioError("Local WebApp audio provider failed")
        return obj


class InstalledWebAppAudio(_AudioAdapter):
    """Explicit same-service-owner option: invoke the installed WebApp audio handlers in process.

    Runs under the voice service's already configured HERMES_HOME. Does not make an
    HTTP request, read credentials from the WebApp, mock authentication, or start listeners.
    """
    def __init__(self, profile_home, **audio):
        super().__init__(**audio)
        from hermes_constants import get_hermes_home
        from hermes_cli.web_routers import audio as native
        if Path(profile_home).resolve() != Path(get_hermes_home()).resolve():
            raise NativeAudioError("Voice service is not running in the requested Hermes profile")
        self.routes = native

    def open_caption_preview(self, on_partial):
        # Reuse the WebApp's bounded rolling STT preview; never add a cloud recognizer.
        from speech.transcription import transcriber as tt
        from speech.transcription.preview import LOCAL_PROVIDERS, open_preview_session
        with self.routes._config_profile_scope(None):
            if tt._get_provider(tt._load_stt_config()) not in LOCAL_PROVIDERS:
                return None
            return open_preview_session(on_partial=on_partial, purpose="conversation")

    def _native_pieces(self, text, stop):
        # Exactly the resolver, profile scope, cutter and cleaner used by the installed WebApp.
        from speech.synthesis.streaming import resolve_streaming_provider
        from speech.synthesis.text_normalize import _strip_markdown_for_tts
        from tools.tts_tool import _get_provider, _load_tts_config, _resolve_max_text_length

        with self.routes._config_profile_scope(None):
            cfg = _load_tts_config()
            streamer = resolve_streaming_provider(cfg)
            if streamer is None or stop.is_set():
                return
            cap = _resolve_max_text_length(_get_provider(cfg), cfg)
            run_total = 0
            # configured device gets a completed answer, not token deltas. Keep it in one
            # provider request when it fits, so punctuation doesn't re-open TTS.
            for sentence in (text,):
                cleaned = _strip_markdown_for_tts(sentence)
                if not cleaned or stop.is_set():
                    continue
                for piece in self.routes._split_text_for_speak_stream(cleaned, cap):
                    if stop.is_set():
                        return
                    convert = None
                    iterator = iter(streamer.stream(piece))
                    owner = closing(iterator) if hasattr(iterator, "close") else nullcontext(iterator)
                    with owner as provider:
                        for packet in provider:
                            if stop.is_set():
                                return
                            if not packet:
                                continue
                            # Provider commonly learns its true output rate when its first PCM arrives.
                            if convert is None:
                                convert = _StreamPCM24(streamer.sample_rate, streamer.channels)
                            out = convert.feed(packet)
                            run_total += len(out)
                            if run_total > PCM_LIMIT:
                                raise NativeAudioError("Native speech exceeded limits")
                            if out:
                                yield out
                    if convert is not None:
                        out = convert.finish()
                        run_total += len(out)
                        if run_total > PCM_LIMIT:
                            raise NativeAudioError("Native speech exceeded limits")
                        if out:
                            yield out

    async def stream_speech(self, text, *, fallback=True):
        """Yield real WebApp-provider PCM as produced; closing cancels local publication.

        Call this only for public text; private application results must use speak_private().
        Pass fallback=False when verifying the provider actually streams.
        """
        if type(text) is not str or not 1 <= len(text.strip()) <= SPEAK_LIMIT:
            raise NativeAudioError("Invalid synthesis text")
        stop = threading.Event()
        pending = queue.Queue(maxsize=8)
        DONE, FAILED = object(), object()

        def put(value):
            while not stop.is_set():
                try:
                    pending.put(value, timeout=.10)
                    return
                except queue.Full:
                    pass

        def produce():
            sent = False
            try:
                try:
                    with closing(self._native_pieces(text, stop)) as pieces:
                        for piece in pieces:
                            if stop.is_set():
                                return
                            put(piece)
                            sent = True
                except Exception:
                    if sent or not fallback:
                        raise
                if not sent and not stop.is_set():
                    if not fallback:
                        raise NativeAudioError("Configured WebApp provider returned no streaming PCM")
                    # Match the WebApp's last resort only before any audio, never replay a partial reply.
                    data = self.speak(text)
                    for start in range(0, len(data), 4800):
                        if stop.is_set():
                            return
                        put(data[start:start + 4800])
            except Exception:
                put(FAILED)
            finally:
                put(DONE)

        threading.Thread(target=produce, name="xiaohe-webapp-tts", daemon=True).start()
        try:
            while True:
                try:
                    chunk = await asyncio.to_thread(pending.get, True, .20)
                except queue.Empty:
                    continue
                if chunk is DONE:
                    break
                if chunk is FAILED:
                    raise NativeAudioError("Native WebApp streaming speech failed")
                yield chunk
        finally:
            stop.set()

    def _post(self, endpoint, payload, timeout, response_limit):
        async def invoke():
            if endpoint == STT_ROUTE:
                request = self.routes.AudioTranscriptionRequest(**payload)
                return await self.routes.transcribe_audio_upload(request, profile=None)
            if endpoint == TTS_ROUTE:
                request = self.routes.TTSSpeakRequest(**payload)
                return await self.routes.speak_text(request, profile=None)
            raise NativeAudioError("Unsupported local audio operation")

        try:
            # The selected device profile invokes these blocking methods in its audio worker.
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            raise NativeAudioError("Native audio belongs on the relay's audio worker")
        try:
            obj = asyncio.run(asyncio.wait_for(invoke(), timeout=timeout))
            if (type(obj) is not dict or obj.get("ok") is not True
                    or len(json.dumps(obj, ensure_ascii=False).encode("utf8")) > response_limit):
                raise NativeAudioError("Local WebApp audio provider returned invalid output")
            return obj
        except Exception:
            raise NativeAudioError("Installed WebApp audio operation failed") from None
