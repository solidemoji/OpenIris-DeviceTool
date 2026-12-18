"""GUI headless 验证：不点鼠标直接驱动 App 的方法。

分两部分：
  A. 纯 UI 逻辑（不依赖设备）：模式 -> 按钮文案 / 模块显隐
  B. 需要设备的路径：下拉标签->端口号解析、do_status 实际读取
     （设备不在线时自动跳过）
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# 自检隔离：LOCALAPPDATA 指到临时目录 —— 不读/不写用户真实 ui.json（语言选择）
# 也不受用户当前语言影响（固定中文默认）
import tempfile
_TMP_LOCAL = os.path.join(tempfile.gettempdir(), "oidt_gui_flow_test")
os.makedirs(_TMP_LOCAL, exist_ok=True)
os.environ["LOCALAPPDATA"] = _TMP_LOCAL

import app as appmod
from oi.constants import MODE_SETUP, MODE_UVC, MODE_WIFI
from oi.device import valid_mdns_name

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

fails = []
def wait_idle(quiet=1.2, timeout=60.0):
    """等到「没任务在跑 + UI/日志队列都空」并稳定 quiet 秒。

    光看 busy 不够：refresh_devices 结束后还会 after(300, do_status)，
    那个 do_status 会在稍后才开跑并覆盖 UI —— 必须等到真正静默。
    """
    t0 = time.time()
    ok_since = None
    while time.time() - t0 < timeout:
        a.update()
        time.sleep(0.05)
        if (not a.busy) and a._ui_q.empty() and a.q.empty():
            ok_since = ok_since if ok_since else time.time()
            if time.time() - ok_since >= quiet:
                return True
        else:
            ok_since = None
    return False


a = appmod.App(smoke=False)
a.withdraw()
wait_idle(1.5)
print(f"（初始化完成：设备 {list(a._label_map)}）")


def visible(w):
    return bool(w.grid_info())


# ---------------------------------------------------------------- A. 纯 UI 逻辑
print("\n=== A0. 布局：模式按钮在设备下拉框下方 + 按钮不重复 ===")


def count_btn(widget, text):
    """递归数某个文本的按钮出现几次（防布局改动后遗留重复控件）。"""
    n = 0
    for ch in widget.winfo_children():
        try:
            if isinstance(ch, appmod.ctk.CTkButton) and text in str(ch.cget("text")):
                n += 1
        except Exception:
            pass
        n += count_btn(ch, text)
    return n


for _lbl in ("刷新设备", "读取状态", "切换模式", "检查更新", "扫描网络", "配网并连接"):
    _n = count_btn(a, _lbl)
    print(f"  按钮「{_lbl}」数量 = {_n}  (期望 1)")
    if _n != 1:
        fails.append(f"按钮「{_lbl}」应只有 1 个，实为 {_n}")

gi = a.modes_frame.grid_info()
print(f"  模式按钮容器: row={gi.get('row')} column={gi.get('column')} "
      f"columnspan={gi.get('columnspan')}  (期望 row=1, 即在设备行下方)")
if int(gi.get("row", -1)) != 1:
    fails.append("模式切换按钮应在设备下拉框下方（row=1）")
dgi = a.dev_menu.grid_info()
print(f"  设备下拉框:   row={dgi.get('row')} column={dgi.get('column')} sticky={dgi.get('sticky')}"
      f"  (期望 row=0 且粘住拉伸)")
if int(dgi.get("row", -1)) != 0:
    fails.append("设备下拉框应仍在第一行")
# 左对齐：按钮容器与设备下拉框在同一列
if int(gi.get("column", -1)) != int(dgi.get("column", -2)):
    fails.append(f"模式按钮应与设备下拉框左对齐（同列），"
                 f"实为 column {gi.get('column')} vs {dgi.get('column')}")
else:
    print(f"  左对齐 OK：按钮容器与下拉框同在 column={gi.get('column')}")

print("\n=== A. 模式 -> 界面联动（不需要设备）===")


def btn_shown(b):
    """pack 过的按钮才可见（pack_forget 后 winfo_manager() 为 ''）。"""
    return bool(b.winfo_manager())


cases = [
    # (模式, 名称, 期望可见的顶栏按钮, 期望 WiFi 配网/地址区可见)
    (MODE_UVC, "UVC", ("wifi",), False),
    (MODE_WIFI, "WiFi", ("uvc",), True),
    (MODE_SETUP, "Setup", ("wifi", "uvc"), False),   # 两个按钮都给，但不显示配网区
    (-1, "未知", ("mode",), True),                    # 读不到状态时全显示，便于自救
]
for mode, name, want_btns, want_vis in cases:
    a._apply_mode_visibility(mode)
    a.update()
    shown = tuple(k for k, b in (("wifi", a.btn_goto_wifi), ("uvc", a.btn_goto_uvc),
                                 ("mode", a.btn_mode)) if btn_shown(b))
    vis = {"设备地址区": visible(a.addr_frame), "配网区": visible(a.wifi_frame),
           "地址格": visible(a._stat_cells["ip"])}
    ok = shown == want_btns and all(v == want_vis for v in vis.values())
    print(f"  mode={name:6s} 顶栏按钮={shown} 可见={vis}  {'OK' if ok else '不一致!'}")
    if shown != want_btns:
        fails.append(f"mode={name} 顶栏按钮应为 {want_btns}，实为 {shown}")
    for k, v in vis.items():
        if v != want_vis:
            fails.append(f"mode={name} {k} 可见性应为 {want_vis}，实为 {v}")

print("\n=== A1b. UVC 无响应设备：只给「盲发切 Wi-Fi」按钮 ===")
a._apply_mode_visibility(-1, wifi_available=False, blind=True)
a.update()
shown = tuple(k for k, b in (("wifi", a.btn_goto_wifi), ("uvc", a.btn_goto_uvc),
                             ("mode", a.btn_mode), ("blind", a.btn_blind)) if btn_shown(b))
print(f"  blind=True 顶栏按钮={shown} 配网区可见={bool(a.wifi_frame.grid_info())}")
if shown != ("blind",):
    fails.append(f"盲发场景顶栏应只有 blind 按钮，实为 {shown}")
if a.wifi_frame.grid_info():
    fails.append("盲发场景不应显示配网区")

print("\n=== A1c. 刷新后选中哪个端口（pick_port；用户要求别总跳到端口号最大的）===")
_port_cases = [
    ("COM580", ["COM347", "COM580", "COM176"], {"COM347", "COM580", "COM176"}, "COM580",
     "普通刷新：原端口还在 → 保持选中"),
    ("COM580", ["COM347", "COM176"], {"COM580", "COM176"}, "COM347",
     "切模式/刷写后：原端口消失 → 选新出现的"),
    ("COM580", ["COM347", "COM176"], set(), "COM347",
     "首次刷新（无历史）→ 列表第一个"),
    ("", ["COM580", "COM347"], {"COM580", "COM347"}, "COM580",
     "从未选中 → 列表第一个"),
    ("COM580", [], {"COM580"}, "",
     "设备全掉线 → 空串"),
]
for _prev, _ports, _last, _want, _desc in _port_cases:
    _got = appmod.pick_port(_prev, _ports, _last)
    _ok = _got == _want
    print(f"  {_desc}\n     prev={_prev!r} ports={_ports} last={sorted(_last)}"
          f" -> {_got!r} (期望 {_want!r}) {'OK' if _ok else '不一致!'}")
    if not _ok:
        fails.append(f"pick_port({_prev}, {_ports}) 应为 {_want}，实为 {_got}")

print("\n=== A1d. 画面旋转 180° 选项（_flip_on + 勾选框）===")
for _cam, _want in (({"vflip": 1, "href": 1}, True), ({"vflip": 1, "href": 0}, False),
                    ({"vflip": 0, "href": 0}, False), ({"vflip": "1", "href": "1"}, True),
                    ({}, False)):
    _got = appmod._flip_on(_cam)
    print(f"  _flip_on({_cam}) = {_got} (期望 {_want}) {'OK' if _got == _want else '不一致!'}")
    if _got != _want:
        fails.append(f"_flip_on({_cam}) 应为 {_want}，实为 {_got}")
if not hasattr(a, "chk_flip"):
    fails.append("缺 chk_flip 勾选框")
else:
    a.chk_flip.select()
    a.update()
    _sel = bool(a.chk_flip.get())
    a.chk_flip.deselect()
    a.update()
    _unsel = bool(a.chk_flip.get())
    print(f"  勾选框 select/deselect: {_sel} -> {_unsel}")
    if not (_sel and not _unsel):
        fails.append("chk_flip select/deselect 异常")

print("\n=== A1e. 传感器帧率档位（_fll_label + 下拉）===")
for _fll, _want in ((38, "60 fps"), (112, "50 fps"), ("112", "50 fps"), (0, "fll=0"), (48, "fll=48"), (None, "")):
    _got = appmod._fll_label(_fll)
    print(f"  _fll_label({_fll!r}) = {_got!r} (期望 {_want!r}) {'OK' if _got == _want else '不一致!'}")
    if _got != _want:
        fails.append(f"_fll_label({_fll!r}) 应为 {_want!r}，实为 {_got!r}")
if not hasattr(a, "fps_menu"):
    fails.append("缺 fps_menu 下拉")
else:
    _vals = list(a.fps_menu.cget("values"))
    print(f"  下拉档位: {_vals}")
    if _vals[:2] != ["60 fps", "50 fps"]:
        fails.append(f"fps 档位应为 ['60 fps','50 fps']，实为 {_vals}")
    if not hasattr(a, "do_apply_camera"):
        fails.append("缺 do_apply_camera 方法")
    if not hasattr(a, "btn_apply_cam"):
        fails.append("缺 btn_apply_cam 按钮")
    else:
        import inspect as _inspect
        _src = _inspect.getsource(appmod.App.do_apply_camera)
        if '"fll"' not in _src or '"vflip"' not in _src:
            fails.append("do_apply_camera 应同时提交 vflip/href 与 fll")
    a.fps_var.set("50 fps")
    a.update()
    if a.fps_var.get() != "50 fps":
        fails.append("fps_var 设置异常")

print("\n=== A1f. 检查更新：版本比较 / 地址已隐藏 ===")
for _cur, _av, _want in (("1.0.2", "1.1.0", True), ("1.1.0", "1.1.0", False), ("1.1.0", "1.0.2", False),
                         ("", "1.1.0", False), ("1.0.2", "", False), ("0.9.9", "1.0.0", True)):
    _got = appmod.has_update(_cur, _av)
    print(f"  has_update({_cur!r}, {_av!r}) = {_got} (期望 {_want}) {'OK' if _got == _want else '不一致!'}")
    if _got != _want:
        fails.append(f"has_update({_cur!r},{_av!r}) 应为 {_want}")
if hasattr(a, "fw_url_var"):
    fails.append("固件地址输入框应已隐藏（fw_url_var 仍存在）")
if not hasattr(a, "lbl_update"):
    fails.append("缺 lbl_update 更新提示标签")
if getattr(a, "btn_fw_load", None) is None or str(a.btn_fw_load.cget("text")) != "检查更新":
    fails.append("固件列表按钮应改名为「检查更新」")

print("\n=== A1g. 检查更新：主站连不上 → 自动切备用站（Netlify）===")
fl = appmod.flasher
_real_get = fl.http_get
_PAGE_HTML = ('<esp-web-install-button manifest="./manifest.json">'
              '<button slot="activate"><span class="zh">刷入测试固件</span></button></esp-web-install-button>')
_MANIFEST = ('{"name":"FaceTracker","version":"9.9.9","builds":[{"chipFamily":"ESP32-S3",'
             '"parts":[{"path":"a.bin","offset":4096}]}]}')
_seen = []
def _fake_get(url, timeout=25.0):
    _seen.append(url)
    if "github.io" in url:
        raise fl.FlashError(f"下载失败 {url}：getaddrinfo failed")
    if url.endswith("manifest.json"):
        return _MANIFEST.encode()
    return _PAGE_HTML.encode()
fl.http_get = _fake_get
try:
    a.do_load_firmware()
    wait_idle(2.0)
    _opts = a._fw_opts
    print("  选项:", [(o.title, o.version) for o in _opts],
          "| manifest:", _opts[0].manifest_url if _opts else None)
    _ok = (bool(_opts) and _opts[0].version == "9.9.9"
           and _opts[0].manifest_url.startswith(fl.BACKUP_PAGE))
    if not _ok:
        fails.append("主站失败时没自动切备用站")
    if not any("备用站" in zh for zh, _en in a._logs):
        fails.append("日志里没有切备用站的记录")
    if not any(u.startswith(fl.BACKUP_PAGE) for u in _seen):
        fails.append("没有请求过备用站 URL")
    # 都失败 ⇒ FlashError
    def _all_fail(url, timeout=25.0):
        raise fl.FlashError("下载失败 %s：x" % url)
    fl.http_get = _all_fail
    try:
        fl.list_firmware()
        fails.append("主/备站都失败时应抛 FlashError")
    except fl.FlashError as e:
        print("  两站都失败 ->", str(e)[:70])
finally:
    fl.http_get = _real_get
    a._fw_opts = []

print("\n=== A2. mDNS 名校验 + 密码眼睛 ===")
for nm, want in (("eye-left", True), ("ppft-2", True), ("-bad", False), ("bad name", False), ("", False)):
    got = valid_mdns_name(nm)
    print(f"  valid_mdns_name({nm!r}) = {got} {'OK' if got == want else '不一致!'}")
    if got != want:
        fails.append(f"valid_mdns_name({nm!r}) 应为 {want}")

a.pwd_var.set("secret123")
before = a.ent_pwd.cget("show")
a.toggle_pwd_visible()
a.update()
mid = a.ent_pwd.cget("show")
a.toggle_pwd_visible()
a.update()
after = a.ent_pwd.cget("show")
print(f"  密码框 show: {before!r} -> {mid!r} -> {after!r}（应为 '•' -> '' -> '•'）")
if not (before == "•" and mid == "" and after == "•"):
    fails.append("密码眼睛切换异常")

print("\n=== A3. 长操作过渡态（状态栏不留旧值）===")
wait_idle(1.0)


def pump_ui(seconds=1.5):
    """UI 更新走 self.ui 队列 + 主线程定时器，必须真的让事件循环跑一会儿。"""
    t0 = time.time()
    while time.time() - t0 < seconds:
        a.update()
        time.sleep(0.05)


a._set_pending("切换中 → Wi-Fi…")
pump_ui()
txt = a.fields["mode"].cget("text")
col = str(a.fields["mode"].cget("text_color"))
print(f"  _set_pending -> mode={txt!r} 颜色={col}")
if txt != "切换中 → Wi-Fi…" or col not in ("#ffb74d", str(appmod.TH_ACCENT)):
    fails.append(f"_set_pending 未生效（{txt!r}/{col}）")
a._set_field("ip", "连接中…", "#ffb74d")
pump_ui()
ip_txt = a.fields["ip"].cget("text")
print(f"  _set_field   -> ip={ip_txt!r}")
if ip_txt != "连接中…":
    fails.append("_set_field 未生效")

print("\n=== A4. 固件刷写选项不堆积（连点两次「检查更新」）===")


def wait_until(cond, timeout=45.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        a.update()
        time.sleep(0.05)
        if cond():
            return True
    return False


a.do_load_firmware()
wait_idle(2.0)
n1 = count_btn(a, "刷写")
rows1 = len(a._fw_rows)
a.do_load_firmware()
wait_idle(2.0)
n2 = count_btn(a, "刷写")
rows2 = len(a._fw_rows)
print(f"  第一次：按钮={n1} 行={rows1} ／ 第二次：按钮={n2} 行={rows2}"
      f"（期望两边都等于页面上的固件数 {len(a._fw_opts)}，且 > 0）")
if not (len(a._fw_opts) > 0 and n1 == n2 == rows1 == rows2 == len(a._fw_opts)):
    fails.append(f"固件选项按钮堆积或数量异常（{n1}/{rows1}/{n2}/{rows2}，页面选项 {len(a._fw_opts)}）")

# 固件列表加载后不许把右栏撑宽（否则会挤掉左侧模块）
w_right = a.right.winfo_reqwidth()
w_opts = a.fw_opts_frame.winfo_reqwidth()
print(f"  右栏请求宽度={w_right}px  选项容器={w_opts}px（阈值 520，超了就会挤左栏）")
if w_right > 520:
    fails.append(f"固件列表把右栏撑到 {w_right}px —— 会挤占左侧模块")

# ---------------------------------------------------------------- B. 需要设备
print("\n=== B. 设备相关（需设备在线）===")
t0 = time.time()
while time.time() - t0 < 40:
    a.update()
    time.sleep(0.05)
    if a._label_map and not a.busy:
        break
a.update()

if not a._label_map:
    print("  设备不在线 —— 跳过端口解析与 do_status 验证")
else:
    for label, expect_port in a._label_map.items():
        a.dev_var.set(label)
        got = a._sel_port()
        dev = a._dev()
        dev_port = dev.port if dev else None
        ok = got == expect_port and dev_port == expect_port
        print(f"  {label!r:28} -> _sel_port={got!r} _dev().port={dev_port!r}  {'OK' if ok else '不一致!'}")
        if not ok:
            fails.append(f"{label} 端口解析错误")

    for pid, want_mode, _ in ((0x8000, "UVC", None), (0x1001, None, None)):
        port = next((c.port for c in a.candidates if c.pid == pid), None)
        if not port:
            continue
        for label, p in a._label_map.items():
            if p == port:
                a.dev_var.set(label)
                break
        print(f"  驱动 do_status() 于 {port} (pid=0x{pid:04X}) …")
        a.do_status()
        t0 = time.time()
        while time.time() - t0 < 40:
            a.update()
            time.sleep(0.05)
            if not a.busy:
                break
        a.update()
        got_btn = a.btn_mode.cget("text")
        shown = tuple(k for k, b in (("wifi", a.btn_goto_wifi), ("uvc", a.btn_goto_uvc),
                                     ("mode", a.btn_mode), ("blind", a.btn_blind)) if btn_shown(b))
        mode_txt = a.fields["mode"].cget("text")
        vis = visible(a.addr_frame)
        print(f"    模式={mode_txt!r} 顶栏按钮={shown} WiFi模块可见={vis}")
        if mode_txt in ("未知", "固件未知", "", "—"):
            print("    设备不可达/固件未知 —— 跳过按钮断言（此时给禁用占位按钮是正确行为）")
            continue
        want_btns = {"WIFI": ("uvc",), "UVC": ("wifi",), "SETUP": ("wifi", "uvc"),
                     "UVC·无响应": ("blind",)}.get(mode_txt, ("mode",))
        if shown != want_btns:
            fails.append(f"{port}（{mode_txt}）顶栏按钮应为 {want_btns}，实为 {shown}")
        want_vis = mode_txt == "WIFI"
        if vis != want_vis:
            fails.append(f"{port}（{mode_txt}）WiFi 模块可见性应为 {want_vis}，实为 {vis}")

a.destroy()
print("\n结论:", "全部通过" if not fails else f"有问题: {fails}")
sys.exit(0 if not fails else 1)
