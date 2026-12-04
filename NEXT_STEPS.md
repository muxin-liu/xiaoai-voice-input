# 下一步任务清单

> 更新时间：2026-11-30
> 当前阶段：M4 进行中（四向手势已实现并自测通过，待真机验收）；M1~M3 已完成

---

## 一、当前状态（已确认的事实，不用重查）

| 项 | 结论 |
|---|---|
| 设备 | 小爱鼠标 BLE `FC:14:99:E5:40:3C`，**私有 GATT 协议（非 HID）**，按键与音频共用 `AF00`→`AF05`(写)/`AF06`(通知) |
| 音频链路 | **M1 ✅**：麦克风 → BLE 50B/包 → 32 位 `asc_lib.dll` 解码(MMF 16kHz) → VB-Cable → 系统麦克风 |
| 语音上屏 | **M2 ✅**：`m2_app.py` 按键 toggle → 微信输入法 WeType(Ctrl+Win) 识别上屏；AGC+噪声门+Cable 增益补偿已调 |
| 托盘/主窗 | **M3 ✅**：pystray 三态图标 + tkinter 主窗，明暗随系统(WM_SETTINGCHANGE)；MuteGuard 录音期间解除通信闪避 |
| 按键码 | `0xCB` 语音短按 / `0xCC` 语音按住 / `0xC9` 翻译键 / `0xCD·0xCE·0xCF` 右拨·左拨·中键 |
| 按键特性 | ① 只有按下无松开（`0xC9`/`0xCB`/`0xCC`）；② 一次按压连发两条（间隔 22ms，必须 600ms 防抖）；③ 设备会休眠，启动前动一下鼠标唤醒 |
| 手势引擎 | **M4 核心已实现** `tools/gesture.py`：`0xC9` 开 1.5s 手势窗 → WH_MOUSE_LL 累积位移+吞没光标 → 40px 主轴判定 → SendInput 注入 |
| 手势已修的坑 | DPI 坐标错位(PER_MONITOR_AWARE_V2)、x64 钩子句柄截断、开窗前划动的回溯种子(250ms/限幅300px/时效200ms)、重复上报防抖、tap 三重防护 |
| 标定结论 | 20 次四向标定 19/20 正确；角度偏差 ≤24°，**主轴分类法够用，无需按角度扇区重写** |
| 注入热键 | SendInput 对普通应用有效；**微信输入法会过滤部分注入热键（勿配 Ctrl+Win）** |

## 二、任务清单

### M4 — 四向手势 + 两键映射（进行中）

- [x] T1. 手势引擎 `tools/gesture.py`（手势窗/钩子/吞没/主轴判定/SendInput）
- [x] T2. DPI 与 x64 钩子安装两大 bug 修复
- [x] T3. 开窗前完成的划动（回溯种子）+ 重复上报防抖 + tap 三重防护
- [x] T4. 标定采集 `tools/gesture_calibrate.py` + 角度分析（主轴法确认够用）
- [x] T5. 动作表持久化：`config.json` 增加 `gesture` 段；`m2_app.py` 增加 `load/save_config` 嵌套合并
- [x] T6. 接入 `m2_app.py`：`on_key` 收 `0xC9` → `gesture.open_window()`；`main()` 启动引擎
- [x] **T7. 真机验收通过（2026-12-02）**：四向滑动可用；并定位到"先出 Enter 再出快捷键"的真因——**鼠标固件按翻译键时会同时发一个 HID 小键盘回车**（键盘钩子实测 `vk=0x0D flags=0x01`），已用 `suppress_hid_enter` 键盘钩子吞掉
- [x] T8. 参数按手感调整：时间窗 1500ms / 阈值 40px（设置页滑条可热改）
- [x] T9. 采集到的 25 条真实轨迹已入库并做算法复验（`tools/gesture_data.jsonl`，模拟器 `gesture_sim.py`）

### M4 — 其余（待做）

