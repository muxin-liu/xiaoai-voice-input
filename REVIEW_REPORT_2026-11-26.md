# 独立复盘报告：程序化触发第三方输入法语音

- 日期：2026-11-26
- 范围：重新审视"如何程序化触发豆包/微信输入法语音输入"，找漏掉的解法
- 证据基础：项目文档（PROBLEM_STATEMENT / DESIGN / DEVLOG / tools 全部测试脚本）、SayAll 全量调查文档（含 2026-09~11 的 20+ 份 investigation 与 evidence）、本机实测（窗口枚举、注册表、注入对照实验）、网络查证（2026-11 现状）

---

## 〇、本次复盘的决定性发现（先说结论）

**所有基于 SendInput 的注入实验都是空操作——注入从未发生过。**

x64 上 `INPUT` 结构体必须是 **40 字节**（union 需覆盖 MOUSEINPUT 的 32 字节），
而项目所有测试脚本（test_inject_compare.py / test_ctrlwin.py / test_tsf_wetype.py /
m2_app.py）用的是 `pad * 24` → sizeof = **32 字节**。

本机 LL 钩子自证实验（2026-11-26）：

| 结构体 | SendInput 返回 | GetLastError | LL 钩子收到的事件 |
|---|---|---|---|
| 32B（用户脚本原版） | **0** | 87 (ERROR_INVALID_PARAMETER) | **0（什么都没发生）** |
| 40B（正确） | 1 | 0 | 1，标记 [注入] |

SayAll 调查文档里有一模一样的教训：*"32 字节 INPUT 结构 bug 曾使一轮实验全部无效——注入类实验必须校验 SendInput 返回值"*（`2026-09-04-avoid-driver-signing-input-paths.md`）。我们踩了同一个坑。

**由此，"微信输入法新版加了注入防护"这个结论的证据全部作废**（详见第二节第 1 条）。
工具脚本的结构体已修正（当前 pad=32 / sizeof=40），下一步是重测，不是继续找新路。

---

## 一、【新发现的解法】（按可行性排序）

### 方案 1：修复结构体后重测微信输入法（分钟级，最高优先）

- **原理**：微信输入法 WeType 经 SayAll 五轮 deep-investigate 实证**不检查 LLKHF_INJECTED**（与豆包决定性对照），SendInput 注入 Ctrl+Win 按住即可唤起语音，本机 E2E 终验通过（19 字精确转写 ×2，ConsentStore mic start 铁证）。之前"注入无效"的实验全部是 32B 结构体的空操作。
- **实现路径**：
  1. 跑 `test_tsf_wetype.py`（结构体已修好）——它已经包含正确要素：
     - 会话级 TSF 激活（`TF_IPPMF_FORSESSION=0x20000000`，SayAll 反复强调 dwFlags=0 是"静默无效"的陷阱）；
     - 逐事件发送（Ctrl↓ → 100ms → Win↓），两键同批零间隔会被 WeType 拒绝；
  2. **按住 ≥1.5 秒**——WeType 自带 >500ms 长按门限（二进制字符串 `kLongPressEnd: pre-recording cancelled (< 500ms)`），快按会取消预录音；
  3. 校验 SendInput 返回值 == 1（脚本已加）；
  4. 成功判据：屏幕弹微信语音条 + ConsentStore mic start（`wetype_update` 开麦）+ WeType 吞掉注入的 LWin 并自注入 break key（extra="WTYP"）——这是注入被接受的特征指纹。
- **风险**：用户本机 WeType 是 **3.0.2.44**，SayAll 实证的是 2.1.3.18。大版本升级可能加了防护——这正是要重测的原因，一次实验即可裁决。语音功能无需登录（SayAll 已证）。
- **工作量**：10 分钟。
- **与已有尝试的差异**：之前所有"微信无反应"实验的注入都是空操作（err=87）。这是第一次真正把事件发进系统。

### 方案 2：绕开"触发 IME"——直连豆包 ASR + 文本上屏（doubao-ime-win 模式）

