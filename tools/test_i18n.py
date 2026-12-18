"""界面语言切换（中文 / English）headless 验证。

- LOCALAPPDATA 指向临时目录 ⇒ 不污染真实的 %LOCALAPPDATA%\\OpenIrisDeviceTool\\ui.json
- 检查：切 EN 后静态控件/占位符/表头/标题全部变英文、无残留中文；切回中文复原；选择会存盘
"""
import os
import re
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

TMP = os.path.join(tempfile.gettempdir(), "oidt_i18n_test")
shutil.rmtree(TMP, ignore_errors=True)
os.makedirs(TMP, exist_ok=True)
os.environ["LOCALAPPDATA"] = TMP

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import app as appmod  # noqa: E402

CJK = re.compile(r"[\u4e00-\u9fff]")
fails = []


def visible_texts(a):
    """递归收集所有控件的可见文本 + 占位符。"""
    out = []

    def walk(w, skip=False):
        if w is a.btn_lang_zh:
            skip = True  # 语言按钮本身就是「中文」，不算残留
        if skip:
            pass
        else:
            try:
                t = w.cget("text")
                if isinstance(t, str) and t:
                    out.append((str(w), t))
            except Exception:
                pass
            try:
                ph = w.cget("placeholder_text")
                if isinstance(ph, str) and ph:
                    out.append((str(w) + ".placeholder", ph))
            except Exception:
                pass
        for ch in w.winfo_children():
            walk(ch, skip)

    walk(a)
    return out


a = appmod.App()
a.update()

print("=== L1. 默认中文 ===")
print("  语言 =", a._lang, "| 标题 =", a.title())
if a._lang != "zh" or "设备工具" not in a.title():
    fails.append("默认应为中文")
if "刷新设备" not in str(a.btn_refresh.cget("text")):
    fails.append("默认 btn_refresh 应为「刷新设备」")

print("\n=== L2. 切到 English ===")
a.set_lang("en")
a.update()
expected = {
    "btn_refresh": "Refresh",
    "btn_status": "Read status",
    "btn_fw_load": "Check for updates",
    "btn_scan": "Scan networks",
    "btn_wifi": "Connect",
    "btn_apply_cam": "Apply camera",
}
for name, want in expected.items():
    got = str(getattr(a, name).cget("text"))
    ok = got == want
    print(f"  {name}: {got!r} (期望 {want!r}) {'OK' if ok else '不一致!'}")
    if not ok:
        fails.append(f"{name} 英文应为 {want}，实为 {got}")
cht = str(a.chk_erase.cget("text"))
print("  chk_erase:", cht)
if "Erase" not in cht:
    fails.append("chk_erase 没切英文")
try:
    ph = a.ent_mdns.cget("placeholder_text")
    print("  ent_mdns placeholder:", ph)
    if "Custom" not in str(ph):
        fails.append("ent_mdns 占位符没切英文")
except Exception as e:
    fails.append(f"读 placeholder 失败: {e}")
for col, want in (("rssi", "Signal"), ("ch", "Channel"), ("auth", "Security")):
    got = a.tree.heading(col, "text")
    print(f"  tree heading[{col}] = {got!r}")
    if got != want:
        fails.append(f"表头 {col} 应为 {want}，实为 {got}")
print("  标题 =", a.title())
if a.title() != "OpenIris Device Tool":
    fails.append("英文标题不对")

# 动态文本（不依赖设备）：pending / 过渡态 / 更新提示
a._set_pending("刷写中…", "Flashing…")
import time as _time
for _ in range(12):      # 等主线程队列把 ui() 回调跑掉
    a.update(); _time.sleep(0.03)
print("  pending(en) mode text =", a.fields["mode"].cget("text"))
if a.fields["mode"].cget("text") != "Flashing…":
    fails.append("英文 pending 文案不对")
