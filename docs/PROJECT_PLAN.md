# 小米小爱蓝牙语音鼠标改造 · 全项目制作与多对话并行规划

> 目标：不依赖小米官方软件、不修改系统默认音频输出设备，把 **小米小爱蓝牙语音鼠标（`Mi Smart Mouse` / `VID_2717 PID_501D` / `ATB110x`）** 改造成：
> 1. **语音键** → 系统级语音输入（经 VB-Cable 喂给微信输入法，文字直接上屏到当前光标处）；
> 2. **翻译键** → 按住拖动鼠标上下左右触发常用快捷键（鼠标手势）。
>
> 兼容要求：后台可与 **SayAll 无线麦（只管小爱遥控器 `C0:5D:39:C2:ED:DB`）** 同时常驻，平时交替使用。

---

## 一、整体制作路线图（6 个阶段）

先用一张依赖图看清：**哪些必须串行卡关，哪些可以立刻开多个对话框并行干**。

```mermaid
flowchart TD
    P0["阶段 0：实机抓包与契约锁定（必须最先完成）"]
    P1["阶段 1：MVP 语音链路跑通（BLE 音频 -> VB-Cable -> 微信输入法出字）"]
    P2["阶段 2：翻译键手势与快捷键引擎"]
    P3["阶段 3：视觉资产设计（LOGO / 托盘图标 / HUD 图标）"]
    P4["阶段 4：桌面 UI（系统托盘 / 不抢焦点浮窗 / 设置面板）"]
    P5["阶段 5：总装联调、稳定性加固与打包发布"]

    P0 --> P1
    P0 --> P2
    P0 -.可立刻并行.-> P3
    P0 -.基于契约可并行.-> P4
    P1 --> P5
    P2 --> P5
    P3 --> P4
    P4 --> P5
```

### 各阶段目标与亲手验收标准

| 阶段 | 核心目标 | 依赖前置 | 阶段结束时的亲手验收方法 |
| :--- | :--- | :--- | :--- |
| **阶段 0：硬件抓包与契约锁定** | 实机抓包确认：语音键/翻译键的 `0xAF06` 键值与按下/松开映射、`0xD0`/`0xD1` 启停音频流、40B 音频包解码验证；落盘目录结构与 `docs/protocol.md`、`docs/contracts.md` | 无（已基本突破，仅差最后 15 秒人声解码确认） | 按下/松开语音键和翻译键均打印准确日志；录下一段 5 秒人声解码成 `.wav` 播放能清晰听见人声 |
| **阶段 1：MVP 语音输入跑通** | 完成 BLE 断线重连 + 实时解码 + 定向输出至 `CABLE Input`（不改默认播放设备）+ 触发微信输入法收音与结束 | 阶段 0 | 打开记事本，按住语音键说一句话并松开，文字准确出现在光标处；同时检查 Windows 声音设置，默认扬声器仍为 `Mi Monitor` |
| **阶段 2：翻译键四向手势引擎** | 基于 `0xAF06` 翻译键按下/松开事件，监听鼠标位移超过阈值判定上下左右，松开派发可配置快捷键 | 阶段 0 | 在浏览器/记事本中按住翻译键分别向上/下/左/右拖动并松开，准确触发复制/粘贴/撤销/切换窗口等预设快捷键 |
| **阶段 3：品牌与图标视觉资产** | 设计项目 LOGO、`.ico` 应用图标、多状态托盘图标（待机/录音/手势/断开）、HUD 方向图标 | **无硬依赖，可立刻开新对话** | 在 Windows 深色/浅色任务栏 100%~150% 缩放下预览图标清晰可辨，文件命名与尺寸全部符合资产清单 |
| **阶段 4：托盘、浮窗 HUD 与设置界面** | `pystray` 托盘控制 + **不抢焦点**的录音指示条与四向手势圆盘 + `pywebview` 配置页（改热键/语音模式/灵敏度） | 阶段 0 接口契约 + 阶段 3 图标（可先用占位图并行开发） | 在记事本输入时触发语音/手势浮窗，**光标不丢失**；设置页修改快捷键后即时生效并落盘 |
| **阶段 5：总装联调与打包分发** | 合并全部模块、处理鼠标休眠重连与防重复启动、`PyInstaller` 打包 `.exe`、开机自启与使用说明 | 阶段 1~4 全部完成 | 双击打包后的 `.exe`，完成记事本语音出字 + 四向手势 + 与 SayAll 遥控器交替使用 + 休眠唤醒恢复全套实测 |

