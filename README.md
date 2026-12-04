# 小爱语音输入

把小爱蓝牙语音鼠标的**语音键**改造成 Windows 全系统可用的语音输入工具。按下鼠标语音键说话，文字直接落到当前光标处 —— 不依赖小米官方软件，也不需要安装任何第三方驱动。

> 适用设备：小米小爱蓝牙语音鼠标（BLE，VID `0x2717` / PID `0x501D`）

## 特性

- **按一下说、再按一下结束**：语音键控制录音，音频在本地解码后送入虚拟声卡，由输入法转成文字。
- **翻译键四向手势**：单击触发回车；按住上下左右滑动，分别触发可自定义的快捷键（默认 `Ctrl+Z` / `Enter` / `Ctrl+C` / `Ctrl+V`）。
- **首次引导 7 步**：虚拟声卡、通信闪避、鼠标连接、解码输出、输入法、麦克风实测、实说一句，全部为真实检测。
- **便携免安装**：解压即用，配置与日志写在 exe 同目录，不写注册表、不改系统默认音频设备。
- **托盘常驻**：关闭窗口后继续在托盘工作，深浅色跟随系统。

## 工作原理

```
鼠标麦克风
   │  BLE 私有 GATT（AF00 服务）
   ▼
主程序（64 位）── 音频帧 ──▶ 解码子进程（32 位，asc_lib.dll）
                                    │ PCM 16 kHz
                                    ▼
                            CABLE In 16ch（虚拟声卡播放侧）
                                    │
                                    ▼
                         输入法从 CABLE Output 录音 → 识别上屏
```

主程序同时负责：监听 BLE 按键事件、注入输入法的语音热键（微信输入法为 `Ctrl + Win`）、驱动四向手势引擎。

## 环境要求

| 项目 | 要求 |
| --- | --- |
| 系统 | Windows 10 / 11 64 位 |
| 运行时 | WebView2 Runtime（Win11 自带，Win10 需单独安装） |
| 虚拟声卡 | [VB-Audio Virtual Cable](https://vb-audio.com/Cable/) |
| 输入法 | [微信输入法](https://z.weixin.qq.com/) |

## 安装使用

到 [Releases](https://github.com/muxin-liu/xiaoai-voice-input/releases) 下载，两种版本任选其一：

| 版本 | 文件 | 说明 |
| --- | --- | --- |
| 安装版 | `xiaoai-voice-input-setup-*.exe` | 双击安装，自动创建开始菜单/桌面快捷方式，可从「应用和功能」卸载 |
| 便携版 | `xiaoai-voice-input-v*-win64.zip` | 解压到任意目录，双击 `小爱语音输入.exe` 即用，不写注册表 |

两种版本功能完全一致，都只装到当前用户目录，可随时切换。

1. 按上表下载并安装（或解压运行）小爱语音输入。
2. 安装 VB-Cable，装完**重启电脑**。
3. 安装微信输入法，并把它的麦克风设为 `CABLE Output`。
4. 运行 `小爱语音输入.exe`，按引导走完 7 步。

引导完成后：按一下鼠标语音键开始说话，说完再按一下，文字就会出现在光标处。

## 从源码运行

```bash
git clone https://github.com/muxin-liu/xiaoai-voice-input.git
cd xiaoai-voice-input
pip install -r requirements.txt
python tools/m2_app.py
```

需要注意：

- 需要 Python 3.13 x64，并带 `tkinter`。
- 解码依赖 32 位解释器与 `asc_lib.dll`，源码运行时需按 `tools/py32/` 的说明准备（打包版本已内置，无需处理）。

## 打包

```bash
python -m PyInstaller --noconfirm --distpath dist --workpath build build/小爱语音输入.spec
```

便携版（PyInstaller）产物在 `dist/小爱语音输入/`，重命名为 `小爱语音输入-vX.Y.Z-win64/小爱语音输入/` 后压缩即得。

安装版（[Inno Setup 6](https://jrsoftware.org/isinfo.php)）：

```bash
ISCC.exe /DMyAppVersion=X.Y.Z build/installer.iss
```

产物为 `dist/xiaoai-voice-input-setup-X.Y.Z.exe`。脚本需要简体中文语言文件，首次编译前下载到 `build/lang/ChineseSimplified.isl`：

```bash
curl -L -o build/lang/ChineseSimplified.isl https://raw.githubusercontent.com/jrsoftware/issrc/main/Files/Languages/ChineseSimplified.isl
```

每次发版请把 `xiaoai-voice-input-vX.Y.Z-win64.zip` 与 `xiaoai-voice-input-setup-X.Y.Z.exe` 一并上传到同一个 Release（附件名须为 ASCII）。

## 目录结构

```
tools/
  m2_app.py         主程序：BLE 管线、托盘、主窗、手势接入
  onboarding.py     环境体检与引导逻辑
  webapi_ext.py     网页界面与 Python 的接口扩展
  gesture.py        四向手势引擎
  decode_service.py 32 位解码子进程
  ui_main.html      主窗口界面（三页 + 引导）
  assets/           图标与图片资源
build/              PyInstaller 打包配置
```

## 常见问题

**按语音键没反应？**
先动一下鼠标唤醒设备；确认托盘显示「已连接（待机）」。若仍无反应，查看 exe 同目录的 `app.log`。

**识别不出字？**
检查微信输入法是否在运行、其麦克风是否为 `CABLE Output`，以及是否已安装 VB-Cable。

**录音时音乐声音变小？**
在引导第 2 步点「一键修复」，关闭 Windows 通信闪避。

**可以用豆包输入法吗？**
不支持。豆包会过滤程序注入的按键，只能通过内核级虚拟 HID 驱动绕过，本项目不做该依赖。

## 开发文档

- [DESIGN.md](DESIGN.md)：技术方案与界面设计规范
- [NEXT_STEPS.md](NEXT_STEPS.md)：当前进度、待办与已知问题
- [DEVLOG.md](DEVLOG.md)：协议逆向过程与踩坑记录
