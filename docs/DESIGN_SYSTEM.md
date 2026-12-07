# 声鼠 · VoxMouse 设计语言规范（Design System v1.0）

> 本规范定义了 **声鼠（VoxMouse）** Windows 11 桌面端全套视觉与交互语言，覆盖品牌 Logo、系统托盘状态、**不抢焦点浮窗 HUD（开放式键帽罗盘 & 语音胶囊）** 以及后续 `pywebview` 全部设置与控制页面。
> 机器可读设计令牌同步维护于 [design_tokens.json](../assets/design_tokens.json)。

---

## 1. 品牌视觉基因与核心原则

**定位**：专为小米小爱蓝牙语音鼠标打造的 Windows 11 原生级「无线语音输入 + 开放式手势快捷键」桌面工具。

1. **Win11 Fluent 原生秩序**：采用 Windows 11 标志性的圆角方底（Squircle）、Mica 云母层级、Acrylic 磨砂玻璃与 1px 极细微光描边，融入系统不违和。
2. **一抹小米橙（Signature Mi Orange `#FF6900`）**：致敬小米小爱鼠标实体机身上的标志性语音键。界面保持冷静克制的深灰/纯白/靛蓝骨架，将小米橙**克制地留给语音核心触发点、主硬件激活态与关键引导焦点**，一眼传达硬件血统而不显花哨。
3. **键帽即语言，拒绝写死语义**：手势浮窗与快捷键配置统一采用**物理键帽（Keycap）视觉语言**直接呈现按键（如 `Ctrl` + `C`、`Space`、`Backspace`），不硬编码“复制/粘贴”等固定业务文案，确保后续可自由拓展任意组合键、宏与多场景方案（Profiles）。
4. **外围视觉零打扰**：浮窗 HUD 严格遵循 `WS_EX_NOACTIVATE | WS_EX_TOPMOST | WS_EX_TOOLWINDOW`，出现和消失必须干脆利落（90~140ms），绝不抢焦点、不遮挡主视线。

---

## 2. 色彩系统（Color System）

### 2.1 品牌与硬件强调色

| Token | Hex / Value | 用途说明 |
| :--- | :--- | :--- |
| `--vm-brand-primary` | `#2563EB` | Win11 科技靛蓝：主按钮、待机已连接态、导航选中态 |
| `--vm-brand-primary-hover` | `#1D4ED8` | 主按钮悬停态 |
| `--vm-brand-mi-orange` | `#FF6900` | **小米橙核心点缀**：Logo 语音键、录音激活呼吸点、硬件连接核心标识 |
| `--vm-brand-mi-orange-light` | `#FF8533` | 渐变亮部 / 高光微粒 |
| `--vm-brand-mi-orange-soft` | `rgba(255, 105, 0, 0.16)` | 语音激活或重要硬件标签的浅橙底衬 |

### 2.2 四态状态语义色（与 `AppState` 严格对齐）

| `AppState` | 主色 / 渐变 | 托盘轮廓 | 视觉心智 |
| :--- | :--- | :--- | :--- |
| `IDLE`（已连接待机） | `#3B82F6` → `#2563EB` + 橙芯 `#FF6900` | 蓝底白鼠 + 小米橙语音键 | 沉稳就绪，一眼认出小米鼠标 |
| `VOICE_ACTIVE`（录音中） | `#FF8533` → `#FF6900` → `#E11D48` | 橙红底 + 白色三柱声波 | 强烈收音聚焦，呼应实体红/橙语音键 |
| `GESTURE_ARMED` / `GESTURE_DIR` | `#2DD4BF` → `#14B8A6` → `#0D9488` | 青绿底 + 白色四向分离箭头 | 与蓝/橙彻底拉开色相，方位指向清晰 |
| `DISCONNECTED`（未连接） | `#7B8698`（中岩灰） | 灰底半透鼠 + 白色斜切断开线 | 针对深色 `#202020` 与浅色 `#F3F3F3` 任务栏双向调校对比度，绝不“隐身” |

### 2.3 双主题表面层级（Windows 11 Dark / Light 自适应）

