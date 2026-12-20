import asyncio
import json
import math
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
import struct
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bridge"))
import device_relay as relay
from xiaohe_native_live import ManagedSpeaker
from xiaohe_voice_gateway import GatewayDecision


def tone(packets):
    return b"".join(struct.pack("<hh", s, s) for s in
                    (round(1000*math.sin(i*.18)) for i in range(320*packets)))


class Timing(unittest.TestCase):
    def test_thinking_pause_does_not_split(self):
        v=relay.VAD(400,1.4,2)
        self.assertEqual(v.feed(tone(30)+bytes(1280*50)),[])
        self.assertEqual(v.feed(tone(15)+bytes(1280*69)),[])
        self.assertEqual(len(v.feed(bytes(1280))),1)

class SilentExit(unittest.IsolatedAsyncioTestCase):
    async def test_even_old_exact_phrase_goes_to_model_before_wire_end(self):
        seen=[]
        ended=asyncio.Event()
        class Audio:
            def transcribe(self, pcm):
                self.pcm=pcm
                return "退下吧"
            def speak(self,text):
                raise AssertionError("must not synthesize a confirmation")
        class Model:
            async def turn(self,*args,**kwargs):
                seen.append((args[0], args[1] is control))
                return GatewayDecision(end=True)
        class Device:
            done=asyncio.Event()
            async def call(self,op,args):
                seen.append((op,args))
                return {"ok":True}
        class Control:
            device=Device()
            def admit(self,op,args):
                self.op=op
                return args
        audio=Audio();control=Control()
        async def server(reader,writer):
            try:
                await relay.conversation(reader,writer,"fixture",audio,silence=1.4,
                                         control=control,semantic_factory=Model)
            finally:
                writer.close()
                await writer.wait_closed()
                ended.set()
        async with await asyncio.start_server(server,"127.0.0.1",0) as listener:
            r,w=await asyncio.open_connection("127.0.0.1",listener.sockets[0].getsockname()[1])
            def send(k,b):
                w.write(struct.pack(">BI",k,len(b))+b)
            try:
                send(relay.HELLO,json.dumps(dict(version=2,rate=16000,channels=2,token="fixture",captions=True,
                                                device_id="fixture-speaker",wake_id="wake-1",wake_confidence=.9,
                                                profile="generic",capabilities=["voice"])).encode())
                for pcm in (tone(28),bytes(1280*50),bytes(1280*20)):
                    send(relay.INPUT,pcm)
                await w.drain()
                frames=[]
                async with asyncio.timeout(5):
                    while True:
                        kind,data=await relay.read_frame(r)
                        frames.append((kind,data))
                        if kind==relay.END:break
                self.assertEqual(seen,[("退下吧",True)])
                self.assertTrue(hasattr(audio,"pcm"))
                self.assertFalse(any(k==relay.OUTPUT for k,_ in frames))
            finally:
                w.close()
                await w.wait_closed()
            await asyncio.wait_for(ended.wait(),2)


class ExitOnlyCatalog(unittest.IsolatedAsyncioTestCase):
    async def test_only_empty_exit_for_the_current_turn(self):
        speaker=ManagedSpeaker(Path.cwd(), None, Path.cwd(), tool_less=True, end_only=True)
        self.assertEqual(speaker.tools, frozenset({"end_conversation"}))
        control=object()
        async def tool(name,args,current):
            speaker.active={"used":False,"result":None,"bridge":control,"still_current":lambda:current}
            reader=SimpleNamespace(readline=AsyncMock(return_value=json.dumps(dict(name=name,arguments=args)).encode()+b"\n"))
            output=[]
            writer=SimpleNamespace(write=output.append,drain=AsyncMock(),wait_closed=AsyncMock(),close=lambda:None)
            with patch("device_relay.send_desktop_exit",new_callable=AsyncMock) as send:
                await speaker._tools(reader,writer)
                if name=="end_conversation" and args=={} and current:
                    send.assert_awaited_once_with(control)
                    self.assertTrue(speaker.active["result"].end)
                    self.assertTrue(json.loads(output[0])["ok"])
                else:
                    send.assert_not_called()
                    self.assertIsNone(speaker.active["result"])
                    self.assertFalse(json.loads(output[0])["ok"])
        await tool("delete_page",{},True)
        await tool("end_conversation",{"target":"other"},True)
        await tool("end_conversation",{},False)
        await tool("end_conversation",{},True)


if __name__=="__main__":
    unittest.main()
