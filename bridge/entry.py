"""Hermes extension entry points; nothing listens at import or during doctor."""
import argparse
import asyncio
from contextlib import AsyncExitStack
import json
import os
from pathlib import Path
import sys

HERE=Path(__file__).resolve().parent


def configure_imports(home=None):
    paths=[str(HERE)]
    if home is not None and (home/"hermes-agent").is_dir():
        paths.append(str(home/"hermes-agent"))
    for path in reversed(paths):
        if path not in sys.path:sys.path.insert(0,path)
    # Hermes' isolated subprocess needs the same installed checkout and helpers.
    present=os.environ.get("PYTHONPATH","").split(os.pathsep)
    os.environ["PYTHONPATH"]=os.pathsep.join(dict.fromkeys(x for x in paths+present if x))


def home_dir():
    from hermes_constants import get_hermes_home
    return Path(get_hermes_home()).resolve()


def default_path():
    try:
        home=home_dir()
    except ImportError:
        home=Path(os.getenv("HERMES_HOME") or Path.home()/".hermes")
    return home/"plugin-data"/"xiaohe-bridge"/"config.json"


async def run_bridge(cfg, env):
    if not hasattr(os,"getuid"):
        raise RuntimeError("The live bridge requires a Linux Hermes host")
    home=home_dir()
    configure_imports(home)
    from agent.secret_scope import build_profile_secret_scope, set_secret_scope, reset_secret_scope
    from device_relay import launch
    from xiaohe_control_bridge import ControlBridge
    from device_control import DEVICE_OPS,validate_device_args
    from multi_device_session import MultiDeviceCoordinator
    from xiaohe_native_audio import InstalledWebAppAudio
    from configured_audio import ConfiguredAudio
    from model_config import ConfiguredSpeaker
    token,key=cfg.credentials(env)
    if key is None:
        control=None
    else:
        control=ControlBridge(key,token,allowed_ops=DEVICE_OPS,validate_args=validate_device_args)
    scope=set_secret_scope(build_profile_secret_scope(home),profile_home=str(home))
    try:
        inherited=InstalledWebAppAudio(home)
        audio=ConfiguredAudio(inherited,cfg.stt,cfg.tts,environ=env)
        root=Path("/run/user")/str(os.getuid())/"xiaohe-device"
        session=ConfiguredSpeaker(root,home,model=cfg.model,environ=env,exit_instruction=cfg.exit_instruction)
        try:
            await session.__aenter__()
            async with AsyncExitStack() as stack:
                if control is not None:
                    local=await control.run_local(cfg.socket_path())
                    await stack.enter_async_context(local)
                    stack.callback(control.disconnect)
                coordinator = MultiDeviceCoordinator() if env.get("XIAOHE_MULTI_DEVICE") == "1" else None
                allow_peers = None
                if coordinator is not None:
                    raw_peers = env.get("XIAOHE_MULTI_DEVICE_PEERS", cfg.peer)
                    allow_peers = frozenset(x.strip() for x in raw_peers.split(",") if x.strip())
                listener=await launch(cfg.bind,cfg.port,cfg.peer,token,audio,control=control,voice_local=False,
                                      coordinator=coordinator,allow_peers=allow_peers,
                                      native_audio=audio,semantic_factory=lambda:session,
                                      **cfg.capture_parameters())
                await stack.enter_async_context(listener)
                print(f"Xiaohe bridge ready ({cfg.transport}, {cfg.name})",flush=True)
                await listener.serve_forever()
        finally:
            await session.__aexit__(None,None,None)
    finally:
        reset_secret_scope(scope)


def run_mcp(cfg):
    if not cfg.allow_control:raise ValueError("Enable relay.allow_control before launching MCP")
    if not hasattr(os,"getuid"):raise RuntimeError("MCP requires a Linux private Unix socket")
    os.environ["DEVICE_CONTROL_SOCKET"]=str(cfg.socket_path())
    from device_mcp import main as serve_stdio
    asyncio.run(serve_stdio())
def main(argv=None):
    ap=argparse.ArgumentParser(prog="hermes xiaohe-bridge")
    ap.add_argument("command",choices=("run","doctor","mcp"))
    ap.add_argument("--config",type=Path,default=None)
    ap.add_argument("--check-credentials",action="store_true",help="Doctor also verifies credential presence/format, not connectivity")
    args=ap.parse_args(argv)
    configure_imports()
    from settings import load,SettingsError,secret
    try:
        cfg=load(args.config or default_path())
        if args.command=="doctor":
            if args.check_credentials:
                cfg.credentials(os.environ)
                for block in (cfg.model,cfg.stt,cfg.tts):
                    if "api_key_env" in block:secret(os.environ,block["api_key_env"])
            print(json.dumps(cfg.health(),ensure_ascii=False))
        elif args.command=="mcp":run_mcp(cfg)
        else:asyncio.run(run_bridge(cfg,os.environ))
        return 0
    except KeyboardInterrupt:
        return 0
    except SettingsError as e:
        print(f"Xiaohe configuration: {e}",file=sys.stderr);return 2
    except Exception as e:
        # Provider exceptions can contain request URLs or credentials; never echo them here.
        print(f"Xiaohe {args.command} failed: {type(e).__name__}",file=sys.stderr);return 1


if __name__=="__main__":raise SystemExit(main())
