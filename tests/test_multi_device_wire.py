import asyncio
import json
import struct
import sys
import types
import unittest

from bridge.device_relay import HELLO, STATUS, launch
from bridge.multi_device_session import MultiDeviceCoordinator

# The wire test stops immediately after arbitration; avoid importing the
# optional audio converter and its Hermes-only dependencies.
sys.modules.setdefault("xiaohe_voice_fast", types.SimpleNamespace(audio_parts=lambda *_: ()))


async def frame(reader):
    kind, size = struct.unpack(">BI", await reader.readexactly(5))
    return kind, await reader.readexactly(size)


async def send_hello(writer, device_id, wake_id):
    payload = json.dumps({"version": 2, "rate": 16000, "channels": 2,
                          "token": "a" * 64, "device_id": device_id,
                          "wake_id": wake_id, "wake_confidence": 0.9,
                          "profile": "generic", "capabilities": ["voice"]}).encode()
    writer.write(struct.pack(">BI", HELLO, len(payload)) + payload)
    await writer.drain()


class MultiDeviceWireTest(unittest.TestCase):
    def test_second_client_gets_other_device_state(self):
        async def run():
            coordinator = MultiDeviceCoordinator()
            listener = await launch("127.0.0.1", 0, "127.0.0.1", "a" * 64,
                                    object(), coordinator=coordinator,
                                    allow_peers={"127.0.0.1"})
            port = listener.sockets[0].getsockname()[1]
            first = await asyncio.open_connection("127.0.0.1", port)
            second = await asyncio.open_connection("127.0.0.1", port)
            try:
                await send_hello(first[1], "display", "wake-1")
                kind, body = await frame(first[0])
                self.assertEqual(kind, STATUS)
                self.assertEqual(json.loads(body)["type"], "ready")
                await send_hello(second[1], "tablet", "wake-1")
                kind, body = await frame(second[0])
                self.assertEqual(kind, STATUS)
                state = json.loads(body)
                self.assertEqual(state["status"], "OTHER_DEVICE_RESPONDED")
                self.assertEqual(state["owner_device_id"], "display")
            finally:
                for reader, writer in (first, second):
                    writer.close()
                    await writer.wait_closed()
                listener.close()
                await listener.wait_closed()
        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