- **原理**：豆包输入法的语音识别本质是**云端 Sami ASR**（SayAll 逆向实锤：断网直接拒绝启动）。GitHub 有现成开源项目 **doubao-ime-win**（EvanDbg，MIT，Rust 单文件，2026-11 仍在更新 v1.2.0）：麦克风 → Opus → WebSocket → 豆包 ASR → SendInput 文本上屏。它根本不需要输入法语音条——识别引擎与豆包输入法同源，文字用 `KEYEVENTF_UNICODE` 打字上屏。**豆包的 LL 钩子只拦"语音热键"，不拦打字**。
- **实现路径**（三档，按投入递增）：
  - **a) 黑盒集成（<半天）**：直接跑 doubao-ime-win。音频链路现成——把它的麦克风设为 CABLE Output（`voice.selectedMicrophoneId` 机制它也支持配置）。它的触发是双击 Ctrl 或点悬浮按钮：**鼠标点击它的悬浮按钮不经过任何键盘钩子，绝对可点**（它是我们自己的进程，窗口坐标稳定）。
  - **b) fork 加触发口（1-2 天）**：MIT 许可，给它加一个命名管道/本地 socket 命令（start/stop），鼠标语音键 → 我们的采集进程 → 通知它起停。
  - **c) 自实现协议（3-5 天）**：m2_app 直接实现 ASR WebSocket 协议（音频已在手，PCM→Opus→WS→文本→SendInput），去掉 VB-Cable 中转，链路最短。
- **风险**：ASR 协议是逆向的非官方接口（可能变更；首跑自动注册设备）；依赖网络；账号配额与 ToS 需自行评估。
- **工作量**：半天 ~ 1 周（按档位）。
- **与已有尝试的差异**：完全绕开"注入按键唤起 IME 语音"这个死结。用户目标是"语音键 → 豆包级识别 → 文字上屏"，不是"必须点亮 IME 的语音条"。识别质量不变（同一个 ASR），上屏方式等价（IME 上屏本质也是文本注入）。

### 方案 3：豆包托盘/悬浮条——坐标鼠标点击（不是 UIA！）

- **原理**：SayAll 判死的只是 **UIA provider 路线**（豆包运行时 UI 无 UIA provider）。但**鼠标坐标点击不需要 UIA provider**，且豆包只装了 WH_KEYBOARD_LL（VoiceKeyHookProc）过滤**键盘**注入——`SendInput MOUSEINPUT` 鼠标点击不在其过滤范围。
- **具体怎么找豆包的按钮**（本机窗口枚举实测锚点）：

  | 窗口类 | 含义 | 用途 |
  |---|---|---|
  | `OimeDirectUIWindow` | 豆包悬浮条 | 找麦克风按钮 |
  | `OimeVoiceWaveWindow` | 语音波形窗 | **会话检测器**（出现=语音已启动） |
  | `OmeTrayWindow` | 托盘图标 | 右键菜单入口 |
  | `OmeMessageWindow` | 消息窗 | 备选 IPC 目标 |

  操作序列：
  1. `EnumWindows` + `GetClassNameW` 匹配 `OmeTrayWindow`（固定位置，比悬浮条稳）；
  2. `GetWindowRect` 取矩形 → `SendInput MOUSEINPUT`（MOUSEEVENTF_ABSOLUTE 归一化坐标）右键点托盘 → 菜单弹出；
  3. 菜单项定位：截图（`BitBlt`/`PrintWindow`）+ `cv2.matchTemplate` 模板匹配"语音输入"文案，或菜单弹出后 `EnumWindows` 找 `#32768` 菜单窗口逐项算坐标；
  4. 左键点击菜单项 → 验证 `FindWindow("OimeVoiceWaveWindow")` 变可见（SayAll 已验证此判据）；
  5. 浮动窗口处理：每次触发**重新** FindWindow/GetWindowRect（悬浮条跟随候选窗移动）；句柄用 `IsWindow` 校验；点前保存光标、点后恢复（SayAll probe 的做法）。
- **风险**：豆包改版改文案/菜单结构即失效——所有路线里最脆的一条。但托盘位置固定、判据（OimeVoiceWaveWindow）可靠，可用"点击→判据→重试 2 次"的闭环兜住瞬时失败。
- **工作量**：1-2 天。
- **与已有尝试的差异**：之前"UI 自动化点按钮"被判高风险是因为混同于 UIA；鼠标消息点击是另一条通道，键盘钩子管不着。

### 方案 4：WinUHid 虚拟键盘（豆包唯一被实证通过的"按键"路线）

