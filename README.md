# OpenIris 设备工具

XIAO ESP32-S3 FaceTracker（OpenIris 固件）的 Windows 桌面管理工具。

## 功能

- **设备列表 / 状态**：在线 OpenIris 设备（UVC / Wi-Fi / SETUP 模式），固件未知的可救援端口也会列出；读取模式、IP、设备名、固件版本等状态
- **模式切换**：UVC / Wi-Fi / SETUP（含重启 + 自动等待重新枚举）；UVC 不响应时可「盲发切 Wi-Fi」
- **Wi-Fi 配网**：扫描附近网络、填写 SSID/密码连接；自定义 mDNS 设备名（`名字.local`）
- **画面设置**：画面旋转 180°、传感器帧率 50 / 60 fps（真实 OV2640 帧周期，写 NVS 后重启生效），两项一起提交
- **固件刷写**：从 webflasher 页面读固件清单 → 下载分区 bin → 本地 esptool 刷写；「检查更新」按版本比较提示；主站连不上自动切备用站；支持刷错固件救援
- **界面语言**：右下角 中文 / English 切换（含日志区），选择存 `%LOCALAPPDATA%\OpenIrisDeviceTool\ui.json`

## 安装

从 [Releases](https://github.com/solidemoji/OpenIris-DeviceTool/releases) 下载 `OpenIrisDeviceTool_Setup_<版本>.exe` 运行：

- 安装到 `%LOCALAPPDATA%\Programs\OpenIrisDeviceTool`，无需管理员权限
- 桌面 / 开始菜单快捷方式名不含版本号（升级覆盖同一个）
- 卸载不删 `%LOCALAPPDATA%\OpenIrisDeviceTool`（固件缓存与界面语言设置）

源码运行（Python 3.13）：

```bash
pip install customtkinter pyserial esptool pillow
python app.py
```

## 代码结构

| 路径 | 说明 |
|---|---|
| `app.py` | GUI 入口（CustomTkinter，深色主题）；界面语言切换、日志双语、固件更新提示、后台任务线程 |
| `OpenIrisDeviceTool.spec` | PyInstaller onedir 打包配置（图标、版本资源、collect customtkinter / esptool / oi） |
| `VERSION` | 版本号唯一真源 |
| `assets/` | 程序图标（`OpenIrisDeviceTool.ico` 7 帧 + png） |
| `oi/constants.py` | USB VID/PID、设备模式、REST 路由表 |
| `oi/transport.py` | 串口 / HTTP:81 通道；`list_candidates()` / `probe_port()` |
| `oi/win_serial.py` | Windows 串口句柄（`NoPulseSerial`：打开 1001 端口不触发设备复位） |
| `oi/device.py` | `OpenIrisDevice`：`snapshot()` / 切模式 / 配网 / mDNS / 相机设置 / 扫描 |
| `oi/flasher.py` | webflasher 清单解析、分区下载、esptool 调用、主站→备用站回退 |
| `oi/cli.py` | 命令行 `python -m oi <命令>` |
| `tools/build_installer.py` | 一条命令出安装包（PyInstaller + Inno Setup） |
| `tools/make_logo.py` | 由透明底 PNG 生成圆角图标（png + ico） |
| `tools/gui_flow_test.py` | GUI 无头自检（布局、状态联动、固件清单、主备站回退） |
| `tools/test_i18n.py` | 中英切换自检（控件文本、日志框、选择持久化） |

## 固件刷写 / 检查更新

- 固件来源：`DEFAULT_PAGE`（GitHub Pages）→ 连不上/解析失败时自动切 `BACKUP_PAGE`（Netlify 镜像）；manifest 与各 bin 的下载跟随成功的站点
- 流程：`GET` 页面 → 正则抓 `<esp-web-install-button manifest=...>` → 读 `builds[].parts[]`（偏移）→ 下载到 `%LOCALAPPDATA%\OpenIrisDeviceTool\firmware\<version>_<chip>\` → `esptool write-flash`（可选先 `erase-flash`）
- 版本比较：web 固件 `version` vs 设备 `who_am_i.version`（按数字段比较），web 更高时在固件区提示
- 设备须处于可刷写形态（USB `303A:1001`）；UVC（`303A:8000`）下不能刷。勾选「刷写前擦除全部」会清掉 WiFi 配置与设备名
- 冻结版 esptool 打进程序包：刷写时以 `OpenIrisDeviceTool.exe --esptool …` 工人模式进程内执行；源码版用 `python -m esptool`

## 命令行

```bash
python app.py                       # GUI
python -m oi list [--probe]         # 列出在线设备
python -m oi status --port COM3
python -m oi wifi --ssid X --password Y
python -m oi mode wifi --restart
python -m oi fps 50                 # 50 / 60 fps（写 fll，重启生效）
python -m oi flash --list           # 列出可刷固件（含主备站回退）
python -m oi flash --match v1.1.0
```

## 打包

```bash
python tools/build_installer.py          # 构建 exe + 自检 + 生成 .iss + 编安装包
python tools/build_installer.py --bump   # 先把 VERSION 末位 +1
python tools/build_installer.py --skip-build
```

产物：`dist_installer/OpenIrisDeviceTool_Setup_<版本>.exe`（PyInstaller onedir + Inno Setup，安装到 `%LOCALAPPDATA%\Programs\OpenIrisDeviceTool`）。

## 注意

- UVC 模式下 CDC 响应硬上限 256 字节：大响应命令（`scan_networks`、`get_config`）需在 1001 形态执行；`get_camera_config` 是 UVC 下的短命令回退
- 用 pyserial 直接打开 1001 端口会让设备复位 → 使用 `oi/win_serial.py` 的 `NoPulseSerial`
- SETUP 模式不输出相机视频流（80 端口不通）→ 需切到 Wi-Fi 模式
- 设备连不上、读不到固件版本时「检查更新」只列固件、不提示更新
