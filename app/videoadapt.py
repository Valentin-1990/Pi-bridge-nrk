"""Адаптивна якість відео: коли Starlink гіршає, Pi зменшує потік відео, щоб картинка не зависала,
а керування й телеметрія не стояли в черзі за відео.

Рівні: висока (бітрейт з налаштувань камери) / середня / низька. Що робиться з камерою:
- CSI (rpiCamera): rpiCameraBitrate через API MediaMTX — на льоту, глядачі не відключаються;
- USB (ffmpeg): новий бітрейт ffmpeg — MediaMTX перезапускає ffmpeg, картинка зникає на 1–2 с;
- IP-камера: Pi не перекодовує її відео, тому перемикає джерело на другий потік камери (url_low),
  якщо його задано. Глядачі перепідключаються (QGC сам, 1–3 с).

Сигнал — стан Starlink за останні 10 с: середні втрати, медіана затримки, перешкода зараз.
Гіршає — одразу вниз до потрібного рівня; кращає — на один рівень вгору після upgrade_after_s секунд без проблем.
"""
import json
import statistics
import threading
import time
import urllib.error
import urllib.request

from .config import DRY_RUN
from .generators import usb_cmd

LEVELS = ["low", "medium", "high"]
NAMES = {"high": "висока", "medium": "середня", "low": "низька"}
WINDOW_S = 10
DOWN_GAP_S = 3     # не частіше, ніж раз на 3 с вниз
CHECK_S = 1


