"""Independent public speech stages, tested with explicit loopback providers only."""
import asyncio
from contextlib import contextmanager
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import sys
import threading
import unittest
from unittest.mock import patch
import wave

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bridge.configured_audio import ConfiguredAudio, NativeAudioError


def wav_bytes(pcm, rate=24000, channels=1):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as f:
        f.setparams((channels, 2, rate, 0, "NONE", ""))
        f.writeframes(pcm)
    return buf.getvalue()


def parse_multipart(body, content_type):
    heads = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("ascii")
    parts = BytesParser(policy=policy.default).parsebytes(heads + body)
    return {p.get_param("name", header="content-disposition"): p for p in parts.iter_parts()}


@contextmanager
def peer(make_response):
    records = []
    class Receiver(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            size = int(self.headers["Content-Length"])
            request = (self.path, self.headers, self.rfile.read(size))
            records.append(request)
            status, headers, body = make_response(request)
            self.send_response(status)
            for k, v in headers.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
    with ThreadingHTTPServer(("127.0.0.1", 0), Receiver) as server:
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .01}, daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/v1", records
        finally:
            server.shutdown()
            worker.join(2)


def succeeds(content_type, body):
    return lambda _: (200, {"Content-Type": content_type}, body)


def config(endpoint, model, env=None, **extras):
    return {"backend": "openai", "base_url": endpoint, "model": model,
            **({"api_key_env": env} if env else {}), **extras}


class FakeWebApp:
    def __init__(self):
        self.calls = []
        self.stream_closed = 0

    def transcribe(self, pcm):
        self.calls.append(("stt", pcm))
        return "inherited transcription"

    def speak(self, text):
        self.calls.append(("tts", text))
        return b"\x07\x00"

    def speak_private(self, text):
        self.calls.append(("private", text))
        return b"\x09\x00"

    def open_caption_preview(self, callback):
        self.calls.append(("preview", callback))
        return "preview-handle"

    async def stream_speech(self, text, *, fallback=True):
        self.calls.append(("stream", text, fallback))
        try:
            yield b"\x01\x00"
            yield b"\x02\x00"
        finally:
            self.stream_closed += 1


async def chunks(adapter, text, **kw):
    return [v async for v in adapter.stream_speech(text, **kw)]


