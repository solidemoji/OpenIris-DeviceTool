"""命令行入口：python -m oi <子命令>"""
from __future__ import annotations

import argparse
import json
import sys

from .constants import PID_SERIAL_JTAG, PID_UVC_CDC
from .device import OpenIrisDevice, wait_for_device
from .transport import TransportError, list_candidates, probe_port

try:  # 让中文在 PowerShell 下正常输出
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass


def _print(obj):
    if isinstance(obj, (dict, list)):
        print(json.dumps(obj, ensure_ascii=False, indent=2))
    else:
        print(obj)


def _pick_port(explicit: str | None, *, mode: str = "any") -> tuple[str, int]:
    cands = list_candidates()
    if explicit:
        for c in cands:
            if c.port.upper() == explicit.upper():
                return c.port, c.pid
        return explicit, PID_UVC_CDC if mode == "uvc" else PID_SERIAL_JTAG
    if not cands:
        raise SystemExit("未发现在线 OpenIris 设备（VID 303A）")
    want = {"uvc": PID_UVC_CDC, "flashable": PID_SERIAL_JTAG}.get(mode)
    ordered = [c for c in cands if want is None or c.pid == want] or cands
    c = ordered[0]
    print(f"[自动选择] {c.port}  PID=0x{c.pid:04X}  形态={c.usb_mode}  SN={c.serial_number}")
    return c.port, c.pid


# --------------------------------------------------------------------- 子命令
def cmd_list(args):
    cands = list_candidates()
    if not cands:
        print("未发现在线 OpenIris 设备")
        return 0
    if args.probe:
        print(f"{'端口':<10}{'PID':<10}{'判定':<18}{'探测结果'}")
        for c in cands:
            ok, msg = probe_port(c.port, c.pid)
            if ok:
                verdict = "OpenIris"
            elif c.pid == PID_SERIAL_JTAG:
                verdict = "固件未知(可救援)"
            else:
                # 8000 形态刷不了固件，且「无响应」多为设备忙/流被占用 —— 别用救援语境的措辞
                verdict = "UVC·无响应"
            print(f"{c.port:<10}0x{c.pid:04X}  {verdict:<18}{msg}")
        return 0
    print(f"{'端口':<10}{'PID':<10}{'USB形态':<12}{'可刷写':<8}{'序列号'}")
    for c in cands:
        print(f"{c.port:<10}0x{c.pid:04X}  {c.usb_mode:<12}{'是' if c.flashable else '否':<8}{c.serial_number}")
    return 0


def cmd_status(args):
    port, pid = _pick_port(args.port)
    with OpenIrisDevice(port, pid) as dev:
        s = dev.snapshot()
    if not s.reachable:
        print("设备不可达：" + "; ".join(s.errors))
        return 1
    _print(
        {
            "端口": s.port,
            "USB形态": "UVC(303A:8000)" if s.pid == PID_UVC_CDC else "Serial-JTAG(303A:1001)",
            "当前模式": s.mode_name,
            "板子": s.board,
            "固件": s.firmware,
            "序列号": s.serial_no,
            "MAC": s.mac,
            "设备名(mDNS)": s.mdns_name or "—",
            "可用地址": s.addresses or "—",
            "WiFi": s.wifi,
            "可刷写": s.flashable,
            "错误": s.errors,
        }
    )
    return 0


def cmd_hostname(args):
    port, pid = _pick_port(args.port)
    if not args.set:
        with OpenIrisDevice(port, pid) as dev:
            r = dev.get_mdns_name()
            cur = r.data.get("hostname") if isinstance(r.data, dict) else r.data
        print(f"当前设备名: {cur}")
        print(f"访问地址:   {cur}.local   （以及其当前 IP）")
        return 0

    name = args.set.strip()
    with OpenIrisDevice(port, pid) as dev:
        ip = dev.apply_mdns(name, restart=not args.no_restart,
                            verbose=lambda m: print(f"  {m}"))
    print(f"设备名已设为 {name}；地址 {name}.local" + (f" -> {ip}" if ip else "（尚未解析到，稍等再试）"))
    return 0


def cmd_scan(args):
    port, pid = _pick_port(args.port, mode="flashable")
    with OpenIrisDevice(port, pid, timeout=5) as dev:
        nets = dev.scan(args.timeout)
    print(f"发现 {len(nets)} 个网络（按信号排序）")
    print(f"{'SSID':<32}{'RSSI':>6}{'信道':>6}  {'MAC':<18}加密")
    for n in nets:
        print(f"{str(n.get('ssid')):<32}{n.get('rssi', ''):>6}{n.get('channel', ''):>6}  {n.get('mac_address', ''):<18}{n.get('auth_mode', '')}")
    return 0


