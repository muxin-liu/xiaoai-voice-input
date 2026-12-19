# 声鼠 VoxMouse

专为 **小米小爱蓝牙语音鼠标（Mi Smart Mouse / XASB01ME）** 打造的 Windows 开源语音输入与手势效率伴侣。

无需安装小米官方软件，**绝不修改 Windows 默认扬声器**，通过原生 BLE 协议直连鼠标硬件，将闲置的「红色语音键」与「侧边翻译键」改造成高效率的 **微信输入法语音输入** 与 **四向悬浮手势工具**。

![按键映射主界面](docs/images/preview_keys.png)

---

## 核心特性

- **原生 BLE 直连（免官方驱动）**：直接订阅鼠标 GATT `0xAF00` 语音与按键通道，支持断线自动重连、休眠唤醒恢复与独占冲突提示。
- **实时 Opus 语音桥接（零改动默认扬声器）**：内置 `libopus` 解码器 + 80 Hz 高通滤噪 + Soft AGC 自动增益，静默写入 VB-Cable 虚拟声卡（`CABLE Input` → `CABLE Output`），不干扰外放/耳机声音。
- **微信输入法无缝语音输入**：单击红色语音键即可开始说话，再按一次停止上屏；采用硬件级 PS/2 扫描码触发（默认 `左 Ctrl + 左 Win`），稳定兼容。
- **侧边翻译键双模式改造**：
  - **短按**：默认发送 `回车 (Enter)`，语音说完顺手提交发送（可在界面自定义）。
  - **长按**：呼出 **45% 半透明极简磨砂四向悬浮 HUD**，支持 **420 ms 悬停自动确认**、任意换向重新瞄准与拉回中心取消。默认四向动作：**左 = 复制 (`Ctrl+C`)、右 = 粘贴 (`Ctrl+V`)、上 = 撤销 (`Ctrl+Z`)、下 = 换行 (`Shift+Enter`)**。
- **Xiaomi HyperOS / Miuix 设计语言**：严格遵循官方 Miuix 视觉与色彩规范（浅色 `#F7F7F7` / OLED 纯黑深色 `#000000` + `#3482FF` 澎湃蓝 + 粗轨道胶囊滑块 + Folme 物理弹簧动效），内置正版 `MiSans` 字体，附带 6 步新手向导、配置导入导出、开机自启与一键脱敏诊断信息复制。

| 连接与音频链路 | 深色主题设置页 | 45% 磨砂四向手势 HUD |
| :---: | :---: | :---: |
| ![连接页](docs/images/preview_connection.png) | ![深色设置页](docs/images/preview_settings_dark.png) | ![四向 HUD](docs/images/preview_hud.png) |

---

## 下载与安装（Windows 10 / 11 64 位）

前往右侧 **[Releases](https://github.com/muxin-liu/xiaoai-voice-input/releases)** 页面下载最新版本，提供两种形态：

1. **图形化安装版（推荐）**：`声鼠_VoxMouse_v1.1.0_安装版Setup.exe`
   - 内置澎湃风格安装向导，支持自定义安装目录、桌面与开始菜单快捷方式，并注册 Windows「应用与功能」标准卸载。
2. **免安装单文件版**：`声鼠_VoxMouse_v1.1.0_免安装版.exe`
   - 单个 EXE 双击即用，不写注册表，适合 U 盘随身携带或快速试用。

### 前置准备（约 2 分钟）

1. **蓝牙配对鼠标**：在 Windows 蓝牙设置中正常配对并连接 `Mi Smart Mouse`。
2. **安装 VB-Cable 虚拟声卡**：前往 [vb-audio.com/Cable](https://vb-audio.com/Cable/) 下载并安装，完成后**只需把「默认录音/输入设备」或微信输入法麦克风设为 `CABLE Output`**，切勿更改默认播放设备。
3. **微信输入法语音快捷键**：打开微信输入法设置 → 语音输入 → 确认快捷键为 `左 Ctrl + 左 Win`（或与声鼠软件内保持一致），模式选择「长按说话」。
4. 首次启动声鼠后，可按内置 **6 步新手引导** 一键检测蓝牙、VB-Cable 音频链路与微信语音唤起状态。

---

## 硬件与输入法兼容性说明

- **支持硬件**：小米小爱蓝牙语音鼠标（`Mi Smart Mouse`，型号 `XASB01ME`）。
- **关于其他语音输入法**：经管理员权限实测，豆包输入法与部分独立语音听写工具会过滤带有 `LLKHF_INJECTED` 标记的用户态模拟按键，因此 v1.0 聚焦于对 **微信输入法（WeType）** 提供稳定、零折腾的开箱体验。

---

## 源码运行与本地打包

环境要求：**Windows 10/11**、**Python 3.13**（64 位）。

```powershell
# 1. 安装依赖
py -3.13 -m pip install -r requirements.txt

# 2. 启动主程序（系统托盘运行）
py -3.13 run_voxmouse.py

# 3. 运行单元测试（56 项）
py -3.13 -m unittest discover -s tests -p "test_*.py"
```

### 重新打包分发版

```powershell
# 1. 构建绿色目录版 + 打包载荷 zip
py -3.13 -m PyInstaller --noconfirm --clean voxmouse.spec
Compress-Archive -Path dist/声鼠_VoxMouse/* -DestinationPath dist/声鼠_VoxMouse_v1.1.0_win64.zip -Force

# 2. 构建免安装单文件版 EXE
py -3.13 -m PyInstaller --noconfirm --clean voxmouse_portable.spec

# 3. 构建图形化安装版 Setup.exe（自动内嵌 win64.zip）
py -3.13 -m PyInstaller --noconfirm --clean voxmouse_setup.spec
```

---

## 项目结构

```text
├── run_voxmouse.py          # 主程序入口（支持 --settings / --wizard 参数）
├── config.default.json      # 默认配置模板
├── src/mouse_voice/
│   ├── ble/                 # BLE 设备扫描、连接与 GATT 0xAF00 监听
│   ├── protocol/            # 鼠标按键/语音协议解析与 Opus 解码（内置 libopus-0.dll）
│   ├── audio/               # VB-Cable 路由、80Hz 高通滤波与 Soft AGC 音频前端
│   ├── input/               # PS/2 扫描码热键注入、语音状态机与 420ms 悬停四向手势引擎
│   ├── ui/                  # HyperOS 风格 WebView2 设置主窗体、托盘与 45% 磨砂 HUD
│   └── core/                # 配置持久化、事件总线、单实例锁与系统诊断工具
├── installer/setup_gui.py   # 图形化安装向导与卸载器注册脚本
├── assets/                  # MiSans 字体、图标与鼠标硬件素材
├── tests/                   # 56 项核心模块单元测试
└── docs/                    # 协议分析、架构契约与设计规范文档
```
