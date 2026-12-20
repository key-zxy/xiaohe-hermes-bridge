"""Profile matrix: the core is model-neutral; hardware differences are data."""
import json, os, tempfile
from pathlib import Path
from bridge.settings import load

PROFILES = {
    "lx04": {"audio": {"profile": "lx04", "gain": 12.0, "end_silence_ms": 1400}},
    "android": {"audio": {"profile": "android", "gain": 2.0, "end_silence_ms": 650}},
    "tablet": {"audio": {"profile": "tablet", "gain": 2.0, "end_silence_ms": 650}},
}

def make(profile, audio):
    return {"schema": 2, "relay": {"name": profile, "transport": "tcp", "profile": profile,
            "bind": "192.168.1.10", "peer": "192.168.1.20", "port": 19000,
            "pairing_key_env": "XIAOHE_PAIRING_KEY", "auth_scheme": "derived", "allow_control": False},
            "model": {"backend": "inherit"}, "stt": {"backend": "inherit"}, "tts": {"backend": "inherit"},
            "audio": audio, "dialogue": {"exit_instruction": ""}}

def test_profiles_are_data_not_models():
    for profile, data in PROFILES.items():
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/"config.json"; p.write_text(json.dumps(make(profile, data["audio"])), encoding="utf8")
            cfg=load(p)
            assert cfg.profile == profile
            assert cfg.audio_profile == profile
            assert cfg.capture_parameters()["gain"] == data["audio"]["gain"]

def test_profile_names_do_not_change_transport():
    a=make("lx04", PROFILES["lx04"]["audio"]); b=make("tablet", PROFILES["tablet"]["audio"])
    with tempfile.TemporaryDirectory() as d:
        pa=Path(d)/"a.json"; pb=Path(d)/"b.json"; pa.write_text(json.dumps(a)); pb.write_text(json.dumps(b))
        assert load(pa).transport == load(pb).transport == "tcp"