def cmd_wifi(args):
    port, pid = _pick_port(args.port, mode="flashable")
    with OpenIrisDevice(port, pid, timeout=5) as dev:
        st = dev.provision(args.ssid, args.password, verbose=lambda m: print(f"  {m}"))
    print("配网完成" if st.get("ip_address") else "已写入但未拿到 IP，请检查密码/信号")
    _print(st)
    return 0 if st.get("ip_address") else 1


def cmd_mode(args):
    port, pid = _pick_port(args.port)
    with OpenIrisDevice(port, pid) as dev:
        r = dev.switch_mode(args.mode)
        print(f"switch_mode({args.mode}) -> {r.status} {r.data}")
        if not r.ok:
            return 1
        if args.restart:
            dev.restart()
            print("已请求重启，等待设备回来…")
            cand = wait_for_device(pid=PID_SERIAL_JTAG, timeout=args.wait)
            print(f"-> {cand.port} (PID 0x{cand.pid:04X})" if cand else "-> 等待超时")
    return 0


_FPS_PRESETS = {"60": (38, 60), "50": (112, 50)}


def cmd_fps(args):
    """设置传感器帧率档位：fll（+ UVC 描述符上报的 fps）写 NVS → 重启生效（不改 xclk）。"""
    fps = None
    if args.fll is not None:
        fll = args.fll
    elif args.rate in _FPS_PRESETS:
        fll, fps = _FPS_PRESETS[args.rate]
    else:
        raise SystemExit("fps 需要 50 / 60（或 --fll N 自定义）")
    payload = {"fll": fll, "flh": 0}
    if fps is not None:
        payload["fps"] = fps
    port, pid = _pick_port(args.port)
    with OpenIrisDevice(port, pid) as dev:
        r = dev._cmd("update_camera", payload)
        print(f"update_camera({payload}) -> {r.status} {r.data}")
        if not r.ok:
            return 1
        dev.restart()
        print("已请求重启，等待设备回来…")
        cand = wait_for_device(pid=pid, timeout=args.wait)
        print(f"-> {cand.port} (PID 0x{cand.pid:04X})" if cand else "-> 等待超时")
    return 0


def cmd_make_flashable(args):
    port, pid = _pick_port(args.port)
    with OpenIrisDevice(port, pid) as dev:
        cand, msg = dev.make_flashable(args.target, verbose=lambda m: print(f"  {m}"), wait=args.wait)
    print(msg)
    if cand:
        print(f"设备现在在 {cand.port} —— 可以打开 webflasher / esptool 刷写")
    return 0 if (cand or pid == PID_SERIAL_JTAG) else 1


def cmd_flash(args):
    from . import flasher

    source = args.source or flasher.DEFAULT_PAGE
    if args.list:
        opts = flasher.list_firmware(source)
        for i, o in enumerate(opts):
            print(f"[{i}] {o.title}\n     {o.describe()}")
        return 0

    port = args.port
    if not port:
        cands = [c for c in list_candidates() if c.pid == PID_SERIAL_JTAG]
        if not cands:
            raise SystemExit("没有处于可刷写形态（303A:1001）的设备")
        port = cands[0].port
        print(f"[自动选择] {port}")

    opts = flasher.list_firmware(source)
    if args.match:
        m = args.match.lower()
        pick = [o for o in opts if m in o.title.lower() or m in o.app_bin.lower()]
        if not pick:
            raise SystemExit(f"没有匹配 {args.match!r} 的固件（可用：{[o.title for o in opts]}）")
        opt = pick[0]
    else:
        opt = opts[args.index]

    print(f"刷写目标：{opt.title}")
    print(f"  {opt.describe()}")
    print(f"  端口 {port}  擦除={'是' if args.erase else '否'}")
    parts = flasher.download_parts(opt, progress=lambda m: print(f"  {m}"))
    last = {"p": -1}

    def prog(p):
        if p != last["p"]:
            last["p"] = p
            print(f"  进度 {p}%", flush=True)

    flasher.flash_device(port, opt, parts, chip=opt.chip or "esp32s3", erase=args.erase,
                         on_line=lambda m: print(f"  {m}"), on_progress=prog)
    print("刷写完成，等待设备重新枚举…")
    cand = wait_for_device(timeout=40.0, verbose=lambda m: print(f"  {m}"))
    if cand:
        print(f"设备回来了：{cand.port}（PID 0x{cand.pid:04X}）")
    else:
        print("等待超时 —— 手动确认设备状态")
    return 0


