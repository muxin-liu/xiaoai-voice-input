# 下一步任务清单

> 更新时间：2026-11-24 00:10
> 当前阶段：已定位加密算法（RC4），待找密钥

---

## 一、当前已确认的事实（明天不用重查）

| 项 | 结论 |
|---|---|
| 设备 | 小爱鼠标 BLE `FC:14:99:E5:40:3C`，VID `0x2717` / PID `0x501D`，固件 `0.0.5.9` |
| 驱动依赖 | **不需要**。系统只用微软 `bthleenum.inf` / `bthhid`，无厂商 .sys |
| 服务结构 | `AF00` 下只有 `AF05`(写) / `AF06`(通知)，按键与音频共用一条 MMA 通道 |
| 认证 | `0x02` 信息查询、`0xD0`/`0xD1` 语音控制**都不需要认证** |
| 音频包 | 50 字节/包，50.0 包/秒。结构：`FE DC BA` + `80 01` + `len=002A` + `SN` + `D0` + 40B 数据 + `EF` |
| 加密 | **RC4 流密码**（`mmf_decrypt` 反汇编确认），非 Opus/Speex |
| 音频格式 | 炬芯 Actions **MMF**，16 kHz / 320 样本 / 20 ms |
| 松手信号 | **不存在**。设备只发 `clickStatus=1`，官方软件同样收不到；结束靠 VAD |
| 结束信号 | `0x0E`（type 2）= 设备判定"说完了"；无声音时约 3 秒触发提示、7 秒超时 |
| 按键码 | `0xCB` 语音键短按 / `0xCC` 语音键按住 / `0xC9` 翻译键 / `0xCD·0xCE·0xCF` 右拨·左拨·中键 |
| HID 按键 | **全部是假按键**（为满足 HOGP 自动回连而声明），三路验证均无事件 |

## 二、任务清单

### P0 — 找 RC4 密钥（明天优先，预计 1~2 小时）

- [ ] **T1. 在 `asc_lib.dll` 数据段搜候选密钥**
  - 扫描 16/32 字节高熵常量，排除代码区
  - 脚本：新增 `tools/find_key.py`
  - 判定：找出的常量能否让 `cap_*.json` 解出合理 PCM

- [ ] **T2. 反汇编 `mmf_decrypt` 完整函数**
  - 现有 `tools/disasm_asc.py` 只输出 45 条，需扩到整个函数（到 `ret`）
  - 重点：key 指针来自哪个参数（`rcx/rdx/r8/r9` 或栈上第 5+ 个）

- [ ] **T3. 反汇编 `ASC_Set_Parameter`**
  - 密钥可能通过此函数在初始化时注入
  - 同时看全局变量写入（`mov [rip+0x...]`）的模式

### P1 — 若 P0 拿到密钥（预计 1~2 小时）

- [ ] **T4. Python 实现 RC4 并验证**
  - 标准 KSA + PRGA，20 行
  - 用 `tools/capture/cap_*.json` 的密文解密，看是否出现可解码的 MMF 数据

- [ ] **T5. 解码 MMF 得到 PCM**
  - 优先直接调用 `asc_lib.dll` 的 `ASC_Decoder_Init` + `ASC_Decoder`（ctypes）
  - 备选：自己实现
  - 验收：解出的 WAV 有人声，能听清

### P2 — 若 P0 拿不到密钥（才需要做）

- [ ] **T6. 分析 `AUTH_STAGE` 认证流程**
  - `BTDLL.dll` 里的 `AUTH_STAGE--%d >>>,(channel-%s)encrypted`
  - 密钥可能由认证握手派生

- [ ] **T7. 重新解决 frida 安装**
  - 换网络环境 / 用离线 wheel / 或换成 API Monitor、x64dbg
  - 用于运行时验证密钥

### P3 — 产品化（与 P0-P2 独立，可并行）

- [ ] **T8. 测试 toggle 版语音桥**
  - 文件：`tools/mouse_toggle.py`（已写好，未实测）
  - 命令：`python tools/mouse_toggle.py`
  - 流程：打开记事本 → 按语音键 → 说话 → 再按一次 → 看文字是否上屏
  - 待确认：Win+H 是否满足需求，或改用豆包输入法

- [ ] **T9. 开机自启 + 常驻**
  - 做成无窗口后台进程，或加托盘图标

## 三、已知的坑（别重复踩）

1. **别再用 Opus/Speex 解** —— 格式是 MMF，已穷举 60 组参数全部失败
2. **`XADLL.dll` 里的 AES 是 OpenSSL（HTTPS 用）**，与音频无关
3. **清华 pip 镜像没有 Python 3.13 的 frida**，官方源 58 MB 下载会超时
4. **用户终端的 `python` 是 3.14，没有 winrt**。跑脚本要用绝对路径：
   `& "$env:USERPROFILE\.workbuddy\binaries\python\versions\3.13.12\python.exe" <脚本>`
5. **按键上报有重复**：一次按压会连发两条（间隔 22ms），必须做 600ms 防抖
6. **设备会休眠**：脚本启动前需动一下鼠标唤醒，否则连不上

## 四、关键路径速查

```
程序目录   C:\Program Files (x86)\Mi Smart Mouse\
日志        ...\log\年\月\日\时_分_秒_0.log   （每次启动一个文件）
用户配置    C:\Users\<用户>\AppData\Roaming\Mi Smart Mouse\appconfig.json
核心库      asc_lib.dll（68KB，解码+RC4）、BTDLL.dll（蓝牙+认证）、XADLL.dll（网络+UI）
抓包数据    tools\capture\cap_*.json
```

## 五、工具清单（已写好，可直接用）

| 脚本 | 用途 |
|---|---|
| `tools/disasm_asc.py` | PE 导出解析 + capstone 反汇编 |
| `tools/capture_audio.py` | 采集语音流原始包，存 JSON |
| `tools/decode_codec.py` / `brute_decode.py` | 编码穷举（已证明方向错误，留作参考） |
| `tools/mouse_toggle.py` | **产品原型**：按键 toggle 触发 Win+H |
| `tools/mouse_voice.py` | 早期版本：按住模式 |
| `tools/key_mma.py` / `key_auto.py` | 按键事件监听/自动会话 |
| `tools/hook_avcodec.js` | frida hook 脚本（环境就绪后可用） |
| `tools/gatt_winrt.py` / `gatt_hid.py` | GATT 服务枚举 |
