"""设备层：把命令封装成语义化 API（配网 / 模式切换 / 状态 / 寻址）。"""
from __future__ import annotations

import json
import re
import socket
import time
from dataclasses import dataclass, field


from .constants import (
    LARGE_RESPONSE,
    MODE_LABELS,
    MODE_SETUP,
    MODE_UVC,
    MODE_WIFI,
    PID_SERIAL_JTAG,
    PID_UVC_CDC,
)
from .transport import (
    PortCandidate,
    Response,
    SerialTransport,
    TransportError,
    TruncatedResponse,
    list_candidates,
)

list_devices = list_candidates

# mDNS 名（RFC 1035 label：字母数字开头结尾，中间可含连字符）
_MDNS_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")


def valid_mdns_name(name: str) -> bool:
    return bool(_MDNS_RE.match(name or ""))


def mdns_url(name: str) -> str:
    """设备在局域网里的 mDNS 地址。"""
    return f"{name}.local"


def resolve_mdns(name: str, timeout: float = 30.0, interval: float = 1.0) -> str | None:
    """轮询解析 <name>.local，成功返回 IP。"""
    host = mdns_url(name)
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            return socket.gethostbyname(host)
        except OSError:
            time.sleep(interval)
    return None


@dataclass
class DeviceSnapshot:
    port: str
    pid: int
    reachable: bool = False
    board: str = ""
    firmware: str = ""
    mode: int = -1
    serial_no: str = ""
    mac: str = ""
    mdns_name: str = ""
    wifi: dict = field(default_factory=dict)
    camera: dict = field(default_factory=dict)   # get_config 的 camera_config（含 vflip / href）
    errors: list[str] = field(default_factory=list)

    @property
    def mode_name(self) -> str:
        return MODE_LABELS.get(self.mode, "未知")

    @property
    def flashable(self) -> bool:
        return self.pid == PID_SERIAL_JTAG

    @property
    def ip(self) -> str:
        return self.wifi.get("ip_address", "") if isinstance(self.wifi, dict) else ""

    @property
    def addresses(self) -> list[str]:
        """可用于访问设备的地址：IP 与 <mDNS 名>.local。

        ⚠ 没有 IP 就**不给** .local —— mDNS 服务只在 SETUP/WIFI 模式启动，
        UVC 模式下 WiFi 子系统压根没跑，`.local` 必然解析不了；报出去只会误导用户。
        """
        out = []
        if self.ip:
            out.append(self.ip)
            if self.mdns_name:
                out.append(mdns_url(self.mdns_name))
        return out


