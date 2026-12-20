import json, os, subprocess, sys, tempfile, unittest
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]; sys.path.insert(0,str(ROOT/"bridge"))
from settings import load, SettingsError

class Configuration(unittest.TestCase):
 def exemplar(self): return json.loads((ROOT/"config.example.json").read_text(encoding="utf8"))
 def write(self,d,data):
  p=Path(d)/"config.json";p.write_text(json.dumps(data),encoding="utf8");return p
 def test_schema2_profile_and_pipeline(self):
  raw=self.exemplar();raw["model"]={"backend":"hermes","provider":"example","model":"m1"};raw["stt"]={"backend":"openai","base_url":"http://127.0.0.1:8081/v1","model":"asr"};raw["tts"]={"backend":"openai","base_url":"https://speech.example.org/v1","model":"speak","api_key_env":"TTS_KEY","voice":"sample"}
  with tempfile.TemporaryDirectory() as d: cfg=load(self.write(d,raw))
  self.assertEqual([cfg.model["model"],cfg.stt["model"],cfg.tts["model"]],["m1","asr","speak"]);self.assertEqual(cfg.profile,"android")
 def test_profiles_are_not_models(self):
  for profile in ("lx04","android","tablet"):
   raw=self.exemplar();raw["relay"]["profile"]=profile;raw["relay"]["name"]=profile;raw["audio"]["profile"]=profile
   with tempfile.TemporaryDirectory() as d: cfg=load(self.write(d,raw))
   self.assertEqual(cfg.profile,profile);self.assertEqual(cfg.audio_profile,profile)
 def test_private_and_env_validation(self):
  bad=[("bind","0.0.0.0"),("peer","192.168.1.10"),("pairing_key_env","sk-inline")]
  for field,value in bad:
   raw=self.exemplar();raw["relay"][field]=value
   with self.subTest(field=field),tempfile.TemporaryDirectory() as d:self.assertRaises(SettingsError,load,self.write(d,raw))
 def test_duplicate_keys(self):
  with tempfile.TemporaryDirectory() as d:
   p=Path(d)/"x.json";p.write_text('{"schema":2,"schema":2}',encoding="utf8")
   with self.assertRaises(SettingsError):load(p)
 def test_doctor_redacts_environment(self):
  secret="xh1_"+"01"*32;env=dict(os.environ,XIAOHE_PAIRING_KEY=secret)
  r=subprocess.run([sys.executable,"-B","-m","bridge.entry","doctor","--config","config.example.json","--check-credentials"],cwd=ROOT,env=env,capture_output=True,text=True)
  self.assertEqual(r.returncode,0);self.assertNotIn(secret,r.stdout+r.stderr);self.assertTrue(json.loads(r.stdout)["desktop_mcp"])
if __name__=="__main__":unittest.main()