| 层级 Token | 深色模式（Dark · 默认推荐） | 浅色模式（Light） | 使用场景 |
| :--- | :--- | :--- | :--- |
| `--vm-bg-canvas` | `#111318` | `#F3F5F9` | 窗口底层画布 |
| `--vm-bg-mica` | `#181B22` | `#ECEFF5` | 侧边导航栏 / 顶部状态条 |
| `--vm-bg-card` | `#1F232D` | `#FFFFFF` | 设置项分组卡片 |
| `--vm-bg-card-hover` | `#262B37` | `#F8FAFC` | 可点击行悬停态 |
| `--vm-bg-acrylic-hud` | `rgba(20, 23, 30, 0.84)` | `rgba(250, 251, 254, 0.86)` | 不抢焦点浮窗 HUD 磨砂底盘 |
| `--vm-border-subtle` | `rgba(255, 255, 255, 0.08)` | `rgba(15, 23, 42, 0.08)` | 常规卡片与分隔线（1px） |
| `--vm-border-strong` | `rgba(255, 255, 255, 0.16)` | `rgba(15, 23, 42, 0.16)` | 悬浮描边、HUD 外环微光、键帽描边 |
| `--vm-text-primary` | `#F8FAFC` | `#0F172A` | 标题、核心值、键帽字符 |
| `--vm-text-secondary` | `#A1AEC2` | `#475569` | 说明文字、副标题 |
| `--vm-text-muted` | `#6B788E` | `#7C8A9E` | 禁用态、硬件 MAC 地址、次要提示 |

---

## 3. 字体、圆角与间距规范

### 3.1 字体栈
- **UI 正文字体**：`'Segoe UI Variable', 'Segoe UI', 'Microsoft YaHei UI', system-ui, sans-serif`
- **快捷键键帽 / 数值 / MAC 专用等宽字体**：`'Cascadia Mono', 'JetBrains Mono', 'Consolas', monospace`（开启 `font-variant-numeric: tabular-nums` 防止音量/延迟数字跳动）

### 3.2 字阶（Type Scale）
- **页面主标题**：`20px / 600 / lh 28px`
- **卡片组标题**：`14px / 600 / lh 20px`
- **正文 / 控件标签**：`13px / 400 / lh 20px`
- **辅助说明**：`12px / 400 / lh 16px`
- **键帽文字（Keycap）**：`12px / 600 / lh 16px / letter-spacing 0.02em`

### 3.3 圆角与网格
- 基础间距单位：`4px`（卡片内边距 `16px`，页面边距 `24px`，卡片间距 `16px`，列表行间距 `10px`）
- 圆角阶梯：
  - `6px`：物理键帽（Keycap）、小徽章
  - `8px`：输入框、常规按钮、下拉选项
  - `12px`：设置分组卡片、快捷键槽位
  - `16px`：大面板容器、HUD 卡片
  - `9999px`：语音输入胶囊 HUD、状态圆点、分段开关

---

## 4. 图标与视觉资产映射清单

全部正式资产位于 `assets/` 目录（构建源脚本位于 `_workflow/design/build_assets.py`）：

| 资产路径 | 规格 | 用途 |
| :--- | :--- | :--- |
| `assets/logo/logo.svg` | 512×512 矢量 SVG | 设置页品牌头图、关于页、文档与高分屏展示 |
| `assets/logo/logo_512.png` | 512×512 透明 PNG | 安装包、欢迎卡片、托盘弹窗头图 |
| `assets/icons/app.ico` | 16/24/32/48/64/128/256 多帧 | Windows `.exe` 图标、窗口标题栏、任务栏（≤32px 已做独立光学加粗） |
| `assets/icons/tray_idle.png` | 64×64 透明 PNG（含 SVG 源） | `AppState.IDLE` 系统托盘 |
| `assets/icons/tray_voice.png` | 64×64 透明 PNG（含 SVG 源） | `AppState.VOICE_ACTIVE` 系统托盘 |
| `assets/icons/tray_gesture.png` | 64×64 透明 PNG（含 SVG 源） | `AppState.GESTURE_ARMED` / `GESTURE_DIR` 系统托盘 |
| `assets/icons/tray_offline.png` | 64×64 透明 PNG（含 SVG 源） | `AppState.DISCONNECTED` 系统托盘 |
| `assets/icons/hud/hud_up.{svg,png}` | 64×64 纯几何矢量/PNG | 开放式手势罗盘 · 上方向箭头 |
| `assets/icons/hud/hud_down.{svg,png}` | 64×64 纯几何矢量/PNG | 开放式手势罗盘 · 下方向箭头 |
| `assets/icons/hud/hud_left.{svg,png}` | 64×64 纯几何矢量/PNG | 开放式手势罗盘 · 左方向箭头 |
| `assets/icons/hud/hud_right.{svg,png}` | 64×64 纯几何矢量/PNG | 开放式手势罗盘 · 右方向箭头 |
| `assets/icons/hud/hud_center.{svg,png}` | 64×64 纯几何矢量/PNG | 手势罗盘中心死区锚点环 |
| `assets/icons/hud/hud_mic.{svg,png}` | 64×64 纯几何矢量/PNG | 语音胶囊 HUD 麦克风图标 |
| `assets/icons/hud/hud_wave.{svg,png}` | 64×64 纯几何矢量/PNG | 语音态静态/回退声波图标 |
| `assets/icons/hud/hud_offline.{svg,png}` | 64×64 纯几何矢量/PNG | 浮窗轻提示 · 鼠标断连图标 |