---

## 二、多对话框并行分工方案（拆成 5 个独立对话）

为了让多个对话框各干各的、最后拼起来**零冲突**，按如下 **5 条工作线** 拆分：

| 对话框编号 | 负责角色 | 负责目录 / 产出物 | 何时可以开启 |
| :--- | :--- | :--- | :--- |
| **对话 1（本对话）** | **总控架构师 & 硬件抓包** | `docs/`、`_workflow/`、`src/mouse_voice/core/` | **正在进行**（完成阶段 0 最终解码） |
| **对话 2** | **视觉与图标设计师** | `assets/logo/`、`assets/icons/` | **现在就能开！**（不依赖任何代码） |
| **对话 3** | **BLE 语音与虚拟麦克风工程师** | `src/mouse_voice/protocol/`、`src/mouse_voice/audio/` | 阶段 0 产出 `docs/protocol.md` 后立刻开启 |
| **对话 4** | **按键状态机与鼠标手势工程师** | `src/mouse_voice/input/` | 阶段 0 产出 `docs/protocol.md` 后立刻开启 |
| **对话 5** | **桌面 UI 与浮窗交互工程师** | `src/mouse_voice/ui/` | 确认 `docs/contracts.md` 后即可用 Mock 数据并行开发 |

---

## 三、统一工程目录与文件存放规范

全部项目文件均放在当前工作区 `d:\DEV\AI\小爱鼠标改造语音输入-gemini\` 下，重要产出与临时流程文件严格分目录：

```text
d:\DEV\AI\小爱鼠标改造语音输入-gemini\
├── _workflow/                 # 不重要的临时/流程性文件（抓包脚本、原始日志、测试 wav 等）
│   └── probes/
├── docs/                      # 重要项目文档
│   ├── PROJECT_PLAN.md        # [对话1] 本规划文档
│   ├── protocol.md            # [对话1] 抓包结论：0xAF05/0xAF06 报文、键值与音频编码
│   └── contracts.md           # [对话1] 状态枚举、事件总线与 config.json 字段契约
├── assets/                    # 视觉资产（全部由对话 2 维护）
│   ├── logo/
│   │   ├── logo.svg
│   │   └── logo_512.png
│   └── icons/
│       ├── app.ico            # 含 16/24/32/48/64/128/256 多分辨率
│       ├── tray_idle.png      # 64x64 透明 PNG：待机已连接
│       ├── tray_voice.png     # 64x64 透明 PNG：录音中（高亮色）
│       ├── tray_gesture.png   # 64x64 透明 PNG：手势激活中
│       └── tray_offline.png   # 64x64 透明 PNG：未连接（灰态）
├── src/mouse_voice/           # 正式 Python 3.13 源码包
│   ├── core/                  # [对话1] config.py / events.py / state.py
│   ├── protocol/              # [对话3] ble_client.py / codec.py
│   ├── audio/                 # [对话3] cable_sink.py
│   ├── input/                 # [对话4] voice_controller.py / gesture_engine.py / hotkey_sender.py
│   ├── ui/                    # [对话5] tray.py / hud_overlay.py / settings_app.py
│   └── main.py                # [对话1] 总装启动入口、单实例锁
├── config.default.json        # 默认配置模板
├── scripts/                   # 正式构建与打包脚本（如 PyInstaller）
└── tests/                     # 单元测试与硬件 Mock 桩
```

### 关键接口契约（供各对话框对齐）

1. **核心状态枚举（`AppState`）**：
   - `DISCONNECTED`：鼠标未连接 / 正在重连
   - `IDLE`：已连接待机
   - `VOICE_ACTIVE`：语音键触发中（正在推流到 VB-Cable + 微信输入法收音）
   - `GESTURE_ARMED`：按住翻译键，未超死区
   - `GESTURE_DIR`：附带方向 `UP` / `DOWN` / `LEFT` / `RIGHT` 及目标快捷键名
2. **配置文件结构（`config.json` 草案）**：
   ```json
   {
     "device": {
       "mac": "fc:14:99:e5:40:3c",
       "vid": "2717",
       "pid": "501d"
     },
     "audio": {
       "output_device_keyword": "CABLE Input",
       "sample_rate": 16000,
       "gain": 1.0
     },
     "voice": {
       "mode": "hold",
       "ime_trigger_hotkey": "待实测微信输入法快捷键",
       "start_delay_ms": 120,
       "stop_tail_ms": 250
     },
     "gesture": {
       "enabled": true,
       "deadzone_px": 45,
       "lock_cursor_while_holding": false,
       "actions": {
         "up":    { "label": "复制",   "hotkey": "ctrl+c" },
         "down":  { "label": "粘贴",   "hotkey": "ctrl+v" },
         "left":  { "label": "撤销",   "hotkey": "ctrl+z" },
         "right": { "label": "切换窗口", "hotkey": "alt+tab" }
       }
     }
   }
   ```

---

## 四、各并行对话框开场 Prompt 模板（可直接复制）

### 模板 A：给「对话 2 · 视觉与图标设计师」（现在就能开！）

```text
我正在做一个 Windows 桌面工具，把小米小爱蓝牙语音鼠标改造成「系统级无线语音输入 + 翻译键四向手势快捷键」工具（类似 SayAll 无线麦，极简、轻快、科技感、适配 Windows 11）。

