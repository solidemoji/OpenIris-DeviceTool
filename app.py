"""OpenIris 设备工具（GUI）

职责：固件模式切换（UVC / WiFi / SETUP）与 WiFi 配网。
刷写本身仍交给 webflasher —— 本工具负责把设备切到「可刷写」的 USB 形态。

python app.py            正常启动
python app.py --smoke     自检（1.5 秒后自动关闭，用于验证界面能构建）
"""
from __future__ import annotations

import json
import os
import queue
import re
import sys
import threading
import time

import tkinter as tk

import customtkinter as ctk
from tkinter import ttk

from oi import flasher
from oi.constants import MODE_SETUP, MODE_UVC, MODE_WIFI, PID_SERIAL_JTAG, PID_UVC_CDC
from oi.device import OpenIrisDevice, blind_switch, wait_for_device
from oi.transport import TransportError, list_candidates, probe_port

# ===== 主题令牌：与 PPFT-NEXT 同一套（Hermes 客户端风格）=====
TH_BG, TH_PANEL, TH_CARD, TH_CARD_HI = ("#ffffff", "#181818"), ("#ffffff", "#181818"), ("#f6f6f6", "#242424"), ("#ebebeb", "#2e2e2e")
TH_BORDER, TH_TEXT, TH_MUTED, TH_DIM = ("#d4d4d4", "#3a3a3a"), ("#111111", "#f2f2f2"), ("#5f5f5f", "#9a9a9a"), ("#8a8a8a", "#6e6e6e")
TH_ACCENT, TH_ACCENT_HI = ("#a86a12", "#b97818"), ("#c07f1c", "#d18f24")
TH_OK, TH_DANGER = ("#1f7a45", "#2f7d4f"), ("#a02f2f", "#a33a3a")
TH_HILITE = ("#e3e3e3", "#2e2e2e")
TH_PRIMARY_BG, TH_PRIMARY_FG, TH_PRIMARY_HI = ("#1b1b1b", "#f2f2f2"), ("#ffffff", "#101010"), ("#333333", "#ffffff")

BTN_GHOST = {"fg_color": "transparent", "hover_color": TH_HILITE, "text_color": TH_TEXT, "corner_radius": 0}
BTN_OK = {"fg_color": TH_PRIMARY_BG, "hover_color": TH_PRIMARY_HI, "text_color": TH_PRIMARY_FG, "corner_radius": 0}
CB_MENU = {"button_color": TH_BORDER, "button_hover_color": ("#c9c9c9", "#4a4a4a"), "fg_color": TH_CARD,
           "dropdown_fg_color": TH_CARD, "dropdown_hover_color": TH_HILITE, "dropdown_text_color": TH_TEXT,
           "corner_radius": 0}
ENTRY_STYLE = {"fg_color": TH_CARD, "border_color": TH_BORDER, "border_width": 1, "corner_radius": 0}
CHK_BLUE = {"fg_color": TH_PRIMARY_BG, "hover_color": TH_PRIMARY_HI, "checkmark_color": TH_PRIMARY_FG,
            "border_color": TH_BORDER, "border_width": 1, "text_color": TH_TEXT, "corner_radius": 0}
UI_FONT = ("Microsoft YaHei", 13)
UI_FONT_BOLD = ("Microsoft YaHei", 14, "bold")
UI_FONT_DESC = ("Microsoft YaHei", 12)
UI_FONT_MINI = ("Microsoft YaHei", 11)

# 全局直角（创建控件之前改主题；CTk 默认圆角 6~8）
for _wcls in ("CTkButton", "CTkCheckBox", "CTkRadioButton", "CTkSwitch", "CTkFrame", "CTkEntry",
              "CTkComboBox", "CTkOptionMenu", "CTkSegmentedButton", "CTkTextbox",
              "CTkProgressBar", "CTkScrollbar"):
    if _wcls in ctk.ThemeManager.theme and "corner_radius" in ctk.ThemeManager.theme[_wcls]:
        ctk.ThemeManager.theme[_wcls]["corner_radius"] = 0
try:
    ctk.ThemeManager.theme["CTkLabel"]["text_color"] = TH_TEXT
except Exception:
    pass

ctk.set_appearance_mode("dark")
ctk.set_default_color_theme("blue")

PAD = {"padx": 14, "pady": 0}


def _add_hline(parent, row, columnspan=1, padx=0, pady=0):
    """1px 细线（CTkFrame height=1 会被内部 canvas 吃掉 ⇒ 用原生 tk.Frame）。"""
    f = tk.Frame(parent, height=1, bd=0, highlightthickness=0, bg=TH_BORDER[1])
    f.grid(row=row, column=0, columnspan=columnspan, sticky="ew", padx=padx, pady=pady)
    return f


def _flip_on(cam: dict) -> bool:
    """camera_config 里「画面旋转 180°」是否已开（vflip 与 href 都要为 1）。"""
    def on(v) -> bool:
        return str(v).strip().lower() in ("1", "true", "yes")

    return on(cam.get("vflip", 0)) and on(cam.get("href", 0))


# 传感器帧率档位 → (OV2640 帧长 fll, UVC 描述符上报的 fps)（xclk=23MHz 固件实测）
# 50fps: fll=112 → 19.994ms/50.014fps；60fps: fll=38 → 16.688ms/59.92fps（均 0 掉帧）
FPS_PRESETS: list[tuple[str, int, int]] = [("60 fps", 38, 60), ("50 fps", 112, 50)]


def _fll_label(fll) -> str:
    """camera_config.fll → 菜单标签；非预设值显示 fll 原值（只读展示）。"""
    try:
        v = int(str(fll).strip())
    except (TypeError, ValueError):
        return ""
    for label, val, *_ in FPS_PRESETS:
        if val == v:
            return label
    return f"fll={v}"


def _ver_tuple(v: str) -> tuple[int, ...]:
    """'1.1.0' -> (1, 1, 0)；'0.1.16-alpha' -> (0, 1, 16)。"""
    parts: list[int] = []
    for p in str(v or "").strip().lstrip("vV").split("."):
        num = ""
        for ch in p:
            if ch.isdigit():
                num += ch
            else:
                break
        parts.append(int(num) if num else 0)
    return tuple(parts)


def has_update(current: str, available: str) -> bool:
    """web 上的固件版本是否高于设备当前固件版本。"""
    if not current or not available:
        return False
    return _ver_tuple(available) > _ver_tuple(current)


# ---- 界面语言（中文 / English）：选择存盘在 %LOCALAPPDATA%\OpenIrisDeviceTool\ui.json
UI_CFG = os.path.join(
    os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"),
    "OpenIrisDeviceTool",
    "ui.json",
)


def load_lang() -> str:
    """上次选的语言（'zh' / 'en'）；默认中文。"""
    try:
        with open(UI_CFG, encoding="utf-8") as f:
            return "en" if json.load(f).get("lang") == "en" else "zh"
    except Exception:
        return "zh"


def save_lang(lang: str) -> None:
    try:
        os.makedirs(os.path.dirname(UI_CFG), exist_ok=True)
        tmp = UI_CFG + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"lang": lang}, f)
        os.replace(tmp, UI_CFG)
    except Exception:
        pass


def _res_path(*parts: str) -> str:
    """随包资源路径：冻结版在 _MEIPASS（onedir = _internal），源码态在项目根。"""
    base = getattr(sys, "_MEIPASS", None) or os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, *parts)


