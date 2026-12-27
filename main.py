"""Sound Guard — защита от soundpad/громких звуков в Discord.

    python main.py          — защита: лимитер + авто-мьют + уведомления
    python main.py meter    — только звук + индикатор уровня (подбор порогов, без Discord)
    python main.py unmute   — снять локальный мьют со всех в текущем голосовом канале
    python main.py daemon   — фоновый режим: защита включается, пока запущен Discord
                              (ставится в автозапуск через ./install.sh)
"""
import asyncio
import contextlib
import fcntl
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import requests

import config as C
from audio_guard import AudioGuard
from discord_ipc import DiscordIPC, RPCError

ROOT = Path(__file__).parent
TOKEN_FILE = ROOT / ".discord_token.json"
SCOPES = ["rpc", "rpc.voice.read", "rpc.voice.write"]
LOCK_FILE = ROOT / ".sound-guard.lock"
_lock = None


def single_instance():
    """Две копии выводили бы звук дважды и мьютили наперегонки — не даём."""
    global _lock
    _lock = open(LOCK_FILE, "w")
    try:
        fcntl.flock(_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit("Sound Guard уже запущен (возможно, в фоне). Остановить фон: ./uninstall.sh")


def discord_running() -> bool:
    return subprocess.run(["pgrep", "-x", "Discord"], capture_output=True).returncode == 0


def load_env():
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())
    missing = [k for k in ("DISCORD_CLIENT_ID", "DISCORD_CLIENT_SECRET") if not os.environ.get(k)]
    if missing:
        sys.exit(f"нет {', '.join(missing)} — заполни .env (см. .env.example)")


def log(msg):
    print(time.strftime("[%H:%M:%S] ") + msg, flush=True)


def filelog(msg):
    with open(ROOT / C.LOG_FILE, "a") as f:
        f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")


def notify(title, text):
    log(f"{title}: {text}")
    if C.NOTIFY_MACOS:
        esc = lambda s: s.replace("\\", "\\\\").replace('"', '\\"')
        subprocess.Popen(["osascript", "-e",
                          f'display notification "{esc(text)}" with title "{esc(title)}"'])


# --- OAuth ------------------------------------------------------------------
def _token_request(**data):
    r = requests.post("https://discord.com/api/oauth2/token", timeout=15, data={
        "client_id": os.environ["DISCORD_CLIENT_ID"],
        "client_secret": os.environ["DISCORD_CLIENT_SECRET"],
        "redirect_uri": os.environ.get("DISCORD_REDIRECT_URI", "http://localhost"),
        **data,
    })
    r.raise_for_status()
    tok = r.json()
    tok["expires_at"] = time.time() + tok.get("expires_in", 0) - 60
    TOKEN_FILE.write_text(json.dumps(tok))
    TOKEN_FILE.chmod(0o600)
    return tok


async def login(ipc: DiscordIPC) -> dict:
    tok = json.loads(TOKEN_FILE.read_text()) if TOKEN_FILE.exists() else None
    if tok and tok.get("expires_at", 0) < time.time() and tok.get("refresh_token"):
        try:
            tok = await asyncio.to_thread(_token_request, grant_type="refresh_token",
                                          refresh_token=tok["refresh_token"])
        except requests.RequestException:
            tok = None
    if tok:
        try:
            return await ipc.command("AUTHENTICATE", {"access_token": tok["access_token"]})
        except RPCError:
            pass
    log("подтверди доступ в окне Discord…")
    auth = await ipc.command("AUTHORIZE", {"client_id": ipc.client_id, "scopes": SCOPES},
                             timeout=300)
    tok = await asyncio.to_thread(_token_request, grant_type="authorization_code",
                                  code=auth["code"])
    return await ipc.command("AUTHENTICATE", {"access_token": tok["access_token"]})


def display_name(vs: dict) -> str:
    u = vs.get("user", {})
    return vs.get("nick") or u.get("global_name") or u.get("username") or u.get("id", "?")


