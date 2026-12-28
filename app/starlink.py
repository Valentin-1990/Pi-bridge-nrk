"""Стан Starlink (тарілка, у тому числі Mini) через її локальний gRPC API.

  Pi ─► роутер Starlink ─► тарілка 192.168.100.1:9200 (gRPC, SpaceX.API.Device.Device/Handle, get_status)

Типи повідомлень беремо з самої тарілки (gRPC reflection, бібліотека yagrc), а не зашиваємо номери полів:
SpaceX змінює протокол з новими прошивками. Невідомі або відсутні поля просто не показуються.
Зміни стану і попередження тарілки йдуть у QGC як STATUSTEXT від імені апарата.
"""
import os
import threading
import time
from collections import deque

os.environ.setdefault("MAVLINK20", "1")
from pymavlink import mavutil  # noqa: E402

MAV = mavutil.mavlink
COMPID = MAV.MAV_COMP_ID_ONBOARD_COMPUTER
HISTORY = 300          # точок історії (≈5 хв при опитуванні раз на секунду)
RETRY_S = 10           # тарілки не знайдено: пробуємо знову через 10 с

# попередження тарілки → текст для людини; невідомі показуються як є
ALERTS = {
    "motors_stuck": "мотори нахилу заклинило",
    "thermal_throttle": "перегрів, швидкість знижено",
    "thermal_shutdown": "перегрів, тарілку вимкнено",
    "mast_not_near_vertical": "тарілка не вертикально",
    "unexpected_location": "незвичне місце (обмеження сервісу)",
    "slow_ethernet_speeds": "повільний Ethernet (кабель?)",
    "slow_ethernet_speeds_100": "Ethernet лише 100 Мбіт/с",
    "roaming": "роумінг",
    "install_pending": "встановлюється оновлення",
    "is_heating": "підігрів (сніг/лід)",
    "power_supply_thermal_throttle": "перегрів блока живлення",
    "is_power_save_idle": "режим енергозбереження",
    "moving_while_not_mobile": "рух без мобільного тарифу",
    "moving_too_fast_for_policy": "швидкість понад дозволену тарифом",
    "dbf_telem_stale": "застаріла телеметрія антени",
    "low_motor_current": "малий струм моторів",
    "lower_signal_than_predicted": "сигнал слабший за очікуваний",
    "obstruction_map_reset": "карту перешкод скинуто",
}
STATES = {
    "CONNECTED": "на зв'язку", "BOOTING": "завантажується", "SEARCHING": "шукає супутники", "STOWED": "складена",
    "THERMAL_SHUTDOWN": "вимкнена через перегрів", "NO_SATS": "немає супутників", "OBSTRUCTED": "перешкода",
    "NO_DOWNLINK": "немає прийому", "NO_PINGS": "немає відповіді від мережі", "NO_SCHEDULE": "немає розкладу супутників",
    "SLEEPING": "сплячий режим", "MOVING": "рух", "UNKNOWN": "невідомо",
}


def _f(d: dict, *path, default=None):
    for p in path:
        if not isinstance(d, dict) or p not in d:
            return default
        d = d[p]
    return d


def parse_status(st: dict) -> dict:
    """dish_get_status (MessageToDict, імена полів як у proto) → те, що показуємо.
    Protobuf не передає нульових значень, тому відсутнє числове поле = 0."""
    outage = st.get("outage") or {}
    state = outage.get("cause") or ("CONNECTED" if st else "UNKNOWN")
    if isinstance(state, int):
        state = str(state)
    obs = st.get("obstruction_stats") or {}
    alerts = sorted(k for k, v in (st.get("alerts") or {}).items() if v is True)
    return {
        "state": state,
        "state_text": STATES.get(state, state),
        "latency_ms": round(float(st.get("pop_ping_latency_ms", 0)), 1) if "pop_ping_latency_ms" in st else None,
        "drop_rate": round(float(st.get("pop_ping_drop_rate", 0)), 4),
        "down_bps": float(st.get("downlink_throughput_bps", 0)),
        "up_bps": float(st.get("uplink_throughput_bps", 0)),
        "obstructed": bool(obs.get("currently_obstructed", False)),
        "fraction_obstructed": round(float(obs.get("fraction_obstructed", 0)), 4),
        "obstruction_avg_s": obs.get("avg_prolonged_obstruction_duration_s"),
        "obstruction_every_s": obs.get("avg_prolonged_obstruction_interval_s"),
        "alerts": [{"id": a, "text": ALERTS.get(a, a)} for a in alerts],
        "outage_s": round(int(outage.get("duration_ns", 0)) / 1e9, 1) if outage else None,
        "snr_ok": st.get("is_snr_above_noise_floor"),
        "uptime_s": int(_f(st, "device_state", "uptime_s", default=0) or 0) or None,
        "hardware": _f(st, "device_info", "hardware_version"),
        "software": _f(st, "device_info", "software_version"),
        "gps_sats": _f(st, "gps_stats", "gps_sats"),
        "eth_mbps": st.get("eth_speed_mbps"),
    }