---

## 5. 核心组件设计语言

### 5.1 物理键帽组件（Keycap Badge）
整个软件（HUD 浮窗 + 设置页快捷键配置）统一用 **Keycap 键帽** 表达按键，取代呆板的纯文字：
- **单键形态**：`Space`、`Backspace`、`Esc`、`Enter`、`Tab`
- **组合键形态**：多个独立键帽之间用极轻的 `+`（透明度 `0.4`）或 `4px` 紧凑间距排列，例如 `[Ctrl]` `[C]`、`[Ctrl]` `[Shift]` `[T]`
- **立体细节**：背景 `--vm-keycap-bg`，1px 边框 `--vm-keycap-border`，阴影 `inset 0 1px 0 rgba(255,255,255,0.16), 0 2px 0 var(--vm-keycap-shadow)`，呈现克制的实体按键触感。
- **激活高亮态（手势命中时）**：键帽底色转为半透青绿/实心青绿 `#14B8A6`（或按配置使用小米橙 `#FF6900`），文字纯白，底部阴影压缩 `1px` 并下移 `1px`（模拟“按下触发”的微物理反馈）。

### 5.2 开放式手势罗盘 HUD（Open Radial Keycap HUD）
彻底摒弃写死的中文动作方块，采用**数据驱动、可无限扩展的极简玻璃罗盘**：

- **整体形态**：
  - 鼠标按住翻译键时，在光标中心出现一套极简半透磨砂组件（默认约 `268px × 208px`，背景全透明，仅中心锚点 + 四个独立悬浮键帽胶囊可见，视觉极轻、绝不糊成一坨大方块！）。
  - **中心死区锚点**：`40px × 40px` 圆形磨砂玻璃环，内嵌 `hud_center` 锚点图标；拖动超过 `deadzone_px` 时，中心环外圈旋转/高亮指向命中方向的微光弧线。
  - **四向开放槽位**：上、下、左、右各悬浮一枚**方向键帽胶囊**（`hud_<dir>` 微箭头 + 动态键帽组 `keys[]`）。
    - **未命中（Armed）**：磨砂半透暗玻璃，键帽清晰但低调（透明度 `0.85`）。
    - **方向命中（Active）**：胶囊平滑放大 `1.06x`（`90ms`），边框亮起 `#2DD4BF` 青绿微光，箭头与键帽高亮；其余未命中方向柔退至 `0.42` 透明度，视觉焦点 100% 锁定。
    - **松手派发**：键帽快速执行 `60ms` 轻压反馈后整体 `110ms` 淡出。

- **开放式接口契约（供阶段 4 UI 与后续扩展遵守）**：
  ```json
  {
    "profile": "default",
    "activeDirection": "up",
    "slots": [
      { "dir": "up",    "keys": ["Ctrl", "C"],      "hotkey": "ctrl+c",    "enabled": true },
      { "dir": "down",  "keys": ["Ctrl", "V"],      "hotkey": "ctrl+v",    "enabled": true },
      { "dir": "left",  "keys": ["Backspace"],      "hotkey": "backspace", "enabled": true },
      { "dir": "right", "keys": ["Space"],          "hotkey": "space",     "enabled": true }
    ]
  }
  ```
  - **开放扩展能力**：
    1. `keys` 为任意字符串数组，自动适配 1~4 个键帽宽度，不裁剪、不写死名称；
    2. 未来新增自定义预设组（如“剪辑模式 / 浏览模式 / 代码模式”）、或扩展 8 方向/斜向槽位时，只需变更 `slots` 数组即可由同一 HUD 渲染引擎自动排版；
    3. 若某方向 `enabled: false` 或未绑定，槽位自动隐藏或呈现极淡占位点，保持干净。

### 5.3 底部语音状态胶囊 HUD（Floating Voice Pill）
- **位置与尺寸**：屏幕底部居中（距任务栏上方 `28px`），尺寸约 `196px × 42px`，全圆角 `9999px`。
- **结构（从左到右）**：
  1. **状态光点**：`8px` 小米橙 `#FF6900` 柔和呼吸光点；
  2. **麦克风徽标**：`18px` `hud_mic.svg`；
  3. **实时 5 柱音量律动条**：高度随实时 PCM RMS 音量动态缩放，配色为 `#FF8533 → #FF6900 → #F43F5E`；
  4. **极简模式标签**（可选，等宽大写 `11px`）：如 `HOLD` / `LOCK`（点按锁定模式），不堆砌冗长中文句子。

---

