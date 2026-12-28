"""Схеми налаштувань. Суворі обмеження полів не дають вписати у файли
конфігурації зайві рядки (наприклад, через символ нового рядка)."""
from typing import Literal, Optional
from pydantic import BaseModel, Field, field_validator, model_validator

NAME = r"^[a-zA-Z0-9_-]{1,32}$"
HOST = r"^[a-zA-Z0-9.:\-]{1,253}$"
DEVICE = r"^/dev/[a-zA-Z0-9_/\-.:+]{1,200}$"
HOSTNAME = r"^[a-zA-Z0-9][a-zA-Z0-9-]{0,62}$|^$"


class GcsEndpoint(BaseModel):
    name: str = Field(pattern=NAME)
    address: str = Field(pattern=HOST)
    port: int = Field(ge=1, le=65535)
    mode: Literal["normal", "server"] = "normal"


BAUDS = (57600, 115200, 230400, 460800, 500000, 921600, 1500000, 2000000)


class FlightController(BaseModel):
    name: str = Field(pattern=NAME)
    enabled: bool = True
    device: str = Field(pattern=DEVICE)
    baud: int = 921600
    flow_control: bool = False
    # те, що побачив автопошук: для підписів на сторінці стану
    sysid: Optional[int] = Field(None, ge=1, le=255)
    label: str = Field("", max_length=120)

    @field_validator("device")
    @classmethod
    def _dev(cls, v: str) -> str:
        if ".." in v:
            raise ValueError("Недопустимий шлях")
        return v

    @field_validator("baud")
    @classmethod
    def _baud(cls, v: int) -> int:
        if v not in BAUDS:
            raise ValueError(f"Швидкість має бути однією з {BAUDS}")
        return v


class MavlinkSettings(BaseModel):
    flight_controllers: list[FlightController] = Field(default_factory=list, max_length=6)
    tcp_server_port: int = Field(5760, ge=0, le=65535)  # 0 = вимкнено
    gcs_endpoints: list[GcsEndpoint] = Field(default_factory=list, max_length=8)

    @model_validator(mode="before")
    @classmethod
    def _migrate(cls, d):
        # старий формат: один політник у полях serial_device/baud
        if isinstance(d, dict) and "serial_device" in d and "flight_controllers" not in d:
            d = dict(d)
            d["flight_controllers"] = [{"name": "fc1", "device": d.pop("serial_device"),
                                        "baud": d.pop("baud", 921600),
                                        "flow_control": d.pop("flow_control", False)}]
        return d

    @model_validator(mode="after")
    def _unique(self):
        names = [f.name for f in self.flight_controllers] + [e.name for e in self.gcs_endpoints]
        if len(set(names)) != len(names) or "webui" in names:
            raise ValueError("Назви політників і наземних станцій мають бути унікальні (webui зарезервовано)")
        devs = [f.device for f in self.flight_controllers]
        if len(set(devs)) != len(devs):
            raise ValueError("Один порт вказано для двох політників")
        return self


class CameraControlSettings(BaseModel):
    """Керування IP-камерою: день/ніч, ІЧ-підсвітка. Адреса — з RTSP URL."""
    enabled: bool = False
    protocol: Literal["auto", "onvif", "hikvision", "dahua", "reolink"] = "auto"
    port: int = Field(80, ge=1, le=65535)                         # HTTP/ONVIF-порт камери
    user: str = Field("", pattern=r"^[^\s<>&\"']{0,64}$")       # порожньо — з RTSP URL
    password: str = Field("", pattern=r"^[^\r\n]{0,128}$")      # порожньо — з RTSP URL


class Camera(BaseModel):
    name: str = Field(pattern=NAME)
    enabled: bool = True
    type: Literal["csi", "usb", "rtsp"] = "csi"
    csi_id: int = Field(0, ge=0, le=3)
    device: str = Field("/dev/video0", pattern=DEVICE)
    url: str = ""
    url_low: str = ""        # другий (слабший) потік IP-камери: на нього Pi перемикається, коли зв'язок поганий
    width: int = Field(1280, ge=160, le=3840)
    height: int = Field(720, ge=120, le=2160)
    fps: int = Field(30, ge=1, le=120)
    bitrate_kbps: int = Field(2000, ge=100, le=20000)
    encoder: Literal["libx264", "h264_v4l2m2m"] = "h264_v4l2m2m"
    control: CameraControlSettings = Field(default_factory=CameraControlSettings)

    @field_validator("url", "url_low")
    @classmethod
    def _url(cls, v: str) -> str:
        if v and (not v.startswith(("rtsp://", "rtsps://")) or any(c in v for c in "\r\n\"' ")):
            raise ValueError("URL має починатися з rtsp:// і не містити пробілів та лапок")
        return v