def cmd_blind_switch(args):
    """盲发切模式：设备「只收不发」时用，靠 USB 端口变化判定是否生效。"""
    from .device import blind_switch

    ok, msg = blind_switch(args.port, args.mode, poll_seconds=args.poll,
                           verbose=lambda m: print(f"  {m}"))
    print(("✅ " if ok else "✗ ") + msg)
    return 0 if ok else 1


def cmd_http(args):
    """走 HTTP:81 通道读状态/切模式（设备已联网时用）。"""
    from .transport import HttpTransport

    t = HttpTransport(args.host, args.port81, timeout=5.0)
    for name in (args.cmd or ["ping", "get_config", "get_mdns_name"]):
        try:
            r = t.command(name)
            print(f"{name}: {r.status} {str(r.data)[:300]}")
        except TransportError as e:
            print(f"{name}: 失败 {e}")
    return 0


def build_parser():
    p = argparse.ArgumentParser(prog="oi", description="OpenIris 设备工具（配网 / 模式切换）")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("list", help="列出在线设备")
    sp.add_argument("--probe", action="store_true", help="逐个打开验证（会占用端口）")
    sp.set_defaults(func=cmd_list)

    sp = sub.add_parser("status", help="读取设备状态")
    sp.add_argument("--port")
    sp.set_defaults(func=cmd_status)

    sp = sub.add_parser("hostname", help="查看/设置设备名（mDNS，XXXX.local）")
    sp.add_argument("--set", help="新设备名，如 ppft-eye")
    sp.add_argument("--no-restart", action="store_true", help="只写入，不重启")
    sp.add_argument("--port")
    sp.set_defaults(func=cmd_hostname)

    sp = sub.add_parser("scan", help="扫描附近 WiFi（需 1001 形态）")
    sp.add_argument("--port")
    sp.add_argument("--timeout", type=int, default=12000, help="扫描超时 ms")
    sp.set_defaults(func=cmd_scan)

    sp = sub.add_parser("wifi", help="配置 WiFi 并连接")
    sp.add_argument("--port")
    sp.add_argument("--ssid", required=True)
    sp.add_argument("--password", default="")
    sp.set_defaults(func=cmd_wifi)

    sp = sub.add_parser("mode", help="切换模式")
    sp.add_argument("mode", choices=["setup", "uvc", "wifi"])
    sp.add_argument("--port")
    sp.add_argument("--restart", action="store_true", help="切换后立刻重启")
    sp.add_argument("--wait", type=float, default=30.0)
    sp.set_defaults(func=cmd_mode)

    sp = sub.add_parser("fps", help="设置传感器帧率档位（OV2640 帧长 fll，不用刷固件）")
    sp.add_argument("rate", nargs="?", choices=["60", "50"], help="60 / 50 fps")
    sp.add_argument("--fll", type=int, default=None, help="自定义 fll（0-255，每 1 = 加 1 行）")
    sp.add_argument("--port")
    sp.add_argument("--wait", type=float, default=30.0)
    sp.set_defaults(func=cmd_fps)

    sp = sub.add_parser("make-flashable", help="切到可刷写状态（UVC -> WiFi/SETUP）")
    sp.add_argument("--port")
    sp.add_argument("--target", choices=["wifi", "setup"], default="wifi")
    sp.add_argument("--wait", type=float, default=30.0)
    sp.set_defaults(func=cmd_make_flashable)

    sp = sub.add_parser("flash", help="从 webflasher 拉固件并用 esptool 刷写")
    sp.add_argument("--list", action="store_true", help="只列出可选固件")
    sp.add_argument("--source", default=None, help="webflasher 页面地址")
    sp.add_argument("--index", type=int, default=0, help="选项序号（--list 可看）")
    sp.add_argument("--match", help="按关键词挑固件（如 60hz / lighthouse）")
    sp.add_argument("--erase", action="store_true", help="先完全擦除（会清掉 NVS 配置）")
    sp.add_argument("--port")
    sp.set_defaults(func=cmd_flash)

    sp = sub.add_parser("blind-switch", help="盲发切模式（设备「只收不发」时用；按端口变化判定）")
    sp.add_argument("--port", required=True)
    sp.add_argument("--mode", choices=["wifi", "uvc", "setup"], default="wifi")
    sp.add_argument("--poll", type=float, default=80.0, help="轮询新端口出现的秒数（设备重启后枚举可能较慢）")
    sp.set_defaults(func=cmd_blind_switch)

    sp = sub.add_parser("http", help="走 HTTP:81 读设备信息（需已联网）")
    sp.add_argument("--host", required=True)
    sp.add_argument("--port81", type=int, default=81)
    sp.add_argument("--cmd", action="append", help="命令名，可重复；默认 ping/get_config/get_mdns_name")
    sp.set_defaults(func=cmd_http)
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except TransportError as e:
        print(f"错误：{e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
