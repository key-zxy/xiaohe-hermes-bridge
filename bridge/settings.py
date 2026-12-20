"""Generic, strict bridge configuration.

The runtime is transport/profile neutral. Hardware behaviour belongs in the selected
profile; the core never identifies a device by manufacturer, model or IP address.
"""
from dataclasses import dataclass
from pathlib import Path
import hashlib, hmac, ipaddress, json, os, re
from urllib.parse import urlsplit

PRIVATE = tuple(ipaddress.IPv4Network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
ENV_NAME = re.compile(r"[A-Z][A-Z0-9_]{1,79}\Z")
NAME = re.compile(r"[a-z][a-z0-9-]{0,31}\Z")
STAGE_KEYS = {
    "model": {"backend", "provider", "base_url", "model", "api_key_env"},
    "stt": {"backend", "base_url", "model", "api_key_env", "timeout"},
    "tts": {"backend", "base_url", "model", "api_key_env", "timeout", "voice"},
}
MODES = {"model": {"inherit", "openai", "hermes"}, "stt": {"inherit", "openai"}, "tts": {"inherit", "openai"}}

class SettingsError(ValueError): pass

def exact(value, keys, name):
    if not isinstance(value, dict) or not set(value) <= set(keys):
        raise SettingsError(f"Unknown or invalid fields in {name}")
    return value

def env_name(value, field):
    if type(value) is not str or not ENV_NAME.fullmatch(value):
        raise SettingsError(f"{field} must be an environment variable name")
    return value

def secret(env, name):
    value=env.get(name)
    if type(value) is not str or not value or len(value)>4096 or any(c in value for c in "\r\n\0"):
        raise SettingsError(f"Set {name} in the service environment")
    return value

def private_ipv4(value, field):
    try: addr=ipaddress.IPv4Address(value) if type(value) is str else None
    except ValueError: addr=None
    if addr is None or not any(addr in net for net in PRIVATE):
        raise SettingsError(f"{field} must be a specific private IPv4 address")
    return str(addr)

def stage(raw, kind):
    value=dict(exact(raw, STAGE_KEYS[kind], kind)); backend=value.setdefault("backend", "inherit")
    if backend not in MODES[kind]: raise SettingsError(f"Unknown {kind}.backend")
    if backend=="inherit" and set(value)!={"backend"}: raise SettingsError(f"{kind}: inherited settings cannot be overridden")
    if backend=="hermes" and not {"provider","model"} <= value.keys(): raise SettingsError(f"{kind}.hermes requires provider and model")
    if backend=="openai" and not {"base_url","model"} <= value.keys(): raise SettingsError(f"{kind}.openai requires base_url and model")
    for key in ("provider","base_url","model","voice"):
        if key in value and (type(value[key]) is not str or not value[key].strip() or any(c in value[key] for c in "\r\n\0")): raise SettingsError(f"Invalid {kind}.{key}")
    if "base_url" in value:
        try: u=urlsplit(value["base_url"]); _=u.port
        except ValueError as e: raise SettingsError(f"Invalid {kind}.base_url") from e
        if not u.hostname or u.username or u.password or u.query or u.fragment or not (u.scheme=="https" or (u.scheme=="http" and u.hostname in {"127.0.0.1","localhost","::1"})):
            raise SettingsError(f"{kind}.base_url must be HTTPS or explicit loopback HTTP")
    if "api_key_env" in value: env_name(value["api_key_env"], f"{kind}.api_key_env")
    if "timeout" in value and (type(value["timeout"]) not in (int,float) or not 1<=value["timeout"]<=90): raise SettingsError(f"Invalid {kind}.timeout")
    return value

def derive_key(raw, purpose): return hmac.new(raw, purpose.encode(), hashlib.sha256).hexdigest()

@dataclass(frozen=True)
class Settings:
    name:str; transport:str; profile:str; bind:str; peer:str; port:int
    pairing_env:str; control_env:str|None; auth_scheme:str; allow_control:bool
    audio_profile:str; audio_gain:float; end_silence_ms:int; exit_instruction:str
    model:dict; stt:dict; tts:dict
    def capture_parameters(self):
        # Profiles are data; the core never checks a hardware model.
        return {"threshold":350,"gain":self.audio_gain,"silence":self.end_silence_ms/1000}
    def credentials(self, env):
        shared=secret(env,self.pairing_env)
        if self.auth_scheme=="derived":
            if not re.fullmatch(r"xh1_[a-f0-9]{64}",shared): raise SettingsError(f"{self.pairing_env} must use xh1_ plus 64 lowercase hex characters")
            raw=bytes.fromhex(shared[4:]); voice=derive_key(raw,"xiaohe-device-v2/voice"); control=derive_key(raw,"xiaohe-device-v2/control")
            return voice, (control if self.allow_control else None)
        if not re.fullmatch(r"[a-f0-9]{64}",shared): raise SettingsError(f"{self.pairing_env} must be 64 lowercase hexadecimal characters")
        control=secret(env,self.control_env) if self.allow_control and self.control_env else None
        if control is not None and (not re.fullmatch(r"[a-f0-9]{64}",control) or control==shared): raise SettingsError("control credential must be independent")
        return shared,control
    def socket_path(self): return Path("/run/user")/str(os.getuid())/("xiaohe-device-"+self.name)/"device.sock"
    def health(self): return {"name":self.name,"transport":self.transport,"profile":self.profile,"listen":f"{self.bind}:{self.port}","voice_tools":"end_conversation","desktop_mcp":self.allow_control,"audio_profile":self.audio_profile,"audio_gain":self.audio_gain,"end_silence_ms":self.end_silence_ms,**{k:getattr(self,k)["backend"] for k in ("model","stt","tts")}}

def load(path):
    try:
        data=Path(path).read_bytes()
        if len(data)>65536: raise SettingsError("Configuration exceeds 64 KiB")
        def unique(pairs):
            out={}
            for k,v in pairs:
                if k in out: raise SettingsError("Duplicate JSON configuration key")
                out[k]=v
            return out
        root=json.loads(data, object_pairs_hook=unique)
    except (OSError,UnicodeError,json.JSONDecodeError) as e: raise SettingsError("Cannot read configuration file as JSON") from e
    root=exact(root,{"schema","relay","model","stt","tts","audio","dialogue"},"configuration")
    if root.get("schema") != 2: raise SettingsError("Only schema 2 is accepted")
    relay=exact(root.get("relay"),{"name","transport","profile","bind","peer","port","pairing_key_env","control_key_env","auth_scheme","allow_control"},"relay")
    name=relay.get("name"); transport=relay.get("transport"); profile=relay.get("profile")
    if type(name) is not str or not NAME.fullmatch(name): raise SettingsError("relay.name must be a lowercase identifier")
    if type(transport) is not str or not NAME.fullmatch(transport): raise SettingsError("relay.transport must be a lowercase identifier")
    if type(profile) is not str or not NAME.fullmatch(profile): raise SettingsError("relay.profile must be a lowercase identifier")
    bind=private_ipv4(relay.get("bind"),"relay.bind"); peer=private_ipv4(relay.get("peer"),"relay.peer")
    if bind==peer: raise SettingsError("relay.bind and relay.peer must differ")
    port=relay.get("port")
    if type(port) is not int or not 1024<=port<=65535: raise SettingsError("relay.port must be 1024..65535")
    auth=relay.get("auth_scheme","derived")
    if auth not in {"derived","raw"}: raise SettingsError("relay.auth_scheme must be derived or raw")
    pairing=env_name(relay.get("pairing_key_env","XIAOHE_PAIRING_KEY"),"relay.pairing_key_env")
    control=relay.get("allow_control",False)
    if type(control) is not bool: raise SettingsError("relay.allow_control must be boolean")
    control_env=relay.get("control_key_env")
    if control and auth=="raw": control_env=env_name(control_env or "XIAOHE_CONTROL_KEY","relay.control_key_env")
    elif control_env is not None: raise SettingsError("control_key_env only applies to raw auth")
    audio=exact(root.get("audio",{}),{"profile","gain","end_silence_ms"},"audio")
    audio_profile=audio.get("profile",profile)
    if type(audio_profile) is not str or not NAME.fullmatch(audio_profile): raise SettingsError("audio.profile must be a lowercase identifier")
    gain=audio.get("gain",2.0); silence=audio.get("end_silence_ms",650)
    if type(gain) not in (int,float) or not .5<=gain<=24: raise SettingsError("audio.gain must be .5..24")
    if type(silence) is not int or not 400<=silence<=3500: raise SettingsError("audio.end_silence_ms must be 400..3500")
    dialogue=exact(root.get("dialogue",{}),{"exit_instruction"},"dialogue"); exit_instruction=dialogue.get("exit_instruction","")
    if type(exit_instruction) is not str or len(exit_instruction)>1600 or "\0" in exit_instruction: raise SettingsError("Invalid dialogue.exit_instruction")
    stages=tuple(stage(root.get(x,{}),x) for x in ("model","stt","tts"))
    return Settings(name,transport,profile,bind,peer,port,pairing,control_env,auth,control,audio_profile,float(gain),silence,exit_instruction,*stages)
