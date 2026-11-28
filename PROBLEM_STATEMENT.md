# 问题描述：如何发送"非注入"按键事件给过滤了 LLKHF_INJECTED 的输入法

> 用途：拿去搜索、问 AI、发论坛时直接用

---

## 一句话问题

**Windows 上，如何在不安装内核驱动的前提下，向目标进程发送一个"看起来是物理按键"的键盘事件？**
（目标进程用 `WH_KEYBOARD_LL` 钩子检查 `LLKHF_INJECTED` 标志，命中即丢弃）

---

## 背景

做一个工具：把蓝牙鼠标的语音键映射成"语音输入"的触发器。流程是
**鼠标按键 → 采集音频 → 送虚拟声卡 → 输入法识别 → 文字上屏**。

链路已全部打通，只差最后一环：**触发输入法的语音热键**。

目标输入法及其语音热键：

| 输入法 | 语音热键 | 模式 |
|---|---|---|
| 豆包输入法 | 长按右 Alt | 按住说话 |
| 微信输入法 | 左 Ctrl + 左 Win | 按住说话 |

---

## 已确认的事实（实测，非推测）

1. **物理按键能触发**
   - 真人按右 Alt → 豆包弹语音条 ✅
   - 真人按 Ctrl+Win → 微信弹语音条 ✅

2. **程序模拟的按键一律无效**
   - `keybd_event` ❌
   - `SendInput`（带真实扫描码 `MapVirtualKey`）❌
   - `SendInput`（scan=0）❌
   - 三种都验证过：注入事件确实到达系统（低级钩子能捕获，带 `LLKHF_INJECTED=0x10` 标志），但输入法不响应

3. **低级钩子对照实验**
   - 同一观测器：物理按键 `injected=0`，程序注入 `injected=1`
   - 只有 `injected=1` 的那些被输入法忽略

4. **输入法激活状态已排除**
   - 手动把输入法切成当前活动输入法后再注入，仍然无效
   - 目标进程不是"未激活"，而是主动过滤

---

## 已排除的方案

| 方案 | 结果 | 原因 |
|---|---|---|
| `keybd_event` / `SendInput` | ❌ | 带 `LLKHF_INJECTED`，被过滤 |
| `SendInput` + 自定义 `dwExtraInfo` | ❌ | 标志由系统设置，不受 `extraInfo` 影响 |
| `PostMessage` / `SendMessage` WM_KEYDOWN | ❌ | 全局钩子不接收窗口消息 |
| `RegisterHotKey` | ❌ | 输入法从未注册系统热键（其调用点只是冲突检测） |
| 篡改钩子里的 `INJECTED` 标志后转发 | ❌ | 每个钩子收到私有副本，修改不跨钩子传播 |
| `AutoHotkey` / `PowerToys` 重映射 | ❌ | 底层仍是 SendInput |
| 注册表 `Scancode Map` 改键 | ❌ | 只对物理键盘的扫描码生效；源按键不在 HID 流里 |

---

## 关键约束

**源设备的按键不在 HID 报告流里。**

- 对比：小米遥控器（RC003）是标准 BLE HID 设备，按键走 HID 报告，
  所以可以在 `WUDFHost.exe` 里用 frida 改写报告缓冲区（把主页键 `0100004a...`
  改成 `010000e2...`=右 Alt），改出来的键 `injected=0`，被输入法接受。
- 本项目的设备（小米蓝牙语音鼠标）**声明了 HID 但按键是假的**（仅用于自动回连），
  真实按键走私有 GATT 服务（自定义协议），**WUDFHost 里没有这个按键的影子**，
  因此"改写 HID 报告"这条路不适用。

---

## 想解决的核心问题

**在源按键不在 HID 流的前提下，如何产生一个 `LLKHF_INJECTED=0` 的按键事件？**

---

## 搜索关键词

英文：
- `bypass LLKHF_INJECTED`
- `simulate physical keystroke without kernel driver`
- `SendInput ignored by application low level hook`
- `inject keyboard event not marked as injected`
- `virtual HID keyboard driver Windows`
- `WinUHid` / `Interception` driver / `HID report injection`

中文：
- 绕过 LLKHF_INJECTED
- 模拟物理按键 输入法不响应
- 注入按键 被识别为模拟

---

## 已知相关项目（值得查）

| 项目 | 线索 |
|---|---|
| **SayAll / remote-mic-app**（GitHub: `GetSayAll/remote-mic-app-windows`） | frida 注入 WUDFHost 改写 HID 报告，经实测 `injected=0`；只对遥控器有效 |
| **ZSTDJan** | 按键注入要求管理员权限 + Frida HID 旁路 |
| **Voice_VibeCoding** | 语音键注入优先用 WinUHid 虚拟键盘驱动，SendInput 仅作降级 |
| **Interception**（`oblitum/Interception`） | 键盘过滤驱动，可从驱动层注入事件（需安装驱动） |
| **WinUHid**（`tetherx/WinUHid`） | 虚拟 HID 设备驱动，注入事件无注入标志 |

---

## 期望的答案形态

优先想知道：
1. 有没有**免驱动**的方式（用户态 API、隐藏 API、COM 接口）？
2. 如果必须驱动，哪个方案的**风险最低**（签名、蓝屏、杀软误报）？
3. 有没有项目已经完整解决过"向过滤注入的输入法发送按键"？