请你负责设计并生成全套视觉资产，所有文件保存到当前工作区目录：
d:\DEV\AI\小爱鼠标改造语音输入-gemini\assets\
（临时草稿或流程脚本请放到 d:\DEV\AI\小爱鼠标改造语音输入-gemini\_workflow\ 下，不要写到 C 盘。）

需要产出：
1. 项目名字建议（给我 3 个简短好记的中英文备选名）和配色方案（浅色/深色任务栏都清晰）。
2. 主品牌 LOGO：assets/logo/logo.svg 与 assets/logo/logo_512.png（融合鼠标/声波/麦克风的极简几何风格）。
3. Windows 应用图标：assets/icons/app.ico（包含 16/24/32/48/64/128/256 多分辨率）。
4. 4 个系统托盘状态图标（64x64 透明 PNG，线条粗细需保证缩放到 16x16 时依然清晰锐利）：
   - assets/icons/tray_idle.png（待机已连接）
   - assets/icons/tray_voice.png（录音中，醒目高亮色）
   - assets/icons/tray_gesture.png（手势激活中）
   - assets/icons/tray_offline.png（未连接，低饱和灰态）

先给我 2~3 套视觉方向和命名提案，确认后再批量生成最终文件。
```

### 模板 B：给「对话 3 · BLE 语音与虚拟麦克风工程师」（阶段 0 抓包完成后开）

```text
我正在开发 Windows Python 3.13（py -3.13）工具，把小米小爱蓝牙语音鼠标（MAC: fc:14:99:e5:40:3c, VID_2717, PID_501D, 芯片 ATB110x）的语音流转发到 VB-Cable。
请先阅读 d:\DEV\AI\小爱鼠标改造语音输入-gemini\docs\protocol.md 和 docs\contracts.md。

你只负责以下两个目录（临时测试文件放 _workflow/）：
- src/mouse_voice/protocol/（BLE 0xAF00 连接、0xAF05 帧写入、0xAF06 通知解析、断线重连、音频流解码为 16kHz/16bit 单声道 PCM）
- src/mouse_voice/audio/（用 sounddevice 定向写入 VB-Audio Virtual Cable 的 CABLE Input，严禁修改系统默认音频输出设备，空闲时释放流以便与 SayAll 交替使用）

