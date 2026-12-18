"""传输层：串口（Serial-JTAG / CDC）与 HTTP(:81)。

两种通道的报文格式不同（见 OpenIris-ESPIDF 源码），此处统一成
`Response(status, data, raw)`。

串口后端选择（重要）：
  - 303A:1001（Serial-JTAG）→ Windows 下用 NoPulseSerial（ctypes 禁用 DTR/RTS）
    否则 pyserial 打开端口会把 RTS 置位、触发 ESP32-S3 自动复位电路 → 设备重启。
    实测：pyserial 每次打开都收到 22KB 启动日志；NoPulse 则 0 字节。
  - 303A:8000（UVC/CDC）→ pyserial 即可（TinyUSB CDC 无此复位电路）。
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field

try:
    import serial
    from serial.tools import list_ports
except ImportError:  # pragma: no cover
    serial = None
    list_ports = None

from .constants import (
    CDC_TX_LIMIT,
    ESP_PIDS,
    ESP_VID,
    PID_SERIAL_JTAG,
    PID_UVC_CDC,
    REST_ROUTES,
    serial_limit,
)
from .win_serial import IS_WINDOWS, NoPulseSerial


class TransportError(RuntimeError):
    """打开失败 / 通信失败。"""


class TruncatedResponse(TransportError):
    """响应被截断（UVC 模式 CDC 通道 256B 上限，固件不重试写）。"""

    def __init__(self, partial: str, limit: int | None):
        self.partial = partial
        self.limit = limit
        super().__init__(f"响应被截断（通道上限 {limit} 字节，收到 {len(partial)} 字节）")


class ResponseParseError(TransportError):
    """通道里没找到命令响应 JSON（可能混了设备日志，或设备未应答）。"""

    def __init__(self, raw: str, hint: str = ""):
        self.raw = raw
        if not raw:
            why = "设备无响应（端口不对 / 设备忙 / 已被其他程序独占）"
        else:
            why = f"未在通道中解析到 JSON 响应（收到 {len(raw)} 字节，可能是设备日志）"
        super().__init__(why + (f"；{hint}" if hint else ""))


@dataclass
class Response:
    command: str
    status: str  # "success" | "error"
    data: object = None
    raw: str = ""

    @property
    def ok(self) -> bool:
        return self.status == "success"

    def __bool__(self) -> bool:
        return self.ok


@dataclass
class PortCandidate:
    port: str
    pid: int
    serial_number: str | None = None
    description: str = ""
    extra: dict = field(default_factory=dict)

    @property
    def usb_mode(self) -> str:
        return "UVC" if self.pid == PID_UVC_CDC else "SETUP/WIFI"

    @property
    def flashable(self) -> bool:
        """当前 USB 形态是否能被 esptool / webflasher 刷写。"""
        return self.pid == PID_SERIAL_JTAG


def list_candidates() -> list[PortCandidate]:
    """列出**在线**的 Espressif 串口（自动忽略历史幽灵端口）。"""
    if list_ports is None:
        return []
    out: list[PortCandidate] = []
    for p in list_ports.comports():
        if p.vid == ESP_VID and p.pid in ESP_PIDS:
            out.append(
                PortCandidate(
                    port=p.device,
                    pid=p.pid,
                    serial_number=p.serial_number,
                    description=p.description or "",
                    extra={"location": getattr(p, "location", None), "hwid": p.hwid},
                )
            )
    return out


def probe_port(port: str, pid: int, timeout: float = 2.0) -> tuple[bool, str]:
    """真正打开端口问一次 who_am_i，返回 (是否确认是 OpenIris, 说明)。

    注意返回值语义：第一项是「确认是 OpenIris 固件」。因为 303A:1001/8000 只是
    Espressif 的 USB 标识，别的板子/别的固件也会命中。

    ⚠ 但判定失败**不等于忽略这个设备** —— 实测有一块刷了别的固件的 XIAO ESP32-S3
    在 1001 上持续吐二进制流（3 秒 638KB、无 JSON、不响应命令），那正是「刷错固件」
    的样子，是**刷写救援的目标**。调用方（GUI）应把它标成「固件未知·可救援」并允许刷写。
    """
    try:
        with SerialTransport(port, pid) as t:
            r = t.command("get_who_am_i", timeout=timeout)
            if r.ok and isinstance(r.data, dict) and "who_am_i" in r.data:
                return True, f"OpenIris {r.data.get('who_am_i')} fw{r.data.get('version')}"
            return False, f"可打开但无 OpenIris 响应（响应：{str(r.data)[:40]}）"
    except TruncatedResponse:
        return True, "OpenIris（响应被 CDC 256B 上限截断）"
    except ResponseParseError as e:
        return False, f"可打开但无 OpenIris 响应（{e}）"
    except TransportError as e:
        return False, str(e)


def extract_json(text: str):
    """在混杂日志的流里定位命令响应 JSON。

    返回 (obj, start, end)；找不到返回 None。
    """
    decoder = json.JSONDecoder()
    idx = 0
    while True:
        i = text.find("{", idx)
        if i < 0:
            return None
        try:
            obj, end = decoder.raw_decode(text[i:])
        except ValueError:
            idx = i + 1
            continue
        if isinstance(obj, dict) and ("results" in obj or "result" in obj or "error" in obj):
            return obj, i, i + end
        idx = i + 1


# --------------------------------------------------------------------------- 串口
class SerialTransport:
    """串口通道。

    报文：发送 `{"commands":[{"command":X,"data":{...}}]}` + "\\n"
          接收 `{"results":[{"command":X,"result":{"status":..,"data":..}}]}`
    """

    def __init__(self, port: str, pid: int = PID_UVC_CDC, baud: int = 115200, backend: str = "auto"):
        self.port = port
        self.pid = pid
        self.baud = baud
        # 1001 形态必须避免 DTR/RTS 复位脉冲
        if backend == "nopulse":
            self._nopulse = True
        elif backend == "pyserial":
            self._nopulse = False
        else:
            self._nopulse = pid == PID_SERIAL_JTAG and IS_WINDOWS
        self._ser = None

    # -- 生命周期 ---------------------------------------------------------
    @property
    def is_open(self) -> bool:
        return self._ser is not None

    @property
    def backend(self) -> str:
        return "nopulse" if self._nopulse else "pyserial"

    def open(self) -> "SerialTransport":
        try:
            if self._nopulse:
                self._ser = NoPulseSerial(self.port).open()
            else:
                self._ser = serial.Serial(self.port, self.baud, timeout=0.1, write_timeout=2.0)
        except Exception as e:
            raise TransportError(f"无法打开 {self.port}：{e}") from e
        if not self._nopulse:
            time.sleep(0.05)
        return self

    def close(self) -> None:
        if self._ser is not None:
            try:
                self._ser.close()
            finally:
                self._ser = None

    def __enter__(self) -> "SerialTransport":
        return self.open()

    def __exit__(self, *exc) -> None:
        self.close()

    # -- 收发 -------------------------------------------------------------
    def send(self, commands: list[dict], timeout: float = 3.0) -> list[Response]:
        """发送一组命令，返回每条命令的 Response（顺序一致）。"""
        if self._ser is None:
            raise TransportError("串口未打开")
        payload = json.dumps({"commands": commands})
        try:
            self._purge()
            self._ser.write(payload.encode("utf-8") + b"\n")
        except Exception as e:
            raise TransportError(f"写入失败：{e}") from e

        obj, raw = self._read_response(timeout)
        if obj is None:
            limit = serial_limit(self.pid)
            if limit and len(raw) >= limit:
                raise TruncatedResponse(raw, limit)
            raise ResponseParseError(raw)

        by_cmd: dict[str, Response] = {}
        for item in obj.get("results", []):
            res = item.get("result", {}) or {}
            by_cmd.setdefault(
                item.get("command", ""),
                Response(
                    command=item.get("command", ""),
                    status=res.get("status", "error"),
                    data=res.get("data"),
                    raw=json.dumps(item, ensure_ascii=False),
                ),
            )
        return [
            by_cmd.get(c["command"], Response(command=c["command"], status="error", data="无响应"))
            for c in commands
        ]

    def command(self, name: str, data: dict | None = None, timeout: float = 3.0) -> Response:
        cmd = {"command": name}
        if data:
            cmd["data"] = data
        return self.send([cmd], timeout=timeout)[0]

    def write_only(self, commands: list[dict]) -> int:
        """只写、不等响应（「盲发」用）。

        场景：UVC 模式下设备可能「只收不发」—— 命令会被执行，但响应回不来。
        此时正常 send() 必然超时报错，判定不了任何东西；盲发 + 观察 USB 端口变化才是判据。
        返回写入的字节数。
        """
        if self._ser is None:
            raise TransportError("串口未打开")
        payload = json.dumps({"commands": commands}).encode("utf-8") + b"\n"
        try:
            self._purge()
            n = self._ser.write(payload)
            flush = getattr(self._ser, "flush", None)
            if callable(flush):
                flush()
            return n or len(payload)
        except Exception as e:
            raise TransportError(f"写入失败：{e}") from e

    # -- 内部 -------------------------------------------------------------
    def _purge(self) -> None:
        if self._nopulse:
            self._ser.purge()
        else:
            self._ser.reset_input_buffer()

    def _read_response(self, timeout: float):
        """读到能解析出命令响应 JSON 为止；返回 (obj|None, 原始文本)。"""
        buf = ""
        t0 = time.time()
        while time.time() - t0 < timeout:
            try:
                chunk = self._ser.read(8192) if not self._nopulse else self._ser.read(65536)
            except Exception:
                break
            if chunk:
                buf += chunk.decode("utf-8", "replace")
                found = extract_json(buf)
                if found is not None:
                    return found[0], buf
            else:
                time.sleep(0.01)
        return None, buf.strip()


# --------------------------------------------------------------------------- HTTP
class HttpTransport:
    """REST 通道（:81）。仅在固件处于 SETUP / WIFI 模式时可用。

    报文：body 为该命令的 data 部分，响应 `{"result":{"status":..,"data":..}}`
    """

    def __init__(self, host: str, port: int = 81, timeout: float = 4.0):
        self.host = host
        self.port = port
        self.timeout = timeout

    @property
    def base(self) -> str:
        return f"http://{self.host}:{self.port}"

    def command(self, name: str, data: dict | None = None) -> Response:
        if name not in REST_ROUTES:
            raise TransportError(f"REST 通道不支持命令 {name}（仅串口可用）")
        method, path = REST_ROUTES[name]
        body = json.dumps(data).encode("utf-8") if data is not None else None
        req = urllib.request.Request(self.base + path, data=body, method=method)
        req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", "replace") or str(e)
        except Exception as e:
            raise TransportError(f"HTTP 请求失败：{e}") from e

        try:
            obj = json.loads(raw)
        except ValueError as e:
            raise ResponseParseError(raw, "HTTP 响应不是 JSON") from e
        res = obj.get("result", obj)
        return Response(
            command=name,
            status=res.get("status", "error") if isinstance(res, dict) else "success",
            data=res.get("data") if isinstance(res, dict) else res,
            raw=raw,
        )

    def ping(self) -> bool:
        try:
            return self.command("ping").ok
        except TransportError:
            return False