class VideoPorts(BaseModel):
    """Порти MediaMTX. Змінюються, якщо на Pi вже працює інший відеосервер."""
    rtsp: int = Field(8554, ge=1024, le=65535)
    webrtc: int = Field(8889, ge=1024, le=65535)
    webrtc_udp: int = Field(8189, ge=1024, le=65535)
    srt: int = Field(8890, ge=0, le=65535)      # 0 = вимкнено
    api: int = Field(9997, ge=1024, le=65535)   # лише для самого Pi (127.0.0.1)

    @model_validator(mode="after")
    def _unique(self):
        used = [p for p in (self.rtsp, self.webrtc, self.webrtc_udp, self.srt, self.api) if p]
        if len(set(used)) != len(used):
            raise ValueError("Порти відеосервера мають бути різні")
        if 0 < self.srt < 1024:
            raise ValueError("Порт SRT: від 1024 або 0 (вимкнено)")
        return self


class CameraSettings(BaseModel):
    cameras: list[Camera] = Field(default_factory=list, max_length=6)
    ports: VideoPorts = Field(default_factory=VideoPorts)


class TailscaleSettings(BaseModel):
    hostname: str = Field("", pattern=HOSTNAME)
    https: bool = False       # HTTPS через tailscale serve (потрібно браузеру для мікрофона)
    ssh: bool = True          # Tailscale SSH: доступ до консолі Pi без відкритого порту 22
    accept_dns: bool = False  # не чіпати DNS на борту (стабільніше на LTE)


class TailscaleLogin(BaseModel):
    auth_key: str = Field("", pattern=r"^(tskey-[A-Za-z0-9-]{10,200})?$")


IFACE = r"^[a-zA-Z0-9_.\-]{1,15}$"


class LanAlias(BaseModel):
    """Додаткова IP-адреса на порту (LAN alias): Pi бачить камери з іншої підмережі."""
    interface: str = Field("eth0", pattern=IFACE)
    address: str                                   # напр. 192.168.144.200/24
    label: str = Field("", max_length=60)
    advertise: bool = True                         # доступ до підмережі з НС через Tailscale

    @field_validator("address")
    @classmethod
    def _addr(cls, v: str) -> str:
        import ipaddress as ia
        v = v.strip()
        try:
            itf = ia.ip_interface(v)
        except ValueError:
            raise ValueError(f"{v}: потрібен формат 192.168.144.200/24")
        net = itf.network
        if itf.version != 4 or "/" not in v:
            raise ValueError(f"{v}: потрібна IPv4-адреса з маскою, напр. 192.168.144.200/24")
        if not 8 <= net.prefixlen <= 30:
            raise ValueError(f"{v}: маска має бути від /8 до /30")
        if not net.is_private or net.overlaps(ia.ip_network("100.64.0.0/10")):
            raise ValueError(f"{v}: дозволено лише приватні мережі (10.x, 172.16–31.x, 192.168.x, 192.0.0.x)")
        if itf.ip in (net.network_address, net.broadcast_address):
            raise ValueError(f"{v}: це адреса мережі або broadcast, оберіть іншу (напр. .200)")
        return f"{itf.ip}/{net.prefixlen}"

    @property
    def network(self) -> str:
        import ipaddress as ia
        return str(ia.ip_interface(self.address).network)

    @property
    def ip(self) -> str:
        return self.address.split("/")[0]


class NetworkSettings(BaseModel):
    aliases: list[LanAlias] = Field(default_factory=list, max_length=16)

    @model_validator(mode="after")
    def _unique(self):
        import ipaddress as ia
        seen: list[tuple[str, object]] = []
        for a in self.aliases:
            net = ia.ip_network(a.network)
            for iface, other in seen:
                if net.overlaps(other):
                    raise ValueError(f"Підмережа {net} вказана двічі" + ("" if iface == a.interface else f" (на {iface} і {a.interface})"))
            seen.append((a.interface, net))
        return self


class AudioSettings(BaseModel):
    """USB-звукова карта на Pi: динаміки для голосу з НС."""
    enabled: bool = False
    card: str = Field("", pattern=r"^[A-Za-z0-9_]{0,32}$")   # ALSA id карти, напр. "Device"
    mic_card: str = Field("", pattern=r"^[A-Za-z0-9_]{0,32}$")  # карта з мікрофоном (потік mic); порожньо — немає
    mic_gain: int = Field(100, ge=0, le=100)
    volume: int = Field(80, ge=0, le=100)
    talk_from_tailnet: bool = True   # дозволити надсилати звук у динаміки з пристроїв Tailscale (QGC, ffmpeg, OBS)
    talk_from_lan: bool = False      # те саме з локальних мереж (10/8, 172.16/12, 192.168/16)