a._update_info = ("1.1.0", "1.0.2")
a._render_update_hint()
uh = a.lbl_update.cget("text")
print("  update hint:", uh)
if "New firmware v1.1.0" not in uh:
    fails.append("英文更新提示不对")

cjk = [(w, t) for w, t in visible_texts(a) if CJK.search(t)]
print("\n=== L3. 英文模式下残留中文控件 ===")
print("  ", cjk if cjk else "无")
for w, t in cjk:
    fails.append(f"英文模式残留中文: {w} = {t!r}")

print("\n=== L5. 日志区跟随语言 + oi 消息翻译 ===")
samples = [
    ("OpenIris（响应被 CDC 256B 上限截断）", "256 B CDC limit"),
    ("可打开但无 OpenIris 响应（响应：{}）", "Port opens but no OpenIris response"),
    ("已重启，等待设备回来…", "Rebooted; waiting for device"),
    ("设备回到 COM5", "Device back on COM5"),
    ("（顺带收到 12 字节回包：设备在回话）", "device is answering"),
    ("已盲发 switch_mode(wifi) + restart_device → 共写入 30 字节（不等响应，改看端口变化）", "Blind-sent switch_mode(wifi)"),
    ("切换生效：新端口 COM5（0x1001）", "Switch applied: new port COM5"),
    ("  跳过 COM5（MAC 不匹配）", "skip COM5 (MAC mismatch)"),
    ("x [esp32s3] · 4 个分区 · app=a.bin", "partitions"),
    ("esptool 不可用（x）—— 先 pip install esptool", "esptool unavailable"),
    ("a.bin 已缓存（123 字节）", "cached (123 bytes)"),
    ("下载 a.bin …", "Downloading a.bin"),
    ("  完成 99 字节", "done, 99 bytes"),
    ("无法打开 COM5：拒绝访问", "Cannot open COM5"),
    ("响应被截断（通道上限 256 字节，收到 300 字节）", "Response truncated"),
]
for zh, want in samples:
    en = appmod._tr_generic(zh)
    ok = want in en and not CJK.search(en)
    print(f"  {zh[:30]!r} -> {en[:62]!r} {'OK' if ok else '不一致!'}")
    if not ok:
        fails.append(f"_tr_generic 未译好: {zh} -> {en}")

a.log("未发现在线 OpenIris 设备", "No online OpenIris device found")
for _ in range(10):
    a.update(); _time.sleep(0.03)
txt = a.log_box.get("1.0", "end")
if "No online OpenIris device found" not in txt:
    fails.append("EN 模式新日志没写英文")
if CJK.search(txt):
    fails.append("EN 模式日志框残留中文: " + txt.strip().splitlines()[-1][:60])
print("  日志框(EN) 中文残留:", "无" if not CJK.search(txt) else "有!")

print("\n=== L4. 切回中文 + 存盘 ===")
a.set_lang("zh")
a.update()
txt2 = a.log_box.get("1.0", "end")
if "未发现在线 OpenIris 设备" not in txt2:
    fails.append("切回中文后日志框未恢复中文")
print("  日志框(ZH) 恢复中文:", "OK" if "未发现在线 OpenIris 设备" in txt2 else "失败")
if "刷新设备" not in str(a.btn_refresh.cget("text")):
    fails.append("切回中文失败")
cfg = os.path.join(TMP, "OpenIrisDeviceTool", "ui.json")
print("  ui.json:", open(cfg, encoding="utf-8").read() if os.path.isfile(cfg) else "(缺)")
a.set_lang("en")
a.destroy()

# 新实例应记住 en
a2 = appmod.App()
a2.update()
print("  新实例语言 =", a2._lang, "| 标题 =", a2.title())
if a2._lang != "en" or a2.title() != "OpenIris Device Tool":
    fails.append("语言选择没持久化")
a2.set_lang("zh")
a2.destroy()

print("\n结论:", "全部通过" if not fails else f"{len(fails)} 项失败")
for f in fails:
    print("  ✗", f)
sys.exit(1 if fails else 0)