# --- Discord-часть ---------------------------------------------------------
class Session:
    def __init__(self, ipc: DiscordIPC, me: str):
        self.ipc, self.me = ipc, me
        self.channel = None
        self.names: dict[str, str] = {}
        self.speaking: dict[str, float] = {}     # uid -> когда начал говорить
        self.stopped: dict[str, float] = {}      # uid -> когда замолчал
        self.muted: set[str] = set()

        ipc.on("SPEAKING_START", self._start)
        ipc.on("SPEAKING_STOP", self._stop)
        ipc.on("VOICE_STATE_CREATE", self._state)
        ipc.on("VOICE_STATE_UPDATE", self._state)
        ipc.on("VOICE_CHANNEL_SELECT", self._channel_select)

    def _start(self, d):
        self.speaking[d["user_id"]] = time.monotonic()

    def _stop(self, d):
        self.speaking.pop(d["user_id"], None)
        self.stopped[d["user_id"]] = time.monotonic()

    def _state(self, vs):
        uid = vs.get("user", {}).get("id")
        if uid:
            self.names[uid] = display_name(vs)
            if vs.get("mute"):
                self.muted.add(uid)
            else:
                self.muted.discard(uid)

    async def _channel_select(self, d):
        await self.attach()

    async def attach(self):
        """(Пере)подписаться на текущий голосовой канал."""
        if self.channel:
            for evt in ("SPEAKING_START", "SPEAKING_STOP", "VOICE_STATE_CREATE", "VOICE_STATE_UPDATE"):
                try:
                    await self.ipc.unsubscribe(evt, {"channel_id": self.channel})
                except RPCError:
                    pass
        self.speaking.clear(); self.stopped.clear(); self.names.clear(); self.muted.clear()
        ch = await self.ipc.command("GET_SELECTED_VOICE_CHANNEL")
        self.channel = ch["id"] if ch else None
        if not ch:
            log("ты не в голосовом канале — жду")
            return
        for vs in ch.get("voice_states", []):
            self._state(vs)
        for evt in ("SPEAKING_START", "SPEAKING_STOP", "VOICE_STATE_CREATE", "VOICE_STATE_UPDATE"):
            await self.ipc.subscribe(evt, {"channel_id": self.channel})
        log(f"слежу за каналом «{ch.get('name')}» ({len(self.names)} чел.)")

    def suspects(self, onset: float, at: float) -> tuple[str | None, list[str]]:
        """→ (виновник или None, все кандидаты). Говорил в момент тревоги — кандидат."""
        cands = {u: t for u, t in self.speaking.items()}
        for u, t in self.stopped.items():
            if at - t <= C.SPEAKING_GRACE_S and u not in cands:
                cands[u] = -1e9
        cands = {u: t for u, t in cands.items() if u != self.me and u not in self.muted}
        if len(cands) == 1:
            return next(iter(cands)), list(cands)
        # несколько говорят: виноват тот, кто «включился» вместе с громким звуком
        started = [u for u, t in cands.items()
                   if onset - C.ONSET_BEFORE_S <= t <= onset + C.ONSET_AFTER_S]
        return (started[0] if len(started) == 1 else None), list(cands)

    async def handle_alarm(self, level_db: float, onset: float, loud_s: float, at: float):
        uid, cands = self.suspects(onset, at)
        names = ", ".join(self.names.get(u, u) for u in cands) or "никто"
        filelog(f"ALARM {level_db:.1f} dB, громко {loud_s:.2f} с; говорили: {names}; "
                f"мьют: {self.names.get(uid, uid) if uid else '-'}")
        if not uid:
            notify("Sound Guard", f"громкий звук ({level_db:.0f} dB) заглушён, "
                                  f"но виновник неясен (говорили: {names}) — никого не мьючу")
            return
        name = self.names.get(uid, uid)
        try:
            await self.ipc.command("SET_USER_VOICE_SETTINGS", {"user_id": uid, "mute": True})
            self.muted.add(uid)
            notify("Sound Guard", f"🔇 {name} замьючен: громкий звук {level_db:.0f} dB "
                                  f"{loud_s:.1f} с")
        except (RPCError, ConnectionError, asyncio.TimeoutError) as e:
            notify("Sound Guard", f"не смог замьютить {name}: {e}")