class VideoAdapt:
    def __init__(self, settings, starlink):
        self._settings = settings        # () -> Settings (уся конфігурація: потрібні камери й порти)
        self._sl = starlink
        self.level = "high"
        self.reason = ""
        self.events: list[dict] = []
        self.applied: dict[str, dict] = {}   # камера → що застосовано {"what", "ok", "error"}
        self._good_since = 0.0
        self._last_change = 0.0
        self._mtx_started = None
        self._info_t = 0.0
        self._dirty = True
        self._force = False
        self._manual = False
        self._wake = threading.Event()
        threading.Thread(target=self._loop, daemon=True, name="video-adapt").start()

    def reapply(self):
        """Конфіг камер збережено (MediaMTX перечитав файл зі «стандартними» значеннями) — застосувати знову."""
        self._force = True
        self._wake.set()

    def snapshot(self) -> dict:
        s = self._settings().video_adapt
        return {"enabled": s.enabled, "mode": s.mode, "level": self.level, "level_text": NAMES[self.level],
                "reason": self.reason, "cameras": self.applied, "events": self.events[-15:]}

    # ---------------- рішення ----------------
    def _quality(self, a) -> tuple[str | None, str]:
        """→ (рівень, який дозволяє зв'язок, пояснення); None — даних Starlink немає."""
        snap = self._sl.snapshot()
        if not snap["enabled"] or not snap["fresh"]:
            return None, "немає даних від Starlink"
        now = time.time()
        h = [p for p in snap["history"] if now - p[0] <= WINDOW_S]
        if not h:
            return None, "немає даних від Starlink"
        drop = sum(p[2] for p in h) / len(h) * 100
        lats = [p[1] for p in h if p[1] is not None]
        lat = statistics.median(lats) if lats else 0
        obs = bool(h[-1][3])
        txt = f"втрати {drop:.1f}%, затримка {lat:.0f} мс" + (", перешкода" if obs else "")
        if obs or drop >= a.bad_drop_pct or lat >= a.bad_latency_ms:
            return "low", txt
        if drop >= a.poor_drop_pct or lat >= a.poor_latency_ms:
            return "medium", txt
        return "high", txt

    def _decide(self, a):
        now = time.time()
        was_manual, self._manual = self._manual, a.mode != "auto"
        if a.mode != "auto":
            return a.mode, "вибрав оператор"
        q, why = self._quality(a)
        if q is None:
            return self.level, why   # без даних нічого не міняємо
        if was_manual:               # оператор повернув «авто» — одразу те, що дозволяє зв'язок
            self._good_since = 0.0
            return q, why
        cur, want = LEVELS.index(self.level), LEVELS.index(q)
        if want < cur:
            self._good_since = 0.0
            if now - self._last_change >= DOWN_GAP_S:
                return q, why
            return self.level, why
        if want > cur:
            if not self._good_since:
                self._good_since = now
            if now - self._good_since >= a.upgrade_after_s:
                self._good_since = now   # наступний крок вгору — знову після паузи
                return LEVELS[cur + 1], why
            return self.level, f"{why}; вгору через {a.upgrade_after_s - (now - self._good_since):.0f} с"
        self._good_since = 0.0
        return self.level, why

    def _loop(self):
        while True:
            try:
                s = self._settings()
                a = s.video_adapt
                if not a.enabled:
                    if self.level != "high":   # вимкнули — повертаємо камери до звичайної якості
                        self._set_level("high", "адаптивну якість вимкнено", s)
                    self.reason = "вимкнено"
                else:
                    level, why = self._decide(a)
                    self.reason = why
                    if level != self.level:
                        self._set_level(level, why, s)
                    elif self._force or self._mtx_restarted(s):
                        self._force = False
                        self._apply(s, force=True)
                    elif self._dirty:
                        self._apply(s)
            except Exception as e:  # цикл не повинен падати
                self._event(f"Помилка адаптивної якості: {e}")
            if self._wake.wait(CHECK_S):
                self._wake.clear()

    def _set_level(self, level: str, why: str, s):
        old = self.level
        self.level = level
        self._last_change = time.time()
        self._event(f"Якість відео: {NAMES[old]} → {NAMES[level]} ({why})")
        self._apply(s)

    # ---------------- застосування ----------------
    def _targets(self, s) -> dict[str, dict]:
        """камера → PATCH для MediaMTX на поточному рівні (None — нічого зробити не можна)."""
        a = s.video_adapt
        pct = {"high": 100, "medium": a.medium_pct, "low": a.low_pct}[self.level]
        out = {}
        for c in s.cameras.cameras:
            if not c.enabled:
                continue
            kbps = c.bitrate_kbps if pct == 100 else max(a.min_kbps, c.bitrate_kbps * pct // 100)
            if c.type == "csi":
                out[c.name] = {"patch": {"rpiCameraBitrate": kbps * 1000}, "what": f"{kbps} кбіт/с"}
            elif c.type == "usb":
                out[c.name] = {"patch": {"runOnInit": usb_cmd(c, kbps)}, "what": f"{kbps} кбіт/с"}
            elif c.url_low:
                low = self.level != "high"
                out[c.name] = {"patch": {"source": c.url_low if low else c.url}, "what": "другий потік" if low else "основний потік"}
            else:
                out[c.name] = {"patch": None, "what": "якість задає камера (додайте URL другого потоку)"}
        return out

    def _apply(self, s, force: bool = False):
        """force — MediaMTX перечитав конфіг або перезапустився: наших змін у ньому вже немає."""
        api = s.cameras.ports.api
        applied, retry = {}, False
        for name, t in self._targets(s).items():
            prev = self.applied.get(name, {})
            if t["patch"] is None:
                applied[name] = {"what": t["what"], "ok": None}
                continue
            if not force and prev.get("patch") == t["patch"] and prev.get("ok"):
                applied[name] = prev
                continue
            err = self._patch(api, name, t["patch"])
            applied[name] = {"what": t["what"], "ok": not err, "error": err, "patch": t["patch"]}
            if err:
                retry = True
                if err != prev.get("error"):
                    self._event(f"{name}: не вдалося змінити якість: {err}")
        self.applied = applied
        self._dirty = retry   # помилка — пробуємо ще раз наступного циклу

    def _mtx_restarted(self, s) -> bool:
        """MediaMTX перезапустився — зміни через його API втрачено. На високій якості нічого не змінено, тож і перевіряти нічого."""
        now = time.time()
        if DRY_RUN or self.level == "high" or now - self._info_t < 10:
            return False
        self._info_t = now
        started = self._get(s.cameras.ports.api, "/v3/info").get("started")
        if not started:
            return False
        changed = self._mtx_started is not None and started != self._mtx_started
        self._mtx_started = started
        return changed

    @staticmethod
    def _get(api: int, path: str) -> dict:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{api}{path}", timeout=2) as r:
                return json.loads(r.read())
        except (OSError, ValueError):
            return {}

    @staticmethod
    def _patch(api: int, name: str, body: dict) -> str:
        if DRY_RUN:
            return ""
        req = urllib.request.Request(f"http://127.0.0.1:{api}/v3/config/paths/patch/{name}", method="PATCH",
                                     data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=3):
                return ""
        except urllib.error.HTTPError as e:
            return f"MediaMTX {e.code}: {e.read().decode(errors='replace')[:150]}"
        except OSError as e:
            return f"MediaMTX недоступний: {e}"

    def _event(self, text: str):
        self.events.append({"t": time.time(), "text": text})
        del self.events[:-50]