## 6. 全软件页面布局语言（供后续 `pywebview` 界面统一遵循）

后续软件所有页面（设置中心、手势方案管理、音频与连接诊断、关于页）统一采用 **Win11 Settings 轻量化双栏架构**（建议默认窗口尺寸 `780 × 540`，最小 `680 × 480`）：

1. **左侧紧凑导航栏（宽度 `196px`，`--vm-bg-mica`）**：
   - 顶部品牌区：`28px` `logo.svg` + **声鼠** `VoxMouse`（副标极小版本号）
   - 导航项（圆角 `8px`，选中态左侧 `3px` 靛蓝/小米橙指示条）：
     - 概览与设备（蓝牙连接状态、电池/信号、与 SayAll 共存状态）
     - 语音输入（按住/点按模式、触发热键录制、VB-Cable 设备与增益、防吞字缓冲）
     - 手势快捷键（交互式四向/多向可视化鼠标映射面板 + 开放式方案 Profile 列表 + 死区灵敏度滑块）
     - 通用设置（开机自启、HUD 位置与透明度、深浅主题跟随系统）
   - 底部硬件状态胶囊：实时显示小米鼠标在线/离线状态点 + 快速重连按钮。

2. **右侧主内容区（`--vm-bg-canvas`，内边距 `24px`）**：
   - **卡片式分组（Setting Group Card）**：圆角 `12px`，`--vm-bg-card` + `1px --vm-border-subtle`，每条设置项左侧“标题 + 一行浅灰副说明”，右侧“控件（开关 / 分段选择 / 键帽录制框 / 滑块）”。
   - **快捷键录制器（Hotkey Recorder）**：点击后进入录制态（边框亮起小米橙 `#FF6900` 脉冲微光，提示“请按下任意组合键...”），按下即实时渲染为标准物理键帽组件，支持单键（如 `Space`、`Backspace`）与任意修饰组合键。
   - **手势配置页核心视觉**：页面顶部直接内嵌一个**可点击交互的四向罗盘画布**（与 HUD 完全同源的视觉语言），点击上/下/左/右任意键帽胶囊即可原地录制或替换快捷键，所见即所得！

---

## 7. 动效规范（Motion）

| 场景 | 时长 | 缓动曲线 | 原则 |
| :--- | :--- | :--- | :--- |
| HUD 方向切换 / 键帽按压 | `90ms` | `cubic-bezier(0.2, 0.8, 0.2, 1)` | 零延迟感，跟手优先 |
| 浮窗出现 / 淡出 | `140ms` | `cubic-bezier(0.16, 1, 0.3, 1)` | 轻度 `scale(0.96 → 1)` + 透明淡入 |
| 卡片悬停 / 开关切换 | `180ms` | `cubic-bezier(0.2, 0.8, 0.2, 1)` | 顺滑柔和，不弹跳晃眼 |
| 录音态声波律动 | 实时 30~60fps | 线性平滑阻尼（Lerp `0.35`） | 响应真实说话音量，静默时回落为 4px 小圆点 |

---

## 8. CSS Variables 速查（直接复制到 `pywebview`）

```css
:root, [data-theme="dark"] {
  --vm-brand-primary: #2563EB;
  --vm-brand-mi-orange: #FF6900;
  --vm-state-gesture: #14B8A6;
  --vm-state-offline: #7B8698;

  --vm-bg-canvas: #111318;
  --vm-bg-mica: #181B22;
  --vm-bg-card: #1F232D;
  --vm-bg-acrylic-hud: rgba(20, 23, 30, 0.84);
  --vm-border-subtle: rgba(255, 255, 255, 0.08);
  --vm-border-strong: rgba(255, 255, 255, 0.16);
  --vm-text-primary: #F8FAFC;
  --vm-text-secondary: #A1AEC2;
  --vm-text-muted: #6B788E;
  --vm-keycap-bg: #272C38;
  --vm-keycap-border: rgba(255, 255, 255, 0.16);
  --vm-keycap-shadow: #0B0D12;
}

[data-theme="light"] {
  --vm-bg-canvas: #F3F5F9;
  --vm-bg-mica: #ECEFF5;
  --vm-bg-card: #FFFFFF;
  --vm-bg-acrylic-hud: rgba(250, 251, 254, 0.86);
  --vm-border-subtle: rgba(15, 23, 42, 0.08);
  --vm-border-strong: rgba(15, 23, 42, 0.16);
  --vm-text-primary: #0F172A;
  --vm-text-secondary: #475569;
  --vm-text-muted: #7C8A9E;
  --vm-keycap-bg: #FFFFFF;
  --vm-keycap-border: rgba(15, 23, 42, 0.14);
  --vm-keycap-shadow: #CBD5E1;
}
```