- [x] **m4-webview**：pywebview 三页外壳（`tools/ui_main.html`，1024×700）接真实逻辑——状态轮询 500ms、动作表改绑（弹窗校验+热更新）、增益/开机自启/恢复默认持久化；点 X=隐藏到托盘；webview 不可用自动回退 tkinter。WebApi 冒烟 15 项全 PASS
- [x] m4-webview 增强（并行会话产出，已合入）：按键页真实产品图+引线标注、快捷键录入弹窗、常用键快绑、时间窗/阈值滑条（`webapi_ext.py` 的 `set_gesture_param`）、连接页最近录音统计、设置页复制诊断、录音浮层
- [x] **m4-stability**：解码进程崩溃重启、开机自启、断连重连完善

### M4.5 — 上手体验

- [x] **onboarding**：环境体检/首启向导（`tools/ui_onboarding.html` + `tools/onboarding.py`，与主窗共享 `WebApi`；托盘「环境体检」+ 设置页「打开体检页」入口，完成即收窗）。6 项体检：CABLE / 通信闪避（可一键修复）/ 鼠标 BLE / 解码与输出 / 微信输入法引导 / 麦克风实测
- [ ] **overlay**：录音浮层已做页面内版（录音时右下角电平+计时）；**独立小窗版**待做
- [ ] **手势自学习（首次使用校准）**：新用户按自己的习惯往四个方向各滑几次，采集其真实轨迹，自动算出适合他的 `timeout_ms`（时间窗）与 `threshold_px`（滑动阈值）并写入 config；复用现有采集/分析脚本（`gesture_collect.py`/`gesture_sim.py`），做成向导式入口

### M5 — 收尾

- [ ] **输入法适配扩展**：增加输入法选项，支持腾讯最新的 Chatterfly 输入法（`config.json` 的 `ime` 字段扩展；呼出/结束的按键序列需实测确认，参考现有 `ime_down()/ime_up()` 的逐键发送方式）

- [ ] **docs-refresh 剩余**：README 状态速览更新（M2"待实测"已过时）
- [ ] **about**：关于/检查更新页
- [ ] **packaging**：PyInstaller 双进程打包（主程序 + 32 位解码器）成开箱即用工具；打包前移除 `m2_app` 的 `(Trae)` 测试后缀

## 三、已知的坑（别重复踩）

1. **GATT 独占**：同一时刻只能一个进程连 AF00。启动前 `Get-CimInstance Win32_Process` 查残留 python 进程。
2. **设备休眠**：AF05/AF06 缺失 = 没唤醒，动一下鼠标重试。
3. **按键双发**：一次按压连发两条（22ms），任何新按键入口都要防抖。
4. **DPI**：`GetCursorPos` 逻辑坐标 vs 钩子物理坐标，进程必须先设 DPI 感知（`gesture.py` 导入时已处理）。
5. **注入结构体**：x64 下 `INPUT` 必须 40 字节（pad=32），pad=24 会让 SendInput 返回 0。
6. **微信输入法过滤注入热键**：动作表勿配 Ctrl+Win；WeType 语音要用逐键发送（间隔 ≥80ms）。
7. **用户终端 `python` 是 3.14 无 winrt**：一律用 `D:\DEV\python\python.exe`（3.13.12）。
8. **pycaw `SetMute` 需第二参 EventContext**；winrt 钉 3.2.1（4.x 缺 GATT 子模块）。
9. **鼠标固件自带 HID 小键盘回车**：按翻译键时先发 `vk=0x0D + 扩展位`（比 BLE 快 200~300ms），不屏蔽就会"先出 Enter 再出快捷键"。`gesture.py` 的 `suppress_hid_enter` 已处理；代价是物理小键盘回车也被吞（主键盘 Enter 不受影响）。
10. **手势回溯种子只做初始累积**：开窗瞬间不直接触发方向，避免把"按键前定位鼠标"误判成划动。

## 四、关键路径速查

