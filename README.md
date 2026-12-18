# OpenIris 设备工具

OpenIris 固件（XIAO ESP32-S3 FaceTracker）的 Windows 设备管理工具：**模式切换 + WiFi 配网 + 画面旋转/传感器帧率 + 固件刷写（检查更新）**。

`oi/` 是纯 Python 包，可独立 import 使用；GUI 入口是 `app.py`。

## 为什么需要它

OpenIris 固件按模式切换 USB 形态：

| 设备模式 | USB VID:PID | 串口 | 能否被 esptool/webflasher 刷写 | HTTP :81 |
|---|---|---|---|---|
| SETUP (0) | `303A:1001` | USB Serial-JTAG，响应完整 | ✅ 能（自动进下载模式） | ✅ |
| WIFI (2) | `303A:1001` | USB Serial-JTAG，响应完整 | ✅ 能 | ✅ |
| UVC (1) | `303A:8000` | TinyUSB 复合设备里的 CDC | ❌ **不能**（端口都变了） | ❌（WiFi 子系统未启动） |

所以「UVC 模式刷不了固件」是固件结构决定的，只能先切回 WiFi/SETUP + 重启。

## 固件刷写（复用 webflasher 的清单，不内嵌网页）

不打开/嵌入网页：只从 webflasher 页面读「有哪些可刷固件」，在软件里渲染成按钮，
真正的烧录交给本机 **esptool**（浏览器那套 WebSerial 只有浏览器能用）。

流程：
1. `GET` 页面 → 正则抓 `<esp-web-install-button manifest="...">` 与按钮文字
2. `GET` 各 manifest → `builds[].parts[]`（chipFamily / path / offset）
3. 下载分区 bin 到 `%LOCALAPPDATA%\OpenIrisDeviceTool\firmware\<version>_<chip>\`
4. `esptool --chip esp32s3 --port COMx --baud 460800 --before default_reset --after hard_reset
   write-flash --flash-mode dio --flash-freq 80m --flash-size detect <off> <bin> ...`
   （勾选擦除则先 `erase-flash`）
5. 进度从 esptool 的 `(NN %)` 里解析（esptool 用 `\r` 刷进度，一行可能挤多个百分比 → 取最后一个）

webflasher 地址**不在界面显示**：固定使用 `DEFAULT_PAGE`（`https://solidemoji.github.io/XiaoEsp32S3-OpenIrisESPIDF-WebFlasher/`）；**主站连不上/页面解析失败时自动切备用站** `BACKUP_PAGE`（`https://xiaoesp32s3-openirisespidf-webflasher.netlify.app/`，同页面的 Netlify 镜像）——manifest 与各个 bin 的下载也跟着走备用站，日志会写「主站连不上，自动切备用站…」「已使用备用站」。
右上按钮叫「**检查更新**」：拉回页面上的固件列表后，把 web 固件 `version` 与设备
`who_am_i` 里的 `version` 按数字段比较（`1.1.0 > 1.0.2`），web 更高时在固件区提示
「发现新固件 vX（当前 vY）—— 可点「刷写」更新」并写日志；否则清空提示。

刷新后的 webflasher（v1.1.0 单一固件）：

前置条件与注意：
- **设备必须处于可刷写形态（USB 1001）**：UVC 模式下刷不了，先用顶部「切换 Wi-Fi 模式」。
- 勾选「刷写前擦除全部」会执行 `erase-flash` → **设备上的 WiFi 配置与自定义设备名会丢失**（首次刷写推荐）。
- esptool 自己控制 DTR/RTS 进下载模式，这与命令通道用的 `NoPulseSerial`（刻意不复位）无关。
- esptool 需先 `pip install esptool`（本机已装 v5.4.0）。

## 六个必须绕开的坑（全部已实测复现）

1. **UVC 模式下 CDC 响应硬上限 256 字节**
   `tusb_config.h: CFG_TUD_CDC_TX_BUFSIZE=256`，而 `SerialManager_esp32s3.cpp:105` 的
   `tud_cdc_write()` 不检查返回值、不重试 → 超长响应被静默丢弃。
   实测：`get_who_am_i` 123B ✅、`get_device_mode` 105B ✅、`get_config` 恰好 256B 截断 ❌。
   同一台设备切到 1001 形态后 `get_config` = **493B 完整** ✅。
   → 大响应命令（`scan_networks`、`get_config`）必须在 `1001` 形态下执行。