class OpenIrisDevice:
    """一台 OpenIris 设备（一个串口）。"""

    def __init__(self, port: str, pid: int | None = None, timeout: float = 3.0):
        self.timeout = timeout
        if pid is None:
            for c in list_candidates():
                if c.port.upper() == port.upper():
                    pid = c.pid
                    break
        self.port = port
        self.pid = pid if pid is not None else PID_UVC_CDC
        self._t = SerialTransport(port, self.pid)
        # save_config 会关闭设备端 NVS 会话（见 save_config 注释），此后写入静默失败
        self.nvs_closed = False

    def _check_nvs(self) -> None:
        if self.nvs_closed:
            raise TransportError(
                "设备 NVS 会话已被 save_config 关闭，继续写入会静默失败 —— "
                "请先重启设备（restart）恢复会话"
            )

    # -- 上下文 -----------------------------------------------------------
    def __enter__(self) -> "OpenIrisDevice":
        self._t.open()
        return self

    def __exit__(self, *exc) -> None:
        self._t.close()

    @property
    def is_uvc_usb(self) -> bool:
        return self.pid == PID_UVC_CDC

    @property
    def flashable(self) -> bool:
        return self.pid == PID_SERIAL_JTAG

    def _cmd(self, name: str, data: dict | None = None, timeout: float | None = None) -> Response:
        try:
            return self._t.command(name, data, timeout or self.timeout)
        except TruncatedResponse as e:
            hint = ""
            if name in LARGE_RESPONSE:
                hint = "（该命令响应较大；请先切到 WiFi/SETUP 模式再执行）"
            raise TransportError(f"{name} 失败：{e}{hint}") from e

    # -- 只读 -------------------------------------------------------------
    def who_am_i(self) -> Response:
        return self._cmd("get_who_am_i")

    def device_mode(self) -> Response:
        return self._cmd("get_device_mode")

    def serial_number(self) -> Response:
        return self._cmd("get_serial")

    def wifi_status(self) -> Response:
        return self._cmd("get_wifi_status")

    def scan(self, timeout_ms: int = 12000) -> list[dict]:
        """扫描附近 WiFi。响应较大 —— 需要通道支持（1001 模式）。"""
        r = self._cmd("scan_networks", {"timeout_ms": timeout_ms}, timeout=timeout_ms / 1000 + 5)
        if not r.ok:
            raise TransportError(f"扫描失败：{r.data}")
        data = r.data or {}
        nets = data.get("networks", []) if isinstance(data, dict) else data
        return sorted(nets, key=lambda n: n.get("rssi", -999), reverse=True)

    def snapshot(self) -> DeviceSnapshot:
        s = DeviceSnapshot(port=self.port, pid=self.pid)
        opened_here = False
        if not self._t.is_open:
            try:
                self._t.open()
                opened_here = True
            except TransportError as e:
                s.errors.append(str(e))
                return s
        s.reachable = True
        try:
            r = self.who_am_i()
            if r.ok and isinstance(r.data, dict):
                s.board = r.data.get("who_am_i", "")
                s.firmware = r.data.get("version", "")
            r = self.device_mode()
            if r.ok and isinstance(r.data, dict):
                s.mode = int(r.data.get("value", -1))
            r = self.serial_number()
            if r.ok and isinstance(r.data, dict):
                s.serial_no = r.data.get("serial", "")
                s.mac = r.data.get("mac", "")
            r = self.wifi_status()
            if r.ok and isinstance(r.data, dict):
                s.wifi = r.data
            elif not r.ok:
                s.errors.append(f"wifi_status: {r.data}")
            r = self.get_mdns_name()
            if r.ok and isinstance(r.data, dict):
                s.mdns_name = str(r.data.get("hostname", ""))
            # camera_config（vflip/href/fll）：get_config 响应较大，仅 1001 通道能完整读；
            # UVC(8000) 下会被 256B 上限截断 → 退回到短命令 get_camera_config（固件新增）。
            try:
                r = self._cmd("get_config")
                if r.ok:
                    d = r.data
                    if isinstance(d, str):
                        try:
                            d = json.loads(d)
                        except Exception:
                            d = {}
                    if isinstance(d, dict):
                        s.camera = d.get("camera_config", {}) or {}
            except TransportError:
                try:
                    r = self._cmd("get_camera_config")
                    if r.ok:
                        d = r.data
                        if isinstance(d, str):
                            try:
                                d = json.loads(d)
                            except Exception:
                                # 固件返回的是片段 `"camera_config": {...}`（无外层花括号）
                                try:
                                    d = json.loads("{" + d + "}")
                                except Exception:
                                    d = {}
                        if isinstance(d, dict):
                            s.camera = d.get("camera_config", {}) or {}
                except TransportError:
                    pass
        except TransportError as e:
            s.errors.append(str(e))
        finally:
            if opened_here:
                self._t.close()
        return s

    # -- 配网 -------------------------------------------------------------
    def set_wifi(
        self,
        ssid: str,
        password: str,
        name: str = "main",
        bssid: str | None = None,
        channel: int = 0,
        power: int = 0,
    ) -> Response:
        self._check_nvs()
        data = {"name": name, "ssid": ssid, "password": password, "channel": channel, "power": power}
        if bssid:
            data["bssid"] = bssid
        return self._cmd("set_wifi", data)

    def connect_wifi(self) -> Response:
        # 注意：设备端是**同步阻塞**地做连接尝试（每个已存网络最多等 10s），
        # 所以响应会晚很久才回来，超时必须给足，否则命令其实成功了却报失败。
        return self._cmd("connect_wifi", timeout=45.0)

    def save_config(self) -> Response:
        """⚠ 危险命令，正常流程不要用。

        固件 `ProjectConfig::save()` 末尾会执行 `pref->end()`（ProjectConfig.cpp:42），
        也就是**关闭 NVS 会话**；而 `Preferences::putString()` 开头是
        `if (!_started) return 0;` —— 静默失败、连日志都没有。
        结果：调过 save_config 之后，所有 set_* 写入都无效，但命令仍返回 success
        （实测：配网时调了它，随后的 set_mdns 白写，重启后名字还是旧的）。

        各项配置在对应 set_* 命令里已经各自保存（如 setWifiConfig 内部就是
        `network.save()`），所以**不需要**这个命令。真要用，之后必须重启设备。
        """
        r = self._cmd("save_config")
        if r.ok:
            self.nvs_closed = True
        return r

    def wait_for_ip(self, timeout: float = 30.0, interval: float = 2.0) -> dict | None:
        """轮询 get_wifi_status，直到拿到 IP。"""
        t0 = time.time()
        last: dict = {}
        while time.time() - t0 < timeout:
            r = self.wifi_status()
            last = r.data if isinstance(r.data, dict) else {}
            if last.get("ip_address"):
                return last
            time.sleep(interval)
        return last or None

    def provision(self, ssid: str, password: str, *, verbose=print) -> dict:
        """完整配网：写入 -> 连接 -> 等 IP。

        注意：**不要**再调 save_config —— 固件里每个 set_* 命令内部已经 save 了，
        而 save_config 会顺手关闭 NVS 会话（ProjectConfig.cpp:42 的 pref->end()），
        导致之后所有配置写入静默失败。实测踩过这个坑。
        """
        r = self.set_wifi(ssid, password)
        verbose(f"set_wifi  -> {r.status} {r.data}")
        if not r.ok:
            raise TransportError(f"写入 WiFi 失败：{r.data}")
        r = self.connect_wifi()
        verbose(f"connect_wifi -> {r.status} {r.data}")
        st = self.wait_for_ip()
        verbose(f"wifi_status -> {st}")
        return st or {}

    # -- 设备名 / 寻址 -----------------------------------------------------
    def get_mdns_name(self) -> Response:
        return self._cmd("get_mdns_name")

    def set_mdns(self, hostname: str) -> Response:
        self._check_nvs()
        if not valid_mdns_name(hostname):
            raise TransportError(
                f"不合法的设备名 {hostname!r}：只允许字母/数字/连字符，1-63 位，首尾不能是连字符"
            )
        return self._cmd("set_mdns", {"hostname": hostname})

    def apply_mdns(self, hostname: str, *, restart: bool = True, wait: float = 40.0, verbose=print):
        """改设备 mDNS 名（固件只写 NVS，重启后生效）；默认重启并验证 <name>.local。"""
        mac = device_mac(self)
        r = self.set_mdns(hostname)
        verbose(f"set_mdns({hostname}) -> {r.status} {r.data}")
        if not r.ok:
            raise TransportError(f"改名失败：{r.data}")
        if not restart:
            verbose("已写入，重启设备后生效")
            return None
        self.restart()
        verbose("已重启，等待设备回来…")
        self._t.close()
        cand = wait_for_device(timeout=wait, verbose=verbose, expect_mac=mac or None)
        verbose(f"设备回到 {cand.port}" if cand else "等待超时（检查 USB 连接）")
        ip = resolve_mdns(hostname, timeout=30.0)
        verbose(f"{mdns_url(hostname)} -> {ip}" if ip else f"{mdns_url(hostname)} 暂时解析不到")
        return ip

    # -- 模式 -------------------------------------------------------------
    def switch_mode(self, mode: str) -> Response:
        """mode: setup / uvc / wifi。需重启生效。"""
        self._check_nvs()
        return self._cmd("switch_mode", {"mode": mode})

    def restart(self) -> Response:
        try:
            return self._cmd("restart_device", timeout=2.0)
        except TransportError as e:
            # 设备可能已经开始重启、串口断开
            return Response(command="restart_device", status="success", data=str(e))

    def make_flashable(self, target: str = "wifi", *, wait: float = 30.0, verbose=print):
        """把设备切到可刷写状态（USB 从 303A:8000 回到 303A:1001）。

        返回 (candidate, 说明)；切完会等设备重新枚举。
        """
        if self.flashable:
            verbose(f"{self.port} 已是可刷写形态（PID 0x{self.pid:04X}）")
            return None, "已是可刷写形态"

        mac = device_mac(self)
        r = self.switch_mode(target)
        verbose(f"switch_mode({target}) -> {r.status} {r.data}")
        if not r.ok:
            raise TransportError(f"切换模式失败：{r.data}")
        self.restart()
        verbose("已请求重启，等待 USB 重新枚举…")
        self._t.close()
        cand = wait_for_device(pid=PID_SERIAL_JTAG, timeout=wait, verbose=verbose, expect_mac=mac or None)

        if cand:
            verbose(f"设备回来了：{cand.port} (PID 0x{cand.pid:04X})，现在可以刷写")
        else:
            verbose("等待超时：请手动确认设备是否已回到 1001 形态")
        return cand, "已切换并重启"