```
工作区      D:\DEV\AI\小爱鼠标改造语音输入-Trae（git worktree，分支 trae-agent）
Python      D:\DEV\python\python.exe（3.13.12，winrt/pycaw/tkinter 齐全）
32位Python  tools\py32\python.exe（解码服务用）
主程序      tools\m2_app.py（M2+M3+MuteGuard+手势接入）
手势引擎    tools\gesture.py（独立测试：tools\test_gesture.py）
标定/数据   tools\gesture_collect.py + gesture_data.jsonl；模拟器 gesture_sim.py
主窗页面    tools\ui_main.html（三页）；体检页 tools\ui_onboarding.html + onboarding.py
WebApi 扩展 tools\webapi_ext.py（手势参数热更新、录音统计）
配置        config.json（ime/gain/gesture 动作表）
设计规范    DESIGN.md（§9 设计语言、§10 技术栈与三页规划）
开发日志    DEVLOG.md（协议逆向 + 踩坑教训）
```

## 五、工具清单

| 脚本 | 用途 |
|---|---|
| `tools/m2_app.py` | **主程序**：语音通道 + 托盘 + webview 主窗 + 手势 |
| `tools/ui_main.html` | 主窗三页界面（按键/连接/设置，pywebview js_api 驱动） |
| `tools/ui_preview.py` | 主窗独立预览（无后端，控件提示"预览模式"） |
| `tools/decode_service.py` | 32 位解码子进程（asc_lib.dll MMF） |
| `tools/gesture.py` | 手势引擎（可被 m2_app/test_gesture/calibrate 复用） |
| `tools/test_gesture.py` | 手势端到端测试（BLE + 角标 toast + 注入日志） |
| `tools/gesture_calibrate.py` | 四向标定采集（`python tools/gesture_calibrate.py [次数] [方向]`） |
| `tools/gatt_winrt.py` | GATT 服务枚举诊断 |

## 六、0.6.6~0.6.11 打包与后续规划（2026-12-03）

- **已发布 v0.6.11**：https://github.com/muxin-liu/xiaoai-voice-input/releases/tag/v0.6.11
  - 仓库 https://github.com/muxin-liu/xiaoai-voice-input（公开，默认分支 main）
  - 附件①便携版 `xiaoai-voice-input-v0.6.11-win64.zip`（47,210,762 字节，解压即用）
  - 附件②安装版 `xiaoai-voice-input-setup-0.6.11.exe`（34,986,800 字节，Inno Setup，装到 `%LOCALAPPDATA%\Programs\小爱语音输入`，免管理员）
  - 发版流程：改 APP_VERSION → `python -m PyInstaller ...` → 生成版本目录与 zip → 编译安装包（见下）→ `git commit` → `git push origin HEAD:main` → `git tag -a vX.Y.Z` + push → `gh release create/upload` 上传两个附件（附件名用 ASCII，GitHub 会过滤中文）

