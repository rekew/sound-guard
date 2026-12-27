"""Звуковой тракт: BlackHole (звук Discord) → лимитер + детектор → наушники.

Лимитер смотрит на 1 блок (5 мс) вперёд, поэтому гасит пик ДО того, как он
прозвучит. Детектор при громком звуке полностью глушит вывод (duck) и сообщает
наверх, чтобы виновника замьютили в Discord.
"""
import math
import time

import numpy as np
import sounddevice as sd

import config as C


def db_to_amp(db):
    return 10 ** (db / 20)


def amp_to_db(a):
    return 20 * math.log10(max(a, 1e-9))


def find_device(name, kind):
    if name is None:
        return sd.default.device[1 if kind == "output" else 0]
    key = "max_output_channels" if kind == "output" else "max_input_channels"
    for i, d in enumerate(sd.query_devices()):
        if name.lower() in d["name"].lower() and d[key] > 0:
            return i
    raise RuntimeError(f"не найдено {kind}-устройство «{name}». Есть: "
                       + ", ".join(d["name"] for d in sd.query_devices()))


class AudioGuard:
    def __init__(self, on_alarm=None):
        """on_alarm(level_db, onset, loud_s) вызывается из аудиопотока — должен быть быстрым и потокобезопасным."""
        self.on_alarm = on_alarm
        self.sr, self.block = C.SAMPLE_RATE, C.BLOCK
        self.ceiling = db_to_amp(C.LIMIT_CEILING_DB)
        self.release_mul = db_to_amp(C.LIMIT_RELEASE_DB_PER_S * self.block / self.sr)
        self.instant_ms = db_to_amp(C.INSTANT_DB) ** 2
        self.duck_ms = db_to_amp(C.DUCK_DB) ** 2
        self.clip_ms = db_to_amp(C.CLIP_DB) ** 2
        self.clip_crest = db_to_amp(C.CLIP_CREST_DB) ** 2
        n = max(1, round(C.SUSTAINED_WINDOW_MS * self.sr / 1000 / self.block))
        self.energy = np.zeros(n)
        self.peaks = np.zeros(n)
        self.energy_i = 0
        self.duck_step = self.block / (C.DUCK_RELEASE_S * self.sr)

        self.prev = None        # блок, который выводим сейчас (вход отстаёт на блок)
        self.g = 1.0            # усиление лимитера
        self.d = 1.0            # усиление duck (0 = тишина)
        self.duck_until = 0.0
        self.last_alarm = 0.0
        self.alarms = 0
        self.mute_ms = db_to_amp(C.MUTE_DB) ** 2
        self.mute_hist = np.zeros(max(1, round(C.MUTE_WINDOW_S * self.sr / self.block)), bool)
        self.mute_i = 0
        self.last_loud = -1e9
        self.onset = 0.0
        self.max_db = -120.0
        # для meter
        self.level_db = -120.0
        self.peak_db = -120.0
        self.max_seen_db = -120.0

    def process(self, x: np.ndarray, now: float) -> np.ndarray:
        """x — новый блок (frames, ch). Возвращает блок для вывода (отстаёт на один)."""
        cur, self.prev = (self.prev if self.prev is not None else np.zeros_like(x)), x

        # --- детектор (по необработанному сигналу, на блок впереди вывода) ---
        ms = float(np.mean(x * x))
        self.energy[self.energy_i] = ms
        self.energy_i = (self.energy_i + 1) % len(self.energy)
        window_ms = float(self.energy.mean())
        self.level_db = amp_to_db(math.sqrt(window_ms))
        peak_next = float(np.max(np.abs(x))) if x.size else 0.0
        self.peak_db = amp_to_db(peak_next)
        if self.peak_db > self.max_seen_db:
            self.max_seen_db = self.peak_db
        self.peaks[self.energy_i - 1] = peak_next
        win_peak2 = float(self.peaks.max()) ** 2

        loud = ms > self.instant_ms or window_ms > self.duck_ms or (
            window_ms > self.clip_ms and win_peak2 < window_ms * self.clip_crest)
        if loud:
            self.duck_until = now + C.DUCK_HOLD_S       # глушим сразу — это безвредно
            self.max_db = max(self.max_db, amp_to_db(math.sqrt(max(ms, window_ms))))
            if now - self.last_loud > C.MUTE_WINDOW_S:  # начался новый громкий эпизод
                self.onset = now
                self.max_db = amp_to_db(math.sqrt(max(ms, window_ms)))
            self.last_loud = now
        # мьютить — только если громко долго: так короткие звуки (смех, крик,
        # звуки самого Discord при входе/выходе) не наказываются
        self.mute_hist[self.mute_i] = loud and window_ms > self.mute_ms
        self.mute_i = (self.mute_i + 1) % len(self.mute_hist)
        loud_s = float(self.mute_hist.sum()) * self.block / self.sr
        if loud_s >= C.MUTE_MIN_LOUD_S and now - self.last_alarm >= C.RETRIGGER_S:
            self.last_alarm = now
            self.alarms += 1
            if self.on_alarm:
                self.on_alarm(self.max_db, self.onset, loud_s)

        d0 = self.d
        if now < self.duck_until:
            self.d = 0.0
        else:
            self.d = min(1.0, self.d + self.duck_step)

        # --- лимитер с заглядыванием вперёд ---
        peak_cur = float(np.max(np.abs(cur))) if cur.size else 0.0
        target = min(1.0, self.ceiling / max(peak_cur, peak_next, 1e-9))
        g0 = self.g
        self.g = min(target, g0 * self.release_mul)
        # g0 ≤ ceiling/peak_cur (посчитано блоком раньше) и g ≤ ceiling/peak_cur,
        # значит и линейный переход между ними пик не пропустит.
        # Duck при тревоге включается сразу на текущем блоке (d0 → 0 мгновенно),
        # а отпускается плавно.
        d_start = 0.0 if self.d == 0.0 else d0
        ramp = np.linspace(g0 * d_start, self.g * self.d, len(cur), dtype=np.float32)
        return cur * ramp[:, None]

    def run(self):
        """Открывает аудиопоток. Использовать как контекстный менеджер: `with guard.run(): ...`"""
        sd._terminate(); sd._initialize()   # перечитать устройства (в фоне могли подключить наушники)
        inp = find_device(C.INPUT_DEVICE, "input")
        out = find_device(C.OUTPUT_DEVICE, "output")
        if inp == out or "blackhole" in sd.query_devices(out)["name"].lower():
            raise RuntimeError("вывод указывает на BlackHole — будет петля. В системе выбери "
                               "наушники как вывод или укажи OUTPUT_DEVICE в config.py")
        self.devices = (sd.query_devices(inp)["name"], sd.query_devices(out)["name"])

        def cb(indata, outdata, frames, t, status):
            outdata[:] = self.process(indata.copy(), time.monotonic())

        self.stream = sd.Stream(device=(inp, out), samplerate=self.sr, blocksize=self.block,
                         channels=2, dtype="float32", latency="low", callback=cb)
        return self.stream
