"""Desktop MCP policy, isolation, paired loopback and optional real SDK stdio tests."""
import asyncio
import base64
import contextlib
import importlib.util
import json
import os
from pathlib import Path
import secrets
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bridge"))
from lx04_relay import launch
from start_xiaohe_phone import config, serve_relay
from xiaohe_control_bridge import ControlBridge, digest, encoded, frame, verify, write_frame
from xiaohe_phone_control import PHONE_OPS, call_phone_tool, configured_control, derive_pairing_keys, phone_socket_path, validate_phone_args
from xiaohe_phone_mcp import SPECS

VOICE_KEY = "1" * 64
CONTROL_KEY = "2" * 64
SETTINGS = {
    "play_wake_response": True, "window_brightness_percent": None, "media_volume_percent": 50,
    "wake_audio_configured": False, "startup_page_id": 0, "microphone_muted": False, "conversation_active": False,
}
PAGE = {"id": 10, "title": "办公", "enabled": True, "components": ["clock", "device"],
        "weather_city_index": 0, "refresh_seconds": 4}


def port(fixture):
    return fixture.sockets[0].getsockname()[1]


def private_paths(temp):
    root = Path(temp)
    return {"XIAOHE_PHONE_CONTROL_SOCKET": str(root / "phone" / "device.sock"),
            "LX04_CONTROL_SOCKET": str(root / "lx04" / "device.sock")}