- **原理**：虚拟 HID 键盘发出的键在 LL 钩子眼里=物理键（SayAll 报告层合成实证：31/31 事件 `injected=0`，豆包语音条弹出、松开停止聆听——端到端目视通过）。豆包启动规格也已静态还原：**usage 0x00E6（RightAlt）↓ → 按住 ≥150ms（建议 200ms）→ ↑ 成对**，期间不得有其他按键；环境前置=豆包活动 IME+网络在线+麦克风 CABLE Output+设置页不聚焦。
- **2026 年虚拟 HID 项目现状**（本次查证）：

  | 项目 | 状态 | 结论 |
  |---|---|---|
  | **cgutman/WinUHid**（MIT） | 2025 年起活跃，VHF 用户态框架 | **首选来源**，需自建+审计 |
  | LizardByte/libvirtualhid | 2026-11 仍在发版（UMDF2+VHF） | 商业授权+license 验证，Windows 键盘许可阻断产品使用，个人用可参考架构 |
  | ViGEm | 已归档，且只做手柄 | 不可用 |
  | **oblitum/Interception** | 多年未更新（10 设备上限 bug 未修） | **明确不推荐**：其签名证书被 EA 反作弊封禁（有用户被封号实例）、需关 Secure Boot/测试签名、内核驱动、商用许可矛盾 |
  | microsoft/Windows-driver-samples `vhidmini2` | 官方 UMDF HID minidriver 示例 | 自建路线的起点 |

- **签名成本**（SayAll 对微软官方政策的查证，可直接引用）：内核驱动必须微软签名；**UMDF 用户态驱动只需普通 OV Authenticode catalog 签名（~$70-180/年，开源可用 Certum 更低）**，无需 EV、无需硬件开发者计划。个人自用可先用测试签名模式（`bcdedit /set testsigning on`）零成本验证。
- **风险**：装驱动需管理员+可能重启；杀软误报；Windows 更新兼容；丑但可控（UMDF 崩溃不蓝屏）。
- **工作量**：2-4 周（含签名）；测试签名模式 1 周内可验证。
- **与已有尝试的差异**：SayAll 的"报告层合成"依赖**现成 HID 报告流可改写**（他们的遥控器语音键在键盘集合里）；我们鼠标语音键不在 HID 流（三路验证），所以那条复用不了。但 WinUHid 是**自己造一个键盘设备**，不受此限。

### 方案 5：Win+H 系统听写重评（一晚）

- **原理**：SayAll 已把三件套闭合：唤醒（per-event 序列 LWin↓→80ms→H↓→60ms→H↑→60ms→LWin↑，豆包激活态也有效）✅、生命周期（语音键 DOWN=Win+H、UP=Esc tap、兜底=Esc 幂等）✅、麦克风路由（IPolicyConfig COM 切默认录音到 CABLE Output，CLSID `{870AF99C-171D-4F9E-AF0D-E63DF40C2BC9}`）✅。当时唯一 deferred 是他们机器 Windows 未激活。
- **重评理由**："Win+H 中文识别差"的判断大概率产生于**音频链路未打通/注入未生效时代**。现在 CABLE 16kHz 干净音频 + Windows 11 云端听写模型，识别质量值得一晚重测。注意 Win+H 是 toggle 语义，听写条约 2 分钟自动收起（状态机需补偿）。
- **工作量**：1 晚。**风险**：识别质量仍不满意（这是真风险，但成本低到不值得跳过）。

### 已快速否定、防止重蹈的偏门

| 手段 | 判定 | 依据 |
|---|---|---|
| `PostMessage(WM_KEYDOWN)` 到 IME 窗口 | 死 | 不入系统输入流（SayAll ground truth） |
| `InjectTouchInput` | 无独立价值 | 同样带注入标志；但**触摸点按钮**等价方案 3 的鼠标点击，可作变体 |
| 改钩子内注入标志 / physicalize | 机制级死 | 私有副本不跨钩子传播（三层实证） |
| `enableGlobalVoiceShortcut=true` | 死 | SayAll 7 状态矩阵全败：该开关放宽的是前台激活要求，不是热键注册方式；豆包从不 RegisterHotKey |
| 改 `voice.voiceShortcut` 键位 | 死 | 只改"匹配哪个键"，不改注入标志检查 |
| keybd_event / SendInput / InputInjector / UNICODE | 死（对豆包） | 全带 LLKHF_INJECTED；豆包字节级逆向四层闭环（hookproc `VoiceKeyHookProc`，检查点 `41 f6 46 08 10`） |

---

## 二、【对已有结论的重新评估】

1. **"微信输入法新版加了注入防护（实测注入无效）" → 证据作废，过早判死。**
   测试用的 SendInput 是 32B 结构体空操作（err=87），注入从未发生。"物理有效 vs 注入无效"的对照不成立——注入组是空对照。已知事实是：WeType 2.1.3.18 不检查注入标志（SayAll 五轮实证 + E2E）。3.0.2.44 是否变了，**必须用修好的脚本重测才有资格下结论**。