class DriveSettings(BaseModel):
    """Керування НРК з браузера (геймпад → MANUAL_CONTROL) і сторож зв'язку з оператором."""
    enabled: bool = False                            # приймати керування з вкладки «Керування»
    gcs_sysid: int = Field(255, ge=1, le=255)        # = SYSID_MYGCS / MAV_GCS_SYSID політника, інакше він ігнорує керування
    target_sysid: int = Field(0, ge=0, le=255)       # 0 — політник, що на зв'язку
    max_throttle_pct: int = Field(100, ge=5, le=100)
    max_steer_pct: int = Field(100, ge=5, le=100)
    guard_enabled: bool = False                      # HOLD, якщо оператор пропав
    guard_timeout_s: float = Field(1.5, ge=0.5, le=30)       # без команд з вкладки «Керування»
    guard_qgc_timeout_s: float = Field(2.5, ge=1.5, le=30)   # лише QGC: heartbeat 1 раз на секунду


class VideoAdaptSettings(BaseModel):
    """Адаптивна якість відео за станом Starlink (затримка, втрати, перешкоди)."""
    enabled: bool = False
    mode: Literal["auto", "high", "medium", "low"] = "auto"   # auto або вибір оператора
    medium_pct: int = Field(50, ge=10, le=90)     # % від бітрейту камери (CSI/USB)
    low_pct: int = Field(25, ge=5, le=90)
    min_kbps: int = Field(300, ge=100, le=5000)
    poor_drop_pct: float = Field(1.0, ge=0.1, le=50)    # втрати за 10 с → середня якість
    bad_drop_pct: float = Field(3.0, ge=0.1, le=80)     # → низька
    poor_latency_ms: int = Field(120, ge=30, le=2000)
    bad_latency_ms: int = Field(200, ge=30, le=5000)
    upgrade_after_s: int = Field(20, ge=5, le=300)      # стільки секунд добре — і на рівень вище


class StarlinkSettings(BaseModel):
    """Стан тарілки Starlink через її локальний gRPC API."""
    enabled: bool = True
    address: str = Field("192.168.100.1:9200", pattern=r"^[a-zA-Z0-9.\-]{1,253}:[0-9]{1,5}$")
    poll_s: float = Field(1.0, ge=0.5, le=10)
    mav_statustext: bool = True      # зміни стану і попередження тарілки → STATUSTEXT у QGC


class BmsSettings(BaseModel):
    """BMS по Bluetooth → BATTERY_STATUS у MAVLink (видно в QGC)."""
    enabled: bool = False
    mac: str = Field("", pattern=r"^([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$|^$")
    proto: Literal["auto", "jk", "jbd"] = "auto"
    invert_current: bool = False
    stale_s: int = Field(10, ge=2, le=120)          # скільки секунд без даних вважати їх свіжими
    mav_enabled: bool = True
    sysid: int = Field(0, ge=0, le=255)             # 0 — SYSID політника, що на зв'язку
    compid: int = Field(180, ge=1, le=255)          # MAV_COMP_ID_BATTERY
    battery_id: int = Field(1, ge=0, le=255)        # 0 зайнятий батареєю самого політника
    rate_hz: float = Field(1.0, ge=0.2, le=10.0)
    send_cells: bool = False                        # напруги банок (до 14) замість загальної напруги


class CameraControl(BaseModel):
    daynight: Optional[Literal["day", "night", "auto"]] = None
    ir: Optional[Literal["On", "Off", "Auto"]] = None


class WifiAdd(BaseModel):
    ssid: str = Field(min_length=1, max_length=32)
    password: str = Field("", max_length=63)
    priority: int = Field(0, ge=-999, le=999)
    hidden: bool = False
    connect: bool = False

    @field_validator("password")
    @classmethod
    def _psk(cls, v: str) -> str:
        if v and len(v) < 8:
            raise ValueError("пароль Wi-Fi (WPA) — щонайменше 8 символів")
        return v


class WifiPriority(BaseModel):
    priority: int = Field(ge=-999, le=999)


class WifiRadio(BaseModel):
    on: bool


class PasswordChange(BaseModel):
    old_password: str
    new_password: str = Field(min_length=8, max_length=128)


class Login(BaseModel):
    password: str = Field(max_length=128)


class Settings(BaseModel):
    mavlink: MavlinkSettings = Field(default_factory=lambda: MavlinkSettings(
        gcs_endpoints=[GcsEndpoint(name="gcs", address="0.0.0.0", port=14550, mode="server")]))
    cameras: CameraSettings = Field(default_factory=lambda: CameraSettings(
        cameras=[Camera(name="cam1", type="csi")]))
    tailscale: TailscaleSettings = Field(default_factory=TailscaleSettings)
    network: NetworkSettings = Field(default_factory=NetworkSettings)
    audio: AudioSettings = Field(default_factory=AudioSettings)
    bms: BmsSettings = Field(default_factory=BmsSettings)
    drive: DriveSettings = Field(default_factory=DriveSettings)
    starlink: StarlinkSettings = Field(default_factory=StarlinkSettings)
    video_adapt: VideoAdaptSettings = Field(default_factory=VideoAdaptSettings)
    password_hash: str = ""
    control_key: str = ""   # ключ для QGC: керування камерами без входу у веб-інтерфейс
    telemetry_port: Optional[int] = 14555
