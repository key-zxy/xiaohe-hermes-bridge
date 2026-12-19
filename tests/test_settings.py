import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"bridge"))
from settings import load,SettingsError


class Configuration(unittest.TestCase):
    def write(self, directory, data):
        path=Path(directory)/"config-local.json"
        path.write_text(json.dumps(data),encoding="utf8")
        return path

    def exemplar(self):
        return json.loads((ROOT/"config.example.json").read_text(encoding="utf8"))

    def test_defaults_and_split_pipeline(self):
        raw=self.exemplar()
        raw["model"]={"backend":"hermes","provider":"example","model":"m1"}
        raw["stt"]={"backend":"openai","base_url":"http://127.0.0.1:8081/v1","model":"asr"}
        raw["tts"]={"backend":"openai","base_url":"https://speech.example.org/v1","model":"speak","api_key_env":"TTS_KEY","voice":"sample"}
        with tempfile.TemporaryDirectory() as d:
            cfg=load(self.write(d,raw))
        self.assertEqual([cfg.model["model"],cfg.stt["model"],cfg.tts["model"]],["m1","asr","speak"])
        self.assertEqual(cfg.health()["voice_tools"],"none")

    def test_private_endpoint_and_env_references(self):
        bad=[
            ("relay",{"bind":"0.0.0.0"}),
            ("relay",{"peer":"192.168.1.10"}),
            ("relay",{"pairing_key_env":"sk-hidden-inline"}),
            ("model",{"backend":"openai","base_url":"http://speech.example.org","model":"m","api_key_env":"KEY"}),
            ("model",{"backend":"openai","base_url":"https://provider.example.org","model":"m"}),
            ("stt",{"backend":"inherit","model":"ignored"}),
            ("tts",{"backend":"openai","base_url":"https://x.example.org/?secret=x","model":"m"}),
            ("tts",{"backend":"openai","base_url":"http://127.0.0.1:8080","model":"m","timeout":True}),
        ]
        for block,override in bad:
            data=self.exemplar()
            data[block].update(override)
            with self.subTest(block=block,override=override),tempfile.TemporaryDirectory() as d:
                with self.assertRaises(SettingsError):load(self.write(d,data))

    def test_doctor_redacts_environment(self):
        test_secret="xh1_"+"01"*32
        env=dict(os.environ,XIAOHE_PHONE_PAIRING_KEY=test_secret)
        result=subprocess.run([sys.executable,"-B","-m","bridge.entry","doctor","--config","config.example.json","--check-credentials"],
                              cwd=ROOT,env=env,capture_output=True,check=True,text=True)
        self.assertNotIn(test_secret,result.stdout+result.stderr)
        self.assertEqual(json.loads(result.stdout)["desktop_mcp"],True)

    def test_duplicate_keys_and_legacy_separate(self):
        with tempfile.TemporaryDirectory() as d:
            raw=self.exemplar()
            raw["relay"]={"mode":"lx04","name":"speaker","bind":"192.168.1.10","peer":"192.168.1.21","allow_control":True}
            path=self.write(d,raw)
            cfg=load(path)
            self.assertEqual(cfg.credentials({"LX04_TOKEN":"ab"*32,"LX04_CONTROL_KEY":"cd"*32}),("ab"*32,"cd"*32))
            with self.assertRaises(SettingsError):cfg.credentials({"LX04_TOKEN":"ab"*32,"LX04_CONTROL_KEY":"ab"*32})
            path.write_text('{"schema":1,"schema":1}',encoding="utf8")
            with self.assertRaises(SettingsError):load(path)


if __name__=="__main__":unittest.main()