class OperationTests(unittest.IsolatedAsyncioTestCase):
    def test_off_by_default_and_separate_key_socket(self):
        self.assertEqual(configured_control({}, VOICE_KEY), (None, None))
        with tempfile.TemporaryDirectory() as temp:
            paths = private_paths(temp)
            good = paths | {"XIAOHE_PHONE_CONTROL_KEY": CONTROL_KEY}
            bridge, sock = configured_control(good, VOICE_KEY)
            self.assertEqual(bridge.allowed_ops, PHONE_OPS)
            self.assertEqual(sock.parent.name, "phone")
            for bad in ({"XIAOHE_PHONE_CONTROL_KEY": ""}, {"XIAOHE_PHONE_CONTROL_KEY": "not_hex"},
                        {"XIAOHE_PHONE_CONTROL_KEY": VOICE_KEY}, {"LX04_CONTROL_KEY": CONTROL_KEY},
                        {"LX04_TOKEN": CONTROL_KEY},
                        {"XIAOHE_PHONE_CONTROL_SOCKET": paths["LX04_CONTROL_SOCKET"]},
                        {"XIAOHE_PHONE_CONTROL_SOCKET": "relative/device.sock"}):
                with self.subTest(bad={k: True for k in bad}):
                    if bad == {"XIAOHE_PHONE_CONTROL_KEY": ""}:
                        self.assertEqual(configured_control(good | bad, VOICE_KEY), (None, None))
                    else:
                        with self.assertRaises(ValueError):
                            configured_control(good | bad, VOICE_KEY)

    def test_unified_pairing_roles_match_android_fixture(self):
        # Synthetic bytes 00..1f; the Android fixture uses the same expected lowercase hex.
        raw = bytes(range(32)).hex()
        expected_voice = "a234e31717248da52f33874ed985e68aaf0a47d0dec3db22898747f14897e4a7"
        expected_ctl = "3ff3f856f3972e40bb853ce7916cb13680b8b7c9974bf1d54299ad4e7527ecad"
        self.assertEqual(derive_pairing_keys("xh1_" + raw), (expected_voice, expected_ctl))
        for invalid in (raw, "xh1_"+raw.upper(), "xh2_"+raw, "xh1_"+raw[:-1], "xh1_"+raw+" "):
            with self.assertRaises(ValueError):
                derive_pairing_keys(invalid)
        with tempfile.TemporaryDirectory() as tmp:
            env = private_paths(tmp) | {
                "XIAOHE_PHONE_BIND": "192.168.20.1", "XIAOHE_PHONE_DEVICE": "192.168.20.2",
                "XIAOHE_PHONE_PAIRING_KEY": "xh1_" + raw,
                "XIAOHE_PHONE_TOKEN": "old voice", "XIAOHE_PHONE_CONTROL_KEY": "old control",
            }
            self.assertEqual(config(env), ("192.168.20.1", "192.168.20.2", 18879, expected_voice))
            bridge, _ = configured_control(env, expected_voice)
            self.assertEqual(bridge.key.hex(), expected_ctl)
            self.assertEqual(bridge.allowed_ops, PHONE_OPS)
            with self.assertRaises(ValueError):
                configured_control(env, VOICE_KEY)
            with self.assertRaises(ValueError):
                config(env | {"LX04_TOKEN": raw})

    def test_schema_is_closed_and_matches_allowed_ops(self):
        self.assertEqual(SPECS.keys(), PHONE_OPS)
        for _, schema in SPECS.values():
            self.assertFalse(schema["additionalProperties"])
        self.assertIn("id", SPECS["update_page"][1]["required"])
        self.assertEqual(SPECS["update_settings"][1]["minProperties"], 1)

    async def test_every_tool_preserves_exact_payload_and_projects_known_results(self):
        pages = {"components": [{"id": "clock", "label": "时钟", "internal": "hidden"}],
                 "pages": [PAGE | {"removable": True, "position": 2, "request_id": "do_not_echo"}],
                 "fixed_pages": ["小赫", "设置"], "startup_page_id": 0}
        cases = {
            "list_pages": ({}, pages),
            "create_page": ({"title": "办公", "components": ["clock", "device"], "request_id": "req_1"}, PAGE),
            "update_page": ({"id": 10, "title": "已修改", "enabled": False, "components": ["clock", "device"],
                             "weather_city_index": 23, "refresh_seconds": 8, "position": 0},
                            PAGE | {"position": 0, "startup_page_id": 0}),
            "delete_page": ({"id": 10}, {"removed_id": 10, "startup_page_id": 0}),
            "set_startup_page": ({"id": 0}, {"startup_page_id": 0}),
            "list_weather_cities": ({}, {"cities": ["关闭", "苏州"]}),
            "get_settings": ({}, SETTINGS),
            "update_settings": ({"window_brightness_percent": None, "play_wake_response": False, "media_volume_percent": 10}, SETTINGS),
            "end_conversation": ({}, {"end_requested": True}),
        }
        self.assertEqual(cases.keys(), PHONE_OPS)
        for name, (args, expected) in cases.items():
            async def send(op, data):
                self.assertEqual((op, data), (name, args))
                return {"ok": True, "result": expected | {"token": "must_not_show"}}
            with self.subTest(name=name):
                reply = await call_phone_tool(name, args, send=send)
                self.assertTrue(reply["ok"], reply)
                result = reply["result"]
                for item in ("must_not_show", "do_not_echo", "hidden"):
                    self.assertNotIn(item, repr(result))
                self.assertTrue(set(expected) <= result.keys())

    async def test_no_privilege_expansion_or_coercion(self):
        async def forbidden(*_):
            self.fail("invalid request reached the transport")
        examples = [
            ("shell", {}), ("status", {}), ("set_token", {}), ("ping", {}),
            ("list_pages", {"host": "private"}), ("list_pages", []),
            ("create_page", {"title": "  ", "components": ["clock"]}),
            ("create_page", {"title": "x"*19, "components": ["clock"]}),
            ("create_page", {"title": "a\u202eb", "components": ["clock"]}),
            ("create_page", {"title": "a", "components": ["clock", "clock"]}),
            ("create_page", {"title": "a", "components": ["url"]}),
            ("create_page", {"title": "a", "components": []}),
            ("create_page", {"title": "a", "components": ["clock"], "request_id": "q"*49}),
            ("create_page", {"title": "a", "components": ["clock"], "request_id": " x"}),
            ("update_page", {"id": True, "enabled": True}),
            ("update_page", {"id": 3, "enabled": True}),
            ("update_page", {"id": 10, "enabled": "true"}),
            ("update_page", {"id": 10, "weather_city_index": 24}),
            ("update_page", {"id": 10, "refresh_seconds": 4.0}),
            ("update_page", {"id": 10, "position": 8}),
            ("update_page", {"id": 10}),
            ("set_startup_page", {"id": -1}),
            ("delete_page", {"id": 10, "force": True}),
            ("get_settings", {"include_secrets": True}),
            ("update_settings", {"microphone_muted": False}),
            ("update_settings", {"control_key": "x"}),
            ("update_settings", {"window_brightness_percent": False}),
            ("update_settings", {"media_volume_percent": None}),
            ("update_settings", {}),
            ("end_conversation", {"open_microphone": True}),
        ]
        for op, args in examples:
            with self.subTest(op=op, args=args):
                self.assertEqual((await call_phone_tool(op, args, send=forbidden))["error"], "invalid_request")
        self.assertEqual(validate_phone_args("update_settings", {"window_brightness_percent": None}),
                         {"window_brightness_percent": None})
        self.assertEqual(validate_phone_args("create_page", {"title": " 办公 ", "components": ["clock"]})["title"], "办公")

    async def test_unknown_device_errors_and_malformed_results_are_not_disclosed(self):
        self.assertEqual((await call_phone_tool("get_settings", {}, send=self.reply(
            {"ok": False, "error": "detailed token trace"})))["error"], "device_action_failed")
        self.assertEqual((await call_phone_tool("delete_page", {"id": 1}, send=self.reply(
            {"ok": False, "error": "built_in_use_hide"})))["error"], "built_in_use_hide")
        for bad in ({}, {"ok": 1, "result": SETTINGS}, {"ok": True, "result": {"startup_page_id": True}}):
            with self.subTest(reply=bad):
                self.assertEqual((await call_phone_tool("get_settings", {}, send=self.reply(bad)))["error"],
                                 "device_reply_missing_check_status_before_retry")

    def reply(self, data):
        async def send(*_):
            return data
        return send

    async def test_phone_voice_session_is_never_given_control_tools(self):
        session, audio = object(), object()
        paths = []
        @contextlib.asynccontextmanager
        async def listener():
            yield object()
        class Bridge:
            async def run_local(self, path):
                paths.append(path)
                return listener()
            def disconnect(self):
                paths.append("disconnected")
        bridge = Bridge()
        class Finished(Exception):
            pass
        async def start(*args, **kwargs):
            self.assertIs(kwargs["control"], bridge)
            self.assertFalse(kwargs["voice_local"])
            self.assertIs(kwargs["native_audio"], audio)
            self.assertIs(kwargs["semantic_factory"](), session)
            raise Finished()
        with self.assertRaises(Finished):
            await serve_relay("test-bind", "one-device", 18879, VOICE_KEY, audio, session, bridge, "phone-socket", start)
        self.assertEqual(paths, ["phone-socket", "disconnected"])


