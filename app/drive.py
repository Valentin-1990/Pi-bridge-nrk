"""Керування НРК з браузера і сторож зв'язку з оператором (ArduPilot Rover).

  геймпад ─Gamepad API─► браузер ─WebSocket 20 Гц─► Pi ─MANUAL_CONTROL─► mavlink-router ─► політник

- Керування: MANUAL_CONTROL з SYSID наземної станції (SYSID_MYGCS / MAV_GCS_SYSID політника, зазвичай 255),
  y = кермо, z = газ, -1000..1000 (у Rover 0 — середина, стоп). Rover перетворює їх на RC override каналів
  керма і газу, а кожне повідомлення рахує як heartbeat НС для свого GCS failsafe.
- Команди перестають приходити (зв'язок підвис, вкладку сховано) довше за CMD_STALE: Pi шле «стоп» (0, 0).
  Без команд довше за таймаут сторожа: Pi замовкає, і override політника спливає сам (RC_OVERRIDE_TIME).
- Сторож: апарат озброєний, а від оператора (вкладка «Керування» або HEARTBEAT QGC) нічого немає довше
  за таймаут → HOLD. Один раз на кожну втрату зв'язку; коли зв'язок повернувся, режим не змінюється:
  оператор сам вмикає потрібний.
"""
import math
import os
import secrets
import threading
import time

os.environ.setdefault("MAVLINK20", "1")
from pymavlink import mavutil  # noqa: E402

MAV = mavutil.mavlink
COMPID = MAV.MAV_COMP_ID_ONBOARD_COMPUTER   # 191: так QGC і журнали відрізняють Pi від самої НС
RATE_HZ = 20
CMD_STALE = 0.5        # с без команд з браузера → «стоп»
STOP_AFTER_END = 1.0   # с «стопу» після завершення керування, потім Pi замовкає
OPERATOR_MEMORY = 600  # с: сторож діє, лише якщо оператора було чути за останні 10 хв
HOLD_RETRY = 0.5
HOLD_TRIES = 6

# ArduPilot Rover (Rover/mode.h)
ROVER_MODES = {"MANUAL": 0, "ACRO": 1, "STEERING": 3, "HOLD": 4, "LOITER": 5, "FOLLOW": 6, "SIMPLE": 7,
               "DOCK": 8, "CIRCLE": 9, "AUTO": 10, "RTL": 11, "SMART_RTL": 12, "GUIDED": 15}
HOLD = ROVER_MODES["HOLD"]
ACK = {0: "прийнято", 1: "тимчасово відхилено", 2: "відхилено", 3: "не підтримується", 4: "помилка",
       5: "виконується", 6: "скасовано"}


def _clamp(v, lim=1.0) -> float:
    try:
        v = float(v)
    except (TypeError, ValueError):
        return 0.0
    return max(-lim, min(lim, v)) if math.isfinite(v) else 0.0