# ---- 日志翻译：底层 oi/ 模块给的是中文诊断串 ⇒ 按模式译成英文（切语言时历史行一起重渲染）
_LOG_EN_RULES: list[tuple[str, str]] = [
    # oi/transport.py
    (r"无法打开 (.+?)：(.+)", r"Cannot open \1: \2"),
    (r"^串口未打开$", "Serial port is not open"),
    (r"写入失败：(.+)", r"Write failed: \1"),
    (r"REST 通道不支持命令 (.+?)（仅串口可用）", r"REST channel does not support command \1 (serial only)"),
    (r"HTTP 请求失败：(.+)", r"HTTP request failed: \1"),
    (r"HTTP 响应不是 JSON", "HTTP response is not JSON"),
    (r"响应被截断（通道上限 (\d+) 字节，收到 (\d+) 字节）", r"Response truncated (channel limit \1 bytes, got \2 bytes)"),
    (r"设备无响应（端口不对 / 设备忙 / 已被其他程序独占）",
     "No response from device (wrong port / busy / held by another program)"),
    (r"未在通道中解析到 JSON 响应（收到 (\d+) 字节，可能是设备日志）",
     r"No JSON response on the channel (got \1 bytes, maybe device logs)"),
    (r"OpenIris（响应被 CDC 256B 上限截断）", "OpenIris (response truncated at the 256 B CDC limit)"),
    (r"可打开但无 OpenIris 响应（响应：(.*)）", r"Port opens but no OpenIris response (reply: \1)"),
    (r"可打开但无 OpenIris 响应（(.*)）", r"Port opens but no OpenIris response (\1)"),
    # oi/device.py
    (r"扫描失败：(.+)", r"Scan failed: \1"),
    (r"已写入，重启设备后生效", "Written; takes effect after reboot"),
    (r"已重启，等待设备回来…", "Rebooted; waiting for device…"),
    (r"设备回到 (.+)", r"Device back on \1"),
    (r"等待超时（检查 USB 连接）", "Timed out (check USB connection)"),
    (r"(.+?) 暂时解析不到", r"\1 not resolvable yet"),
    (r"(.+?) 已是可刷写形态（PID (0x[0-9A-Fa-f]+)）", r"\1 already in flashable form (PID \2)"),
    (r"已请求重启，等待 USB 重新枚举…", "Reboot requested; waiting for USB re-enumeration…"),
    (r"设备回来了：(.+?) \(PID (0x[0-9A-Fa-f]+)\)，现在可以刷写", r"Device is back: \1 (PID \2) — ready to flash"),
    (r"等待超时：请手动确认设备是否已回到 1001 形态", "Timed out: check manually whether the device is back in 1001 form"),
    (r"MAC 不匹配", "MAC mismatch"),
    (r"无法确认是 OpenIris", "cannot confirm OpenIris"),
    (r"^(\s+)跳过 (.+?)（(.+?)）$", r"\1skip \2 (\3)"),
    (r"（顺带收到 (\d+) 字节回包：设备在回话）", r"(also received \1 bytes back: device is answering)"),
    (r"已盲发 switch_mode\((.+?)\) \+ restart_device → 共写入 (\d+) 字节（不等响应，改看端口变化）",
     r"Blind-sent switch_mode(\1) + restart_device → wrote \2 bytes (no reply awaited; watching port changes)"),
    (r"端口变化：新增 (.*?)，消失 (.*)", r"Port change: added \1, removed \2"),
    (r"设备已重启（消失 (.*?)），继续等 (0x[0-9A-Fa-f]+) 形态枚举出来…",
     r"Device rebooted (gone \1); waiting for \2 to enumerate…"),
    (r"盲发写入失败：(.+)", r"Blind write failed: \1"),
    (r"切换生效：新端口 (.+?)（(0x[0-9A-Fa-f]+)）", r"Switch applied: new port \1 (\2)"),
    (r"(\d+) 秒内没等到 (0x[0-9A-Fa-f]+) 形态的新端口 —— 命令可能没被执行（设备可能真卡死，可试按住 BOOT 键再插 USB 强制下载模式）",
     r"\1 s elapsed without a new \2 port — the command may not have run (device may be stuck; hold BOOT and plug USB for download mode)"),
    # oi/flasher.py
    (r"下载失败 (.+?)：(.+)", r"Download failed \1: \2"),
    (r"manifest 里没有 builds：(.+)", r"manifest has no builds: \1"),
    (r"页面里没找到 <esp-web-install-button manifest=\.\.\.>：(.+)",
     r"No <esp-web-install-button manifest=...> found on page: \1"),
    (r"下载到空文件：(.+)", r"Empty file downloaded: \1"),
    (r"刷写超时，已中止", "Flashing timed out; aborted"),
    (r"esptool 不可用（(.+?)）—— 先 pip install esptool", r"esptool unavailable (\1) — run: pip install esptool"),
    (r"esptool 退出码 (\d+)（命令：(.+?)）", r"esptool exited with code \1 (command: \2)"),
    (r" 个分区 ", " partitions "),
    (r"(.+?) 已缓存（(\d+) 字节）", r"\1 cached (\2 bytes)"),
    (r"下载 (\S+) …", r"Downloading \1 …"),
    (r" 完成 (\d+) 字节", r"  done, \1 bytes"),
    # Windows 系统错误文本（中文系统上 OSError 带的本地化理由）
    (r"拒绝访问。?", "access is denied"),
    (r"系统找不到指定的文件。?", "the system cannot find the file specified"),
    (r"找不到指定的文件。?", "the system cannot find the file specified"),
    (r"另一个程序正在使用此文件，进程无法访问。?", "the file is in use by another process"),
    (r"设备未就绪。?", "the device is not ready"),
    (r"参数错误。?", "invalid parameter"),
]


def _tr_generic(msg: str) -> str:
    """把 oi 包的中文诊断串译成英文；没命中规则的原样返回（不抛异常）。"""
    s = str(msg)
    for pat, rep in _LOG_EN_RULES:
        try:
            s = re.sub(pat, rep, s)
        except Exception:
            pass
    return s


def pick_port(prev: str, ports: list[str], last_ports: set[str]) -> str:
    """决定刷新后该选中哪个端口。

    用户要求：别每次都跳到端口号最大的那个。
      ① 原选中的端口还在      → 保持选中（普通刷新不动用户的选择）
      ② 原端口没了但有新端口  → 选新出现的（切模式 / 刷固件后设备重启，COM 号会变）
      ③ 都没有               → 退回列表第一个
    """
    if not ports:
        return ""
    upper = {p.upper(): p for p in ports}
    if prev and prev.upper() in upper:
        return upper[prev.upper()]
    if last_ports:
        fresh = sorted(p for p in ports if p.upper() not in last_ports)
        if fresh:
            return fresh[0]
    return ports[0]