- **安装包构建（每次发版都要出）**：
  - 工具：Inno Setup 6.7.4，`ISCC.exe` 在 `C:\Users\刘康\AppData\Local\Programs\Inno Setup 6\`（安装时须关沙箱，否则 `TStrongRandom: Failed to load bcrypt.dll`）
  - 语言文件：`build/lang/ChineseSimplified.isl`（来源 https://raw.githubusercontent.com/jrsoftware/issrc/main/Files/Languages/ChineseSimplified.isl，Inno 自带目录无中文）
  - 脚本：`build/installer.iss`，必须存为 UTF-8 with BOM，否则中文乱码：
    `$p=(Resolve-Path 'build\installer.iss'); $t=[IO.File]::ReadAllText($p,[Text.UTF8Encoding]::new($false)); [IO.File]::WriteAllText($p,$t,[Text.UTF8Encoding]::new($true))`
  - 编译：`ISCC.exe /DMyAppVersion=X.Y.Z build\installer.iss` → 产物 `dist/xiaoai-voice-input-setup-X.Y.Z.exe`
  - 脚本已 `Excludes` 掉 `app.log`/`config.json`/`gesture_calib.json`，避免把本机运行状态打进安装包
  - 验证：`setup.exe /VERYSILENT /NOICONS /DIR=<临时目录>` 静默安装，确认 `小爱语音输入.exe`、`_internal\asc_lib.dll`、`unins000.exe` 齐全且无 config.json，再静默卸载清理

- **0.6.11 已打包**：`dist/小爱语音输入-v0.6.11-win64/` 与 `.zip`（约 45.0MB）。
  - VB-Cable 下载入口改为方案 C：未检测到时在语音设备卡上方显示整条高亮提示（图标 + 「还差一个 VB-Cable 就能用了 / 免费、60 秒装完，装完重启电脑」+ 蓝色大按钮「下载并安装」）；检测到后提示条自动收起，只在页头保留「下载 VB-Cable」小链接。
  - 首次引导隐藏整个侧边栏（`body.onboarding #app-nav`，宽度/透明度过渡 0.3s），避免用户点到尚未可用的页面；点「开始使用」后侧栏滑入。
  - 走完引导后「引导」项从侧栏收起（`applyGuideNav`），需要时从 设置 → 首次设置 → 重新运行向导 进入；重新运行时侧栏保持可见。
  - 验证：JS 语法通过；Edge 无头渲染两种状态（引导期无侧栏 + 提示条、完成期有侧栏 + 小链接）；包内 HTML 命中全部新标记。

- **0.6.10 已打包**：`dist/小爱语音输入-v0.6.10-win64/` 与 `.zip`（约 45.0MB）。引导页去滚动条：
  - 页内留白 22/32/16 → 16/26/12，标题 20→19，lead 行高 20→19，layout gap 26→20 / margin-top 18→12。
  - 怎么做卡片 margin 16→12、padding 14/16→12/14、步间距 10→7、行高 19→18；设备卡片 padding 与条目间距同步收紧；页脚 padding-top 14→10。
  - 右侧检查卡 268→224 宽、内边距 18→16/14、图标 54→46，正文可用宽度增加、换行减少。
  - 用 Edge 无头渲染 1024×700 与 1024×655 逐页核对：第 1/3/6/7 步均无需滚动、页脚按钮完整可见。

- **0.6.9 已打包**：`dist/小爱语音输入-v0.6.9-win64/` 与 `.zip`（约 45.0MB）。四项 UI/配置修正：
  - 连接页删除「豆包输入法」选项（免驱动不可行）；引导第 1 步（装 VB-Cable 驱动那页）新增提示「还要装好微信输入法：它负责把语音变成文字，第 5 步会检测它是否在运行」。
  - 设置页版本号改为动态读取后端 `get_status().version`（`#app-version`），不再硬编码——0.6.6 起的显示脱节问题根除；已写入项目记忆约束。
  - 设置页「权限」三项（蓝牙/按键监听与映射/音频设备）由三行大卡片改为一行三块紧凑布局（`.perm-grid`）。
  - 四向滑动常用快捷键去掉 Ctrl+Y，新增 Ctrl+X / Ctrl+S / Ctrl+F / 退格 / Esc；↓ 下方向默认动作由 `key:Ctrl+Y` 改为 `key:Enter`（m2_app.py 与 gesture.py 的 DEFAULT_CONFIG 同步）。
  - 验证：node --check 语法通过、py_compile 通过；包内 ui_main.html 命中新文案且无豆包/Ctrl+Y/硬编码 0.6.6；exe 内 0.6.9 版本串确认、`key:Ctrl+Y` 已消失。

