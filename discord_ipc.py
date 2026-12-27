"""Минимальный клиент локального Discord RPC (IPC через unix-сокет).

Свой, а не pypresence: там события и ответы на команды читаются из одного буфера
без сопоставления по nonce, и под потоком SPEAKING_* событий ответы теряются.
"""
import asyncio
import inspect
import json
import os
import struct
import subprocess
import uuid

OP_HANDSHAKE, OP_FRAME, OP_CLOSE, OP_PING, OP_PONG = range(5)


def _darwin_tmp() -> str:
    """У launchd-агентов TMPDIR может быть не задан, а сокет Discord лежит в /var/folders/…/T/."""
    try:
        return subprocess.run(["getconf", "DARWIN_USER_TEMP_DIR"], capture_output=True,
                              text=True).stdout.strip() or "/tmp"
    except OSError:
        return "/tmp"


class RPCError(Exception):
    pass


class DiscordIPC:
    def __init__(self, client_id: str):
        self.client_id = client_id
        self.reader = self.writer = None
        self._pending: dict[str, asyncio.Future] = {}
        self._handlers: dict[str, callable] = {}
        self.closed = asyncio.Event()

    async def connect(self):
        base = os.environ.get("XDG_RUNTIME_DIR") or os.environ.get("TMPDIR") or _darwin_tmp()
        for i in range(10):
            try:
                self.reader, self.writer = await asyncio.open_unix_connection(
                    os.path.join(base, f"discord-ipc-{i}"))
                break
            except (FileNotFoundError, ConnectionRefusedError):
                continue
        else:
            raise ConnectionError("Discord не запущен (не найден discord-ipc сокет)")

        self._send(OP_HANDSHAKE, {"v": 1, "client_id": self.client_id})
        op, msg = await self._read_frame()
        if op == OP_CLOSE or msg.get("evt") != "READY":
            raise ConnectionError(f"Discord отклонил подключение: {msg}")
        asyncio.create_task(self._read_loop())

    def on(self, evt: str, handler):
        self._handlers[evt] = handler

    async def command(self, cmd: str, args: dict | None = None, evt: str | None = None,
                      timeout: float = 10.0):
        nonce = str(uuid.uuid4())
        payload = {"cmd": cmd, "args": args or {}, "nonce": nonce}
        if evt:
            payload["evt"] = evt
        fut = asyncio.get_running_loop().create_future()
        self._pending[nonce] = fut
        self._send(OP_FRAME, payload)
        try:
            return await asyncio.wait_for(fut, timeout)
        finally:
            self._pending.pop(nonce, None)

    async def subscribe(self, evt: str, args: dict | None = None):
        return await self.command("SUBSCRIBE", args, evt=evt)

    async def unsubscribe(self, evt: str, args: dict | None = None):
        return await self.command("UNSUBSCRIBE", args, evt=evt)

    def close(self):
        if self.writer:
            self.writer.close()

    # --- internals ---
    def _send(self, op: int, obj: dict):
        body = json.dumps(obj).encode()
        self.writer.write(struct.pack("<II", op, len(body)) + body)

    async def _read_frame(self):
        op, length = struct.unpack("<II", await self.reader.readexactly(8))
        return op, json.loads(await self.reader.readexactly(length))

    async def _read_loop(self):
        err = ConnectionError("соединение с Discord закрыто")
        try:
            while True:
                op, msg = await self._read_frame()
                if op == OP_PING:
                    self._send(OP_PONG, msg)
                    continue
                if op == OP_CLOSE:
                    err = ConnectionError(f"Discord закрыл соединение: {msg.get('message')}")
                    break
                fut = self._pending.get(msg.get("nonce") or "")
                if fut and not fut.done():
                    if msg.get("evt") == "ERROR":
                        fut.set_exception(RPCError(msg["data"].get("message", msg["data"])))
                    else:
                        fut.set_result(msg.get("data"))
                elif msg.get("cmd") == "DISPATCH":
                    handler = self._handlers.get(msg.get("evt"))
                    if handler:
                        res = handler(msg.get("data") or {})
                        if inspect.isawaitable(res):
                            asyncio.create_task(res)
        except (asyncio.IncompleteReadError, OSError) as e:
            err = ConnectionError(f"соединение с Discord потеряно: {e}")
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(err)
        self.closed.set()