class Starlink:
    def __init__(self, settings, telemetry):
        self._settings = settings       # () -> StarlinkSettings
        self._tm = telemetry
        self._lock = threading.Lock()
        self.status: dict | None = None
        self.error = ""
        self.updated = 0.0
        self.history: deque = deque(maxlen=HISTORY)
        self.events: list[dict] = []
        self._prev_state = None
        self._prev_alerts: set = set()
        self._prev_obs = False
        self._obs_since = 0.0
        self._wake = threading.Event()
        threading.Thread(target=self._loop, daemon=True, name="starlink").start()

    def reconnect(self):
        self._wake.set()

    def snapshot(self) -> dict:
        s = self._settings()
        with self._lock:
            age = time.time() - self.updated if self.updated else None
            return {"enabled": s.enabled, "address": s.address, "error": self.error,
                    "fresh": age is not None and age < max(5, s.poll_s * 4),
                    "age_s": round(age, 1) if age is not None else None,
                    "status": self.status, "events": self.events[-15:],
                    "history": list(self.history)}

    def brief(self) -> dict | None:
        """Коротко для вкладки «Керування» і сторінки стану."""
        s = self._settings()
        if not s.enabled:
            return None
        snap = self.snapshot()
        st = snap["status"] if snap["fresh"] else None
        if not st:
            return {"ok": False, "error": snap["error"] or "немає даних"}
        return {"ok": True, **{k: st[k] for k in ("state", "state_text", "latency_ms", "drop_rate", "obstructed")},
                "alerts": [a["text"] for a in st["alerts"]]}

    # ---------------- опитування ----------------
    def _loop(self):
        while True:
            s = self._settings()
            if not s.enabled:
                self._set_error("")
                self._wake.wait(5); self._wake.clear()
                continue
            try:
                import grpc
                from google.protobuf import json_format
                from yagrc import reflector
            except ImportError:
                self._set_error("Модуль gRPC не встановлено: sudo /opt/pi-bridge/venv/bin/pip install --only-binary=grpcio,protobuf -r /opt/pi-bridge/requirements-starlink.txt")
                self._wake.wait(60); self._wake.clear()
                continue
            try:
                with grpc.insecure_channel(s.address) as ch:
                    r = reflector.GrpcReflectionClient()
                    r.load_protocols(ch, symbols=["SpaceX.API.Device.Device"])
                    stub = r.service_stub_class("SpaceX.API.Device.Device")(ch)
                    req = r.message_class("SpaceX.API.Device.Request")
                    while True:
                        s2 = self._settings()
                        if not s2.enabled or s2.address != s.address:
                            break
                        resp = stub.Handle(req(get_status={}), timeout=3)
                        if not resp.HasField("dish_get_status"):
                            raise RuntimeError("пристрій не тарілка Starlink (немає dish_get_status)")
                        st = json_format.MessageToDict(resp.dish_get_status, preserving_proto_field_name=True)
                        self._update(parse_status(st))
                        if self._wake.wait(s2.poll_s):
                            self._wake.clear()
                            break
            except Exception as e:  # тарілка недоступна, не та адреса, обрив
                self._set_error(self._explain(e, s.address))
                if self._wake.wait(RETRY_S):
                    self._wake.clear()

    @staticmethod
    def _explain(e, addr) -> str:
        txt = str(e)
        code = getattr(e, "code", None)
        name = code().name if callable(code) else ""
        if name == "UNAVAILABLE" or "Connection refused" in txt or "failed to connect" in txt.lower():
            return f"Тарілка Starlink не відповідає на {addr}. Pi має бути в мережі роутера Starlink (не bypass)."
        if name == "DEADLINE_EXCEEDED":
            return f"Тарілка на {addr} не відповіла вчасно"
        if name == "PERMISSION_DENIED":
            return "Тарілка відмовила в доступі до стану (PERMISSION_DENIED)"
        return f"Помилка Starlink API: {name or type(e).__name__}: {txt[:200]}"

    def _set_error(self, err: str):
        with self._lock:
            changed = err and err != self.error
            self.error = err
        if changed and self._prev_state not in (None, "LOST"):
            self._prev_state = "LOST"
            self._event("Pi втратив зв'язок з тарілкою: " + err, MAV.MAV_SEVERITY_WARNING, "Starlink: dish not reachable")

    def _update(self, st: dict):
        now = time.time()
        with self._lock:
            self.status, self.error, self.updated = st, "", now
            self.history.append([round(now, 1), st["latency_ms"], st["drop_rate"], int(st["obstructed"])])
        state = st["state"]
        if state != self._prev_state:
            if self._prev_state is not None or state != "CONNECTED":
                ok = state == "CONNECTED"
                self._event(f"Starlink: {st['state_text']}", MAV.MAV_SEVERITY_INFO if ok else MAV.MAV_SEVERITY_WARNING,
                            f"Starlink: {state}")
            self._prev_state = state
        if st["obstructed"] != self._prev_obs:   # лише в журнал: короткі перешкоди часті, у QGC це був би шум
            if st["obstructed"]:
                self._obs_since = now
                self._event("Перешкода над тарілкою", None, None)
            else:
                self._event(f"Перешкода минула ({now - self._obs_since:.0f} с)", None, None)
            self._prev_obs = st["obstructed"]
        cur = {a["id"] for a in st["alerts"]}
        for a in sorted(cur - self._prev_alerts):
            self._event(f"Starlink: {ALERTS.get(a, a)}", MAV.MAV_SEVERITY_WARNING, f"Starlink alert: {a}")
        for a in sorted(self._prev_alerts - cur):
            self._event(f"Starlink: минуло — {ALERTS.get(a, a)}", None, None)
        self._prev_alerts = cur

    def _event(self, text: str, sev, mav_text):
        self.events.append({"t": time.time(), "text": text})
        del self.events[:-50]
        if sev is None or not mav_text or not self._settings().mav_statustext:
            return
        sysid = self._tm.autopilot_sysid()
        if not sysid:
            return
        mav = MAV.MAVLink(None, srcSystem=sysid, srcComponent=COMPID)
        self._tm.send(mav.statustext_encode(sev, mav_text.encode()[:50]).pack(mav))