class PairedTransport(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bridge = ControlBridge(CONTROL_KEY, VOICE_KEY, allowed_ops=PHONE_OPS, validate_args=validate_phone_args)
        self.lan = await launch("127.0.0.1", 0, "127.0.0.1", VOICE_KEY, object(), control=self.bridge)
        # Exercise the local request handler on Windows as well; the real socket is tested separately on Linux.
        self.local = await asyncio.start_server(self.bridge.local_request, "127.0.0.1", 0)

    async def asyncTearDown(self):
        self.bridge.disconnect()
        for srv in (self.local, self.lan):
            srv.close()
            await srv.wait_closed()

    async def local_call(self, op, args):
        r, w = await asyncio.open_connection("127.0.0.1", port(self.local))
        try:
            w.write(encoded({"op": op, "args": args}) + b"\n")
            await w.drain()
            return json.loads(await asyncio.wait_for(r.readline(), 2))
        finally:
            w.close()
            await w.wait_closed()

    async def test_exact_phone_peer_checked_before_pairing(self):
        denied = await launch("127.0.0.1", 0, "127.0.0.2", VOICE_KEY, object(), control=self.bridge)
        async with denied:
            reader, writer = await asyncio.open_connection("127.0.0.1", port(denied))
            try:
                self.assertEqual(await asyncio.wait_for(reader.read(1), 2), b"")
                self.assertIsNone(self.bridge.device)
            finally:
                writer.close()
                await writer.wait_closed()

    async def test_paired_routing_is_restricted_and_uses_existing_framing(self):
        self.assertEqual((await self.local_call("list_pages", {}))["error"], "device_offline_or_not_paired")
        reader, writer = await asyncio.open_connection("127.0.0.1", port(self.lan))
        key = bytes.fromhex(CONTROL_KEY)
        async def paired():
            cli = secrets.token_hex(16)
            await write_frame(writer, {"type": "xiaohe-control-v1", "nonce": cli})
            h = await frame(reader)
            tag = cli + ":" + h["nonce"]
            self.assertTrue(verify(key, "server:" + tag, h["mac"]))
            await write_frame(writer, {"mac": digest(key, "device:" + tag)})
            self.assertTrue(verify(key, "ready:" + tag, (await frame(reader))["mac"]))
            req = await asyncio.wait_for(frame(reader), 2)
            label = tag + ":" + req["id"] + ":"
            self.assertTrue(verify(key, "request:" + label + req["data"], req["mac"]))
            self.assertEqual(json.loads(base64.b64decode(req["data"])),
                             {"op": "update_settings", "args": {"window_brightness_percent": None}})
            data = base64.b64encode(encoded({"ok": True, "result": SETTINGS})).decode()
            await write_frame(writer, {"id": req["id"], "data": data, "mac": digest(key, "response:" + label + data)})
        task = asyncio.create_task(paired())
        try:
            async with asyncio.timeout(2):
                while self.bridge.device is None:
                    await asyncio.sleep(.01)
            rejected = ("status", "set_brightness", "shell", "approve_permission", "ping")
            for op in rejected:
                self.assertEqual((await self.local_call(op, {}))["error"], "invalid_request")
            self.assertEqual((await self.local_call("update_settings", {"token": "x"}))["error"], "invalid_request")
            with self.assertRaises(ValueError):
                await self.bridge.device.call("status", {})
            reply = await self.local_call("update_settings", {"window_brightness_percent": None})
            self.assertEqual(reply, {"ok": True, "result": SETTINGS})
            await task
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            writer.close()
            await writer.wait_closed()


@unittest.skipUnless(os.name == "posix", "Unix socket ownership/mode is a Linux deployment requirement")
class UnixSocketTransport(unittest.IsolatedAsyncioTestCase):
    async def test_private_socket_and_wrong_mode(self):
        with tempfile.TemporaryDirectory() as temp:
            env = private_paths(temp)
            bridge = ControlBridge(CONTROL_KEY, VOICE_KEY, allowed_ops=PHONE_OPS, validate_args=validate_phone_args)
            sock = phone_socket_path(env)
            from unittest.mock import patch
            with patch.dict(os.environ, env):
                async with await bridge.run_local(sock):
                    self.assertEqual((await call_phone_tool("list_pages", {}))["error"], "device_offline_or_not_paired")
                    sock.chmod(0o666)
                    self.assertEqual((await call_phone_tool("list_pages", {}))["error"], "bridge_unavailable")


@unittest.skipUnless(importlib.util.find_spec("mcp") is not None, "Test the optional installed MCP SDK")
class StdioTransport(unittest.IsolatedAsyncioTestCase):
    async def test_real_sdk_initialize_list_call(self):
        with tempfile.TemporaryDirectory() as t:
            proc = await asyncio.create_subprocess_exec(
                sys.executable, "-B", str(ROOT / "bridge" / "xiaohe_phone_mcp.py"),
                env=os.environ | private_paths(t), stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            async def send(method, params, ident=None):
                message = {"jsonrpc": "2.0", "method": method, "params": params}
                if ident is not None:
                    message["id"] = ident
                proc.stdin.write(encoded(message) + b"\n")
                await proc.stdin.drain()
                if ident is not None:
                    raw = await asyncio.wait_for(proc.stdout.readline(), 8)
                    if not raw:
                        self.fail((await proc.stderr.read()).decode("utf-8", errors="replace"))
                    return json.loads(raw)
            try:
                init = await send("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                                 "clientInfo": {"name": "test", "version": "1"}}, 1)
                self.assertIn("tools", init["result"]["capabilities"])
                await send("notifications/initialized", {})
                catalog = (await send("tools/list", {}, 2))["result"]["tools"]
                self.assertEqual({x["name"] for x in catalog}, PHONE_OPS)
                result = (await send("tools/call", {"name": "list_pages", "arguments": {}}, 3))["result"]
                self.assertTrue(result["isError"])
                content = result.get("structuredContent") or json.loads(result["content"][0]["text"])
                self.assertEqual(content["error"], "bridge_unavailable")
            finally:
                if proc.returncode is None:
                    proc.stdin.close()
                    await asyncio.wait_for(proc.wait(), 5)


if __name__ == "__main__":
    unittest.main()
