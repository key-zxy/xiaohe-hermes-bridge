"""Strict, local JSON settings. Credentials are resolved by environment variable name."""
from dataclasses import dataclass
from pathlib import Path
import ipaddress
import json
import os
import re
from urllib.parse import urlsplit

PRIVATE = tuple(ipaddress.IPv4Network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
STAGE_KEYS = {
    "model": {"backend", "provider", "base_url", "model", "api_key_env"},
    "stt": {"backend", "base_url", "model", "api_key_env", "timeout"},
    "tts": {"backend", "base_url", "model", "api_key_env", "timeout", "voice"},
}
MODES = {"model": {"inherit", "openai", "hermes"}, "stt": {"inherit", "openai"}, "tts": {"inherit", "openai"}}
ENV_NAME = re.compile(r"[A-Z][A-Z0-9_]{1,79}\Z")
NAME = re.compile(r"[a-z][a-z0-9-]{0,19}\Z")


class SettingsError(ValueError):
    pass


def exact(value, keys, name):
    if not isinstance(value, dict) or not set(value) <= set(keys):
        raise SettingsError(f"Unknown or invalid fields in {name}")
    return value


def local_ipv4(value, label):
    try:
        a=ipaddress.IPv4Address(value) if type(value) is str else None
    except ValueError:
        a=None
    if a is None or not any(a in part for part in PRIVATE):
        raise SettingsError(f"{label} must be a specific private IPv4 address")
    return str(a)


def env_name(value, field):
    if type(value) is not str or not ENV_NAME.fullmatch(value):
        raise SettingsError(f"{field} must be an environment variable name, not an inline secret")
    return value


def secret(env, name):
    value=env.get(name)
    if type(value) is not str or not value or len(value)>4096 or any(c in value for c in "\r\n\0"):
        raise SettingsError(f"Set {name} in the service environment")
    return value


def stage(raw, kind):
    value=dict(exact(raw, STAGE_KEYS[kind], kind))
    backend=value.setdefault("backend","inherit")
    if type(backend) is not str or backend not in MODES[kind]:
        raise SettingsError(f"Unknown {kind}.backend")
    required = {"backend"}
    if backend=="inherit":
        if set(value)!=required:
            raise SettingsError(f"{kind}: inherited settings cannot also specify an override")
    elif backend=="hermes":
        if not {"provider","model"} <= value.keys() or not set(value) <= {"backend","provider","model"}:
            raise SettingsError("model.hermes requires provider and model")
    else:
        keys={"base_url","model"}
        if not keys <= value.keys() or "provider" in value:
            raise SettingsError(f"{kind}.openai is missing required fields")
    for key in ("provider","base_url","model","voice"):
        if key in value and (type(value[key]) is not str or not 1<=len(value[key].strip())<=512 or any(c in value[key] for c in "\r\n\0")):
            raise SettingsError(f"Invalid {kind}.{key}")
    if "base_url" in value:
        try:
            u=urlsplit(value["base_url"])
            _=u.port
        except ValueError as e:
            raise SettingsError(f"Invalid {kind}.base_url") from e
        if (not u.hostname or u.username or u.password or u.query or u.fragment
                or not (u.scheme=="https" or u.scheme=="http" and u.hostname in {"127.0.0.1","localhost","::1"})):
            raise SettingsError(f"{kind}.base_url must be HTTPS or explicit loopback HTTP")
        if kind=="model" and u.hostname not in {"127.0.0.1","localhost","::1"} and "api_key_env" not in value:
            raise SettingsError("Remote model override requires api_key_env")
    if "api_key_env" in value:
        env_name(value["api_key_env"],f"{kind}.api_key_env")
    if "timeout" in value:
        if type(value["timeout"]) not in (int,float) or not 1<=value["timeout"]<=90:
            raise SettingsError(f"Invalid {kind}.timeout")
    return value


@dataclass(frozen=True)
class Settings:
    name:str
    mode:str
    bind:str
    peer:str
    port:int
    pairing_env:str
    control_env:str|None
    allow_control:bool
    model:dict
    stt:dict
    tts:dict

    def credentials(self, env):
        shared=secret(env,self.pairing_env)
        if self.mode=="phone":
            from xiaohe_phone_control import derive_pairing_keys
            try: token,control=derive_pairing_keys(shared)
            except ValueError: raise SettingsError("Phone pairing requires the xh1_ format") from None
            return token,(control if self.allow_control else None)
        if not re.fullmatch(r"[0-9a-f]{64}",shared):
            raise SettingsError("LX04 voice token requires 64 lowercase hexadecimal digits")
        control=secret(env,self.control_env) if self.allow_control else None
        if control is not None and (not re.fullmatch(r"[0-9a-f]{64}",control) or control==shared):
            raise SettingsError("LX04 control requires its own 64-character key")
        return shared,control

    def socket_path(self):
        return Path("/run/user") / str(os.getuid()) / ("xiaohe-bridge-"+self.name) / "device.sock"

    def health(self):
        return {"name":self.name,"mode":self.mode,"listen":f"{self.bind}:{self.port}",
                "voice_tools":"none", "desktop_mcp":self.allow_control,
                **{k:getattr(self,k)["backend"] for k in ("model","stt","tts")}}


def load(path):
    try:
        data=Path(path).read_bytes()
        if len(data)>65536:raise SettingsError("Configuration exceeds 64 KiB")
        def unique(pairs):
            out={}
            for k,v in pairs:
                if k in out:raise SettingsError("Duplicate JSON configuration key")
                out[k]=v
            return out
        root=json.loads(data,object_pairs_hook=unique)
    except (OSError,UnicodeError,json.JSONDecodeError) as e:
        raise SettingsError("Cannot read configuration file as JSON") from e
    root=exact(root,{"schema","relay","model","stt","tts"},"configuration")
    if type(root.get("schema")) is not int or root["schema"]!=1:
        raise SettingsError("Only schema 1 is accepted")
    relay=exact(root.get("relay"),{"name","mode","bind","peer","port","pairing_key_env","control_key_env","allow_control"},"relay")
    mode=relay.get("mode","phone")
    name=relay.get("name",mode)
    if cname_invalid(name) or mode not in ("phone","lx04"):
        raise SettingsError("Invalid relay name or mode")
    bind=local_ipv4(relay.get("bind"),"relay.bind")
    peer=local_ipv4(relay.get("peer"),"relay.peer")
    if bind==peer:raise SettingsError("Use different server and device addresses")
    port=relay.get("port",18879 if mode=="phone" else 18878)
    if type(port) is not int or not 1024<=port<=65535:
        raise SettingsError("Invalid relay port")
    control=relay.get("allow_control",mode=="phone")
    if type(control) is not bool:raise SettingsError("allow_control must be boolean")
    key=env_name(relay.get("pairing_key_env","XIAOHE_PHONE_PAIRING_KEY" if mode=="phone" else "LX04_TOKEN"),"relay.pairing_key_env")
    remote=relay.get("control_key_env")
    if mode=="phone" and remote is not None:raise SettingsError("Phone MCP comes from the same pairing key")
    if mode=="lx04" and control:
        remote=env_name(remote or "LX04_CONTROL_KEY","relay.control_key_env")
        if key==remote:raise SettingsError("Use distinct LX04 credential variables")
    elif remote is not None:
        raise SettingsError("control_key_env requires enabled LX04 control")
    stages=tuple(stage(root.get(x,{}),x) for x in ("model","stt","tts"))
    if any("api_key_env" in item and item["api_key_env"] in (key,remote) for item in stages):
        raise SettingsError("Provider and device credential variables must be distinct")
    return Settings(name,mode,bind,peer,port,key,remote,control,*stages)


def cname_invalid(value):
    return type(value) is not str or not NAME.fullmatch(value)