def _probe_is_openiris(port: str, pid: int, timeout: float = 2.0, expect_mac: str | None = None):
    """真正打开并问一次 who_am_i —— 避免把别的 303A 设备当成 OpenIris。

    给了 expect_mac 时进一步用 get_serial 比对，确认是同一台设备。
    """
    try:
        with SerialTransport(port, pid) as t:
            r = t.command("get_who_am_i", timeout=timeout)
            if not (r.ok and isinstance(r.data, dict) and "who_am_i" in r.data):
                return None
            if expect_mac:
                r2 = t.command("get_serial", timeout=timeout)
                if not (r2.ok and isinstance(r2.data, dict)):
                    return None
                mac = str(r2.data.get("mac", "")).upper()
                if mac != expect_mac.upper():
                    return None
            return r.data
    except Exception:
        return None


def device_mac(dev: "OpenIrisDevice") -> str:
    """读设备 MAC（用于重启前后识别同一台设备）。"""
    try:
        r = dev.serial_number()
        if r.ok and isinstance(r.data, dict):
            return str(r.data.get("mac", ""))
    except Exception:
        pass
    return ""


def wait_for_device(
    pid: int = PID_SERIAL_JTAG,
    timeout: float = 30.0,
    interval: float = 0.8,
    verbose=None,
    expect_mac: str | None = None,
) -> PortCandidate | None:
    """等待某个 USB 形态的 OpenIris 设备出现（会探测确认，跳过被占用的口）。"""
    t0 = time.time()
    seen: set[str] = set()
    while time.time() - t0 < timeout:
        for c in list_candidates():
            if c.pid != pid:
                continue
            info = _probe_is_openiris(c.port, c.pid, expect_mac=expect_mac)
            if info is not None:
                return c
            if c.port not in seen:
                seen.add(c.port)
                if verbose:
                    why = "MAC 不匹配" if expect_mac else "无法确认是 OpenIris"
                    verbose(f"  跳过 {c.port}（{why}）")
        time.sleep(interval)
    return None