class App(ctk.CTk):
    def __init__(self, smoke: bool = False):
        super().__init__()
        self._smoke = smoke
        self.configure(fg_color=TH_BG)
        try:
            _ico = _res_path("assets", "OpenIrisDeviceTool.ico")
            if os.path.isfile(_ico):
                self.iconbitmap(_ico)
                self.iconbitmap(default=_ico)
        except Exception:
            pass
        self.title("OpenIris 设备工具")
        self.geometry("1280x900")
        self.minsize(1020, 800)

        self.q: queue.Queue[int] = queue.Queue()
        self._logs: list[tuple[str, str]] = []  # 日志历史 (中文, English)，切语言时整框重渲染
        self._ui_q: queue.Queue = queue.Queue()
        self._busy_flag = threading.Event()
        self.candidates: list = []
        self._current_mdns = ""
        self._current_ip = ""
        self._current_mode = -1
        self._label_map: dict[str, str] = {}   # 下拉标签 -> 端口号
        self._fw_opts: list = []               # webflasher 拉到的固件选项
        self._fw_rows: list = []
        self._unknown_ports: set[str] = set()  # 不响应 OpenIris 命令、但可刷写救援的端口
        self._uvc_dead_ports: set[str] = set()  # UVC 形态但命令无响应（可能「只收不发」）
        self._last_ports: set[str] = set()      # 上次刷新看到的端口（用来识别「新出现」的端口）
        self._auto_scan_after = False          # SETUP→Wi-Fi 切完后自动扫描网络
        self._current_fw = ""                  # 设备当前固件版本（do_status 读回；用于更新比较）
        self._lang = load_lang()               # 'zh' / 'en'（右下角切换，存盘）
        self._tr: list[tuple] = []             # 静态双语控件登记 (widget, zh, en, kind, extra)
        self._bi: dict[str, tuple] = {}        # 动态双语文本：str(widget) -> (widget, zh, en)
        self._update_info: tuple[str, str] | None = None   # (web 版本, 设备版本)
        self._port_tags: dict[str, str] = {}   # 端口 -> 标签键（换语言重建下拉）
        self._scan_nets: list = []             # 上次扫描到的网络（换语言重填列表）

        self._build()
        self.after(80, self._drain_log)
        self.after(50, self._drain_ui)
        self.refresh_devices()

        if smoke:
            self.after(1500, self.destroy)

    # ------------------------------------------------------------------ UI
    def _build(self):
        # 左右分栏：左栏（设备/状态/配网/日志）弹性、有最小宽度；右栏固定感（内容不许撑宽挤左侧）
        self.grid_columnconfigure(0, weight=1, minsize=700)
        self.grid_columnconfigure(1, weight=0)
        self.grid_columnconfigure(2, weight=0, minsize=420)
        self.grid_rowconfigure(0, weight=1)

        # 左栏：设备 / 状态 / 地址 / 配网 / 日志        右栏：固件刷写（固定宽度，不挤列表）
        left = ctk.CTkFrame(self, fg_color="transparent", corner_radius=0)
        left.grid(row=0, column=0, sticky="nsew")
        left.grid_columnconfigure(0, weight=1)
        self.left = left

        # 两栏之间的 1px 竖线（原生 tk.Frame；CTk 的 1px 会被 canvas 吃掉）
        self.vline = tk.Frame(self, width=1, bd=0, highlightthickness=0, bg=TH_BORDER[1])
        self.vline.grid(row=0, column=1, sticky="ns")

        right = ctk.CTkFrame(self, fg_color="transparent", corner_radius=0)
        right.grid(row=0, column=2, sticky="new")
        right.grid_columnconfigure(0, weight=1)
        self.right = right

        row = 0

        # ---- 设备条：第一行设备+刷新/读取，第二行模式切换按钮
        #      （按钮挪到下方，窄窗口时不会挤住设备下拉框）
        bar = ctk.CTkFrame(left, fg_color="transparent", corner_radius=0)
        bar.grid(row=row, column=0, sticky="ew", **PAD)
        bar.grid_columnconfigure(1, weight=1)
        self._reg(ctk.CTkLabel(bar, text="设备", font=UI_FONT), "设备", "Device").grid(
            row=0, column=0, padx=(8, 6), pady=(8, 4))
        self.dev_var = ctk.StringVar(value="—")
        self.dev_menu = ctk.CTkOptionMenu(bar, variable=self.dev_var, values=["—"], width=340,
                                          command=lambda _v: self.do_status(),
                                          **CB_MENU, text_color=TH_TEXT, font=UI_FONT, dropdown_font=UI_FONT)
        self.dev_menu.grid(row=0, column=1, sticky="ew", pady=(8, 4))
        self.btn_refresh = self._reg(ctk.CTkButton(bar, text="刷新设备", width=90, command=self.refresh_devices, **BTN_GHOST),
                                     "刷新设备", "Refresh")
        self.btn_refresh.grid(row=0, column=2, padx=6, pady=(8, 4))
        self.btn_status = self._reg(ctk.CTkButton(bar, text="读取状态", width=90, command=self.do_status, **BTN_GHOST),
                                    "读取状态", "Read status")
        self.btn_status.grid(row=0, column=3, padx=(0, 8), pady=(8, 4))

        # 模式切换按钮区：UVC / Wi-Fi 各一个；SETUP（"待选"）时两个都出现；
        # 状态未知时给一个禁用的占位按钮
        modes = ctk.CTkFrame(bar, fg_color="transparent")
        # 放在与设备下拉框同一列（column=1）→ 第一个按钮的左边缘自动与下拉框对齐
        modes.grid(row=1, column=1, columnspan=3, sticky="w", padx=(0, 8), pady=(0, 8))
        self.modes_frame = modes
        self.btn_goto_wifi = self._reg(ctk.CTkButton(modes, text="切换到 Wi-Fi 模式", width=150,
                                                     command=lambda: self.do_goto_mode("wifi"), **BTN_GHOST),
                                       "切换到 Wi-Fi 模式", "Switch to Wi-Fi")
        self.btn_goto_uvc = self._reg(ctk.CTkButton(modes, text="切换到 UVC 模式", width=140,
                                                    command=lambda: self.do_goto_mode("uvc"), **BTN_GHOST),
                                      "切换到 UVC 模式", "Switch to UVC")
        self.btn_mode = self._reg(ctk.CTkButton(modes, text="切换模式", width=140, state="disabled", **BTN_GHOST),
                                  "切换模式", "Switch mode")
        self.btn_blind = self._reg(ctk.CTkButton(modes, text="盲发切 Wi-Fi（无响应设备）", width=250,
                                                 command=self.do_blind_switch,
                                                 **{**BTN_GHOST, "text_color": TH_ACCENT}),
                                   "盲发切 Wi-Fi（无响应设备）", "Blind switch to Wi-Fi (unresponsive)")
        _add_hline(bar, 2, 4)
        row += 1

        # ---- 状态
        st = ctk.CTkFrame(left, fg_color="transparent", corner_radius=0)
        st.grid(row=row, column=0, sticky="ew", **PAD)
        for c in range(3):
            st.grid_columnconfigure(c, weight=1)
        self.fields = {}
        self._stat_cells = {}
        self.stat_frame = st
        items = [
            ("mode", "当前模式", "Current mode"), ("flash", "可刷写", "Flashable"),
            ("ip", "地址 / WiFi", "Address / WiFi"),
        ]
        for i, (key, zh, en) in enumerate(items):
            r, c = divmod(i, 3)
            cell = ctk.CTkFrame(st, fg_color="transparent", corner_radius=0)
            cell.grid(row=r, column=c, sticky="nsew", padx=6, pady=6)
            self._reg(ctk.CTkLabel(cell, text=zh, font=UI_FONT_MINI, text_color=TH_MUTED),
                      zh, en).pack(anchor="w", padx=8, pady=(6, 0))
            v = ctk.CTkLabel(cell, text="—", font=UI_FONT_BOLD)
            v.pack(anchor="w", padx=8, pady=(0, 6))
            self.fields[key] = v
            self._stat_cells[key] = cell
        # 开发/排查用的设备信息，压成一行灰字（玩家不关注但保留可见性）
        self.fields["info"] = ctk.CTkLabel(st, text="", font=UI_FONT_MINI, text_color=TH_DIM)
        self.fields["info"].grid(row=1, column=0, columnspan=3, sticky="w", padx=14, pady=(0, 6))
        _add_hline(st, 2, 3)
        row += 1

        # ---- 画面方向：vflip + href 都置 1 = 旋转 180°（写设备 NVS，重启生效）
        vf = ctk.CTkFrame(left, fg_color="transparent", corner_radius=0)
        vf.grid(row=row, column=0, sticky="ew", **PAD)
        vf.grid_columnconfigure(0, weight=1)
        self.chk_flip = self._reg(
            ctk.CTkCheckBox(vf, text="画面旋转 180°（翻转 + 镜像，写入设备后重启生效）",
                            font=UI_FONT_DESC, **CHK_BLUE),
            "画面旋转 180°（翻转 + 镜像，写入设备后重启生效）",
            "Rotate image 180° (flip + mirror; reboot to apply)")
        self.chk_flip.grid(row=0, column=0, sticky="w", padx=10, pady=6)
        self._reg(ctk.CTkLabel(vf, text="传感器帧率", font=UI_FONT_DESC),
                  "传感器帧率", "Sensor frame rate").grid(row=0, column=1, padx=(16, 6), pady=6)
        self.fps_var = ctk.StringVar(value=FPS_PRESETS[0][0])
        self.fps_menu = ctk.CTkOptionMenu(vf, variable=self.fps_var,
                                          values=[lab for lab, *_ in FPS_PRESETS], width=110,
                                          **CB_MENU, text_color=TH_TEXT, font=UI_FONT, dropdown_font=UI_FONT)
        self.fps_menu.grid(row=0, column=2, padx=(0, 6), pady=6)
        self.lbl_fps = ctk.CTkLabel(vf, text="", font=UI_FONT_MINI, text_color=TH_MUTED)
        self.lbl_fps.grid(row=0, column=3, sticky="w", padx=(0, 6), pady=6)
        # 两项一起提交（改完复选框/下拉不会自动切，统一按这个按钮）
        self.btn_apply_cam = self._reg(ctk.CTkButton(vf, text="应用画面设置", width=116,
                                                     command=self.do_apply_camera, **BTN_OK),
                                       "应用画面设置", "Apply camera")
        self.btn_apply_cam.grid(row=0, column=4, padx=(0, 10), pady=6)
        _add_hline(vf, 1, 5)
        row += 1

        # ---- 设备地址 / 自定义设备名（mDNS）—— 仅非 UVC 模式显示
        adf = ctk.CTkFrame(left, fg_color="transparent", corner_radius=0)
        adf.grid(row=row, column=0, sticky="ew", **PAD)
        self.addr_frame = adf
        self._addr_row = row
        adf.grid_columnconfigure(2, weight=1)
        self._reg(ctk.CTkLabel(adf, text="设备地址", font=UI_FONT_BOLD),
                  "设备地址", "Device address").grid(
            row=0, column=0, padx=(10, 12), pady=(8, 2), sticky="w")
        self.addr_var = ctk.StringVar(value="—")
        ctk.CTkEntry(adf, textvariable=self.addr_var, width=300, state="readonly", font=UI_FONT, **ENTRY_STYLE).grid(
            row=0, column=1, padx=(0, 8), pady=(8, 2), sticky="w")
        self.btn_copy = self._reg(ctk.CTkButton(adf, text="复制地址", width=90, command=self.do_copy_addr, **BTN_GHOST),
                                  "复制地址", "Copy")
        self.btn_copy.grid(row=0, column=2, sticky="w", pady=(8, 2))

        self.chk_mdns = self._reg(ctk.CTkCheckBox(adf, text="自定义设备名(mDNS)", command=self._toggle_mdns,
                                                  font=UI_FONT, **CHK_BLUE),
                                  "自定义设备名(mDNS)", "Custom name (mDNS)")
        self.chk_mdns.grid(row=1, column=0, padx=10, pady=(0, 8), sticky="w")
        self.mdns_var = ctk.StringVar()
        self.ent_mdns = ctk.CTkEntry(adf, textvariable=self.mdns_var, width=180, state="disabled",
                                     placeholder_text="玩家自定义，如 eye-left", font=UI_FONT, **ENTRY_STYLE)
        self.ent_mdns.grid(row=1, column=1, padx=(0, 8), pady=(0, 8), sticky="w")
        self._reg(self.ent_mdns, "玩家自定义，如 eye-left", "Custom, e.g. eye-left", kind="placeholder")
        self.ent_mdns.bind("<KeyRelease>", lambda _e: self._update_mdns_hint())
        self.lbl_mdns = self._reg(ctk.CTkLabel(adf, text="→ 设备名.local", font=UI_FONT_MINI,
                                               text_color=TH_MUTED),
                                  "→ 设备名.local", "→ device-name.local")
        self.lbl_mdns.grid(row=1, column=2, sticky="w", pady=(0, 8))
        self.btn_mdns = self._reg(ctk.CTkButton(adf, text="应用并重启", width=110, command=self.do_set_mdns, **BTN_GHOST),
                                  "应用并重启", "Apply & reboot")
        self.btn_mdns.grid(row=1, column=3, padx=(0, 10), pady=(0, 8))
        _add_hline(adf, 2, 4)
        row += 1

        # ---- 配网（仅非 UVC 模式显示）
        wf = ctk.CTkFrame(left, fg_color="transparent", corner_radius=0)
        wf.grid(row=row, column=0, sticky="nsew", **PAD)
        self.wifi_frame = wf
        self._wifi_row = row
        wf.grid_columnconfigure(0, weight=1)
        wf.grid_rowconfigure(2, weight=1)
        self.left.grid_rowconfigure(row, weight=1)
        head = ctk.CTkFrame(wf, fg_color="transparent")
        head.grid(row=0, column=0, sticky="ew", padx=6, pady=(8, 0))
        self._reg(ctk.CTkLabel(head, text="WiFi 配网", font=UI_FONT_BOLD), "WiFi 配网", "Wi-Fi setup").pack(side="left")
        self.btn_scan = self._reg(ctk.CTkButton(head, text="扫描网络", width=110, command=self.do_scan, **BTN_GHOST),
                                  "扫描网络", "Scan networks")
        self.btn_scan.pack(side="right")

        form = ctk.CTkFrame(wf, fg_color="transparent")
        form.grid(row=1, column=0, sticky="ew", padx=6, pady=6)
        ctk.CTkLabel(form, text="SSID", font=UI_FONT).grid(row=0, column=0, padx=(0, 6))
        self.ssid_var = ctk.StringVar()
        ctk.CTkEntry(form, textvariable=self.ssid_var, width=260, font=UI_FONT, **ENTRY_STYLE).grid(row=0, column=1, padx=(0, 12))
        self._reg(ctk.CTkLabel(form, text="密码", font=UI_FONT), "密码", "Password").grid(row=0, column=2, padx=(0, 6))
        self.pwd_var = ctk.StringVar()
        self.ent_pwd = ctk.CTkEntry(form, textvariable=self.pwd_var, width=180, show="•", font=UI_FONT, **ENTRY_STYLE)
        self.ent_pwd.grid(row=0, column=3, padx=(0, 4))
        self.btn_eye = ctk.CTkButton(form, text="👁", width=34, command=self.toggle_pwd_visible, **BTN_GHOST)
        self.btn_eye.grid(row=0, column=4, padx=(0, 10))
        self.btn_wifi = self._reg(ctk.CTkButton(form, text="配网并连接", width=110, command=self.do_provision, **BTN_OK),
                                  "配网并连接", "Connect")
        self.btn_wifi.grid(row=0, column=5)

        # 网络列表
        style = ttk.Style()
        style.theme_use("clam")
        style.configure("OI.Treeview", background=TH_PANEL[1], fieldbackground=TH_PANEL[1],
                        foreground=TH_TEXT[1], rowheight=24, borderwidth=0,
                        bordercolor=TH_BORDER[1], lightcolor=TH_BORDER[1], darkcolor=TH_BORDER[1])
        style.layout("OI.Treeview", [("Treeview.treearea", {"sticky": "nswe"})])
        style.configure("OI.Treeview.Heading", background=TH_CARD[1], foreground=TH_TEXT[1],
                        relief="flat", borderwidth=0)
        style.map("OI.Treeview.Heading", background=[("active", TH_CARD[1])])
        cols = ("ssid", "rssi", "ch", "auth")
        self.tree = ttk.Treeview(wf, columns=cols, show="headings", height=10, style="OI.Treeview")
        for c, (zh, en, w) in zip(cols, (("SSID", "SSID", 300), ("信号", "Signal", 70),
                                         ("信道", "Channel", 60), ("加密", "Security", 70))):
            self._reg(self.tree, zh, en, kind="heading", extra=c)
            self.tree.column(c, width=w, anchor="w")
        self.tree.grid(row=2, column=0, sticky="nsew", padx=6, pady=(0, 8))
        self.tree.bind("<<TreeviewSelect>>", self._pick_network)
        _add_hline(wf, 3, 1)
        row += 1

        # ---- 固件刷写（右栏，固定宽度：不挤左侧的网络列表）
        fl = ctk.CTkFrame(self.right, fg_color="transparent", corner_radius=0)
        fl.grid(row=0, column=0, sticky="new", **PAD)
        fl.grid_columnconfigure(0, weight=1)
        self.flash_frame = fl

        fh = ctk.CTkFrame(fl, fg_color="transparent")
        fh.grid(row=0, column=0, sticky="ew", padx=6, pady=(8, 0))
        self._reg(ctk.CTkLabel(fh, text="固件刷写", font=UI_FONT_BOLD), "固件刷写", "Firmware").pack(side="left")
        self.btn_fw_load = self._reg(ctk.CTkButton(fh, text="检查更新", width=140, command=self.do_load_firmware, **BTN_GHOST),
                                     "检查更新", "Check for updates")
        self.btn_fw_load.pack(side="right")

        # 更新提示（web 固件版本 > 设备固件版本时显示）
        self.lbl_update = ctk.CTkLabel(fl, text="", font=UI_FONT_MINI, text_color=TH_ACCENT,
                                       anchor="w", justify="left", wraplength=300)
        self.lbl_update.grid(row=1, column=0, sticky="w", padx=10, pady=(2, 0))

        self.fw_opts_frame = ctk.CTkFrame(fl, fg_color="transparent")
        self.fw_opts_frame.grid(row=2, column=0, sticky="ew", padx=10)
        self.lbl_fw_placeholder = self._reg(
            ctk.CTkLabel(self.fw_opts_frame, text="（点右上「检查更新」查看可用固件）",
                         font=UI_FONT_MINI, text_color=TH_DIM),
            "（点右上「检查更新」查看可用固件）",
            "(Click “Check for updates” above to list firmware)")
        self.lbl_fw_placeholder.pack(anchor="w")

        self.chk_erase = self._reg(
            ctk.CTkCheckBox(fl, text="刷写前擦除全部（首次刷写推荐；会清掉已保存的 WiFi 配置与设备名）",
                            font=UI_FONT_MINI, **CHK_BLUE),
            "刷写前擦除全部（首次刷写推荐；会清掉已保存的 WiFi 配置与设备名）",
            "Erase all before flashing (clears saved Wi-Fi & device name)")
        self.chk_erase.grid(row=3, column=0, sticky="w", padx=10, pady=(6, 2))

        fpf = ctk.CTkFrame(fl, fg_color="transparent")
        fpf.grid(row=4, column=0, sticky="ew", padx=6, pady=(0, 4))
        self.fw_progress = ctk.CTkProgressBar(fpf, width=280, fg_color=TH_BORDER, progress_color=TH_TEXT, corner_radius=0)
        self.fw_progress.set(0)
        self.fw_progress.pack(side="left", padx=(4, 10))
        self.fw_pct = ctk.CTkLabel(fpf, text="", width=50, font=UI_FONT_DESC)
        self.fw_pct.pack(side="left")

        self._reg(ctk.CTkLabel(fl, text="刷错固件救回：按住 BOOT 键再插 USB（强制下载模式）", font=UI_FONT_MINI,
                               text_color=TH_DIM),
                  "刷错固件救回：按住 BOOT 键再插 USB（强制下载模式）",
                  "Recovery: hold BOOT and plug in USB (download mode)").grid(row=5, column=0, sticky="w", padx=12)
        self._reg(ctk.CTkLabel(fl, text="→ 刷新设备 → 选固件刷写（固件未知的设备也能直接刷）", font=UI_FONT_MINI,
                               text_color=TH_DIM),
                  "→ 刷新设备 → 选固件刷写（固件未知的设备也能直接刷）",
                  "→ Refresh → pick firmware & flash (unknown boards too)").grid(row=6, column=0, sticky="w", padx=12, pady=(0, 8))
        _add_hline(fl, 7, 1)

        # ---- 日志
        self.log_box = ctk.CTkTextbox(left, height=140, font=UI_FONT_DESC, fg_color=TH_PANEL,
                                       border_color=TH_BORDER, border_width=1, text_color=TH_TEXT, corner_radius=0)
        self.log_box.grid(row=row, column=0, sticky="ew", **PAD)
        self.log_box.configure(state="disabled")
        self._log_row = row

        # ---- 语言切换（右下角）
        self.lang_bar = ctk.CTkFrame(self, fg_color="transparent", corner_radius=0)
        self.lang_bar.place(relx=1.0, rely=1.0, x=-20, y=-12, anchor="se")
        self.btn_lang_zh = ctk.CTkButton(self.lang_bar, text="中文", width=44, height=24,
                                         command=lambda: self.set_lang("zh"), **BTN_GHOST)
        self.btn_lang_en = ctk.CTkButton(self.lang_bar, text="English", width=62, height=24,
                                         command=lambda: self.set_lang("en"), **BTN_GHOST)
        self.btn_lang_zh.pack(side="left", padx=(0, 2))
        self.btn_lang_en.pack(side="left")

        self.bind("<F5>", lambda _e: self.refresh_devices())

        self._apply_lang()
    # ------------------------------------------------------------ 双语（中/英）
    def _t(self, zh: str, en: str) -> str:
        return en if self._lang == "en" else zh

    def _reg(self, w, zh: str, en: str, kind: str = "text", extra=None):
        """登记静态双语控件；切换语言时统一重设。返回控件本身便于链式布局。"""
        self._tr.append((w, zh, en, kind, extra))
        self._set_widget_text(w, kind, extra, self._t(zh, en))
        return w

    @staticmethod
    def _set_widget_text(w, kind: str, extra, val: str) -> None:
        try:
            if kind == "text":
                w.configure(text=val)
            elif kind == "placeholder":
                w.configure(placeholder_text=val)
            elif kind == "heading":
                w.heading(extra, text=val)
        except Exception:
            pass

    def _bi_set(self, w, zh: str, en: str) -> None:
        """写动态双语文本（记住两种语言，切换语言时重放）。"""
        self._bi[str(w)] = (w, zh, en)
        try:
            w.configure(text=self._t(zh, en))
        except Exception:
            pass

    def set_lang(self, lang: str) -> None:
        if lang not in ("zh", "en") or lang == self._lang:
            return
        self._lang = lang
        save_lang(lang)
        self._apply_lang()

    def _apply_lang(self) -> None:
        for w, zh, en, kind, extra in self._tr:
            self._set_widget_text(w, kind, extra, self._t(zh, en))
        for w, zh, en in list(self._bi.values()):
            try:
                w.configure(text=self._t(zh, en))
            except Exception:
                pass
        self.title(self._t("OpenIris 设备工具", "OpenIris Device Tool"))
        self.btn_lang_zh.configure(text_color=TH_TEXT if self._lang == "zh" else TH_DIM)
        self.btn_lang_en.configure(text_color=TH_TEXT if self._lang == "en" else TH_DIM)
        self._relabel_ports()
        self._render_update_hint()
        self._fill_nets()
        self._render_logs()

    _PORT_TAGS = {
        "ok_uvc": ("UVC(不可刷写)", "UVC (not flashable)"),
        "ok": ("可刷写", "Flashable"),
        "unknown": ("固件未知·可救援", "Unknown FW · recoverable"),
        "dead": ("UVC·无响应", "UVC · no response"),
    }

    def _port_label(self, port: str, tag: str) -> str:
        zh, en = self._PORT_TAGS.get(tag, (tag, tag))
        return f"{port} · {self._t(zh, en)}"

    def _relabel_ports(self) -> None:
        """按当前语言重建端口下拉（不用重新探测设备）。"""
        if not hasattr(self, "dev_menu") or not self._port_tags:
            return
        cur = self._sel_port()
        labels, new_map = [], {}
        for p, tag in self._port_tags.items():
            lab = self._port_label(p, tag)
            labels.append(lab)
            new_map[lab] = p
        self._label_map = new_map
        self.dev_menu.configure(values=labels or ["—"])
        self.dev_var.set(self._port_label(cur, self._port_tags[cur]) if cur in self._port_tags
                         else (labels[0] if labels else "—"))

    def _render_update_hint(self) -> None:
        if not hasattr(self, "lbl_update"):
            return
        if self._update_info:
            new, cur = self._update_info
            self.lbl_update.configure(text=self._t(
                f"发现新固件 v{new}（当前 v{cur}）—— 可点「刷写」更新",
                f"New firmware v{new} (current v{cur}) — click Flash to update"))
        else:
            self.lbl_update.configure(text="")

    def _fill_nets(self) -> None:
        """按当前语言重建网络列表（扫描结果已缓存）。"""
        if not hasattr(self, "tree"):
            return
        try:
            self.tree.delete(*self.tree.get_children())
            for n in self._scan_nets:
                ssid = (n.get("ssid") or "").strip() or self._t("（隐藏网络）", "(hidden)")
                self.tree.insert("", "end", values=(ssid, n.get("rssi", ""), n.get("channel", ""),
                                                    n.get("auth_mode", "")))
        except Exception:
            pass

    # ---------------------------------------------------------------- 工具
    def log(self, zh: str, en: str | None = None):
        """写一条日志（中文原文 + 英文译文）。en 省略时按规则表自动翻译。"""
        if en is None:
            en = _tr_generic(zh)
        self._logs.append((zh, en))
        self.q.put(len(self._logs) - 1)
        if getattr(self, "_smoke", False):
            print(f"[log] {en if self._lang == 'en' else zh}", flush=True)

    def _render_logs(self):
        """按当前语言整框重绘日志（历史行也跟着切）。"""
        if not hasattr(self, "log_box"):
            return
        try:
            self.log_box.configure(state="normal")
            self.log_box.delete("1.0", "end")
            for zh, en in self._logs:
                self.log_box.insert("end", (en if self._lang == "en" else zh) + "\n")
            self.log_box.see("end")
            self.log_box.configure(state="disabled")
        except Exception:
            pass

    def _drain_log(self):
        try:
            while True:
                idx = self.q.get_nowait()
                zh, en = self._logs[idx]
                self.log_box.configure(state="normal")
                self.log_box.insert("end", (en if self._lang == "en" else zh) + "\n")
                self.log_box.see("end")
                self.log_box.configure(state="disabled")
        except queue.Empty:
            pass
        self.after(80, self._drain_log)

    @property
    def busy(self) -> bool:
        """真正的忙闲以线程安全的事件为准，不要依赖 UI 回调时序。"""
        return self._busy_flag.is_set()

    def _set_busy(self, busy: bool):
        state = "disabled" if busy else "normal"
        for b in (self.btn_refresh, self.btn_status, self.btn_scan, self.btn_wifi,
                  self.dev_menu, self.btn_copy, self.btn_mdns, self.chk_mdns,
                  self.btn_fw_load, self.chk_erase, self.btn_goto_wifi, self.btn_goto_uvc,
                  self.btn_blind, self.btn_eye, self.chk_flip):

            try:
                b.configure(state=state)
            except Exception:
                pass

    def _task(self, name, fn, *args, **kwargs):
        zh_n, en_n = name if isinstance(name, tuple) else (name, name)
        if self._busy_flag.is_set():
            self.log(f"[{zh_n}] 上一个操作还在进行，请稍候",
                     f"[{en_n}] previous operation still running, please wait")
            return

        def runner():
            self.ui(lambda: self._set_busy(True))
            try:
                fn(*args, **kwargs)
            except TransportError as e:
                self.log(f"[{zh_n}] 失败：{e}", f"[{en_n}] failed: {_tr_generic(str(e))}")
            except Exception as e:  # noqa: BLE001
                self.log(f"[{zh_n}] 异常：{type(e).__name__}: {e}",
                         f"[{en_n}] error: {type(e).__name__}: {_tr_generic(str(e))}")
            finally:
                self._busy_flag.clear()
                self.ui(lambda: self._set_busy(False))

        self._busy_flag.set()
        self.log(f"—— {zh_n} ——", f"—— {en_n} ——")
        threading.Thread(target=runner, daemon=True).start()

    def _dev(self, port: str | None = None) -> OpenIrisDevice | None:
        port = port or self._sel_port()
        if not port or port == "—":
            self.log("没有选中设备", "No device selected")
            return None
        pid = None
        for c in self.candidates:
            if c.port.upper() == port.upper():
                pid = c.pid
                break
        return OpenIrisDevice(port, pid, timeout=5.0)

    def ui(self, fn) -> None:
        """线程安全地把 UI 更新交给主线程执行。

        工作线程里**不能**直接碰 Tk 控件、也不能调 self.after()（会抛
        'main thread is not in main loop'），所以统一走队列，由主线程的
        _drain_ui 定时器消费。
        """
        self._ui_q.put(fn)

    def _drain_ui(self):
        while True:
            try:
                fn = self._ui_q.get_nowait()
            except queue.Empty:
                break
            try:
                fn()
            except Exception as e:  # noqa: BLE001
                print(f"[UI 回调异常] {type(e).__name__}: {e}", file=sys.stderr)
        self.after(50, self._drain_ui)

    def _pick_network(self, _event=None):
        sel = self.tree.selection()
        if sel:
            ssid = self.tree.item(sel[0], "values")[0]
            if ssid and ssid not in ("（隐藏网络）", "(hidden)"):
                self.ssid_var.set(ssid)

    # ------------------------------------------------------------- 设备列表
    def refresh_devices(self):
        want_port = self._sel_port()       # 主线程先读（Tk 变量不能在 worker 里碰）
        last_ports = set(self._last_ports)

        def job():
            self.candidates = list_candidates()
            if not self.candidates:
                self._port_tags = {}
                def reset():
                    self.dev_menu.configure(values=["—"])
                    self.dev_var.set("—")
                    self._current_mode = -1
                    self._apply_mode_visibility(-1)

                self.ui(reset)
                self.log("未发现在线 OpenIris 设备", "No online OpenIris device found")
                return
            labels = []
            self._label_map = {}
            self._port_tags = {}
            self._unknown_ports = set()
            self._uvc_dead_ports = set()
            for c in self.candidates:
                ok, msg = probe_port(c.port, c.pid)
                if not ok and c.pid == PID_UVC_CDC:
                    # UVC 下偶发无响应（设备忙 / 视频流被占用）→ 短重试一次（别拖慢刷新）
                    time.sleep(0.3)
                    ok2, msg2 = probe_port(c.port, c.pid, timeout=1.5)
                    if ok2:
                        ok, msg = ok2, msg2
                    else:
                        msg = msg2
                if ok:
                    key = "ok_uvc" if c.pid == PID_UVC_CDC else "ok"
                    self.log(f"{c.port} 0x{c.pid:04X} {msg}", f"{c.port} 0x{c.pid:04X} {_tr_generic(msg)}")
                elif c.pid == PID_SERIAL_JTAG:
                    # 不是「坏设备」——可能是刷错固件的板子，必须留下来给它刷回去
                    self._unknown_ports.add(c.port)
                    key = "unknown"
                    self.log(f"{c.port} 0x{c.pid:04X} {msg}", f"{c.port} 0x{c.pid:04X} {_tr_generic(msg)}")
                    self.log("   ↳ 若这是刷错固件的板子，选它并直接刷写即可救回",
                             "   ↳ If this board has wrong firmware, select it and flash directly to recover")
                else:
                    # UVC 形态本来就不能刷写（要刷得先切回 1001），别用救援语境的措辞
                    key = "dead"
                    self._uvc_dead_ports.add(c.port)
                    self.log(f"{c.port} 0x{c.pid:04X} {msg}", f"{c.port} 0x{c.pid:04X} {_tr_generic(msg)}")
                    self.log("   ↳ UVC 形态无法刷写；无响应多为视频流被占用（PPFT/相机应用）"
                             "或设备忙 —— 可先试顶部的【盲发切 Wi-Fi】",
                             "   ↳ UVC mode cannot be flashed; no reply is usually a busy video stream "
                             "(PPFT / camera app) or busy device — try «Blind switch to Wi-Fi» above")
                self._port_tags[c.port] = key
                label = self._port_label(c.port, key)
                labels.append(label)
                self._label_map[label] = c.port
            if not labels:
                self._last_ports = set()
                self._port_tags = {}
                def reset_none():
                    self.dev_menu.configure(values=["—"])
                    self.dev_var.set("—")
                    self._current_mode = -1
                    self._apply_mode_visibility(-1, wifi_available=False)

                self.ui(reset_none)
                self.log("没有任何 Espressif 端口在线 —— 插好 USB 后按「刷新设备」",
                         "No Espressif port online — plug in the USB cable and press «Refresh»")
                return
            multi = len(labels) > 1
            all_ports = list(self._label_map.values())
            pick = pick_port(want_port, all_ports, last_ports)
            self._last_ports = {p.upper() for p in all_ports}
            if want_port and pick and pick.upper() != want_port.upper():
                self.log(f"原端口 {want_port} 已不在，自动选中现端口 {pick}",
                         f"Previous port {want_port} is gone; selected {pick}")

            def apply():
                self.dev_menu.configure(values=labels)
                target = next((l for l in labels if self._label_map.get(l) == pick), labels[0])
                self.dev_var.set(target)
                names = list(self._label_map.values())
                if multi and len([p for p in names if p not in self._unknown_ports]) > 1:
                    self.log(f"检测到多台 OpenIris 设备 —— 建议用「自定义设备名」给每台起不同名字",
                             "Multiple OpenIris devices detected — give each a distinct name via «Custom name (mDNS)»")
                self.after(300, self.do_status)   # 自动读一次状态，好确定按钮文案/模块显隐

            self.ui(apply)

        self._task(("刷新设备", "Refresh devices"), job)

    def _sel_port(self) -> str:
        """从下拉标签解析出端口号（'COM347 · 可刷写' -> 'COM347'）。"""
        label = self.dev_var.get()
        if label in self._label_map:
            return self._label_map[label]
        return label.split(" · ")[0].strip()   # 兜底

    # ---------------------------------------------------------------- 状态
    def do_status(self):
        port = self._sel_port()

        def job():
            if port in self._uvc_dead_ports:
                # UVC 形态但命令无响应：不是「固件未知」，也可能命令仍能执行（只收不发）
                self.log(f"{port} 是 UVC 形态但不回命令 —— 可用顶部【盲发切 Wi-Fi】试"
                         f"（命令可能仍被执行，只是响应回不来）",
                         f"{port} is in UVC mode but does not answer — try «Blind switch to Wi-Fi» at the top "
                         f"(the command may still run; only the reply is missing)")

                def apply_dead():
                    self._bi_set(self.fields["mode"], "UVC·无响应", "UVC · no response")
                    self.fields["mode"].configure(text_color=TH_ACCENT)
                    self._bi_set(self.fields["flash"], "否", "No")
                    self.fields["flash"].configure(text_color=TH_DANGER)
                    self._bi_set(self.fields["ip"], "—", "—")
                    self._bi_set(self.fields["info"], "", "")
                    self._current_mode = -1
                    self._apply_mode_visibility(-1, wifi_available=False, blind=True)

                self._current_fw = ""
                self.ui(apply_dead)
                return

            if port in self._unknown_ports:
                # 固件未知设备：不响应 OpenIris 命令，别去 snapshot（会白读几百 KB 垃圾）
                can_flash = any(c.port.upper() == port.upper() and c.pid == PID_SERIAL_JTAG
                                for c in self.candidates)
                self.log(f"{port} 不响应 OpenIris 命令 —— 固件未知"
                         f"{'（可直接刷写救援）' if can_flash else ''}",
                         f"{port} does not answer OpenIris commands — unknown firmware"
                         f"{' (can be flashed directly to recover)' if can_flash else ''}")

                def apply_unknown():
                    self._bi_set(self.fields["mode"], "固件未知", "Unknown firmware")
                    self._bi_set(self.fields["flash"], "是" if can_flash else "否",
                                 "Yes" if can_flash else "No")
                    self.fields["flash"].configure(text_color=TH_OK if can_flash else TH_DANGER)
                    self._bi_set(self.fields["ip"], "—", "—")
                    self._bi_set(self.fields["info"], "", "")
                    self._current_mode = -1
                    self._apply_mode_visibility(-1, wifi_available=False)

                self._current_fw = ""
                self.ui(apply_unknown)
                return

            dev = self._dev(port)
            if dev is None:
                return
            s = dev.snapshot()
            if not s.reachable:
                self.log("设备不可达：" + "; ".join(s.errors),
                         "Device unreachable: " + "; ".join(_tr_generic(str(e)) for e in s.errors))
                return
            wifi = s.wifi if isinstance(s.wifi, dict) else {}
            ip = wifi.get("ip_address") or wifi.get("status") or "—"
            self._current_ip = wifi.get("ip_address", "") or ""
            self._current_mdns = s.mdns_name or ""
            self._current_mode = s.mode
            self._current_fw = s.firmware or ""

            def apply():
                self._bi_set(self.fields["mode"], s.mode_name, s.mode_name)
                self.fields["mode"].configure(text_color=TH_TEXT)
                self._bi_set(self.fields["flash"], "是" if s.flashable else "否",
                             "Yes" if s.flashable else "No")
                self.fields["flash"].configure(text_color=TH_OK if s.flashable else TH_DANGER)
                self._bi_set(self.fields["ip"], str(ip), str(ip))
                self.fields["ip"].configure(text_color=TH_TEXT)
                _info = f"{s.board} · fw {s.firmware} · {s.mac}"
                self._bi_set(self.fields["info"], _info, _info)
                self.addr_var.set("   |   ".join(s.addresses) or "—")
                if not self.chk_mdns.get():
                    self.mdns_var.set(s.mdns_name)
                self._update_mdns_hint()
                self._apply_mode_visibility(s.mode)
                # 画面旋转勾选框回显（UVC 模式读不到 camera_config 时不动它，避免误显示"未勾"）
                if s.camera:
                    if _flip_on(s.camera):
                        self.chk_flip.select()
                    else:
                        self.chk_flip.deselect()
                    # 传感器帧率档位回显（fll → 预设标签；非预设值显示 fll=NN）
                    if "fll" in s.camera:
                        lab = _fll_label(s.camera.get("fll"))
                        vals = [l for l, *_ in FPS_PRESETS]
                        if lab and lab not in vals:
                            vals.append(lab)
                        self.fps_menu.configure(values=vals)
                        self.fps_var.set(lab or "—")
                        _zh = f"fll={s.camera.get('fll')}"
                        _en = _zh
                        if "fps" in s.camera:
                            _zh += f" · 枚举{int(s.camera.get('fps'))}fps"
                            _en += f" · enum {int(s.camera.get('fps'))} fps"
                        self._bi_set(self.lbl_fps, _zh, _en)
                if self._auto_scan_after:
                    self._auto_scan_after = False
                    self.after(800, self.do_scan)   # SETUP→Wi-Fi 切完后直接进入配网流程

            self.ui(apply)
            state = "可刷写" if s.flashable else "不可刷写"
            state_en = "flashable" if s.flashable else "not flashable"
            if s.addresses:
                self.log(f"状态读取成功：{s.mode_name} / {state} / 地址 {', '.join(s.addresses)}",
                         f"Status OK: {s.mode_name} / {state_en} / address {', '.join(s.addresses)}")
            else:
                # UVC 模式没有网络：报 .local 会误导（解析不了），改成报设备名
                self.log(f"状态读取成功：{s.mode_name} / {state} / "
                         f"设备名 {s.mdns_name or '—'}（UVC 无网络，无可用地址）",
                         f"Status OK: {s.mode_name} / {state_en} / device name {s.mdns_name or '—'} "
                         f"(no network in UVC mode)")
            if s.errors:
                self.log("  注意：" + "; ".join(s.errors),
                         "  Note: " + "; ".join(_tr_generic(str(e)) for e in s.errors))

        self._task((f"读取状态 {port}", f"Read status {port}"), job)

    # ------------------------------------------------------- 设备地址/设备名
    def _best_addr(self) -> str:
        """优先 `<设备名>.local`（IP 会随 DHCP 变）；**没有 IP 就不给 .local**（UVC 下解析不了）。"""
        if self._current_ip and self._current_mdns:
            return f"{self._current_mdns}.local"
        return self._current_ip or ""

    def _toggle_mdns(self):
        if self.chk_mdns.get():
            self.ent_mdns.configure(state="normal")
            if not self.mdns_var.get().strip():
                self.mdns_var.set(self._current_mdns)
            self.log("设备名由你决定（字母/数字/连字符）。多台设备请起不同名字，方便在 PPFT 里区分",
                     "Pick the name yourself (letters/digits/hyphen). Use a different name per device so PPFT can tell them apart")
        else:
            self.ent_mdns.configure(state="disabled")
        self._update_mdns_hint()

    def _update_mdns_hint(self):
        name = self.mdns_var.get().strip()
        if name:
            self._bi_set(self.lbl_mdns, f"→ {name}.local", f"→ {name}.local")
        else:
            self._bi_set(self.lbl_mdns, "→ 设备名.local", "→ device-name.local")

    def do_copy_addr(self):
        addr = self._best_addr()
        if not addr:
            self.log("暂无可复制地址，先「读取状态」", "No address to copy yet — click «Read status» first")
            return
        self.clipboard_clear()
        self.clipboard_append(addr)
        self.log(f"已复制到剪贴板：{addr}", f"Copied to clipboard: {addr}")

    def do_set_mdns(self):
        name = self.mdns_var.get().strip()
        port = self._sel_port()

        def job():
            if not name:
                self.log("请填写设备名（字母/数字/连字符）", "Enter a device name (letters/digits/hyphen)")
                return
            dev = self._dev(port)
            if dev is None:
                return
            with dev:
                ip = dev.apply_mdns(name, restart=True, verbose=self.log)
            self._current_mdns = name
            self.log(f"设备名已生效：{name}.local" + (f"（{ip}）" if ip else ""),
                         f"Device name active: {name}.local" + (f" ({ip})" if ip else ""))
            self.log(f"PPFT 相机源可直接填 {name}.local", f"PPFT camera source can use {name}.local directly")
            self.ui(lambda: self.after(1200, self.do_status))

        self._task((f"设置设备名 {name}", f"Set device name {name}"), job)

    # ------------------------------------------------------------ 模式切换
    def _apply_mode_visibility(self, mode: int, wifi_available: bool | None = None,
                               blind: bool = False):
        """按当前模式决定：显示哪些区域 + 顶栏给哪几个模式切换按钮。

        - UVC：藏 WiFi 相关（那时没有网络栈）
        - SETUP：顶栏**两个**切换按钮都显示（让玩家自己选），但**不显示**配网区（还没选无线）
        - WIFI：正常显示地址区 + 配网区
        - 未知：全显示（读状态失败时还能自救），按钮给个禁用占位
        - blind=True（UVC 形态但命令无响应）：只给【盲发切 Wi-Fi】—— 那种设备可能「只收不发」

        wifi_available 用于「固件未知」这类情况 —— 不知道有没有网络栈，直接传 False。
        """
        if wifi_available is not None:
            show_wifi = wifi_available
        else:
            show_wifi = mode not in (MODE_UVC, MODE_SETUP)
        if show_wifi:
            self.addr_frame.grid()
            self.wifi_frame.grid()
            self._stat_cells["ip"].grid()
        else:
            self.addr_frame.grid_remove()
            self.wifi_frame.grid_remove()
            self._stat_cells["ip"].grid_remove()
        self.left.grid_rowconfigure(self._wifi_row, weight=1 if show_wifi else 0)
        self.stat_frame.grid_columnconfigure(2, weight=1 if show_wifi else 0)

        if blind:
            self._show_mode_buttons(("blind",))
        elif mode == MODE_UVC:
            self._show_mode_buttons(("wifi",))
        elif mode == MODE_WIFI:
            self._show_mode_buttons(("uvc",))
        elif mode == MODE_SETUP:
            self._show_mode_buttons(("wifi", "uvc"))
        else:
            self._show_mode_buttons(("mode",))

    def _show_mode_buttons(self, keys: tuple[str, ...]) -> None:
        """顶栏只显示需要的模式按钮（SETUP 时两个都显示）。"""
        for key, btn in (("wifi", self.btn_goto_wifi), ("uvc", self.btn_goto_uvc),
                         ("mode", self.btn_mode), ("blind", self.btn_blind)):
            if key in keys:
                btn.pack(side="left", padx=(0, 6))
            else:
                btn.pack_forget()

    def _set_pending(self, zh: str, en: str | None = None):
        """长操作（切换模式 / 重启 / 刷写）期间，状态栏给过渡态，别让用户对着旧值傻等。"""
        en = en or zh

        def apply():
            self._bi_set(self.fields["mode"], zh, en)
            self.fields["mode"].configure(text_color=TH_ACCENT)
            self._bi_set(self.fields["flash"], "…", "…")
            self.fields["flash"].configure(text_color=TH_ACCENT)
            self._bi_set(self.fields["ip"], "…", "…")

        self.ui(apply)

    def _set_field(self, key: str, text: str, color: str | None = None, *, en: str | None = None):
        """单独给某个状态格设过渡文本（如配网时的「连接中…」）。"""
        self._bi_set(self.fields[key], text, en or text)
        if color:
            self.fields[key].configure(text_color=color)

    def do_goto_mode(self, target: str):
        """切到指定模式（含重启 + 等重新枚举）。

        - 开头就把状态栏切成「切换中…」，避免用户以为没反应；
        - 结束（无论成败）**自动刷新设备列表与状态**，不需要用户手点「读取状态」；
        - 特例：从 SETUP 切到 Wi-Fi 时，切完自动开始扫描网络 —— 这正是玩家的下一步。
        """
        port = self._sel_port()
        from_setup = self._current_mode == MODE_SETUP
        label = ("切换到 Wi-Fi 模式", "Switch to Wi-Fi") if target == "wifi" else ("切换到 UVC 模式", "Switch to UVC")
        self._set_pending(f"切换中 → {'Wi-Fi' if target == 'wifi' else 'UVC'}…",
                          f"Switching → {'Wi-Fi' if target == 'wifi' else 'UVC'}…")

        def job():
            try:
                dev = self._dev(port)
                if dev is None:
                    return
                with dev:
                    r = dev.switch_mode(target)
                    self.log(f"switch_mode({target}) -> {r.status} {r.data}")
                    if not r.ok:
                        return
                    dev.restart()
                    self.log("已重启，等待设备重新枚举…", "Rebooted; waiting for device to re-enumerate…")
                    cand = wait_for_device(timeout=30.0, verbose=self.log)
                    if cand:
                        self.log(f"设备回到 {cand.port}（PID 0x{cand.pid:04X}）",
                                   f"Device back on {cand.port} (PID 0x{cand.pid:04X})")
                        if target == "wifi":
                            self.log("现在是 Wi-Fi 模式 —— 可直接用 webflasher 刷固件",
                                      "Now in Wi-Fi mode — you can flash with the webflasher")
                            if from_setup:
                                self._auto_scan_after = True
                                self.log("读完状态后自动扫描附近网络…", "Will scan nearby networks after reading status…")
                    else:
                        self.log("等待超时 —— 请点「刷新设备」确认", "Timed out — click «Refresh» to confirm")
            finally:
                self.ui(lambda: self.after(600, self.refresh_devices))

        self._task(label, job)

    def do_blind_switch(self):
        """盲发切 Wi-Fi：设备「只收不发」时，写命令**不等响应**，靠 USB 端口变化判定是否生效。

        实测依据：UVC 模式下设备可能命令照做、但响应回不来 —— 常规 switch_mode 只会超时报错，
        盲发 + 轮询端口（8000 消失 + 1001 出现）才是有效判据。
        """
        port = self._sel_port()
        self._set_pending("盲发切换中…", "Blind switching…")

        def job():
            try:
                self.log(f"向 {port} 盲发 switch_mode(wifi) —— 不等响应，改看端口是否重新枚举…",
                         f"Blind-sending switch_mode(wifi) to {port} — not waiting for a reply; watching for port re-enumeration…")
                ok, msg = blind_switch(port, "wifi", verbose=self.log)
                self.log(("✅ " if ok else "✗ ") + msg, ("✅ " if ok else "✗ ") + _tr_generic(msg))
                if ok:
                    self.log("设备已回到 1001 形态 —— 之后读取状态 / 配网 / 刷写都正常",
                              "Device is back in 1001 form — read status / Wi-Fi setup / flashing all work now")
            finally:
                self.ui(lambda: self.after(1500, self.refresh_devices))

        self._task(("盲发切换", "Blind switch"), job)

    def do_apply_camera(self):
        """把「画面旋转 180°」+「传感器帧率」一起写入设备（update_camera）→ 重启生效。

        两个字段同一条 update_camera 提交（用户要求：不能一改某项就自动切换）。
        vflip/href 都置 1 = 旋转 180°；fll = OV2640 帧长寄存器（真实帧周期，不改 xclk，不用刷固件）
        """
        preset = {lab: (fll, fps) for lab, fll, fps in FPS_PRESETS}
        label = self.fps_var.get()
        if label not in preset:
            self.log(f"当前帧率档位 {label!r} 不是预设值 —— 只能选 60 fps / 50 fps",
                         f"Frame rate {label!r} is not a preset — choose 60 fps / 50 fps")
            return
        fll, fps = preset[label]
        val = 1 if self.chk_flip.get() else 0
        port = self._sel_port()
        pid = next((c.pid for c in self.candidates if c.port.upper() == port.upper()), PID_SERIAL_JTAG)
        self._set_pending("应用画面设置…", "Applying camera settings…")

        def job():
            try:
                dev = self._dev(port)
                if dev is None:
                    return
                with dev:
                    r = dev._cmd("update_camera",
                                 {"vflip": val, "href": val, "fll": fll, "flh": 0, "fps": fps})
                    self.log(f"update_camera(vflip={val}, href={val}, fll={fll}, fps={fps}) -> {r.status} {r.data}")
                    if not r.ok:
                        return
                    r2 = dev.restart()
                    self.log(f"restart_device -> {r2.status}")
                self.log("已重启，等待设备回来…", "Rebooted; waiting for device…")
                cand = wait_for_device(pid=pid, timeout=30.0, verbose=self.log)
                if cand:
                    self.log(f"画面设置已应用：旋转180° {'开' if val else '关'} / {label}（fll={fll}）",
                              f"Camera settings applied: rotate 180° {'on' if val else 'off'} / {label} (fll={fll})")
            finally:
                self.ui(lambda: self.after(800, self.refresh_devices))

        self._task(("应用画面设置", "Apply camera settings"), job)

    # ---------------------------------------------------------------- 配网
    def do_scan(self):
        port = self._sel_port()

        def job():
            dev = self._dev(port)
            if dev is None:
                return
            if dev.is_uvc_usb:
                self.log("UVC 模式下扫描响应会被截断（CDC 256B 上限）→ 先切到 WiFi/SETUP 模式再看",
                         "Scan responses get truncated in UVC mode (256 B CDC limit) — switch to WiFi/SETUP mode first")
                return
            self.log("扫描中（约 20 秒，设备会短暂切到 APSTA）…",
                     "Scanning (about 20 s; device briefly switches to APSTA)…")
            with dev:
                nets = dev.scan(20000)
            self._scan_nets = list(nets)
            self.ui(self._fill_nets)
            self.log(f"发现 {len(nets)} 个网络", f"Found {len(nets)} networks")
            weak = [n for n in nets if isinstance(n.get("rssi"), int) and n["rssi"] < -85]
            if weak and len(weak) == len(nets):
                self.log("提示：所有网络信号都弱于 -85 dBm，检查天线或靠近路由器",
                         "Hint: all networks are weaker than -85 dBm — check the antenna or move closer to the router")

        self._task(("扫描网络", "Scan networks"), job)

    def toggle_pwd_visible(self):
        """密码框后面的小眼睛：明文 / 密文切换（方便确认密码有没有输错）。"""
        hidden = bool(self.ent_pwd.cget("show"))
        self.ent_pwd.configure(show="" if hidden else "•")
        self.btn_eye.configure(text="🙈" if hidden else "👁")

    def do_provision(self):
        ssid = self.ssid_var.get().strip()
        pwd = self.pwd_var.get()
        port = self._sel_port()
        self._set_field("ip", "连接中…", TH_ACCENT, en="Connecting…")

        def job():
            try:
                if not ssid:
                    self.log("请先选择或填写 SSID", "Pick or enter an SSID first")
                    return
                dev = self._dev(port)
                if dev is None:
                    return
                with dev:
                    st = dev.provision(ssid, pwd, verbose=self.log)
                if st.get("ip_address"):
                    self.log(f"成功：IP {st['ip_address']}", f"Success: IP {st['ip_address']}")
                    self.log("提示：可顺手用上方「自定义设备名」给这台设备起个名字，PPFT 里用 名字.local 访问更稳",
                              "Hint: name this device via «Custom name (mDNS)» above — name.local is more stable in PPFT")
                    if self._current_mode == MODE_SETUP:
                        self.log("⚠ 当前还是 SETUP 模式 —— 这个模式不输出相机流（80 端口连不上）。",
                                      "⚠ Still in SETUP mode — no camera stream in this mode (port 80 unreachable).")
                        self.log("   点顶部「切换到 Wi-Fi 模式」，重启后 http://<IP>/ 才有画面",
                                      "   Click «Switch to Wi-Fi» at the top; http://<IP>/ works after reboot")
                else:
                    self.log("未拿到 IP —— 检查密码或信号，可重试", "No IP received — check the password or signal and retry")
            finally:
                # 配网后自动刷新状态栏（IP / 地址），不需要用户再点「读取状态」
                self.ui(lambda: self.after(900, self.do_status))

        self._task((f"配网 {ssid}", f"Wi-Fi setup {ssid}"), job)


    # ---------------------------------------------------------------- 刷写
    def do_load_firmware(self):
        """检查更新：拉默认 webflasher 列表；web 固件版本 > 设备当前固件 → 提示更新。"""
        url = flasher.DEFAULT_PAGE

        def job():
            self.log(f"检查更新：{url}", f"Checking for updates: {url}")

            def _fallback(u: str, _errs: list[str]) -> None:
                self.log(f"主站连不上，自动切备用站：{u}",
                         f"Primary site unreachable — switching to backup: {u}")

            opts = flasher.list_firmware(on_fallback=_fallback)
            if opts and opts[0].manifest_url.startswith(flasher.BACKUP_PAGE):
                self.log(f"已使用备用站：{flasher.BACKUP_PAGE}",
                         f"Using backup site: {flasher.BACKUP_PAGE}")
            self._fw_opts = opts
            self.log(f"共 {len(opts)} 个可选固件", f"{len(opts)} firmware option(s) available")
            for o in opts:
                self.log(f"  · {o.title} — {o.describe()}", f"  · {o.title} — {_tr_generic(o.describe())}")

            # 设备当前固件版本：优先用 do_status 读到的；没有就现场读一次 who_am_i
            cur_fw = self._current_fw
            if not cur_fw:
                try:
                    dev = self._dev(self._sel_port())
                    if dev is not None:
                        with dev:
                            r = dev.who_am_i()
                            if r.ok and isinstance(r.data, dict):
                                cur_fw = str(r.data.get("version", "") or "")
                                self._current_fw = cur_fw
                except Exception:
                    cur_fw = ""

            newest = max(opts, key=lambda o: _ver_tuple(o.version)) if opts else None
            if newest is not None and has_update(cur_fw, newest.version):
                self._update_info = (newest.version, cur_fw)
                self.log(f"发现新固件 v{newest.version}（当前 v{cur_fw}）—— 可点「刷写」更新",
                         f"New firmware v{newest.version} (current v{cur_fw}) — click Flash to update")
            else:
                self._update_info = None
                if cur_fw:
                    self.log(f"当前固件 v{cur_fw} 已是最新", f"Firmware v{cur_fw} is up to date")
            self.ui(self._render_update_hint)

            def build():
                # 彻底清掉上一次的选项行（整个容器），避免重复点「检查更新」后按钮堆积
                for w in self.fw_opts_frame.winfo_children():
                    w.destroy()
                self._fw_rows = []
                for i, o in enumerate(opts):
                    r = ctk.CTkFrame(self.fw_opts_frame, fg_color="transparent")
                    r.pack(fill="x", pady=3)
                    self._reg(ctk.CTkButton(r, text="刷写", width=56,
                                            command=lambda idx=i: self.do_flash(idx), **BTN_OK),
                              "刷写", "Flash").pack(side="left", padx=(0, 8))
                    # 文字竖排两行 + 限宽换行：固件名很长也不许把右栏撑宽（否则挤掉左侧模块）
                    col = ctk.CTkFrame(r, fg_color="transparent")
                    col.pack(side="left", fill="x", expand=True)
                    ctk.CTkLabel(col, text=o.title, font=UI_FONT_DESC, anchor="w",
                                 justify="left", wraplength=270).pack(anchor="w")
                    ctk.CTkLabel(col, text=f"v{o.version} · {o.chip} · {o.app_bin}",
                                 font=UI_FONT_MINI, text_color=TH_MUTED, anchor="w",
                                 justify="left", wraplength=270).pack(anchor="w")
                    self._fw_rows.append(r)   # 记账（否则下次清理时找不到这些行）

            self.ui(build)

        self._task(("检查更新", "Check for updates"), job)

    def _set_progress(self, pct: float):
        def apply():
            self.fw_progress.set(max(0.0, min(1.0, pct / 100.0)))
            self.fw_pct.configure(text=f"{int(pct)}%")

        self.ui(apply)

    def do_flash(self, idx: int):
        if not (0 <= idx < len(self._fw_opts)):
            self.log("固件列表还没拉取，先点「检查更新」", "Firmware list not loaded yet — click «Check for updates» first")
            return
        opt = self._fw_opts[idx]
        port = self._sel_port()
        erase = bool(self.chk_erase.get())
        self._set_pending("刷写中…", "Flashing…")

        def job():
            try:
                dev = self._dev(port)
                if dev is None:
                    return
                if not dev.flashable:
                    self.log("当前是 UVC 模式（USB 形态不对）—— 刷不了固件",
                                  "Device is in UVC mode (wrong USB form) — cannot flash")
                    self.log("先用顶部「切换 Wi-Fi 模式」，等设备重启回来再刷",
                                  "Use «Switch to Wi-Fi» at the top first; flash after the device is back")
                    return
                self.log(f"开始刷写：{opt.title}", f"Flashing: {opt.title}")
                self.log(f"  {opt.describe()}", f"  {_tr_generic(opt.describe())}")
                if erase:
                    self.log("已勾选擦除：会先 erase-flash —— 设备上的 WiFi 配置/设备名会丢失",
                                      "Erase is checked: erase-flash runs first — saved Wi-Fi config and device name will be lost")
                parts = flasher.download_parts(opt, progress=self.log)
                self._set_progress(0)
                flasher.flash_device(port, opt, parts, chip=opt.chip or "esp32s3", erase=erase,
                                     on_line=self.log, on_progress=self._set_progress)
                self._set_progress(100)
                self.log("刷写完成，等待设备重新枚举…", "Flashing done; waiting for device to re-enumerate…")
                cand = wait_for_device(timeout=30.0, verbose=self.log)
                if cand:
                    self.log(f"设备回来了：{cand.port}（PID 0x{cand.pid:04X}）",
                                   f"Device is back: {cand.port} (PID 0x{cand.pid:04X})")
                self.log("如需要，用上方「WiFi 配网」重新联网", "If needed, reconnect Wi-Fi with «Wi-Fi setup» above")
            finally:
                # 刷完（无论成败）自动刷新设备与状态栏
                self.ui(lambda: self.after(1500, self.refresh_devices))

        self._task((f"刷写 {opt.title}", f"Flash {opt.title}"), job)