2. **用 pyserial 打开 1001 端口会让设备复位**
   pyserial 打开串口时按 DCB 默认值把 DTR/RTS 置位，而 ESP32-S3 的 USB-Serial-JTAG
   自动复位电路里 `RTS=1 → EN=LOW → 芯片复位`。
   实测：用 pyserial 打开 1001 端口 **3/3 次都收到 22KB 完整启动日志**（设备真的重启了）；
   打开期间 ESP-IDF 日志还会和命令响应混在同一条流里，导致 JSON 解析失败。
   → `oi/win_serial.py` 的 `NoPulseSerial`：CreateFileW + 一次性把
   `fDtrControl`/`fRtsControl` 设为 DISABLE，再 `msvcrt.open_osfhandle` 转 fd 收发。
   实测：打开后 0 字节、响应干净（123/127/106 字节）。
   仅 1001 端口需要这样处理；8000（TinyUSB CDC）没有这个复位电路。

3. **`save_config` 会关掉 NVS 会话，之后所有写入静默失败**
   `ProjectConfig::save()` 末尾执行 `pref->end()`（`ProjectConfig.cpp:42`），而
   `Preferences::putString()` 开头是 `if (!_started) return 0;` —— 静默失败，
   连日志都没有，命令却照样返回 `"Config updated"`。
   实测：配网时调了 `save_config`，随后的 `set_mdns` 看似成功，重启后设备名还是旧的。
   → 各项配置在对应 `set_*` 命令内部**已经各自保存**（`setWifiConfig` 内部就是
   `network.save()`），所以**根本不需要 save_config**。
   `oi/device.py` 里 `provision()` 不再调用它；`save_config()` 调用后会置
   `nvs_closed` 标志，后续写操作直接报错而不是静默失败。

4. **响应里可能混着设备日志**
   `_read_response()` 不假设流是纯 JSON，而是扫描定位 `{"results"...}`（`extract_json`），
   避免日志噪声把解析冲掉。

5. **`303A:1001/8000` 不等于「这是 OpenIris」——但这恰恰是救援入口**
   那只是 Espressif 的 USB 标识。实测：一块刷了**别的固件**的 XIAO ESP32-S3 在 `1001` 上
   持续输出二进制流（3 秒 638 KB、无 `app_init`/`ESP-ROM`、无任何 JSON），完全不响应
   OpenIris 命令 —— 这正是「刷错固件」的典型样子。
   所以**不能把判定失败的设备忽略掉**，而要当成刷写救援目标：
   - `probe_port()` 仍实发 `get_who_am_i` 判定，但判定失败 ≠ 忽略；
   - GUI 标注为「固件未知·可救援」（USB 为 1001 时）并允许直接刷写；
   - 刷写不依赖设备是否认识 OpenIris 命令 —— esptool 只需要端口 + 能进下载模式。
   - 连串口都枚举不出来时：**按住 BOOT 键再插 USB** 强制进下载模式，再刷新设备。

6. **SETUP 模式没有视频流 —— 新刷设备默认就是 SETUP（很容易以为是"设备坏了"）**
   `startWiFiMode()` 里 `if (mode == StreamingMode::WIFI) streamServer.startStreamServer();`
   → SETUP 只起 WiFi/mDNS/REST(:81)，**不起 80 端口**。
   实测（同一台设备，同一 IP）：
   | 模式 | `http://<ip>:81/api/ping/` | `http://<ip>/`（相机流） |
   |---|---|---|
   | SETUP | 200 `pong` | **Connection refused** |
   | WIFI | 200 `pong` | 200 `multipart/x-mixed-replace`（8 秒 2.1 MB）|
   典型现象：刷完新固件（尤其勾了完全擦除）→ 配网成功、IP 也拿到了 → 网页/工具里填 IP
   却提示「设备拒绝访问」。**根因就是设备还停在 SETUP**。
   → 解法：切到 Wi-Fi 模式（工具顶部按钮）或走有线 UVC。工具在配网成功后也会提示这一点。

## mDNS 设备名（XXXX.local）

固件支持 mDNS 寻址，比 IP 更稳（IP 会随 DHCP 变）：