- **0.6.8 已打包**：`dist/小爱语音输入-v0.6.8-win64/` 与 `.zip`（约 45.0MB）。引导第 6/7 步加「按一下开始、再按一下结束」提醒：
  - 第 6 步麦克风实测：录音中状态行显示「正在收音…说完再按一下语音键结束」；已收到声音且仍在录音时显示「✓ 已收到声音。说完再按一下语音键结束」。
  - 第 7 步说一句话试试：新增 300ms 轮询 `mic_test_poll`，录音中状态行/右侧检查卡显示「录音中 · 说完再按一下语音键结束」（文字先上屏时保留该提醒）；离开步骤/切页/重新开始均停止轮询。
  - 「怎么做」文案与输入框占位改为按一下/再按一下的表述；状态行新增蓝色 `.rec` 样式。
  - 验证：node --check 语法通过；包内 ui_main.html 新文案全量命中；exe 内 0.6.8 版本串确认；冒烟受用户正运行的 0.6.7 实例（单实例互斥）挡住，仅 UI 改动、风险低。

- **0.6.7 已打包**：`dist/小爱语音输入-v0.6.7-win64/` 与 `dist/小爱语音输入-v0.6.7-win64.zip`（约 45.0MB）。针对「第 6 步按语音键不启动录音」的结构性修复：
  - `run()` 拆出 `_run_connected()`：连接后的初始化/注册/主循环全部纳入 `try/finally`，任何路径（含 BaseException）都释放解码器/播放器/设备并写 `管线清理完成`——修复 0.6.5 现场「解码子进程残留、线程消失」。
  - `_pipeline()` 双层兜底：内层 `except BaseException` 记 `管线线程异常`，最外层记 `管线线程退出`——线程任何死法必留日志，不再无声消失。
  - 引导页体检新增两项：`pipe_alive`（管线线程存活）、`loop_ok`（事件循环运行），check_pipeline 显示「管线线程已退出/事件循环未运行」，体检查得出「线程已死导致按键静默失效」。
  - 版本号 0.6.7；exe 反汇编验证新文案全部打入（管线清理完成/管线线程异常/管线线程退出/pipe_alive/loop_ok/onboarding 两项提示）。
  - 本地冒烟 PASS：启动 45s 存活、`Thread-5 (_pipeline)` 在新代码行、日志出现「管线就绪」。
- **0.6.6 已打包**：`dist/小爱语音输入-v0.6.6-win64.zip`（约 45.0MB）。
  - 首次启动自动进引导；最后一步按钮为「开始使用」，完成后写入 `onboarded=true` 并进主页面。
  - `asc_lib.dll` 已随包内置（优先加载包内副本），**无需安装/运行小米官方软件**。
  - 配置写在 exe 同目录的 `config.json`，便携；运行日志写在同目录 `app.log`。
  - 0.6.5：引导步骤守卫（仅第 3 步允许按键探测拦截）、麦克风实测提示按键被收到但未启动、运行日志、麦克风步骤状态改为按 app.state 判断。
  - 0.6.6（诊断增强，定位「第 6 步按语音键不启动录音」）：
    - 反汇编证实 0.6.5 的 `toggle()` 无事件循环保护、`on_notify` 无异常日志、`run/_pipeline` 用窗口版不可见的 `print` —— 调度前异常/管线中断对用户与日志全不可见。
    - 新增日志：`toggle 无法调度：事件循环 X`、`toggle 协程开始`、`管线就绪（loop id=…）`、`管线中断 + Ns 后重连`、`通知回调异常`；`log()` 加锁防并发丢行。
- **待验收**：托盘退出所有旧实例 → 解压 `dist/小爱语音输入-v0.6.7-win64.zip` → 走引导到第 6 步复现 → 若仍不启动，按 `app.log` 中 `管线线程异常/管线线程退出/toggle 无法调度` 定死根因后修复。
- [ ] **ASR 可选模式（后续）**：从 `Player.push` 取解码后 PCM，直接送 FunASR/SenseVoice（离线）或云端接口，再用 SendInput 上屏；可去掉 VB-Cable + 输入法依赖，代价是模型体积与 CPU/内存占用。先验收 0.6.5，再决定离线还是云端。