def _ensure_stdio() -> None:
    """冻结的 windowed exe 里 sys.stdout/stderr 可能是 None。

    父进程用管道接我们（--esptool 子进程）时，取回 OS 标准句柄并接上，
    否则 esptool 的日志/进度全部丢失。
    """
    if sys.stdout is not None and sys.stderr is not None:
        return
    try:
        import ctypes
        import msvcrt
        import os
        for name, std_id in (("stdout", -11), ("stderr", -12)):
            if getattr(sys, name) is not None:
                continue
            h = ctypes.windll.kernel32.GetStdHandle(std_id)
            if not h or h == -1:
                continue
            fd = msvcrt.open_osfhandle(h, os.O_WRONLY | os.O_TEXT)
            setattr(sys, name, open(fd, "w", encoding="utf-8", errors="replace", buffering=1))
    except Exception:
        pass


def _run_esptool(argv: list[str]) -> int:
    """冻结版工人模式：esptool 以模块形式打进包，进程内执行。"""
    _ensure_stdio()
    try:
        import esptool
    except Exception as e:  # pragma: no cover
        print(f"esptool unavailable: {e}", file=sys.stderr)
        return 2
    try:
        esptool.main(argv)
        return 0
    except SystemExit as e:
        return int(e.code or 0)


def main():
    if "--esptool" in sys.argv:
        return _run_esptool(sys.argv[sys.argv.index("--esptool") + 1:])
    smoke = "--smoke" in sys.argv
    app = App(smoke=smoke)
    if smoke:
        app.after(1600, lambda: None)
    app.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