- `set_mdns` 只写 NVS，**必须重启才生效**（mDNS 服务在 `startWiFiMode()` 里启动）。
- 改名后解析立刻跟上（改名验证那一刻自己就解析成功）✅
- Windows 原生能解析 `.local`（`Resolve-DnsName` / `ping` 都通），不需要装 Bonjour。
- 设备名**由玩家自定义**（双眼各一台时得能区分），工具只提供入口，不预设固定值：
  - 平时只读显示设备当前名字；勾选「自定义设备名(mDNS)」才解锁输入框。
  - 改名后自动重启 + 自动验证 `<名字>.local` 能解析，并在日志里提示可直接填进 PPFT 相机源。
  - 检测到多台设备时提醒"给每台起不同名字"。
- 名字规则：字母/数字/连字符，1-63 位，首尾不能是连字符。
- 注意：出厂默认名来自 `CONFIG_GENERAL_ADVERTISED_NAME`，多台设备出厂同名会撞 —— 所以建议配网时顺手命名。

## 实测记录（2026-09-15）

| 项目 | 结果 |
|---|---|
| UVC → WiFi 切换 | `COMx (PID 8000)` → `COMy (PID 1001)`，MAC 保持一致 ✅ |
| 切换后模式 | `get_device_mode` → `WiFi (2)`，启动日志 `Loaded device mode: 2` ✅ |
| 1001 大响应 | `get_config` 493B、`scan_networks` 480B 均完整 ✅ |
| 扫描结果 | 20s 超时扫到 4 个网络（含 2 个隐藏 SSID），信号偏弱 -93~-96 dBm |
| HTTP :81 | 未实测（当时设备未联网） |

## 通道能力对照（决定哪个操作必须走哪条通道）

| 操作 | 串口 | HTTP :81 | 说明 |
|---|:--:|:--:|---|
| `get_who_am_i` / `get_serial` | ✅ | ✅ | |
| `get_device_mode`（当前模式） | ✅ | ❌ | REST 无端点 |
| `get_wifi_status`（连接状态 + IP） | ✅ | ❌ | REST 无端点 |
| `scan_networks` | ✅ | ❌ | REST 无端点，且响应大 |
| `get_config` | ✅ | ✅ | **但不含 device_mode**（`TrackerConfig_t::toRepresentation()` 里就没输出它）；含已存 networks 列表、相机/AP/mDNS/txpower 配置 |
| `set_wifi` / `connect_wifi` | ✅ | ✅ | |
| `switch_mode` | ✅ | ✅ | PATCH `/api/update/device/mode/` |
| `restart_device` | ✅ | ✅ | REST 里注册的允许方法是 **GET** |
| 响应长度 | 1001 无限制 / 8000 限 256B | 无限制 | |

结论：
- **配网 + 读状态** → 必须走串口（HTTP 拿不到扫描列表、连接状态、当前模式）。
- **远程操作**（已有网络时切模式 / 改 WiFi / 重启）→ HTTP 可用，适合以后 PPFT 整合进无线流程。
- HTTP 写完配置后想确认结果，只能靠 `get_config` 里的 networks 或直接看 MJPEG 流是否通。
- `get_config` 的 networks 里密码是**明文**，界面展示时注意脱敏。

## 协议（依据固件源码）

- 串口：发 `{"commands":[{"command":"switch_mode","data":{"mode":"wifi"}}]}` + `\n`
  收 `{"results":[{"command":"…","result":{"status":"success","data":…}}]}`
- HTTP :81：每个命令一个端点，body 即 `data` 部分
  例：`POST /api/set/wifi/`、`PATCH /api/update/device/mode/`、`GET /api/reboot/device/`
  收 `{"result":{"status":"…","data":…}}`

命令名表见 `components/CommandManager/CommandManager/CommandManager.cpp`；
REST 路由表见 `components/RestAPI/RestAPI/RestAPI.cpp`（已抄进 `oi/constants.py`）。
注意：`get_wifi_status` / `get_device_mode` / `scan_networks` **没有** REST 端点，只能走串口。

## 用法

```powershell
cd OpenIris-DeviceTool
$env:PYTHONUTF8='1'

python app.py                      # GUI
python -m oi list                  # 列出在线设备
python -m oi list --probe          # 逐个打开验证（会占用端口）
python -m oi status --port COM3    # 读状态
python -m oi scan                  # 扫描 WiFi（需 1001 形态）
python -m oi wifi --ssid X --password Y
python -m oi make-flashable --target wifi    # UVC -> 可刷写，含重启+等回枚举
python -m oi mode setup --restart
python -m oi fps 50                 # 传感器帧率档位：50 / 60 fps（写 fll，重启生效，不用刷固件）
python -m oi fps 60
python -m oi fps --fll 112          # 自定义 fll（每 1 = 加 1 行）
```

