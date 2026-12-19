"""Opt-in phone relay: dedicated voice/control credentials, exact IPv4, tool-free voice."""
import asyncio
from contextlib import AsyncExitStack
import ipaddress
import os
from pathlib import Path
import re
import sys

from xiaohe_phone_control import configured_control, configured_pairing

PRIVATE = tuple(ipaddress.IPv4Network(x) for x in ("10.0.0.0/8","172.16.0.0/12","192.168.0.0/16"))
LEGACY_PORT = 18878


def config(env):
    def private(name):
        p = ipaddress.IPv4Address(env[name])
        if not any(p in net for net in PRIVATE):
            raise ValueError(f"{name} requires a specific RFC1918 IPv4")
        return str(p)
    bind, peer = private("XIAOHE_PHONE_BIND"), private("XIAOHE_PHONE_DEVICE")
    pair = configured_pairing(env)
    token = pair[0] if pair is not None else env["XIAOHE_PHONE_TOKEN"]
    port = int(env.get("XIAOHE_PHONE_PORT","18879"))
    if (bind==peer or not 1024<=port<=65535 or port==int(env.get("LX04_PORT",LEGACY_PORT))
            or not re.fullmatch("[0-9a-f]{64}",token)
            or token in (env.get("LX04_TOKEN"), env.get("LX04_CONTROL_KEY"))):
        raise ValueError("Use an independent phone IPv4, port and 64-hex token")
    return bind, peer, port, token


async def serve_relay(bind, peer, port, token, audio, session, bridge, socket_path, launch):
    async with AsyncExitStack() as stack:
        if bridge is not None:
            listener = await bridge.run_local(socket_path)
            await stack.enter_async_context(listener)
            stack.callback(bridge.disconnect)
        server = await launch(bind, port, peer, token, audio, control=bridge, voice_local=False,
                              native_audio=audio, semantic_factory=lambda: session, threshold=350, gain=2.)
        await stack.enter_async_context(server)
        await server.serve_forever()


async def main():
    bind, peer, port, token = config(os.environ)
    bridge, socket_path = configured_control(os.environ, token)
    base = Path(__file__).resolve().parent
    home = Path(os.environ["HERMES_HOME"]).resolve()
    sys.path[:0]=[str(base),str(home/"hermes-agent")]
    os.environ["PYTHONPATH"]=os.pathsep.join([str(base),str(home/"hermes-agent")])
    from agent.secret_scope import build_profile_secret_scope,set_secret_scope,reset_secret_scope
    from lx04_relay import launch
    from xiaohe_native_audio import InstalledWebAppAudio
    from xiaohe_native_live import ManagedSpeaker
    state = set_secret_scope(build_profile_secret_scope(home), profile_home=str(home))
    try:
        audio = InstalledWebAppAudio(home)
        root = Path("/run/user") / str(os.getuid()) / "xiaohephone"
        session = ManagedSpeaker(root, None, home, tool_less=True)
        # Explicit try/finally also tears down an isolated child if startup fails.
        try:
            await session.__aenter__()
            # The owner's stdio MCP and this private child conversation never share tools.
            await serve_relay(bind, peer, port, token, audio, session, bridge, socket_path, launch)
        finally:
            await session.__aexit__(None,None,None)
    finally:
        reset_secret_scope(state)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
