# 小爱鼠标改造语音输入 — 项目入口索引

> 给任何新接手的 Agent 或人类：先读本文件，再按下面的顺序读其他文档。

## 一句话项目简介

把小米蓝牙语音鼠标的语音键和麦克风，改造成**不依赖小米官方软件**的 Windows 语音输入工具：
按键事件 + 麦克风音频都从 BLE 私有协议（GATT AF00 服务）直接抓取。

## 文档阅读顺序（按此顺序读，15 分钟建立完整认知）

1. **`PROBLEM_STATEMENT.md` / `ISSUE-001-按键触发.md`** — 核心难题：模拟按键带 `LLKHF_INJECTED=1` 被输入法忽略。
   **11-27 已裁决**：微信输入法不过滤（✅ 可用），豆包过滤（❌ 需驱动）——细节看 ISSUE-001 的 11-27 更新节。
2. **`DEVLOG.md`** — 完整开发日志：协议逆向过程、M1 验收数据、10 条踩坑教训。
3. **`NEXT_STEPS.md`** — 当前待办（T1~T9）、已知坑速查、关键路径速查、工具清单。
4. **`DESIGN.md` / `FEATURES.md`** — 技术方案设计与功能清单。
5. **`.workbuddy/memory/2026-11-23.md`、`2026-11-24.md`** — 按日工作日志（硬件实测数据、协议结论、
   双进程架构决策、PortAudio/WinRT 死锁等关键坑）。

## 当前状态速览（截至 2026-11-30）

- ✅ **M1 已打通**：鼠标麦克风 → BLE 采集(64位) → 32位解码(asc_lib.dll) → VB-Cable → 系统麦克风 →
  语音识别全链路无官方软件运行。验证：识别结果 "喂，123321。"
- ✅ **M2 已完成（多轮真机验收）**：按键 toggle → WeType 识别上屏；AGC+噪声门+Cable 增益补偿、
  600ms 防抖、VAD 续流(0xD0)、冷却期均已实测通过。**微信输入法注入 ✅；豆包注入 ❌ 确认过滤**（需 WinUHid）。
- ✅ **M3 已完成**：pystray 三态托盘 + tkinter 主窗，明暗随系统；MuteGuard 录音期间解除通信闪避
  （注册表 `UserDuckingPreference=3` 已写入）。
- 🔄 **M4 进行中（四向手势）**：`tools/gesture.py` 引擎已完成——`0xC9` 翻译键开 1.5s 手势窗、
  WH_MOUSE_LL 累积位移+吞没光标、40px 主轴判定、SendInput 注入；已修 DPI 错位/x64 钩子截断/
  回溯种子/重复上报防抖/tap 三重防护。标定 19/20 正确，动作表已持久化到 `config.json` 并接入
  `m2_app.py`。**待真机验收（按住翻译键四向移动只出快捷键、单纯按住出 Enter）**。
- ⏳ 待做：m4-webview（pywebview 三页）、m4-stability、M4.5 体检/向导/浮层、M5 关于页与打包。

## 关键事实速查

- 设备：小米蓝牙语音鼠标，BLE，MAC `FC:14:99:E5:40:3C`，VID `0x2717` / PID `0x501D`
- 私有服务：AF00（AF03 write / AF04 notify 传音频，AF05/AF06 认证控制）；音频 16kHz MMF 帧
- 架构：**双进程** — 64 位 Python 跑 BLE（pywinrt 只有 64 位）+ 32 位 Python（`tools/py32/`）加载
  x86 的 `asc_lib.dll` 解码，管道通信
- 官方软件（反汇编对象）：`C:\Program Files (x86)\Mi Smart Mouse\`（asc_lib.dll / BTDLL.dll / XADLL.dll）

## ⚠️ 三个重要注意点

1. **`tools/sayall-src/` 是第三方开源项目**（SayAll/remote-mic-app-windows，作为参考实现拉下来的），
   **不是本项目的代码**，不要花时间分析它；本项目只借鉴了它的 frida 改 HID 报告思路（仅对标准 HID 设备有效）。
2. **运行环境**：用户终端的 `python` 是 3.14（无 winrt）。跑主程序/BLE 脚本用
   `D:\DEV\python\python.exe`（3.13.12，winrt/pycaw/tkinter 齐全）；解码脚本用 `tools/py32/` 的 32 位 embeddable Python。
3. **高危操作**：重启 `bthserv` 会断开所有 BLE 设备（用户的 SayAll 遥控器会失效）；官方软件运行过之后
   AF00 会 `AccessDenied`。动蓝牙服务前先确认影响面。

## 已知坑 Top 5（细节见 DEVLOG / NEXT_STEPS）

1. 音频格式是 **MMF**，不是 Opus/Speex（60 组参数穷举全失败，别再试）
2. **先建 GATT 订阅再 `import sounddevice`**，顺序反了 WinRT 永久死锁（COM apartment 被 PortAudio 改成 MTA）
3. WASAPI 不支持跨设备 duplex，采集/播放必须两个单向流；播放只能用 `CABLE In 16ch`
4. 按键上报一次按压连发两条（间隔 22ms），需 600ms 防抖
5. 脚本启动前先动一下鼠标唤醒，否则连不上

## tools/ 目录怎么用

不逐个看。按 `NEXT_STEPS.md` 的工具清单按需查，常用的：
- `tools/m2_app.py` — **主程序**（语音通道 + 托盘 + 主窗 + 手势）
- `tools/gesture.py` — 四向手势引擎（测试：`test_gesture.py`，标定：`gesture_calibrate.py`）
- `tools/decode_service.py` — 32 位解码子进程
- `tools/diag_gatt.py` / `gatt_winrt.py` — GATT 服务枚举诊断
- `tools/m1_pipeline.py` — M1 主流水线（历史核心成果）
- `tools/capture/` — 抓包数据
