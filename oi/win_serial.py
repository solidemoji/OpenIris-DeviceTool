"""Windows 下不触发 ESP32-S3 自动复位电路的串口打开方式。

问题（实测）：pyserial 打开串口时按 DCB 默认值把 DTR/RTS 置位，而 ESP32-S3 的
USB-Serial-JTAG 自动复位电路里 `RTS=1 → EN=LOW → 芯片复位`。结果：每次用
pyserial 打开 303A:1001 端口，设备都会重启（实测收到 22KB 完整启动日志，3/3 复现）。

绕过办法：
  CreateFileW 打开 → GetCommState/SetCommState 把 fDtrControl、fRtsControl
  一次性设为 DISABLE → SetCommTimeouts 设成立即返回 → msvcrt.open_osfhandle
  转成 fd，用 os.read/os.write 收发。
全程不置位 DTR/RTS，芯片不被复位。

仅 Windows 可用；其他平台回落到 pyserial。
"""
from __future__ import annotations

import ctypes
import os
import struct
import sys
import time
from ctypes import wintypes as wt

IS_WINDOWS = sys.platform == "win32"

if IS_WINDOWS:
    import msvcrt

GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
OPEN_EXISTING = 3
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

PURGE_TXCLEAR = 0x0004
PURGE_RXCLEAR = 0x0008

# DCB 位域偏移（Win32 dcb.h）
DCB_SIZE = 28
OFF_FLAGS = 8            # DWORD 位域组
BIT_DTR_CONTROL = 4      # bits 4-5
BIT_RTS_CONTROL = 12     # bits 12-13

_k32 = ctypes.WinDLL("kernel32", use_last_error=True) if IS_WINDOWS else None

if IS_WINDOWS:
    _k32.CreateFileW.restype = wt.HANDLE
    _k32.CreateFileW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.c_void_p,
                                 wt.DWORD, wt.DWORD, wt.HANDLE]
    _k32.GetCommState.argtypes = [wt.HANDLE, ctypes.c_void_p]
    _k32.SetCommState.argtypes = [wt.HANDLE, ctypes.c_void_p]
    _k32.SetCommTimeouts.argtypes = [wt.HANDLE, ctypes.c_void_p]
    _k32.PurgeComm.argtypes = [wt.HANDLE, wt.DWORD]
    _k32.CloseHandle.argtypes = [wt.HANDLE]


class NoPulseSerial:
    """不产生复位脉冲的串口（Windows）。"""

    def __init__(self, port: str):
        self.port = port if port.startswith("\\\\.\\") else "\\\\.\\" + port
        self._handle = None
        self._fd: int | None = None

    # ------------------------------------------------------------------
    def open(self) -> "NoPulseSerial":
        if not IS_WINDOWS:
            raise OSError("NoPulseSerial 仅支持 Windows")
        h = _k32.CreateFileW(self.port, GENERIC_READ | GENERIC_WRITE, 0, None,
                             OPEN_EXISTING, 0, None)
        if not h or h == INVALID_HANDLE_VALUE:
            err = ctypes.get_last_error()
            raise OSError(err, f"CreateFileW({self.port}) 失败", self.port)
        self._handle = h

        try:
            # 立刻把 DTR/RTS 设为 DISABLE —— 不产生复位脉冲
            dcb = bytearray(DCB_SIZE)
            struct.pack_into("<I", dcb, 0, DCB_SIZE)
            if not _k32.GetCommState(h, (ctypes.c_char * DCB_SIZE).from_buffer(dcb)):
                raise OSError(ctypes.get_last_error(), "GetCommState 失败")
            flags = struct.unpack_from("<I", dcb, OFF_FLAGS)[0]
            flags &= ~(0b11 << BIT_DTR_CONTROL)
            flags &= ~(0b11 << BIT_RTS_CONTROL)
            struct.pack_into("<I", dcb, OFF_FLAGS, flags)
            if not _k32.SetCommState(h, (ctypes.c_char * DCB_SIZE).from_buffer_copy(dcb)):
                raise OSError(ctypes.get_last_error(), "SetCommState 失败")

            # 读：立即返回（无数据时返回 0 字节）
            to = struct.pack("<5I", 0xFFFFFFFF, 0, 0, 0, 0)
            if not _k32.SetCommTimeouts(h, ctypes.c_char_p(to)):
                raise OSError(ctypes.get_last_error(), "SetCommTimeouts 失败")

            self._fd = msvcrt.open_osfhandle(h, os.O_RDWR | os.O_BINARY)  # noqa: F821
            self.purge()
        except Exception:
            self.close()
            raise
        return self

    def close(self) -> None:
        if self._fd is not None:
            try:
                os.close(self._fd)      # 同时关闭底层 handle
            except Exception:
                pass
            self._fd = None
            self._handle = None
        elif self._handle:
            try:
                _k32.CloseHandle(self._handle)
            except Exception:
                pass
            self._handle = None

    def __enter__(self) -> "NoPulseSerial":
        return self.open()

    def __exit__(self, *exc) -> None:
        self.close()

    # ------------------------------------------------------------------
    def purge(self, rx: bool = True, tx: bool = True) -> None:
        if self._handle:
            flags = (PURGE_RXCLEAR if rx else 0) | (PURGE_TXCLEAR if tx else 0)
            _k32.PurgeComm(self._handle, flags)

    def write(self, data: bytes) -> int:
        if self._fd is None:
            raise OSError("串口未打开")
        total = 0
        while total < len(data):
            n = os.write(self._fd, data[total:])
            if n <= 0:
                break
            total += n
        return total

    def read(self, n: int = 8192, timeout: float = 0.5) -> bytes:
        """读 n 字节；立即返回模式下无数据时返回 b''（配合 timeout 轮询）。"""
        if self._fd is None:
            raise OSError("串口未打开")
        return os.read(self._fd, n)

    def read_until_idle(self, timeout: float = 3.0, idle: float = 0.15, chunk: int = 65536) -> bytes:
        """读到连续 idle 秒无新数据，或总超时。"""
        buf = b""
        t0 = time.time()
        last_data = t0
        while time.time() - t0 < timeout:
            try:
                c = os.read(self._fd, chunk)
            except OSError:
                break
            if c:
                buf += c
                last_data = time.time()
            else:
                if time.time() - last_data > idle:
                    break
                time.sleep(0.01)
            if len(buf) >= 262144:
                break
        return buf
