"""Opt-in companion to the device relay; Android dials the LAN listener."""
import asyncio
import base64
import contextlib
import hmac
import json
import os
import re
import secrets
import stat
import struct
from pathlib import Path

KIND, LIMIT = 10, 8192
OPS = {
    "status", "get_settings", "weather_cities", "end_conversation",
    "set_media_volume", "set_brightness", "set_startup_page", "set_weather_city",
}


def secure_socket_path(*, env=None, variable="DEVICE_CONTROL_SOCKET", directory="xiaohe-mcp"):
    env = os.environ if env is None else env
    value = env.get(variable)
    uid = os.getuid() if hasattr(os, "getuid") else os.getpid()
    path = Path(value) if value else Path("/run/user") / str(uid) / directory / "device.sock"
    if not path.is_absolute() or path.name != "device.sock":
        raise ValueError("Require an absolute private socket path named device.sock")
    return path


def encoded(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()


async def frame(reader):
    kind, length = struct.unpack(">BI", await reader.readexactly(5))
    if kind != KIND or not 0 < length <= LIMIT:
        raise ValueError("bad control frame")
    return json.loads(await reader.readexactly(length))


async def write_frame(writer, obj):
    body = encoded(obj)
    if not 0 < len(body) <= LIMIT:
        raise ValueError("bad control frame")
    writer.write(struct.pack(">BI", KIND, len(body)) + body)
    await asyncio.wait_for(writer.drain(), 2)


class Device:
    def __init__(self, reader, writer, key, tag, admit=None):
        self.reader, self.writer, self.key, self.tag = reader, writer, key, tag
        self.admit = admit
        self.seq = 0
        self.lock = asyncio.Lock()
        self.done = asyncio.Event()

    async def call(self, op, args):
        if self.admit is not None and (op != "ping" or args != {}):
            args = self.admit(op, args)
        async with self.lock:
            if self.done.is_set():
                raise ConnectionError("device offline")
            self.seq += 1
            ident = str(self.seq)
            data = base64.b64encode(encoded({"op": op, "args": args})).decode()
            label = f"{self.tag}:{ident}:"
            try:
                await write_frame(self.writer, {"id": ident, "data": data, "mac": digest(self.key, "request:" + label + data)})
                reply = await asyncio.wait_for(frame(self.reader), 5)
                if not isinstance(reply, dict):
                    raise ValueError("bad control response")
                payload = reply.get("data")
                if reply.get("id") != ident or not isinstance(payload, str) or not verify(self.key, "response:" + label + payload, reply.get("mac")):
                    raise ValueError("bad control response")
                result = json.loads(base64.b64decode(payload, validate=True))
                if not isinstance(result, dict) or type(result.get("ok")) is not bool:
                    raise ValueError("bad control response")
                return result
            except BaseException:
                # An incomplete exchange cannot be replayed or resumed.
                self.done.set()
                self.writer.close()
                raise


def digest(key, text):
    return hmac.digest(key, text.encode(), "sha256").hex()


def verify(key, text, actual):
    return isinstance(actual, str) and re.fullmatch(r"[a-f0-9]{64}", actual) is not None and hmac.compare_digest(digest(key, text), actual)


class ControlBridge:
    def __init__(self, key_hex, voice_token, *, allowed_ops=None, validate_args=None):
        if not re.fullmatch(r"[a-f0-9]{64}", key_hex) or hmac.compare_digest(key_hex, voice_token):
            raise ValueError("Provide a separate 64-character lowercase hexadecimal control key")
        self.key = bytes.fromhex(key_hex)
        self.device = None
        self.allowed_ops = frozenset(OPS if allowed_ops is None else allowed_ops)
        self.validate_args = validate_args
        self.restrict_peer_calls = allowed_ops is not None or validate_args is not None

    def admit(self, op, args):
        if not isinstance(op, str) or op not in self.allowed_ops or not isinstance(args, dict):
            raise ValueError("invalid request")
        return self.validate_args(op, args) if self.validate_args else args

    def disconnect(self):
        device = self.device
        self.device = None
        if device is not None:
            device.done.set()
            device.writer.close()

    async def accept(self, reader, writer, hello_bytes):
        d = None
        try:
            if len(hello_bytes) > 256:
                return
            hello = json.loads(hello_bytes)
            if not isinstance(hello, dict) or hello.get("type") != "xiaohe-control-v1":
                return
            cli = hello.get("nonce")
            if not isinstance(cli, str) or not re.fullmatch(r"[a-f0-9]{32}", cli):
                return
            srv = secrets.token_hex(16)
            tag = cli + ":" + srv
            await write_frame(writer, {"nonce": srv, "mac": digest(self.key, "server:" + tag)})
            auth = await asyncio.wait_for(frame(reader), 5)
            if not verify(self.key, "device:" + tag, auth.get("mac")):
                return
            if self.device is not None and not self.device.done.is_set():
                return
            d = Device(reader, writer, self.key, tag, self.admit if self.restrict_peer_calls else None)
            await write_frame(writer, {"mac": digest(self.key, "ready:" + tag)})
            # Keep the lease private until mutual authentication completes.
            if self.device is not None and not self.device.done.is_set():
                return
            self.device = d
            while not d.done.is_set():
                try:
                    await asyncio.wait_for(d.done.wait(), 10)
                except asyncio.TimeoutError:
                    result = await d.call("ping", {})
                    if not result.get("ok"):
                        break
        except (ValueError, TypeError, AttributeError, OSError, asyncio.IncompleteReadError, asyncio.TimeoutError):
            pass
        finally:
            if d is not None:
                d.done.set()
                if self.device is d:
                    self.device = None

    async def local_request(self, reader, writer):
        try:
            pending = await asyncio.wait_for(reader.readline(), 3)
            if not 0 < len(pending) <= LIMIT:
                raise ValueError()
            request = json.loads(pending)
            op = request.get("op")
            args = self.admit(op, request.get("args", {}))
            device = self.device
            if device is None or device.done.is_set():
                result = {"ok": False, "error": "device_offline_or_not_paired"}
            else:
                try:
                    result = await asyncio.wait_for(device.call(op, args), 8)
                except (OSError, ValueError, asyncio.TimeoutError, asyncio.IncompleteReadError):
                    result = {"ok": False, "error": "device_reply_missing_check_status_before_retry"}
        except (ValueError, AttributeError, TypeError, asyncio.TimeoutError):
            result = {"ok": False, "error": "invalid_request"}
        try:
            writer.write(encoded(result) + b"\n")
            await asyncio.wait_for(writer.drain(), 2)
        except (ConnectionError, asyncio.TimeoutError):
            pass
        finally:
            writer.close()
            with contextlib.suppress(ConnectionError):
                await writer.wait_closed()

    async def run_local(self, path):
        path.parent.mkdir(mode=0o700, parents=False, exist_ok=True)
        for folder in (path.parent, path.parent.parent):
            info = folder.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise PermissionError("Control socket directories must be owned and private")
        if os.path.lexists(path):
            existing = path.lstat()
            if not stat.S_ISSOCK(existing.st_mode) or existing.st_uid != os.getuid():
                raise FileExistsError("Refusing to replace unrecognized path")
            try:
                _, writer = await asyncio.wait_for(asyncio.open_unix_connection(str(path)), 1)
            except ConnectionRefusedError:
                path.unlink()
            else:
                writer.close()
                await writer.wait_closed()
                raise RuntimeError("Control socket already active")
        prior = os.umask(0o177)
        try:
            srv = await asyncio.start_unix_server(self.local_request, str(path), limit=LIMIT)
        finally:
            os.umask(prior)
        return srv