GUI 里对应：「画面旋转 180°」勾选框 + 「传感器帧率」下拉 + **「应用画面设置」按钮**（改完不会自动切，
点按钮一次提交 `update_camera(vflip, href, fll, fps)` → 重启 → 刷新状态；右侧灰字回显 `fll=NN · 枚举NNfps`）。
UVC 模式下读取回显用固件新增的短命令 **`get_camera_config`**（`get_config` 会被 CDC 256B 上限截断，
只剩 `camera_confi...` 一半；该命令返回 `"camera_config": {...}` 片段、无外层花括号，解析要包一层 `{}`）。
`tools/test_fps_gui.py` 驱动 UI 端到端自检。

### 枚举帧率跟随实际帧率（fps 字段 + 改写 UVC 描述符）

UVC 描述符里的 `dwFrameInterval` 原本编译期固定为 `10000000/CONFIG_UVC_CAM1_FRAMERATE`(60)。
`camera_config` 新增 **`fps`** 字段（默认 60）：启动时 `deviceConfig->load()` 后调
`uvc_descriptor_set_frame_rate(fps)`，把配置描述符拷到 RAM 副本后把所有 `dwFrameInterval` 替换成
`10000000/fps`（仅在配置变化时，模板描述符本身不动）。工具下发射频时 `fps` 与 `fll` 一起写。

实测（ffmpeg -f dshow -list_options true -i video="FaceTracker"）：
- `oi fps 50` → 枚举 `vcodec=mjpeg 240x240 fps=50`；`oi fps 60` → `fps=60.0002`
- 同档实测 50.034fps / 20.000ms 中位，0 掉帧

⚠ 换 fll 必须同时写 fps（GUI/`oi fps` 已带上）；`--fll` 自定义时不带 fps，枚举仍显示旧值。

## 注意

- 本机 PnP 里有几百条 Espressif 幽灵记录，`list_candidates()` 只取在线项，
  `probe_port()` 进一步过滤「列得出来但打不开」的端口（被浏览器 WebSerial
  / ET Flashing Tool 独占时打不开）。
- Windows 下同一进程二次打开同一串口会 `PermissionError`；
  `OpenIrisDevice.snapshot()` 会复用已打开的句柄。

## 帧率调整：OV2640 帧长寄存器 fll / flh（2026-12 实测）

帧率必须是**真的变**（不是软件抽帧/补帧）。OV2640 的 AEC 曝光最长只有 1 个帧周期，**改曝光不会改帧率**；
真正改帧周期的是 **FLL (0x46) / FLH (0x47)**（sensor bank=1 → esp32-camera `set_reg` 用 `0x146/0x147`）：
每 bit FLL 加 1 行、FLH 加 256 行 dummy line，
`Tframe = (L + fll + 256·flh) × Tline`（CIF/240x240 实测 L≈336，Tline≈52µs@21MHz）。
它只加空行，**Tline/曝光时间不变**（改 xclk 会把曝光行时长一起改）。

固件侧：`camera_config` 新增 `fll` / `flh` 字段（Models.hpp → CommandSchema.hpp/.cpp → ProjectConfig →
camera_commands.cpp → `CameraManager::loadConfigData()` 在 `setCameraResolution` 之后写寄存器）。
`update_camera {fll: N}` + `restart_device` 生效。

xclk = 21MHz 实测（240x240，cv2 DSHOW 抓帧）：

| fll | 帧周期 | fps |
|---|---|---|
| 0 | 17.54ms | 57.0 |
| 17 | 18.41ms | 54.3 |
| 46 | 19.89ms | 50.27 |
| 47 | 19.94ms | 50.15 |
| 48 | 19.99ms | 50.05 |

再把 sdkconfig 的 `CONFIG_CAMERA_USB_XCLK_FREQ` 从 21,000,000 微调到 **20,978,000**，
fll=48 → 20s/1000 帧实测 **19.991ms = 50.022fps**，0 掉帧。LEDC 分频步进 ~0.2%、
FRARL（0x2B + REG2A[7:4]）粒度 ~0.56 行（≈29µs），再往下压不动（剩 0.045%）。

工具：
- `python tools/measure_fps.py [秒数] [设备索引]` — UVC 摄像头 DSHOW 抓帧，输出 fps / 中位帧周期 / 掉帧数
- `python tools/set_fll.py <fll> [flh]` — `update_camera` 后重启（自动找 1001/8000 端口）
- `python tools/set_fll.py --show` — 打印 camera_config