async def run_guard():
    load_env()
    loop = asyncio.get_running_loop()
    alarms: asyncio.Queue = asyncio.Queue()
    guard = AudioGuard(on_alarm=lambda db, onset, loud_s: loop.call_soon_threadsafe(
        alarms.put_nowait, (db, onset, loud_s, time.monotonic())))

    async def report_audio():
        while guard.max_seen_db < -70:
            await asyncio.sleep(1)
            if not guard.stream.active:          # защита выключена — молча выходим
                return
        log(f"звук из Discord поступает ({guard.max_seen_db:.0f} dB)")

    with guard.run():
        log(f"звук: {guard.devices[0]} → {guard.devices[1]}; лимитер {C.LIMIT_CEILING_DB} dB")
        asyncio.create_task(report_audio())
        while True:                                     # переподключение к Discord
            ipc = DiscordIPC(os.environ["DISCORD_CLIENT_ID"])
            try:
                await ipc.connect()
                me = (await login(ipc))["user"]["id"]
                s = Session(ipc, me)
                await ipc.subscribe("VOICE_CHANNEL_SELECT")
                await s.attach()
                while not ipc.closed.is_set():
                    try:
                        alarm = await asyncio.wait_for(alarms.get(), 1.0)
                    except asyncio.TimeoutError:
                        continue
                    await s.handle_alarm(*alarm)
            except (ConnectionError, RPCError, asyncio.TimeoutError, requests.RequestException) as e:
                log(f"Discord: {e} — звук защищён, переподключусь через 5 с")
            finally:
                ipc.close()
            while not alarms.empty():                   # без Discord просто глушим
                alarms.get_nowait()
            await asyncio.sleep(5)


async def run_daemon():
    load_env()
    log("фоновый режим: жду запуска Discord")
    while True:
        while not discord_running():
            await asyncio.sleep(2)
        log("Discord запущен — защита включена")
        task = asyncio.create_task(run_guard())
        while discord_running() and not task.done():
            await asyncio.sleep(2)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task
        if task.done() and not task.cancelled() and task.exception():
            log(f"защита упала: {task.exception()!r} — перезапуск")
        else:
            log("Discord закрыт — защита выключена, жду следующего запуска")
        await asyncio.sleep(2)


async def run_unmute():
    load_env()
    ipc = DiscordIPC(os.environ["DISCORD_CLIENT_ID"])
    await ipc.connect()
    me = (await login(ipc))["user"]["id"]
    ch = await ipc.command("GET_SELECTED_VOICE_CHANNEL")
    if not ch:
        sys.exit("ты не в голосовом канале")
    for vs in ch.get("voice_states", []):
        uid = vs["user"]["id"]
        if uid != me and vs.get("mute"):
            await ipc.command("SET_USER_VOICE_SETTINGS", {"user_id": uid, "mute": False})
            log(f"размьючен {display_name(vs)}")
    ipc.close()


def run_meter():
    guard = AudioGuard(on_alarm=lambda *a: None)
    with guard.run():
        print(f"{guard.devices[0]} → {guard.devices[1]}. Ctrl+C — выход.\n"
              f"тишина: окно > {C.DUCK_DB} dB или «сплющенный» звук > {C.CLIP_DB} dB")
        while True:
            lvl = guard.level_db
            bar = "#" * int(max(0, lvl + 60) / 1.5)
            print(f"\rRMS {lvl:6.1f} dB  пик {guard.peak_db:6.1f} dB  тревог {guard.alarms:3d}  "
                  f"{bar:<40}", end="", flush=True)
            time.sleep(0.1)


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "guard"
    try:
        if mode == "unmute":
            asyncio.run(run_unmute())
        else:
            single_instance()
            if mode == "meter":
                run_meter()
            elif mode == "daemon":
                asyncio.run(run_daemon())
            else:
                asyncio.run(run_guard())
    except KeyboardInterrupt:
        print()