2. **"SendInput + 真实扫描码 / scan=0 豆包无反应" → 同样是空操作，此轮证据无效。**
   但豆包判死结论**本身仍成立**——依据换一下：keybd_event 那轮是真注入（不走 INPUT 结构体）且被忽略，加上 SayAll 的字节级逆向四层闭环。**结论对，证据链有洞**。

3. **"InputInjector 无效" → 可信**（不走 INPUT 结构体，且 SayAll 独立佐证）。

4. **"TSF/COM 参数错位崩溃" → 已解，不算遗留。**
   comtypes 的 COMMETHOD 正确处理 vtable（test_tsf_wetype.py 已在用）；手写 WINFUNCTYPE 的错位是实现问题不是路线问题。

5. **"UI 自动化点麦克风按钮" 风险评级应下调。**
   SayAll 判死的是 UIA provider（豆包/WeType 运行时 UI 均无 provider）。鼠标坐标点击是另一条通道，豆包的键盘钩子管不到。真正风险只剩"改版失效"，可用托盘（固定位置）+ OimeVoiceWaveWindow 判据闭环缓解。

6. **"SayAll 路线对本鼠标走不通" → 判断正确，维持。**
   报告层改写需要键盘集合里有真实报告流；本鼠标键盘集合是假按键、零报告（RawInput/HID/钩子三路验证 + 官方文档"没有按键就声明一两个假的按键"）。但注意边界：这只否定了"改写现有报告"，没否定"自己造虚拟键盘"（方案 4）。

7. **流程漏洞（应写进规范）**：任何注入实验必须先做**注入自证**（LL 钩子日志见 [注入] 标记 + SendInput 返回值 == 1），再观察目标反应。"目标无反应"之前先证明"事件真的发出去了"。本项目的 SendInput 三连败正是缺这一步。

---

## 三、【推荐路线】

**组合拳，验证顺序按最小成本排：**

```
第 0 步（10 分钟）  注入自证：修好的脚本 + LL 钩子确认 [注入] 事件到达
第 1 步（10 分钟）  重测 WeType 3.0.2.44：test_tsf_wetype.py，按住 ≥1.5s
                    ├─ 语音条弹出 → 直接改 m2_app 的 ime_down() 上线（微信可接受）→ 结束
                    └─ 无反应（确认新版加固）→ 进入第 2 步
第 2 步（半天~1周） doubao-ime-win 集成：识别=豆包 ASR，鼠标点击其悬浮按钮触发
                    ├─ 成功 → 结束（识别质量与豆包输入法同源）
                    └─ 不满足（协议/体验）→ 进入第 3 步
第 3 步（1-2 天）   豆包托盘/悬浮条鼠标点击（OmeTrayWindow 锚点 + OimeVoiceWaveWindow 判据）
第 4 步（2-4 周）   WinUHid 虚拟键盘（先测试签名模式验证，再买 OV 证书固化）
并行（1 晚）        Win+H 重测（结构体修复后 + CABLE 音频 + IPolicyConfig 路由）
```

**为什么这个顺序**：第 1 步推翻旧结论只需要 10 分钟，却可能直接结束整个问题；
第 2 步把"触发 IME"换成"调 ASR"，是结构性绕开而不是硬碰；第 3 步保豆包 UI 体验；
第 4 步是唯一被实证通过的"物理键"路线，放在最后是因为有驱动代价。

---

## 四、【如果全部失败】兜底

**结构性兜底（推荐）：把"语音输入"做成我们自己的上屏器。**
用户目标是"语音键 → 豆包级识别 → 文字上屏"，不是"必须点亮 IME 的语音条"。
音频已在手（16kHz PCM），接任意云端 ASR（豆包 ASR 协议 / 讯飞 / 腾讯云 / 阿里云，均有 Python SDK）
→ 文字 `SendInput KEYEVENTF_UNICODE` 上屏。打字不经过 IME 语音热键逻辑，注入标志无关紧要。
VB-Cable、IM E 触发问题全部消失。

**硬件兜底（零驱动签名、绝对物理键）**：
RP2040/ESP32-S3 做 USB HID 小工具——鼠标语音键（BLE/GATT，我们的 Python 已监听）
→ 串口/网络通知开发板 → USB HID 类设备发出右 Alt（按住 200ms 成对）。
HID 类免驱、无签名问题、在豆包眼里 100% 物理。硬件 20 元 + tinyUSB HID keyboard 例程，
这就是"把 BLE 鼠标按键变成虚拟 HID 键"的硬件版。适合长期挂机、拒绝装驱动的场景。

**最后手段**：WinUHid + OV 证书（方案 4 全量落地）。
