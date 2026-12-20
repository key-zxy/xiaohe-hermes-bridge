import asyncio
import json
import math
from pathlib import Path
import struct
import sys
from types import SimpleNamespace
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bridge"))
import device_relay as r


class Preview:
    def __init__(self, on_partial):
        self.on_partial = on_partial
        self.closed = False
        self.pushed = 0

    def push_audio(self, data):
        assert data and len(data) % 640 == 0
        self.pushed += len(data)
        if self.pushed >= 5120 and self.pushed - len(data) < 5120:
            self.on_partial("刚说出")

    def cancel(self):
        self.closed = True
        self.on_partial("过期字幕")


class Audio:
    ffmpeg = "unused"
    def __init__(self):
        self.previews = []
        self.final_calls = 0

    def open_caption_preview(self, callback):
        p = Preview(callback)
        self.previews.append(p)
        return p

    def transcribe(self, data):
        assert len(data) > 5120
        self.final_calls += 1
        return "刚说完的一句话"

    def speak_private(self, text):
        return bytes(960)


class Semantic:
    async def turn(self, user, control, **kwargs):
        assert user == "刚说完的一句话", "preview must not reach Hermes"
        return SimpleNamespace(end=False, private=True, text="私密内容不出现在屏幕")


class Captions(unittest.IsolatedAsyncioTestCase):
    async def test_real_relay_partial_then_final_and_private_reply_mask(self):
        await self.exercise(True)

    async def test_older_apk_no_preview_and_no_caption_frames(self):
        await self.exercise(False)

    async def exercise(self, captions):
        audio=Audio()
        finished=asyncio.Event()
        async def handle(reader, writer):
            try:
                await r.conversation(reader, writer, "fixture", audio, voice_local=True,
                                     native_audio=audio, semantic_factory=Semantic, gain=1)
            finally:
                writer.close()
                await writer.wait_closed()
                finished.set()

        async with await asyncio.start_server(handle, "127.0.0.1", 0) as srv:
            reader,writer = await asyncio.open_connection("127.0.0.1", srv.sockets[0].getsockname()[1])
            async def send(kind, data):
                if isinstance(data,dict):
                    data=json.dumps(data).encode()
                writer.write(struct.pack(">BI",kind,len(data))+data)
                await writer.drain()
            async def receive(test):
                async with asyncio.timeout(3):
                    while True:
                        kind, body=await r.read_frame(reader)
                        if kind!=r.STATUS:
                            continue
                        update=json.loads(body)
                        self.assertNotIn("过期字幕",str(update))
                        self.assertNotIn("私密内容不出现在屏幕",str(update))
                        if not captions:
                            self.assertNotEqual(update.get("type"),"caption")
                        if test(update):
                            return update

            await send(r.HELLO, dict(version=2,rate=16000,channels=2,token="fixture",captions=captions,
                                    device_id="fixture-speaker",wake_id="wake-1",wake_confidence=.9,
                                    profile="generic",capabilities=["voice"]))
            await receive(lambda p:p.get("state")=="listening")
            voiced=b"".join(struct.pack("<hh",x,x) for x in
                            (round(5000*math.sin(2*math.pi*440*i/16000)) for i in range(320)))
            await send(r.INPUT, voiced*25)
            if captions:
                partial=await receive(lambda p:p.get("type")=="caption")
                self.assertEqual(partial["text"],"刚说出")
                self.assertFalse(partial["final"])
                self.assertEqual(audio.final_calls,0)
            await send(r.INPUT, bytes(1280*40))
            if captions:
                final=await receive(lambda p:p.get("type")=="caption" and p["final"])
                self.assertEqual(final["text"],"刚说完的一句话")
                self.assertTrue(audio.previews[0].closed)
            else:
                self.assertFalse(audio.previews)
            reply=await receive(lambda p:p.get("state")=="speaking")
            self.assertEqual(reply["current"]["assistant"],"正在播报查询结果")
            self.assertEqual(audio.final_calls,1)
            await send(r.END,b"")
            writer.close()
            await writer.wait_closed()
            await asyncio.wait_for(finished.wait(),2)


if __name__ == "__main__":
    unittest.main()