要求：
1. 做好线程安全与断连自动重连（兼容鼠标休眠唤醒）。
2. 提供独立可运行的命令行测试脚本，能在不启动 UI 的情况下，验证“对着鼠标说话 -> CABLE Output 收到清晰声音”。
```

### 模板 C：给「对话 4 · 按键状态机与鼠标手势工程师」（阶段 0 抓包完成后开）

```text
我正在开发 Windows Python 3.13（py -3.13）小米小爱鼠标改造工具。
请先阅读 d:\DEV\AI\小爱鼠标改造语音输入-gemini\docs\protocol.md 和 docs\contracts.md。

你只负责目录：src/mouse_voice/input/（临时测试文件放 _workflow/）
需要实现 3 个清晰解耦的模块：
1. voice_controller.py：接收来自 BLE 0xAF06 的语音键事件，支持按住说话（hold）和点按开关（toggle）双模式，协调 0xD0/0xD1 音频启停并发送热键触发微信输入法收音与上屏。
2. gesture_engine.py：接收来自 BLE 0xAF06 的翻译键按下/松开事件，按住期间追踪鼠标位移，超过 deadzone_px 后实时判定上/下/左/右方向并通过事件总线通知 UI，松开后派发对应快捷键。
3. hotkey_sender.py：基于 Win32 SendInput 稳定发送组合键（支持 ctrl/alt/shift/win + 键位）。

完成后提供独立验证脚本，让我能亲手按翻译键拖动鼠标验证四向快捷键。
```

### 模板 D：给「对话 5 · 桌面 UI 与浮窗交互工程师」（契约确认后即可并行开）

```text
我正在开发 Windows Python 3.13（py -3.13）小米小爱鼠标改造工具（已预装 pystray、pywebview、pillow）。
请先阅读 d:\DEV\AI\小爱鼠标改造语音输入-gemini\docs\contracts.md，图标资产位于 assets/icons/（若尚未生成可先用代码绘制临时占位图）。

你只负责目录：src/mouse_voice/ui/（临时测试文件放 _workflow/）
需要实现 3 个组件，并提供一个带模拟按钮的 UI 演示脚本（不依赖真实鼠标硬件即可测试）：
1. tray.py：系统托盘图标随 AppState 切换，右键菜单含“语音模式切换（按住/点按）”、“启用/禁用手势”、“设置”、“退出”。
2. hud_overlay.py：极简半透明浮窗，必须设置 WS_EX_NOACTIVATE | WS_EX_TOPMOST | WS_EX_TOOLWINDOW，**严禁抢占当前输入焦点（记事本光标不能丢）**。
   - 录音时：屏幕底部居中出现小巧语音状态胶囊（可带音量跳动条）。
   - 按住翻译键时：光标附近出现四向手势指示盘，实时高亮当前方向对应的快捷键名称。
3. settings_app.py：使用 pywebview 做的现代风设置页，读写 config.json（语音模式、微信输入法快捷键、VB-Cable 设备、四向手势快捷键与死区灵敏度）。
```

---

## 五、关键风险清单（提前避坑）

1. **语音编解码精确参数（阶段 0 最后确认项）**：
   - 已确认通过 `0xD0` 启动语音后鼠标每秒推送 50 包（20ms/包）、每包 40B 音频数据（16kbps），需录一段真实人声最终锁定确切解码器参数并亲耳验收。
2. **输入法触发可靠性**：
   - 微信输入法是否支持通过外部程序模拟全局快捷键稳定唤起/结束语音输入，需要实测（以及确认是否要加入 100~200ms 缓冲防吞字）。
   - 若微信输入法热键受限，备选路线是直接将解码后的 PCM 送入本地/云端 ASR 再 `SendInput` 上屏。
3. **浮窗抢焦点问题**：
   - 浮窗 HUD 必须使用 Win32 `WS_EX_NOACTIVATE` + `SW_SHOWNOACTIVATE`，避免抢走记事本光标导致无法上屏。
4. **双 Python 版本问题**：
   - 本机默认 `python` 是 3.14，所有正式脚本和打包命令必须统一使用 `py -3.13`（或创建指向 `D:\DEV\python\python.exe` 的 `.venv`）。