def blind_switch(
    port: str,
    mode: str = "wifi",
    pid: int = PID_UVC_CDC,
    poll_seconds: float = 80.0,
    interval: float = 1.0,
    verbose=None,
) -> tuple[bool, str]:
    """盲发 switch_mode：写命令**不等响应**，靠 USB 端口集合变化判定是否生效。

    为什么需要（实测场景）：UVC 模式下设备可能「只收不发」—— 命令其实被执行了，
    但响应回不来。此时常规 command() 只能超时报错，判不出任何东西。
    实测：对无响应的 UVC 端口盲发 switch_mode(wifi) 后，8000 端口消失、2 秒后出现 1001，
    设备正常切到 WiFi 模式（详见技能 openiris-firmware-device.md §4.13）。

    返回 (是否生效, 说明)。生效判据 = 轮询期间出现目标形态的新端口
    （wifi/setup → 303A:1001，uvc → 303A:8000）。
    """
    def say(msg: str):
        if verbose:
            verbose(msg)

    def snap() -> set[tuple[str, int]]:
        return {(c.port.upper(), c.pid) for c in list_candidates()}

    before = snap()
    target_pid = PID_SERIAL_JTAG if mode in ("wifi", "setup") else PID_UVC_CDC
    try:
        with SerialTransport(port, pid) as t:
            n = t.write_only([{"command": "switch_mode", "data": {"mode": mode}}])
            # ⚠ switch_mode 只写 NVS，固件回的是 "restart to apply" —— 必须再补一条重启，
            #   否则端口永远不变（这个坑本会话踩过：只发 switch_mode 判成"没生效"）。
            time.sleep(0.6)
            n += t.write_only([{"command": "restart_device"}])
            # 别写完立刻关串口，给固件收完命令的时间
            time.sleep(1.0)
            try:
                echo = t._ser.read(4096)
                if echo:
                    say(f"（顺带收到 {len(echo)} 字节回包：设备在回话）")
            except Exception:
                pass
        say(f"已盲发 switch_mode({mode}) + restart_device → 共写入 {n} 字节（不等响应，改看端口变化）")
    except TransportError as e:
        return False, f"盲发写入失败：{e}"

    t0 = time.time()
    reported = False
    while time.time() - t0 < poll_seconds:
        time.sleep(interval)
        now = snap()
        # 只有「出现了目标形态的新端口」才算成功 —— 设备重启期间会先消失、几十秒后才枚举回来
        hit = [p for p, q in sorted(now) if q == target_pid and (p, q) not in before]
        if hit:
            say(f"端口变化：新增 {sorted(p for p, _ in (now - before))}，"
                f"消失 {sorted(p for p, _ in (before - now))}")
            return True, f"切换生效：新端口 {hit[0]}（0x{target_pid:04X}）"
        if now != before and not reported:
            reported = True
            say(f"设备已重启（消失 {sorted(p for p, _ in (before - now))}），"
                f"继续等 0x{target_pid:04X} 形态枚举出来…")
    return False, (f"{poll_seconds:.0f} 秒内没等到 0x{target_pid:04X} 形态的新端口 —— "
                   f"命令可能没被执行（设备可能真卡死，可试按住 BOOT 键再插 USB 强制下载模式）")