class ConfiguredAudioTest(unittest.TestCase):
    def test_two_selected_providers_receive_correct_models_and_keys(self):
        src = b"\xfe\xff\x01\x00" * 300
        output = b"\xc0\x00" * 6000
        profile = FakeWebApp()
        with peer(succeeds("application/json", '{"text":" 你好小赫 "}'.encode())) as (stt, stt_seen), \
             peer(succeeds("audio/wav", wav_bytes(output))) as (tts, tts_seen):
            adapter = ConfiguredAudio(profile, config(stt + "/", "vendor/zh-asr:v2", "STT_KEY", timeout=7),
                                      config(tts, "other-speech-3", "TTS_KEY", voice="amber", timeout=11),
                                      environ={"STT_KEY": "only-stt-fixture", "TTS_KEY": "only-tts-fixture"})
            self.assertEqual(adapter.transcribe(src), "你好小赫")
            self.assertEqual(adapter.speak("播报测试"), output)
            self.assertIsNone(adapter.open_caption_preview(lambda _: None))
            values = asyncio.run(chunks(adapter, "分块播报"))
            self.assertEqual(b"".join(values), output)
            self.assertEqual([len(x) for x in values], [4800, 4800, 2400])
            self.assertEqual(adapter.speak_private("private fixture"), b"\x09\x00")
            self.assertEqual(profile.calls, [("private", "private fixture")])

            self.assertEqual(len(stt_seen), 1)
            path, heads, body = stt_seen[0]
            self.assertEqual(path, "/v1/audio/transcriptions")
            self.assertEqual(heads["Authorization"], "Bearer only-stt-fixture")
            self.assertNotIn(b"only-stt-fixture", body)
            parts = parse_multipart(body, heads["Content-Type"])
            self.assertEqual(parts["model"].get_payload(decode=True), b"vendor/zh-asr:v2")
            self.assertEqual(parts["response_format"].get_payload(decode=True), b"json")
            self.assertEqual(parts["file"].get_filename(), "speech.wav")
            self.assertEqual(parts["file"].get_content_type(), "audio/wav")
            with wave.open(io.BytesIO(parts["file"].get_payload(decode=True)), "rb") as speech:
                self.assertEqual((speech.getframerate(), speech.getnchannels(), speech.getsampwidth()),
                                 (16000, 1, 2))
                self.assertEqual(speech.readframes(speech.getnframes()), src)

            self.assertEqual(len(tts_seen), 2)
            for (path, heads, body), spoken in zip(tts_seen, ["播报测试", "分块播报"]):
                self.assertEqual(path, "/v1/audio/speech")
                self.assertEqual(heads["Authorization"], "Bearer only-tts-fixture")
                self.assertNotIn(b"only-tts-fixture", body)
                self.assertEqual(json.loads(body), {"model": "other-speech-3", "input": spoken,
                                                   "voice": "amber", "response_format": "wav"})
            with self.assertRaisesRegex(NativeAudioError, "no native streaming"):
                asyncio.run(chunks(adapter, "no fallback", fallback=False))
            self.assertEqual(len(tts_seen), 2)

    def test_each_stage_can_inherit_independently_and_tts_can_be_anonymous(self):
        profile = FakeWebApp()
        mono = b"\x30\x00" * 320
        stereo = b"\x20\x00\x40\x00" * 320
        with peer(succeeds("audio/x-wav", wav_bytes(stereo, rate=16000, channels=2))) as (url, seen):
            adapter = ConfiguredAudio(profile, {}, config(url, "local-tts"),
                                      environ={"OPENAI_API_KEY": "must-not-use-this"})
            self.assertEqual(adapter.transcribe(mono), "inherited transcription")
            self.assertEqual(adapter.speak("hello"), b"\x30\x00" * 480)
            fn = lambda text: text
            self.assertEqual(adapter.open_caption_preview(fn), "preview-handle")
            _, heads, body = seen[0]
            self.assertIsNone(heads["Authorization"])
            self.assertEqual(json.loads(body)["voice"], "alloy")
            self.assertEqual(profile.calls, [("stt", mono), ("preview", fn)])

        with peer(succeeds("application/json", b'{"text":"remote"}')) as (url, seen):
            adapter = ConfiguredAudio(profile, config(url, "local-stt"), {"backend": "inherit", "base_url": "unused"})
            self.assertEqual(adapter.transcribe(mono), "remote")
            self.assertIsNone(adapter.open_caption_preview(fn))
            self.assertEqual(adapter.speak("local"), b"\x07\x00")
            self.assertEqual(asyncio.run(chunks(adapter, "stream", fallback=False)), [b"\x01\x00", b"\x02\x00"])
            self.assertEqual(profile.calls[-2:], [("tts", "local"), ("stream", "stream", False)])
            self.assertEqual(profile.stream_closed, 1)
            self.assertEqual(len(seen), 1)

    def test_closing_inherited_stream_closes_producer(self):
        profile = FakeWebApp()
        adapter = ConfiguredAudio(profile, {}, {})
        async def abandon():
            stream = adapter.stream_speech("local")
            self.assertEqual(await stream.__anext__(), b"\x01\x00")
            await stream.aclose()
        asyncio.run(abandon())
        self.assertEqual(profile.stream_closed, 1)

    def test_redirect_does_not_forward_key_or_audio_and_does_not_switch_providers(self):
        profile = FakeWebApp()
        with peer(succeeds("application/json", b"{}")) as (sink, target_requests):
            for code in (301, 302, 303, 307, 308):
                def redirect(_):
                    return code, {"Location": sink + "/unexpected"}, b"secret-redirect-response"
                with peer(redirect) as (origin, records):
                    adapter = ConfiguredAudio(profile, config(origin, "asr", "A"), config(origin, "tts", "B"),
                                              environ={"A": "redacted-stt", "B": "redacted-tts"})
                    with self.assertRaisesRegex(NativeAudioError, f"stt provider HTTP {code}"):
                        adapter.transcribe(b"\0\0")
                    with self.assertRaisesRegex(NativeAudioError, f"tts provider HTTP {code}"):
                        adapter.speak("only origin")
                    self.assertEqual(len(records), 2)
            self.assertEqual(target_requests, [])
            self.assertEqual(profile.calls, [])

    def test_errors_never_fall_back_to_public_tts_or_inherited_stt(self):
        class BrokenOffline(FakeWebApp):
            def speak_private(self, text):
                raise RuntimeError("local offline unavailable")

        profile = BrokenOffline()
        def bad(_):
            return 401, {"Content-Type": "application/json"}, b'{"error":"private-api-key"}'
        with peer(bad) as (url, seen):
            adapter = ConfiguredAudio(profile, config(url, "stt"), config(url, "tts"))
            with self.assertRaisesRegex(NativeAudioError, "^stt provider HTTP 401$"):
                adapter.transcribe(b"\0\0")
            with self.assertRaisesRegex(NativeAudioError, "^tts provider HTTP 401$"):
                adapter.speak("public")
            with self.assertRaisesRegex(RuntimeError, "local offline unavailable"):
                adapter.speak_private("leave local only")
            self.assertEqual(len(seen), 2)
            self.assertEqual(profile.calls, [])

    def test_strict_provider_response_bounds_and_input_formats(self):
        def responses(request):
            path, _, body = request
            if path.endswith("transcriptions"):
                return 200, {"Content-Type": "application/json"}, b'{"text":"' + b"*" * (50 * 1024) + b'"}'
            text = json.loads(body)["input"]
            if text == "partial":
                return 200, {"Content-Type": "audio/wave"}, wav_bytes(b"\0\0" * 100)[:-1]
            return 200, {"Content-Type": "audio/wav"}, b"NOT WAV"
        with peer(responses) as (url, seen):
            adapter = ConfiguredAudio(FakeWebApp(), config(url, "stt"), config(url, "tts"))
            with self.assertRaisesRegex(NativeAudioError, "PCM16 mono"):
                adapter.transcribe(b"\x00")
            with self.assertRaisesRegex(NativeAudioError, "Invalid synthesis text"):
                adapter.speak("x"*1501)
            self.assertEqual(seen, [])
            with self.assertRaisesRegex(NativeAudioError, "bounded JSON"):
                adapter.transcribe(b"\0\0")
            with self.assertRaisesRegex(NativeAudioError, "bounded WAV"):
                adapter.speak("invalid")
            with self.assertRaisesRegex(NativeAudioError, "invalid PCM16 WAV"):
                adapter.speak("partial")

    def test_bad_url_headers_model_and_timeout_fail_closed(self):
        profile = FakeWebApp()
        nowhere = "https://api.example.test/v1"
        for url in ("http://remote.example/v1", "http://localhost.example:2/v1", "file:///secret.txt",
                    "https://user:password@api.example.test/v1", "https://api.example.test/v1?key=hidden",
                    "https://api.example.test:0/v1", "https://api.example.test:65536/v1",
                    "https://api.example.test/v1#frag", "https://api.example.test\\bad", " https://example.test",
                    "https://api.example.test/\npath", "http://127.0.0.1%40host:10/v1"):
            with self.subTest(url=url), self.assertRaisesRegex(NativeAudioError, "base_url"):
                ConfiguredAudio(profile, config(url, "m"), {})
        for stage, secret_env in [(config(nowhere, ""), {}), (config(nowhere, "m\nheader"), {}),
                                  (config(nowhere, "m", "MISSING"), {}),
                                  (config(nowhere, "m", "bad-var"), {}),
                                  (config(nowhere, "m", "BAD"), {"BAD": "fixture\r\nX-Hidden: val"}),
                                  (config(nowhere, "m", timeout=False), {}),
                                  (config(nowhere, "m", timeout=float("nan")), {}),
                                  (config(nowhere, "m", timeout=9999), {})]:
            with self.assertRaises(NativeAudioError):
                ConfiguredAudio(profile, stage, {}, secret_env)
        # HTTPS and explicit IPv6 loopback are allowed, but this mock never makes a request.
        with patch("bridge.configured_audio.post", return_value=(b'{"text":"ok"}', "application/json")) as post_mock:
            adapter = ConfiguredAudio(profile, config("http://[::1]:9001/v1/", "m", "TOKEN", timeout=13.5), {},
                                      {"TOKEN": "own-stt-token"})
            self.assertEqual(adapter.transcribe(b"\0\0"), "ok")
            url, _, _, heads, timeout = post_mock.call_args.args
            self.assertEqual(url, "http://[::1]:9001/v1/audio/transcriptions")
            self.assertEqual(heads["Authorization"], "Bearer own-stt-token")
            self.assertEqual(timeout, 13.5)
            adapter = ConfiguredAudio(profile, config("http://localhost:1234/v1", "m"), {})
            self.assertEqual(adapter.transcribe(b"\0\0"), "ok")
            self.assertEqual(post_mock.call_args.args[0], "http://127.0.0.1:1234/v1/audio/transcriptions")
        ConfiguredAudio(profile, config(nowhere, "m"), {})


if __name__ == "__main__":
    unittest.main()
