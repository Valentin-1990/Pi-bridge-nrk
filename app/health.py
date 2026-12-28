"""Захист самого Pi: перегрів, недонапруга, повна SD-карта → журнал і STATUSTEXT у QGC; watchdog.

Два рівні watchdog:
- службовий (systemd WatchdogSec у pi-bridge.service): Pi Bridge кожні кілька секунд каже systemd «живий»,
  але лише якщо цикли керування й телеметрії справді крутяться. Завис — systemd перезапускає службу.
- апаратний (RuntimeWatchdogSec у systemd, ставить install.sh/update.sh): якщо зависло все (ядро, systemd),
  чип watchdog Pi перезавантажує плату. Стан показуємо тут.
"""
import os
import shutil
import socket
import subprocess
import threading
import time

os.environ.setdefault("MAVLINK20", "1")
from pymavlink import mavutil  # noqa: E402

from . import services
from .config import DRY_RUN

MAV = mavutil.mavlink
COMPID = MAV.MAV_COMP_ID_ONBOARD_COMPUTER
TEMP_WARN, TEMP_CRIT = 75.0, 82.0     # °C; Pi 4 скидає частоту з 80 (м'яко) і 85 (жорстко)
DISK_WARN_MB = 1024


def _notify(msg: str) -> bool:
    """sd_notify без залежностей."""
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return False
    if addr.startswith("@"):
        addr = "\0" + addr[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.connect(addr)
            s.sendall(msg.encode())
        return True
    except OSError:
        return False


def _systemd_watchdog() -> dict:
    out = {"hardware_s": None, "service": bool(os.environ.get("WATCHDOG_USEC"))}
    if DRY_RUN:
        return out
    try:
        r = subprocess.run(["systemctl", "show", "-p", "RuntimeWatchdogUSec", "--value"],
                           capture_output=True, text=True, timeout=3)
        v = r.stdout.strip()   # "15s", "0", "infinity"
        if v and v not in ("0", "infinity"):
            out["hardware_s"] = v
    except (OSError, subprocess.SubprocessError):
        pass
    return out


class Health:
    def __init__(self, telemetry, alive_checks: dict):
        self._tm = telemetry
        self._checks = alive_checks         # назва → () -> секунд з останнього «живий» циклу
        self.info: dict = {}
        self.events: list[dict] = []
        self.problems: dict[str, str] = {}  # id → текст поточної проблеми
        self._sev: dict[str, int] = {}      # id → найсерйозніший рівень, про який уже сповістили
        self._wd = _systemd_watchdog()
        self._stuck = ""
        threading.Thread(target=self._loop, daemon=True, name="health").start()

    def snapshot(self) -> dict:
        return {"problems": list(self.problems.values()), "watchdog": self._wd | {"stuck": self._stuck},
                "events": self.events[-15:]}

    def _loop(self):
        _notify("READY=1")
        last_check = 0.0
        while True:
            now = time.time()
            # службовий watchdog: «живий», лише якщо всі цикли крутяться
            stuck = [n for n, f in self._checks.items() if f() > 10]
            self._stuck = ", ".join(stuck)
            if not stuck:
                _notify("WATCHDOG=1")
                self._clear("stuck", "Цикли Pi Bridge знову працюють", None)
            elif not self.problems.get("stuck"):
                self._set("stuck", f"Завис цикл: {self._stuck}. systemd перезапустить Pi Bridge", "Pi: pi-bridge loop stuck, restarting")
            if now - last_check >= 2:
                last_check = now
                try:
                    self._check()
                except Exception as e:  # моніторинг не повинен падати
                    self._event(f"Помилка перевірки стану Pi: {e}")
            time.sleep(2)

    def _check(self):
        i = services.system_info()
        try:
            du = shutil.disk_usage("/")
            i["disk_free_mb"] = du.free // 2**20
            i["disk_used_pct"] = round(100 * du.used / du.total)
        except OSError:
            pass
        self.info = i
        t = i.get("cpu_temp_c")
        if t is not None:
            if t >= TEMP_CRIT:
                self._set("temp", f"Перегрів Pi: {t:.0f} °C, частоту скинуто", f"Pi: CPU {t:.0f}C overheating", MAV.MAV_SEVERITY_CRITICAL)
            elif t >= TEMP_WARN:
                self._set("temp", f"Pi гарячий: {t:.0f} °C", f"Pi: CPU {t:.0f}C hot")
            elif t < TEMP_WARN - 3:
                self._clear("temp", f"Температура Pi в нормі: {t:.0f} °C", f"Pi: CPU temp OK {t:.0f}C")
        if i.get("undervoltage_now"):
            self._set("power", "НЕДОНАПРУГА живлення Pi: перевірте БЖ і кабель", "Pi: UNDERVOLTAGE", MAV.MAV_SEVERITY_CRITICAL)
        elif i.get("undervoltage_now") is False:
            self._clear("power", "Живлення Pi в нормі", "Pi: power OK")
        if i.get("throttled_now") and not self.problems.get("temp"):
            self._set("throttle", "Pi скидає частоту (живлення або температура)", "Pi: CPU throttled")
        elif i.get("throttled_now") is False:
            self._clear("throttle", "Pi працює на повній частоті", None)
        free = i.get("disk_free_mb")
        if free is not None:
            if free < DISK_WARN_MB:
                self._set("disk", f"На SD-карті лишилось {free} МБ", f"Pi: SD card almost full ({free}MB)")
            elif free > DISK_WARN_MB * 1.5:
                self._clear("disk", "Місця на SD-карті достатньо", None)

    def _set(self, pid: str, text: str, mav_text: str | None, sev=MAV.MAV_SEVERITY_WARNING):
        if self.problems.get(pid) == text:
            return
        worse = pid not in self._sev or sev < self._sev[pid]   # у MAVLink менше число = серйозніше
        self.problems[pid] = text
        if worse:   # той самий рівень (76 → 78 °C) — без повторного сповіщення; гірше (гарячий → перегрів) — сповіщаємо
            self._sev[pid] = sev
            self._event(text, mav_text, sev)

    def _clear(self, pid: str, text: str, mav_text: str | None):
        self._sev.pop(pid, None)
        if self.problems.pop(pid, None) is not None:
            self._event(text, mav_text, MAV.MAV_SEVERITY_INFO)

    def _event(self, text: str, mav_text: str | None = None, sev=MAV.MAV_SEVERITY_INFO):
        self.events.append({"t": time.time(), "text": text})
        del self.events[:-50]
        sysid = self._tm.autopilot_sysid()
        if mav_text and sysid:
            mav = MAV.MAVLink(None, srcSystem=sysid, srcComponent=COMPID)
            self._tm.send(mav.statustext_encode(sev, mav_text.encode()[:50]).pack(mav))
