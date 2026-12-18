"""常量：USB 标识、模式枚举、命令名与 REST 路由表。

全部依据 OpenIris-ESPIDF 源码：
  components/CommandManager/CommandManager/CommandManager.cpp  (commandTypeMap)
  components/RestAPI/RestAPI/RestAPI.cpp                       (routes)
  components/SerialManager/...                                  (串口 JSON 协议)
"""

# ---------------------------------------------------------------- USB 标识
ESP_VID = 0x303A

# 固件在 SETUP / WIFI 模式时 USB 为 Serial-JTAG（响应分块写，无长度上限）
PID_SERIAL_JTAG = 0x1001
# 固件在 UVC 模式时 USB 为 TinyUSB 复合设备（UVC + CDC），CDC 响应硬上限 256B
PID_UVC_CDC = 0x8000

ESP_PIDS = (PID_SERIAL_JTAG, PID_UVC_CDC)

# ---------------------------------------------------------------- 模式
# StreamingMode: SETUP=0, UVC=1, WIFI=2   (components/ProjectConfig/.../Models.hpp)
MODE_SETUP = 0
MODE_UVC = 1
MODE_WIFI = 2

MODE_LABELS = {MODE_SETUP: "SETUP", MODE_UVC: "UVC", MODE_WIFI: "WIFI"}
# switch_mode 命令接受字符串
MODE_WIRE = {"setup": "setup", "auto": "auto", "uvc": "uvc", "wifi": "wifi"}

# UVC 模式下必须重启才能刷写（USB 从 303A:8000 回到 303A:1001）
FLASHABLE_PIDS = (PID_SERIAL_JTAG,)

# ---------------------------------------------------------------- 串口约束
# CFG_TUD_CDC_TX_BUFSIZE = 256，固件不重试写 -> 超过即截断（仅 UVC/CDC 通道）
CDC_TX_LIMIT = 256


def serial_limit(pid):
    """该通道单条响应的安全上限（字节）。"""
    return CDC_TX_LIMIT if pid == PID_UVC_CDC else None


# ---------------------------------------------------------------- REST 路由（:81）
# (method, path) -> command name；body 即 commands[].data 部分
REST_ROUTES = {
    "ping": ("GET", "/api/ping/"),
    "get_config": ("GET", "/api/get/config/"),
    "get_mdns_name": ("GET", "/api/get/mdns/"),
    "get_led_duty_cycle": ("GET", "/api/get/led_duty_cycle/"),
    "get_serial": ("GET", "/api/get/serial_number/"),
    "get_led_current": ("GET", "/api/get/led_current/"),
    "get_who_am_i": ("GET", "/api/get/who_am_i/"),
    "set_wifi": ("POST", "/api/set/wifi/"),
    "set_mdns": ("POST", "/api/set/mdns/"),
    "save_config": ("POST", "/api/set/config/save/"),
    "connect_wifi": ("POST", "/api/set/wifi/connect/"),
    "pause": ("POST", "/api/set/pause/"),
    "reset_config": ("POST", "/api/reset/config/"),
    "update_wifi": ("PATCH", "/api/update/wifi/"),
    "switch_mode": ("PATCH", "/api/update/device/mode/"),
    "update_camera": ("PATCH", "/api/update/camera/"),
    "update_ota_credentials": ("PATCH", "/api/update/ota/credentials"),
    "update_ap_wifi": ("PATCH", "/api/update/ap/"),
    "set_led_duty_cycle": ("PATCH", "/api/update/led_duty_cycle/"),
    "delete_network": ("DELETE", "/api/delete/wifi"),
    # 注意：源码里 reboot 端点注册的允许方法就是 GET
    "restart_device": ("GET", "/api/reboot/device/"),
}

# 只有串口通道可用的命令（REST 未暴露）
SERIAL_ONLY = ("scan_networks", "get_wifi_status", "get_device_mode", "start_streaming", "get_battery_status")

# 响应体较大、在 UVC/CDC 通道会被 256B 截断的命令
LARGE_RESPONSE = ("get_config", "scan_networks")
