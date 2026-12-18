"""固件刷写：从 webflasher 页面拉「选项清单」，用本地 esptool 刷写。

不内嵌网页 —— 只借用页面里的 manifest 信息（按钮文字 + 分区表 + bin 路径），
实际烧录交给本机 esptool（走串口），因为浏览器那套 WebSerial 只有浏览器能用。

页面结构（Espressif 的 ESP Web Tools 约定）：
    <esp-web-install-button manifest="./manifest_60hz.json">
        <button slot="activate"><span class="zh">🚀 刷入 FaceTracker (60Hz 版)</span></button>
    </esp-web-install-button>
manifest 结构：
    {"name","version","builds":[{"chipFamily":"ESP32-S3",
      "parts":[{"path":"bootloader.bin","offset":0}, ...]}]}
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

DEFAULT_PAGE = "https://solidemoji.github.io/XiaoEsp32S3-OpenIrisESPIDF-WebFlasher/"
# 备用站（Netlify 镜像，页面/固件同源）：主站连不上（GitHub Pages / DNS 失败）时自动切换
BACKUP_PAGE = "https://xiaoesp32s3-openirisespidf-webflasher.netlify.app/"
PAGES = (DEFAULT_PAGE, BACKUP_PAGE)
CACHE_ROOT = os.path.join(
    os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"),
    "OpenIrisDeviceTool",
    "firmware",
)

UA = {"User-Agent": "OpenIrisDeviceTool/1.0 (+desktop flasher)"}


class FlashError(RuntimeError):
    pass


# --------------------------------------------------------------------- 抓取
def http_get(url: str, timeout: float = 25.0) -> bytes:
    req = urllib.request.Request(url, headers=UA)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read()
    except Exception as e:
        raise FlashError(f"下载失败 {url}：{e}") from e


_BTN_RE = re.compile(
    r"<esp-web-install-button[^>]*?manifest=[\"']([^\"']+)[\"'][^>]*>(.*?)</esp-web-install-button>",
    re.S | re.I,
)
_ZH_RE = re.compile(r"class=[\"']zh[\"'][^>]*>(.*?)</span>", re.S | re.I)
_EN_RE = re.compile(r"class=[\"']en[\"'][^>]*>(.*?)</span>", re.S | re.I)
_TAG_RE = re.compile(r"<[^>]+>")


def _clean(html_fragment: str) -> str:
    text = _TAG_RE.sub(" ", html_fragment)
    text = text.replace("&nbsp;", " ").replace("&amp;", "&")
    return re.sub(r"\s+", " ", text).strip()


def parse_page(html: str, base_url: str) -> list["FirmwareOption"]:
    """从 webflasher 页面解析出可刷选项（按钮文字 + manifest 绝对 URL）。"""
    out: list[FirmwareOption] = []
    for m in _BTN_RE.finditer(html):
        manifest_ref, inner = m.group(1), m.group(2)
        manifest_url = urllib.parse.urljoin(base_url, manifest_ref)
        zh = _ZH_RE.search(inner)
        title = _clean(zh.group(1)) if zh else _clean(_EN_RE.search(inner).group(1) if _EN_RE.search(inner) else inner)
        if not title:
            title = os.path.basename(manifest_ref)
        out.append(FirmwareOption(title=title, manifest_url=manifest_url))
    return out


@dataclass
class FirmwareOption:
    title: str
    manifest_url: str
    name: str = ""
    version: str = ""
    chip: str = ""
    parts: list[dict] = field(default_factory=list)  # {"path","offset","url"}

    @property
    def app_bin(self) -> str:
        """应用分区里的 bin 名（最大的那个 offset）。"""
        if not self.parts:
            return ""
        return max(self.parts, key=lambda p: p["offset"])["path"]

    def describe(self) -> str:
        return f"{self.name} v{self.version} [{self.chip}] · {len(self.parts)} 个分区 · app={self.app_bin}"


def load_manifest(opt: FirmwareOption) -> FirmwareOption:
    """拉取并填充 manifest 详情。"""
    data = json.loads(http_get(opt.manifest_url).decode("utf-8", "replace"))
    opt.name = data.get("name", "")
    opt.version = str(data.get("version", ""))
    builds = data.get("builds") or []
    if not builds:
        raise FlashError(f"manifest 里没有 builds：{opt.manifest_url}")
    build = builds[0]
    opt.chip = (build.get("chipFamily") or "").lower().replace("-", "")
    base = opt.manifest_url
    opt.parts = [
        {
            "path": p["path"],
            "offset": int(p["offset"]),
            "url": urllib.parse.urljoin(base, p["path"]),
        }
        for p in build.get("parts", [])
    ]
    return opt


def list_firmware(page_url: str | None = None, *, on_fallback=None) -> list[FirmwareOption]:
    """列出 webflasher 页面上的全部可刷选项（含 manifest 详情）。

    page_url 为空（默认）时按 PAGES 顺序尝试：主站连不上/页面不对就自动切备用站；
    显式传 page_url 时只用该地址。on_fallback(url, errors) 可选回调：切备用站前通知调用方。
    """
    pages = [page_url] if page_url else list(PAGES)
    errors: list[str] = []
    for i, url in enumerate(pages):
        if i > 0 and on_fallback:
            try:
                on_fallback(url, errors)
            except Exception:
                pass
        try:
            html = http_get(url).decode("utf-8", "replace")
            opts = parse_page(html, url)
            if not opts:
                raise FlashError(f"页面里没找到 <esp-web-install-button manifest=...>：{url}")
            for o in opts:
                load_manifest(o)
            return opts
        except Exception as e:  # noqa: BLE001
            errors.append(f"{url}：{e}")
    raise FlashError("主站/备用站都不可用 —— " + "；".join(errors))


# --------------------------------------------------------------------- 下载
def download_parts(opt: FirmwareOption, *, progress=None, cache_root: str = CACHE_ROOT) -> list[dict]:
    """下载该选项的所有分区 bin 到本地缓存，返回带本地路径的 parts。"""
    tag = re.sub(r"[^0-9A-Za-z._-]+", "_", f"{opt.version}_{opt.chip}") or "fw"
    out_dir = os.path.join(cache_root, tag)
    os.makedirs(out_dir, exist_ok=True)

    result = []
    for p in opt.parts:
        local = os.path.join(out_dir, os.path.basename(p["path"]))
        if os.path.exists(local) and os.path.getsize(local) > 0:
            if progress:
                progress(f"{os.path.basename(local)} 已缓存（{os.path.getsize(local)} 字节）")
        else:
            if progress:
                progress(f"下载 {os.path.basename(p['path'])} …")
            blob = http_get(p["url"], timeout=60.0)
            if not blob:
                raise FlashError(f"下载到空文件：{p['url']}")
            with open(local, "wb") as f:
                f.write(blob)
            if progress:
                progress(f"  完成 {len(blob)} 字节")
        result.append({"offset": p["offset"], "path": local, "name": os.path.basename(p["path"])})
    result.sort(key=lambda x: x["offset"])
    return result


# --------------------------------------------------------------------- 刷写
_PCT_RE = re.compile(r"\((\d+)\s*%\)")


def _esptool_prefix() -> list[str]:
    """调用 esptool 的命令前缀。

    源码态：python -m esptool
    冻结版：本 exe --esptool（此时 sys.executable 是 exe 不是解释器，不能再用 -m）
    """
    if getattr(sys, "frozen", False):
        return [sys.executable, "--esptool"]
    return [sys.executable, "-m", "esptool"]


def esptool_available() -> tuple[bool, str]:
    try:
        r = subprocess.run(_esptool_prefix() + ["version"],
                           capture_output=True, text=True, timeout=60)
        line = (r.stdout or r.stderr).strip().splitlines()
        return r.returncode == 0, (line[0] if line else "")
    except Exception as e:
        return False, str(e)


def build_args(port: str, parts_local: list[dict], *, chip: str = "esp32s3", baud: int = 460800,
               erase: bool = False) -> list[list[str]]:
    """构造要依次执行的 esptool 命令行（erase 可选先擦除）。"""
    base = _esptool_prefix() + ["--chip", chip, "--port", port, "--baud", str(baud),
                                "--before", "default_reset", "--after", "hard_reset"]
    cmds = []
    if erase:
        cmds.append(base + ["erase-flash"])
    wf = base + ["write-flash", "--flash-mode", "dio", "--flash-freq", "80m", "--flash-size", "detect"]
    for p in parts_local:
        wf += [hex(p["offset"]), p["path"]]
    cmds.append(wf)
    return cmds


def _run(cmd: list[str], *, on_line=None, on_progress=None, timeout: float = 900.0) -> int:
    if on_line:
        on_line("$ " + " ".join(os.path.basename(c) if c.endswith(".py") else c for c in cmd[1:]))
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, encoding="utf-8", errors="replace", bufsize=1)
    last = 0
    try:
        for line in proc.stdout:  # type: ignore[union-attr]
            line = line.rstrip()
            if not line:
                continue
            # esptool 的进度用 \r 刷新，一行里可能挤了多个百分比 —— 取最后一个报进度，
            # 这种行不往日志里刷，免得满屏百分比
            pcts = _PCT_RE.findall(line)
            if pcts:
                if on_progress:
                    pct = int(pcts[-1])
                    if pct != last:
                        last = pct
                        on_progress(pct)
                continue
            if on_line:
                on_line(line)
    finally:
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            raise FlashError("刷写超时，已中止")
    return proc.returncode


def flash_device(port: str, opt: FirmwareOption, parts_local: list[dict], *,
                 chip: str = "esp32s3", baud: int = 460800, erase: bool = False,
                 on_line=None, on_progress=None) -> None:
    """真正执行刷写。串口会被 esptool 独占（调用方需保证自己没占着）。"""
    ok, ver = esptool_available()
    if not ok:
        raise FlashError(f"esptool 不可用（{ver}）—— 先 pip install esptool")

    for cmd in build_args(port, parts_local, chip=chip, baud=baud, erase=erase):
        rc = _run(cmd, on_line=on_line, on_progress=on_progress)
        if rc != 0:
            sub = next((c for c in cmd if c in ("erase-flash", "write-flash", "erase-region", "read-flash")),
                       cmd[-1])
            raise FlashError(f"esptool 退出码 {rc}（命令：{sub}）")