class Drive:
    def __init__(self, settings, telemetry):
        self._load = settings              # () -> DriveSettings (читає файл конфігурації)
        self._cached = (0.0, None)
        self._tm = telemetry
        self._lock = threading.Lock()
        self._mav: dict[tuple[int, int], object] = {}
        self.driver: dict | None = None    # {"id", "since", "addr"}
        self._cmd = (0.0, 0.0, False, 0.0)  # кермо, газ, deadman, коли отримано
        self._last_driver_msg = 0.0
        self._sending_until = 0.0          # до коли ще слати «стоп» після завершення керування
        self._out = (0, 0, False)          # що Pi шле зараз: y, z, чи шле взагалі
        self._trips: dict[int, dict] = {}  # SYSID → спрацювання сторожа під час поточної втрати зв'язку
        self.events: list[dict] = []
        self.last_tick = time.monotonic()   # для службового watchdog
        threading.Thread(target=self._loop, daemon=True, name="drive").start()

    def _settings(self):
        """Налаштування з кешем на 1 с: цикл і команди з браузера питають їх 40 разів на секунду."""
        t, v = self._cached
        now = time.monotonic()
        if v is None or now - t > 1.0:
            v = self._load()
            self._cached = (now, v)
        return v

    def reload(self):
        self._cached = (0.0, None)

    # ---------------- керування з браузера ----------------
    def connect(self, addr: str, takeover: bool, cid: str = "") -> tuple[str | None, str | None]:
        """→ (id сесії, помилка). Керує одна людина; інша може перехопити керування явно.
        cid — випадковий id вкладки браузера: після обриву зв'язку та сама вкладка підключається знову без питань,
        навіть якщо Pi ще не помітив, що старе з'єднання мертве."""
        with self._lock:
            same = bool(cid) and bool(self.driver) and self.driver.get("cid") == cid
            if self.driver and not takeover and not same:
                return None, f"Зараз керує інший оператор ({self.driver['addr']}). Можна перехопити керування."
            old = self.driver
            self.driver = {"id": secrets.token_hex(8), "since": time.time(), "addr": addr, "cid": cid}
            self._cmd = (0.0, 0.0, False, 0.0)
        if old and same:
            self._event(f"Оператор {addr} перепідключився")
        elif old:
            self._event(f"Керування перехопив {addr} (було {old['addr']})")
        else:
            self._event(f"Керування з браузера: {addr}")
        return self.driver["id"], None

    def is_driver(self, sid: str) -> bool:
        d = self.driver
        return bool(d) and d["id"] == sid

    def update(self, sid: str, steer, throttle, deadman) -> bool:
        s = self._settings()
        with self._lock:
            if not self.driver or self.driver["id"] != sid:
                return False
            now = time.time()
            self._cmd = (_clamp(steer, s.max_steer_pct / 100), _clamp(throttle, s.max_throttle_pct / 100),
                         bool(deadman), now)
            self._last_driver_msg = now
            return True

    def disconnect(self, sid: str):
        with self._lock:
            if not self.driver or self.driver["id"] != sid:
                return
            addr = self.driver["addr"]
            self.driver = None
            self._cmd = (0.0, 0.0, False, 0.0)
            self._sending_until = time.time() + STOP_AFTER_END
        self._event(f"Керування завершено ({addr})")

    # ---------------- команди ----------------
    def target(self) -> int | None:
        t = self._settings().target_sysid
        if t:
            return t
        return self._tm.autopilot_sysid()

    def command(self, action: str, mode: str | None = None) -> dict:
        sysid = self.target()
        if not sysid:
            raise RuntimeError("Політник не на зв'язку")
        if action == "mode":
            if mode not in ROVER_MODES:
                raise ValueError("Невідомий режим")
            cmd, p = MAV.MAV_CMD_DO_SET_MODE, (MAV.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED, ROVER_MODES[mode])
        elif action in ("arm", "disarm"):
            cmd, p = MAV.MAV_CMD_COMPONENT_ARM_DISARM, (1 if action == "arm" else 0, 0)
        else:
            raise ValueError("Невідома команда")
        sent = time.time()
        if not self._command_long(sysid, cmd, *p):
            raise RuntimeError("mavlink-router ще не на зв'язку з Pi Bridge")
        # чекаємо COMMAND_ACK до 1.5 с (через Starlink зазвичай 0.1–0.3 с)
        while time.time() - sent < 1.5:
            ack = ((self._tm.vehicle(sysid) or {}).get("acks") or {}).get(cmd)
            if ack and ack["t"] >= sent:
                return {"ok": ack["result"] == 0, "result": ACK.get(ack["result"], str(ack["result"]))}
            time.sleep(0.05)
        return {"ok": False, "result": "немає відповіді від політника"}

    # ---------------- стан для веб-інтерфейсу ----------------
    def snapshot(self) -> dict:
        s = self._settings()
        now = time.time()
        op_t, src = self._operator_last()
        timeout = self._guard_timeout(s, now)
        d = self.driver
        y, z, active = self._out
        sysid = self.target()
        v = self._tm.vehicle(sysid) if sysid else None
        return {
            "enabled": s.enabled,
            "target_sysid": sysid,
            "vehicle": {k: v.get(k) for k in ("armed", "mode", "custom_mode", "vehicle_type", "autopilot")} if v else None,
            "driver": {"addr": d["addr"], "since": d["since"],
                       "cmd_age_s": round(now - self._cmd[3], 2) if self._cmd[3] else None} if d else None,
            "output": {"active": active, "steer": y, "throttle": z},
            "guard": {"enabled": s.guard_enabled, "timeout_s": timeout, "source": src,
                      "link_age_s": round(now - op_t, 1) if op_t else None,
                      "tripped": [{"sysid": k, "t": t["t"]} for k, t in list(self._trips.items())]},
            "events": self.events[-15:],
        }

    # ---------------- цикл ----------------
    def _loop(self):
        period = 1.0 / RATE_HZ
        nxt = time.monotonic()
        while True:
            self.last_tick = time.monotonic()
            try:
                self._tick()
            except Exception as e:  # цикл не повинен падати ні за яких умов
                self._event(f"Помилка циклу керування: {e}")
                time.sleep(1)
            nxt += period
            time.sleep(max(0.0, nxt - time.monotonic()))
            if time.monotonic() - nxt > 1:   # відстали (Pi був завантажений): не наздоганяємо пачкою
                nxt = time.monotonic()

    def _tick(self):
        s = self._settings()
        now = time.time()
        sysid = self.target()
        self._control(s, now, sysid)
        self._guard(s, now)

    def _control(self, s, now, sysid):
        with self._lock:
            steer, thr, deadman, t = self._cmd
            driving = self.driver is not None
            since = self.driver["since"] if driving else 0.0
        y = z = 0
        if not s.enabled or not sysid:
            self._out = (0, 0, False)
            return
        if driving:
            age = now - max(t, since)   # вкладка підключилась, але ще нічого не надіслала — рахуємо від підключення
            if age > self._guard_timeout(s, now):
                # зв'язок з браузером пропав: замовкаємо, нехай спливе override і спрацює failsafe політника
                self._out = (0, 0, False)
                return
            if t and age < CMD_STALE and deadman:
                y, z = round(steer * 1000), round(thr * 1000)
        elif now >= self._sending_until:
            self._out = (0, 0, False)
            return
        self._out = (y, z, True)
        mav = self._m(s.gcs_sysid, COMPID)
        # x (pitch) і r (yaw) у Rover не використовуються; INT16_MAX — «не змінювати цей канал»
        msg = mav.manual_control_encode(sysid, 32767, y, z, 32767, 0)
        self._tm.send(msg.pack(mav))

    def _operator_last(self) -> tuple[float, str | None]:
        """Коли востаннє було чути оператора і звідки. Поки відкрита вкладка «Керування», рахується лише вона:
        це канал керування, і якщо він пропав, апаратом ніхто не керує, навіть коли QGC ще на зв'язку."""
        d = self.driver
        if d:
            return max(self._last_driver_msg, d["since"]), "browser"
        qgc, br = self._tm.gcs_last(), self._last_driver_msg
        if not qgc and not br:
            return 0.0, None
        return (br, "browser") if br > qgc else (qgc, "qgc")

    def _guard_timeout(self, s, now) -> float:
        # вкладка «Керування» шле 20 разів на секунду — можна реагувати швидко; QGC шле heartbeat лише раз на секунду
        return s.guard_timeout_s if self.driver else max(s.guard_timeout_s, s.guard_qgc_timeout_s)

    def _guard(self, s, now):
        if not s.guard_enabled:
            self._trips.clear()
            return
        op_t, _ = self._operator_last()
        if not op_t or now - op_t > OPERATOR_MEMORY:
            return   # оператора не було: нема від чого рахувати втрату зв'язку
        age = now - op_t
        lost = age > self._guard_timeout(s, now)
        vehicles = {v["sysid"]: v for v in self._tm.live_vehicles()}
        if not lost:
            for sysid in list(self._trips):
                self._trips.pop(sysid)
                self._event(f"Зв'язок з оператором відновлено. SYSID {sysid} лишається в HOLD, режим вмикайте самі")
                self._statustext(sysid, MAV.MAV_SEVERITY_WARNING, "PiBridge: link back, vehicle stays in HOLD")
            return
        for sysid, v in vehicles.items():
            trip = self._trips.get(sysid)
            if trip is None:
                if not v.get("armed"):
                    continue
                trip = self._trips[sysid] = {"t": now, "tries": 0, "last": 0.0, "done": v.get("custom_mode") == HOLD}
                if trip["done"]:
                    self._event(f"Зв'язок з оператором втрачено ({age:.1f} с), SYSID {sysid} уже в HOLD")
                else:
                    self._event(f"Зв'язок з оператором втрачено ({age:.1f} с) → HOLD для SYSID {sysid}")
                    self._statustext(sysid, MAV.MAV_SEVERITY_CRITICAL, f"PiBridge: no operator {age:.1f}s -> HOLD")
            if trip["done"]:
                continue
            if v.get("custom_mode") == HOLD:
                trip["done"] = True
                self._event(f"SYSID {sysid} у HOLD")
                continue
            if trip["tries"] >= HOLD_TRIES:
                if trip["tries"] == HOLD_TRIES:
                    trip["tries"] += 1
                    self._event(f"SYSID {sysid} не перейшов у HOLD після {HOLD_TRIES} спроб")
                continue
            if now - trip["last"] >= HOLD_RETRY:
                trip["last"] = now
                trip["tries"] += 1
                self._command_long(sysid, MAV.MAV_CMD_DO_SET_MODE, MAV.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED, HOLD)

    # ---------------- MAVLink ----------------
    def _m(self, sysid: int, compid: int):
        k = (sysid, compid)
        if k not in self._mav:
            self._mav[k] = MAV.MAVLink(None, srcSystem=sysid, srcComponent=compid)
        return self._mav[k]

    def _command_long(self, sysid: int, cmd: int, p1=0, p2=0) -> bool:
        mav = self._m(self._settings().gcs_sysid, COMPID)
        msg = mav.command_long_encode(sysid, 1, cmd, 0, p1, p2, 0, 0, 0, 0, 0)
        return self._tm.send(msg.pack(mav))

    def _statustext(self, sysid: int, sev: int, text: str):
        # від імені компонента апарата, як BMS: QGC показує STATUSTEXT лише від апаратів
        mav = self._m(sysid, COMPID)
        msg = mav.statustext_encode(sev, text.encode()[:50])
        self._tm.send(msg.pack(mav))

    def _event(self, text: str):
        self.events.append({"t": time.time(), "text": text})
        del self.events[:-50]
