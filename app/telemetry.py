"""Пасивне читання телеметрії з локального виходу mavlink-router.
Підтримує кілька апаратів (політників) — вони розрізняються за SYSID."""
import math
import os
import threading
import time
from collections import deque

TRACK_MAX = 20000      # точок треку на апарат (≈5.5 год при точці щосекунди)
TRACK_MIN_M = 1.0      # нова точка, коли апарат зрушив на 1 м...
TRACK_MAX_S = 10.0     # ...або раз на 10 с, навіть якщо стоїть


def _dist_m(lat1, lon1, lat2, lon2) -> float:
    k = math.cos(math.radians((lat1 + lat2) / 2))
    return math.hypot((lat2 - lat1) * 111_320, (lon2 - lon1) * 111_320 * k)

os.environ.setdefault("MAVLINK20", "1")
from pymavlink import mavutil  # noqa: E402


class Telemetry:
    def __init__(self, port: int):
        self.port = port
        self.vehicles: dict[int, dict] = {}
        self.tracks: dict[int, deque] = {}     # SYSID → [[t, lat, lon], ...]
        self.gcs_seen: dict[int, float] = {}   # SYSID наземної станції (QGC тощо) → час останнього HEARTBEAT
        self._lock = threading.Lock()
        self._conn = None
        self.last_loop = time.monotonic()   # для службового watchdog
        threading.Thread(target=self._loop, daemon=True, name="telemetry").start()

    def snapshot(self) -> list[dict]:
        now = time.time()
        out = []
        with self._lock:
            for sysid, v in sorted(self.vehicles.items()):
                d = dict(v)
                d["messages"] = list(v.get("messages", []))
                age = now - v["last_hb"]
                d["heartbeat_age_s"] = round(age, 1)
                d["connected"] = age < 3
                if age < 600:  # забуваємо апарати, яких немає понад 10 хв
                    out.append(d)
        return out

    def autopilot_sysid(self) -> int | None:
        """SYSID політника, що зараз на зв'язку (якщо їх кілька — найменший)."""
        now = time.time()
        with self._lock:
            live = [s for s, v in self.vehicles.items() if now - v["last_hb"] < 5]
        return min(live) if live else None

    def live_vehicles(self, max_age: float = 5) -> list[dict]:
        now = time.time()
        with self._lock:
            return [dict(v) for v in self.vehicles.values() if now - v["last_hb"] < max_age]

    def vehicle(self, sysid: int) -> dict | None:
        with self._lock:
            v = self.vehicles.get(sysid)
            return dict(v) if v else None

    def track(self, sysid: int, since: float = 0.0) -> list:
        with self._lock:
            return [p for p in self.tracks.get(sysid, ()) if p[0] > since]

    def clear_track(self, sysid: int):
        with self._lock:
            self.tracks.pop(sysid, None)

    def gcs_last(self) -> float:
        """Коли востаннє було чути будь-яку наземну станцію (0 — ніколи)."""
        with self._lock:
            return max(self.gcs_seen.values(), default=0.0)

    def send(self, frame: bytes) -> bool:
        """Кадр MAVLink у mavlink-router (той самий локальний вихід, з якого читаємо): звідти — до НС і політника."""
        conn = self._conn
        if conn is None or not getattr(conn, "clients", None):   # ще нічого не прийшло від mavlink-router
            return False
        try:
            conn.write(frame)
            return True
        except OSError:
            return False

    def _v(self, sysid: int) -> dict:
        return self.vehicles.setdefault(sysid, {"sysid": sysid, "last_hb": 0.0})

    def _loop(self):
        while True:
            try:
                conn = mavutil.mavlink_connection(f"udpin:127.0.0.1:{self.port}", source_system=254)
                self._conn = conn
                while True:
                    self.last_loop = time.monotonic()
                    msg = conn.recv_match(blocking=True, timeout=1)
                    if msg is not None and msg.get_type() != "BAD_DATA":
                        with self._lock:
                            self._handle(msg)
            except Exception:
                self.last_loop = time.monotonic()
                time.sleep(2)

    def _handle(self, msg):
        t = msg.get_type()
        sysid = msg.get_srcSystem()
        if t == "HEARTBEAT":
            # лише автопілот (компонент 1), а не камери/гімбали/НС
            if msg.type == mavutil.mavlink.MAV_TYPE_GCS:
                self.gcs_seen[sysid] = time.time()
                return
            if msg.autopilot == mavutil.mavlink.MAV_AUTOPILOT_INVALID:
                return
            v = self._v(sysid)
            v.update(last_hb=time.time(),
                     armed=bool(msg.base_mode & mavutil.mavlink.MAV_MODE_FLAG_SAFETY_ARMED),
                     mode=mavutil.mode_string_v10(msg), custom_mode=msg.custom_mode, mav_type=msg.type,
                     vehicle_type=mavutil.mavlink.enums["MAV_TYPE"][msg.type].name.replace("MAV_TYPE_", ""),
                     autopilot=mavutil.mavlink.enums["MAV_AUTOPILOT"][msg.autopilot].name.replace("MAV_AUTOPILOT_", ""))
            return
        if sysid not in self.vehicles:
            return
        v = self.vehicles[sysid]
        if t == "SYS_STATUS":
            v.update(battery_v=round(msg.voltage_battery / 1000, 2) if msg.voltage_battery != 65535 else None,
                     battery_pct=msg.battery_remaining if msg.battery_remaining >= 0 else None)
        elif t == "GPS_RAW_INT":
            v.update(gps_fix=msg.fix_type, gps_sats=msg.satellites_visible)
        elif t == "GLOBAL_POSITION_INT":
            lat, lon = msg.lat / 1e7, msg.lon / 1e7
            v.update(lat=lat, lon=lon, alt_rel_m=round(msg.relative_alt / 1000, 1),
                     hdg=msg.hdg / 100 if msg.hdg != 65535 else None, pos_t=time.time())
            if lat or lon:   # 0,0 — позиції ще немає
                tr = self.tracks.setdefault(sysid, deque(maxlen=TRACK_MAX))
                now = time.time()
                if not tr or now - tr[-1][0] >= TRACK_MAX_S or _dist_m(tr[-1][1], tr[-1][2], lat, lon) >= TRACK_MIN_M:
                    tr.append([round(now, 1), round(lat, 7), round(lon, 7)])
        elif t == "HOME_POSITION":
            v.update(home=[msg.latitude / 1e7, msg.longitude / 1e7])
        elif t == "VFR_HUD":
            v.update(groundspeed=round(msg.groundspeed, 1), heading=msg.heading)
        elif t == "COMMAND_ACK":
            v.setdefault("acks", {})[msg.command] = {"result": msg.result, "t": time.time()}
        elif t == "STATUSTEXT":
            log = v.setdefault("messages", [])
            log.append({"t": time.time(), "sev": msg.severity, "text": msg.text})
            del log[:-20]
