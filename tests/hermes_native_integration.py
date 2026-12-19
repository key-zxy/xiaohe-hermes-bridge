import asyncio,json,os,socket,sys,threading,tempfile,time,types
from pathlib import Path
from http.server import ThreadingHTTPServer
if len(sys.argv)!=3:
    raise SystemExit("Usage: python test_xiaohe_native_adapter.py <Hermes checkout> <Xiaohe hermes directory>")
root=Path(sys.argv[1]).resolve(); sys.path.insert(0,str(root)); sys.path.insert(0,str(Path(sys.argv[2]).resolve()))
import xiaohe_voice_gateway as adapter
def control(home,verb,params=None):
    pointer=home/"gateway.sock.path"
    path=pointer.read_text().strip() if pointer.exists() else str(home/"gateway.sock")
    req={"protocol":1,"id":1,"verb":verb,"params":params or {}}
    with socket.socket(socket.AF_UNIX) as p:
        p.settimeout(2); p.connect(path); p.sendall((json.dumps(req)+chr(10)).encode())
        with p.makefile("rb") as f: reply=json.loads(f.readline())
    if not reply.get("ok"): raise ValueError("control refused")
    return reply["result"]
sys.modules["tests.gateway.test_normal_runtime_boot"]=types.SimpleNamespace(control=control)
from tests.gateway.fixtures.local_recovery_probe import Model,child_env,daemon,websocket,rpc
with tempfile.TemporaryDirectory(prefix="xiaohe-native-proof-") as d:
    base=Path(d); home=base/"state"; user=base/"user"; home.mkdir(mode=0o700);user.mkdir(mode=0o700)
    peer=ThreadingHTTPServer(("127.0.0.1",0),Model);peer.requests=[];peer.blocked=threading.Event();peer.release=threading.Event()
    thread=threading.Thread(target=peer.serve_forever,daemon=True);thread.start()
    url=f"http://127.0.0.1:{peer.server_port}/v1"
    (home/"config.yaml").write_text(json.dumps({"gateway":{"multiplex_profiles":False}, "model":{"provider":"custom","default":"local-wire-stub","base_url":url},"auxiliary":{"title_generation":{"enabled":False}},"platform_toolsets":{"cli":[]},"terminal":{"cwd":str(home)}}))
    env=child_env()|dict(HOME=str(user),USERPROFILE=str(user),HERMES_HOME=str(home),PYTHONPATH=str(root),OPENAI_API_KEY="loopback-only",OPENAI_BASE_URL=url,PYTHONUNBUFFERED="1")
    def row(r):
        if "result" not in r: raise RuntimeError(str(r.get("error",{}).get("message","no result")))
        return r["result"]
    async def drive(desc):
        from contextlib import asynccontextmanager, suppress
        from hermes_cli.gateway_client import GatewayClient
        async with websocket(home,desc) as ws:
            created=row(await rpc(ws,"session.create",request_id="xiaohe-fixture",source="gui",cwd=str(home),toolsets=[]))
        sid=created["session_id"]
        scope=adapter.SpeakerScope("xiaohe-speaker",sid,"xiaohe-speaker:fixture","speaker-session-only",frozenset(),False)
        dials=0
        @asynccontextmanager
        async def dial():
            nonlocal dials
            dials+=1
            async with websocket(home,desc,ping_interval=5) as ws:
                async with GatewayClient(ws) as client:
                    loss=None
                    if dials==1:
                        async def drop():
                            if await asyncio.to_thread(peer.blocked.wait,12):
                                await asyncio.sleep(.2)
                                await ws.close()
                        loss=asyncio.create_task(drop())
                    try: yield adapter.BoundGateway(client,scope)
                    finally:
                        if loss:
                            loss.cancel()
                            with suppress(asyncio.CancelledError): await loss
        phases=[]
        async def phase(n): phases.append(n)
        voice=adapter.SpeakerGateway(scope,dial,wall_s=45)
        t=time.monotonic()
        task=asyncio.create_task(voice.turn("BLOCK_STARTED",on_phase=phase))
        if not await asyncio.to_thread(peer.blocked.wait,15):
            raise AssertionError(task.result() if task.done() else "model fixture did not receive the submission")
        await asyncio.sleep(21)
        assert not task.done(), (task.result() if task.done() else None)
        peer.release.set()
        ans=await task
        assert ans.outcome=="ok" and "RECOVERY_ACK" in ans.text,ans
        assert dials==2 and len(peer.requests)==1,(dials,len(peer.requests))
        print(f"PASS production adapter: real Hermes session waited {time.monotonic()-t:.1f}s, reconnected, submitted once",flush=True)
        peer.release.clear();peer.blocked.clear()
        task=asyncio.create_task(voice.turn("BLOCK_STARTED"))
        assert await asyncio.to_thread(peer.blocked.wait,12)
        assert await voice.cancel_current()
        peer.release.set()
        decision=await task
        assert decision.outcome in {"cancelled","cancel_requested","cancel_unconfirmed"},decision
        assert (await voice.wait_cancelled(timeout=12)).stopped
        print("PASS production adapter: exact in-flight cancellation",flush=True)
    try:
        with daemon(root,home,env,barrier=False) as (_proc,desc):
            asyncio.run(drive(desc))
    finally:
        peer.release.set();peer.shutdown();peer.server_close();thread.join(5)