编译固件在 Git Bash 下不能裸跑 `idf.py`（MSYSTEM 检查 + 缺 cmake/ninja）；
用固件仓库里的 ESP-IDF 环境激活脚本构建（见 OpenIris-ESPIDF 仓库的说明）。

### 60fps 档（xclk=23MHz，2026-12 实测）

xclk 上限用 23MHz（24MHz 这颗相机容易出问题）。23MHz 下：

| fll | 传感器 | 实测（UVC DSHOW，20s） |
|---|---|---|
| 0 | ~62.6fps | 交付 60.0 但 **pacing 丢帧 51/1200（抽帧）** ⚠ 不用 |
| 37 | ~61.0fps | 交付 60.0，pacing 丢帧 21/1200 ⚠ |
| **38** | **59.92fps** | 16.688ms，**0 掉帧** ✅ |
| 39 | 59.78fps | 0 掉帧 |

- 结论：**60fps = xclk 23,000,000 + fll=38**（`python tools/set_fll.py 38 0`）→ 59.92fps，误差 0.13%。

### 单一 23MHz 固件同时覆盖 50 / 60fps（不用再刷固件）

`fll` 运行时改（NVS `camera_config`），切换只跑 `python tools/set_fll.py <fll> 0`：

| 档位 | fll | 实测（UVC DSHOW） |
|---|---|---|
| 60fps | 38 | 16.688ms → 59.92fps，0 掉帧 |
| **50fps** | **112** | 30s/1501 帧：中位 19.994ms → **50.014fps**，0 掉帧 |
| 50 邻近值 | 111 → 50.15 / 113 → 49.89 | |

- 23MHz 下 fll 每 +1 ≈ +44.5µs（~0.2%）；fll=0 传感器上限 ~62.6fps（>60 会被 pacing 丢帧，别用）。
- 50 档 112、60 档 38 都在这同一版固件上；只有改 xclk 才需要重刷。
- fll 在 60 附近的步进不是线性的（37→38 跨了 ~1.1fps），想再贴 60.000 需要 FRARL 细调（~25µs/步）。
- UVCStream pacing `target_fps=60` 的判定：`next_deadline = max(prev+16.667ms, now)`，
  传感器**快于 60 就丢帧凑 60**（抽帧），所以选"略慢"的那档（fll=38）。
- 注：两模式**本来就同 xclk**——`CONFIG_GENERAL_INCLUDE_UVC_MODE=y` 时 `setupCameraPinout()` 里
  `xclk_freq_hz` 一律取 `CONFIG_CAMERA_USB_XCLK_FREQ`（23MHz），`CONFIG_CAMERA_WIFI_XCLK_FREQ` 被覆盖不生效；
  fll/flh 也是同一份 NVS `camera_config` 共用 → 两模式原始帧率一致。
  WiFi MJPEG 实测只收到 ~48fps（fll=37，传感器 ~61）是传输损失，不是 xclk 不同
  （若 16.5MHz，fll=37 最多 43.8fps，收不到 48.2）；用户明确「WiFi 接收有损失不影响，目的是防闪烁」。

## 界面语言（中文 / English）

- 右下角「中文 | English」切换；选择存 `%LOCALAPPDATA%\OpenIrisDeviceTool\ui.json`，下次打开沿用。
- 静态控件（按钮/标签/复选框/占位符/表头/窗口标题）、状态值与过渡态、固件更新提示、端口下拉标签、网络列表、**日志框（含历史行）**都随语言切换。
- 自检：`python tools/test_i18n.py`（LOCALAPPDATA 指到临时目录，不污染真实 ui.json；断言 EN 模式下无残留中文控件 + 持久化）。
- 打包：`python tools/build_installer.py [--bump]`（PyInstaller onedir + Inno Setup；VERSION 为版本真源）。

## 安装

从 GitHub Releases 下载 `OpenIrisDeviceTool_Setup_<版本>.exe` 运行即可：
- 安装到 `%LOCALAPPDATA%\Programs\OpenIrisDeviceTool`（无需管理员权限）；
- 桌面/开始菜单快捷方式名不含版本号（升级覆盖同一个）；
- 卸载不删 `%LOCALAPPDATA%\OpenIrisDeviceTool`（固件缓存与界面语言设置）。
