"""Model override and provider-matching regressions; no actual model or gateway contacted."""
import asyncio
import contextvars
import sys
from pathlib import Path
from types import ModuleType
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bridge"))
from model_config import ConfiguredSpeaker, SettingsError, validate_model_config
from xiaohe_native_live import ManagedSpeaker

HOME = ROOT / "synthetic-profile"
RUN = ROOT / "xiaohephone"
HTTP = {"backend": "openai", "base_url": "https://api.example.test/v1/", "model": "org/test-model",
        "api_key_env": "MODEL_API_KEY"}
HERMES = {"backend": "hermes", "provider": "deepseek", "model": "deepseek-chat"}
ROUTE = {"provider": "deepseek", "api_mode": "chat_completions", "base_url": "https://api.example.test/v1",
         "api_key": "synthetic-provider-token"}
KEY = "synthetic-environment-token"


def speaker(cfg, env=None):
    return ConfiguredSpeaker(RUN, HOME, model=cfg, environ=env or {})


class ModelConfigTests(unittest.TestCase):
    def test_inherit_uses_existing_resolver_and_toolless_scope(self):
        app = speaker({})
        self.assertTrue(app.tool_less)
        self.assertIsNone(app.bridge)
        self.assertEqual(app.tools, frozenset({"end_conversation"}))
        self.assertEqual(app.source_home, HOME.resolve())
        with patch.object(ManagedSpeaker, "_model", return_value=("existing", "http://legacy.example.test/v1", KEY)) as old:
            self.assertEqual(app._model(), ("existing", "http://legacy.example.test/v1", KEY))
            old.assert_called_once_with()

    def test_explicit_provider_bypasses_inheritance_and_reads_only_named_env(self):
        with patch.object(ManagedSpeaker, "_model", side_effect=AssertionError("must not inherit")):
            app = speaker(HTTP, {"MODEL_API_KEY": KEY, "OPENAI_API_KEY": "must-not-read"})
            self.assertEqual(app._model(), ("org/test-model", "https://api.example.test/v1", KEY))
            with self.assertRaises(SettingsError):
                speaker(HTTP, {"OPENAI_API_KEY": KEY})._model()
        for invalid in ("", "with\ncontrol", "two tokens", "\0", "xh1_"+"0"*64):
            with self.subTest(invalid_type=type(invalid)), self.assertRaises(SettingsError):
                speaker(HTTP, {"MODEL_API_KEY": invalid})._model()

    def test_local_keyless_models_and_remote_require_an_env_name(self):
        for url in ("http://localhost:11434/v1", "http://127.0.0.1:11434/v1", "http://[::1]:11434/v1",
                    "https://127.0.0.1:11434/v1"):
            obj = (HTTP | {"base_url": url}).copy()
            obj.pop("api_key_env")
            self.assertEqual(speaker(obj)._model(), ("org/test-model", url.replace("localhost", "127.0.0.1"), "no-key-required"))
        obj = HTTP.copy()
        obj.pop("api_key_env")
        with self.assertRaises(SettingsError):
            validate_model_config(obj)

    def test_invalid_endpoints_do_not_echo_credentials(self):
        urls = ("http://192.168.1.4:8000/v1", "http://api.example.test/v1", "http://localhost.example.test/v1",
                "http://0.0.0.0:8000/v1", "file:///private", "https://@example.test/v1",
                "https://operator:private-token@example.test/v1", "https://example.test/v1?key=private-token",
                "https://example.test/v1#private-token", "https://example.test:bad/v1",
                "https://example.test:0/v1", "https://[::1/v1", "https://example.test\u000a/v1",
                "https://example.test\\private-token", "https://localhost:%31/v1")
        for url in urls:
            with self.subTest(url_type=urls.index(url)), self.assertRaises(SettingsError) as error:
                validate_model_config(HTTP | {"base_url": url})
            self.assertNotIn("private-token", str(error.exception))
        for name in ("HERMES_GATEWAY_TICKET", "HERMES_WEBAPP_TOKEN", "XIAOHE_PAIRING_KEY", "inline-secret"):
            with self.assertRaises(SettingsError):
                validate_model_config(HTTP | {"api_key_env": name})
        for obj in ({"backend": "inherit", "model": "m"}, HERMES | {"provider": "auto"}, HERMES | {"provider": "custom"},
                    HTTP | {"api_key": "must-not-echo"}, {"backend": "alias"}, []):
            with self.assertRaises(SettingsError) as error:
                validate_model_config(obj)
            self.assertNotIn("must-not-echo", str(error.exception))

    def test_named_provider_uses_explicit_model_in_caller_context(self):
        ctx = contextvars.ContextVar("profile_marker")
        hermes_cli = ModuleType("hermes_cli")
        providers = ModuleType("hermes_cli.runtime_provider")
        called = []
        def resolve_runtime_provider(**kwargs):
            called.append((kwargs, ctx.get()))
            return ROUTE
        providers.resolve_runtime_provider = resolve_runtime_provider
        async def run():
            ctx.set("caller-profile")
            return await asyncio.to_thread(speaker(HERMES)._model)
        with patch.dict(sys.modules, {"hermes_cli": hermes_cli, "hermes_cli.runtime_provider": providers}):
            self.assertEqual(asyncio.run(run()), ("deepseek-chat", ROUTE["base_url"], ROUTE["api_key"]))
        self.assertEqual(called, [({"requested": "deepseek", "target_model": "deepseek-chat"}, "caller-profile")])

    def test_confirm_named_custom_provider_with_display_name_and_pool(self):
        cfg = HERMES | {"provider": "custom:studio", "model": "studio-chat"}
        for changed in (
            {"provider": "custom", "source": "custom_provider:Studio Inference", "requested_provider": "custom:studio"},
            {"provider": "custom", "source": "pool:custom:studio", "requested_provider": "studio"},
            {"provider": "custom:studio"},
        ):
            with self.subTest(route=tuple(changed)), patch("model_config._resolve", return_value=ROUTE | changed):
                self.assertEqual(speaker(cfg)._model(), ("studio-chat", ROUTE["base_url"], ROUTE["api_key"]))

    def test_named_provider_rejects_fallback_modes_and_unsupported_credentials(self):
        for route in (
            None,
            ROUTE | {"provider": "openrouter", "requested_provider": "deepseek"},
            ROUTE | {"provider": "custom", "requested_provider": "deepseek", "source": "config"},
            ROUTE | {"provider": "custom", "source": "pool:custom:someone-else", "requested_provider": "deepseek"},
            ROUTE | {"api_mode": "codex_responses"}, ROUTE | {"api_mode": "anthropic_messages"},
            ROUTE | {"model": "unrequested-fallback"}, ROUTE | {"base_url": "http://192.168.0.2:7777/v1"},
            ROUTE | {"api_key": lambda: "do-not-execute"}, ROUTE | {"api_key": "no-key-required"},
            ROUTE | {"extra_headers": {"X-Hermes-Gateway-Ticket": "must-not-echo"}},
            ROUTE | {"request_overrides": {"extra_body": {"provider": "do-not-forward"}}},
        ):
            with self.subTest(route_type=type(route)), patch("model_config._resolve", return_value=route):
                with self.assertRaises(SettingsError) as error:
                    speaker(HERMES)._model()
                self.assertNotIn("must-not-echo", str(error.exception))

    def test_provider_exception_never_surfaces_raw_debug_information(self):
        with patch("model_config._resolve", side_effect=RuntimeError("raw-provider-secret")):
            with self.assertRaises(SettingsError) as error:
                speaker(HERMES)._model()
            self.assertNotIn("raw-provider-secret", str(error.exception))
            self.assertTrue(error.exception.__suppress_context__)


if __name__ == "__main__":
    unittest.main()
