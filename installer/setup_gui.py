"""声鼠 VoxMouse · Windows 标准图形化安装/卸载向导（小米澎湃 OS 风格）。

功能：
- 图形化选择安装目录（默认 %LOCALAPPDATA%\\Programs\\VoxMouse，免 UAC 弹窗）；
- 解压内置的声鼠程序包，创建桌面快捷方式与开始菜单快捷方式（含卸载快捷方式）；
- 注册标准 Windows「应用和功能」卸载项（HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\VoxMouse）；
- 支持 `--uninstall <dir>` 参数一键干净卸载（自动结束运行中进程、移除自启项、快捷方式、注册表与安装目录）。
"""

from __future__ import annotations

import ctypes
import html as html_lib
import os
import shutil
import subprocess
import sys
import threading
import time
import winreg
import zipfile
from pathlib import Path
from typing import Any

APP_NAME = "声鼠 VoxMouse"
APP_VERSION = "1.1.0"
APP_ID = "VoxMouse"
EXE_NAME = "声鼠_VoxMouse.exe"
UNINSTALL_REG_PATH = rf"Software\Microsoft\Windows\CurrentVersion\Uninstall\{APP_ID}"
AUTOSTART_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"


def _resource_path(rel: str) -> Path:
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        p = Path(meipass) / rel
        if p.exists():
            return p
    return Path(__file__).resolve().parents[1] / rel


def _default_install_dir() -> Path:
    local_app = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(local_app) / "Programs" / APP_ID


def _create_shortcut(lnk_path: Path, target: Path, *, args: str = "", icon: Path | None = None, desc: str = "") -> None:
    """通过 PowerShell WScript.Shell 创建标准 Windows .lnk 快捷方式（零额外依赖）。"""
    lnk_path.parent.mkdir(parents=True, exist_ok=True)
    ps_escape = lambda s: str(s).replace("'", "''")
    lines = [
        "$ws = New-Object -ComObject WScript.Shell",
        f"$s = $ws.CreateShortcut('{ps_escape(lnk_path)}')",
        f"$s.TargetPath = '{ps_escape(target)}'",
        f"$s.WorkingDirectory = '{ps_escape(target.parent)}'",
    ]
    if args:
        lines.append(f"$s.Arguments = '{ps_escape(args)}'")
    if icon and icon.exists():
        lines.append(f"$s.IconLocation = '{ps_escape(icon)}'")
    if desc:
        lines.append(f"$s.Description = '{ps_escape(desc)}'")
    lines.append("$s.Save()")
    subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-WindowStyle", "Hidden", "-Command", "; ".join(lines)],
        capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        timeout=15,
    )


def _stop_running_voxmouse() -> None:
    try:
        subprocess.run(
            ["taskkill", "/F", "/IM", EXE_NAME],
            capture_output=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            timeout=5,
        )
    except Exception:
        pass


def _write_uninstall_registry(install_dir: Path, exe_path: Path, uninst_bat: Path, icon_path: Path) -> None:
    size_kb = sum(f.stat().st_size for f in install_dir.rglob("*") if f.is_file()) // 1024
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, UNINSTALL_REG_PATH, 0, winreg.KEY_SET_VALUE) as key:
        winreg.SetValueEx(key, "DisplayName", 0, winreg.REG_SZ, APP_NAME)
        winreg.SetValueEx(key, "DisplayVersion", 0, winreg.REG_SZ, APP_VERSION)
        winreg.SetValueEx(key, "Publisher", 0, winreg.REG_SZ, "VoxMouse")
        winreg.SetValueEx(key, "InstallLocation", 0, winreg.REG_SZ, str(install_dir))
        winreg.SetValueEx(key, "DisplayIcon", 0, winreg.REG_SZ, str(icon_path if icon_path.exists() else exe_path))
        winreg.SetValueEx(key, "UninstallString", 0, winreg.REG_SZ, f'cmd.exe /c ""{uninst_bat}""')
        winreg.SetValueEx(key, "EstimatedSize", 0, winreg.REG_DWORD, int(size_kb))
        winreg.SetValueEx(key, "NoModify", 0, winreg.REG_DWORD, 1)
        winreg.SetValueEx(key, "NoRepair", 0, winreg.REG_DWORD, 1)


def _set_autostart(exe_path: Path, enabled: bool) -> None:
    try:
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, AUTOSTART_REG_PATH, 0, winreg.KEY_SET_VALUE) as key:
            if enabled:
                winreg.SetValueEx(key, APP_ID, 0, winreg.REG_SZ, f'"{exe_path}"')
            else:
                try:
                    winreg.DeleteValue(key, APP_ID)
                except FileNotFoundError:
                    pass
    except Exception:
        pass


def _write_uninstaller_script(install_dir: Path) -> Path:
    desktop = Path(os.environ.get("USERPROFILE", str(Path.home()))) / "Desktop"
    start_menu_dir = Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / APP_NAME
    uninst = install_dir / "uninstall.bat"
    lines = [
        "@echo off",
        "chcp 65001 >nul",
        f'taskkill /F /IM "{EXE_NAME}" >nul 2>&1',
        "timeout /t 1 /nobreak >nul",
        f'reg delete "HKCU\\{AUTOSTART_REG_PATH}" /v "{APP_ID}" /f >nul 2>&1',
        f'reg delete "HKCU\\{UNINSTALL_REG_PATH}" /f >nul 2>&1',
        f'del /F /Q "{desktop / (APP_NAME + ".lnk")}" >nul 2>&1',
        f'rmdir /S /Q "{start_menu_dir}" >nul 2>&1',
        f'start "" /b cmd /c "timeout /t 1 /nobreak >nul && rmdir /S /Q ""{install_dir}"""',
        "exit /b 0",
    ]
    uninst.write_bytes(("\r\n".join(lines) + "\r\n").encode("utf-8"))
    return uninst


class SetupBridge:
    def __init__(self) -> None:
        self._window: Any = None
        self._state: dict[str, Any] = {
            "phase": "ready",
            "percent": 0,
            "message": "准备就绪",
            "install_dir": str(_default_install_dir()),
            "installed_exe": "",
            "error": "",
        }
        self._lock = threading.Lock()

    def bind_window(self, window: Any) -> None:
        self._window = window

    def get_init_info(self) -> dict[str, Any]:
        return {
            "app_name": APP_NAME,
            "version": APP_VERSION,
            "install_dir": self._state["install_dir"],
        }

    def get_progress(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._state)

    def browse_folder(self) -> str:
        if self._window is None:
            return self._state["install_dir"]
        try:
            import webview

            res = self._window.create_file_dialog(webview.FOLDER_DIALOG, directory=self._state["install_dir"])
            if res and len(res) > 0:
                chosen = str(res[0])
                if not chosen.lower().endswith(APP_ID.lower()):
                    chosen = str(Path(chosen) / APP_ID)
                with self._lock:
                    self._state["install_dir"] = chosen
                return chosen
        except Exception:
            pass
        return self._state["install_dir"]

    def start_install(self, options: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            if self._state["phase"] == "installing":
                return {"ok": False, "error": "正在安装中"}
            target_dir = Path(str(options.get("install_dir") or _default_install_dir())).expanduser().resolve()
            self._state.update(
                {
                    "phase": "installing",
                    "percent": 5,
                    "message": "正在停止旧版声鼠进程...",
                    "install_dir": str(target_dir),
                    "error": "",
                }
            )

        create_desktop = bool(options.get("desktop_shortcut", True))
        create_start = bool(options.get("start_menu", True))
        enable_autostart = bool(options.get("autostart", False))

        def _worker() -> None:
            try:
                _stop_running_voxmouse()
                time.sleep(0.3)

                payload_zip = _resource_path(f"payload/声鼠_VoxMouse_v{APP_VERSION}_win64.zip")
                if not payload_zip.is_file():
                    payload_zip = _resource_path(f"dist/声鼠_VoxMouse_v{APP_VERSION}_win64.zip")
                if not payload_zip.is_file():
                    raise FileNotFoundError(f"安装包内缺少程序压缩包: {payload_zip}")

                target_dir.mkdir(parents=True, exist_ok=True)

                with zipfile.ZipFile(payload_zip, "r") as zf:
                    members = zf.infolist()
                    total = max(1, len(members))
                    # 剥离顶层 "声鼠_VoxMouse/" 前缀直接解压到 target_dir
                    for idx, info in enumerate(members, 1):
                        parts = Path(info.filename).parts
                        rel_parts = parts[1:] if len(parts) > 1 and parts[0] == "声鼠_VoxMouse" else parts
                        if not rel_parts:
                            continue
                        dest = target_dir.joinpath(*rel_parts)
                        if info.is_dir():
                            dest.mkdir(parents=True, exist_ok=True)
                        else:
                            dest.parent.mkdir(parents=True, exist_ok=True)
                            with zf.open(info, "r") as src, dest.open("wb") as dst:
                                shutil.copyfileobj(src, dst)
                        if idx % 10 == 0 or idx == total:
                            pct = 10 + int((idx / total) * 72)
                            with self._lock:
                                self._state["percent"] = pct
                                self._state["message"] = f"正在解压核心文件 ({idx}/{total})..."

                exe_path = target_dir / EXE_NAME
                icon_path = target_dir / "_internal" / "assets" / "icons" / "app.ico"

                with self._lock:
                    self._state["percent"] = 86
                    self._state["message"] = "正在创建快捷方式与卸载信息..."

                uninst_bat = _write_uninstaller_script(target_dir)
                _write_uninstall_registry(target_dir, exe_path, uninst_bat, icon_path)
                _set_autostart(exe_path, enable_autostart)

                if create_desktop:
                    desktop = Path(os.environ.get("USERPROFILE", str(Path.home()))) / "Desktop"
                    _create_shortcut(
                        desktop / f"{APP_NAME}.lnk",
                        exe_path,
                        icon=icon_path,
                        desc="小米小爱蓝牙语音鼠标系统级语音输入与四向手势",
                    )

                if create_start:
                    sm_dir = (
                        Path(os.environ.get("APPDATA", ""))
                        / "Microsoft"
                        / "Windows"
                        / "Start Menu"
                        / "Programs"
                        / APP_NAME
                    )
                    _create_shortcut(sm_dir / f"{APP_NAME}.lnk", exe_path, icon=icon_path)
                    _create_shortcut(
                        sm_dir / f"卸载 {APP_NAME}.lnk",
                        Path(os.environ.get("WINDIR", r"C:\Windows")) / "System32" / "cmd.exe",
                        args=f'/c ""{uninst_bat}""',
                        icon=icon_path,
                    )

                with self._lock:
                    self._state.update(
                        {
                            "phase": "done",
                            "percent": 100,
                            "message": "安装完成",
                            "installed_exe": str(exe_path),
                        }
                    )
            except Exception as exc:
                with self._lock:
                    self._state.update(
                        {
                            "phase": "error",
                            "message": "安装失败",
                            "error": str(exc),
                        }
                    )

        threading.Thread(target=_worker, name="VoxMouseSetupWorker", daemon=True).start()
        return {"ok": True}

    def finish_and_close(self, launch_now: bool = True) -> None:
        exe = self._state.get("installed_exe")
        if launch_now and exe and Path(exe).is_file():
            try:
                subprocess.Popen(
                    [exe],
                    cwd=str(Path(exe).parent),
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except Exception:
                pass
        if self._window is not None:
            try:
                self._window.destroy()
            except Exception:
                pass


SETUP_HTML = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8" />
<title>安装 {APP_NAME}</title>
<style>
  :root {{
    --bg: #F7F7F7;
    --surface: #FFFFFF;
    --subtle: #F0F0F0;
    --ink-1: #000000;
    --ink-2: rgba(0, 0, 0, 0.80);
    --ink-3: rgba(0, 0, 0, 0.60);
    --accent: #3482FF;
    --accent-hover: #2573F0;
    --ok: #16B364;
    --err: #E94634;
  }}
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  html, body {{
    width: 100%; height: 100%; overflow: hidden;
    background: var(--bg); color: var(--ink-1);
    font-family: "MiSans", "Microsoft YaHei UI", "Segoe UI", sans-serif;
    user-select: none;
  }}
  .wrap {{
    height: 100%; padding: 28px 32px 24px;
    display: flex; flex-direction: column; gap: 18px;
  }}
  .head {{ display: flex; align-items: center; gap: 14px; }}
  .logo {{
    width: 44px; height: 44px; border-radius: 13px; background: #191C20;
    display: flex; align-items: center; justify-content: center; flex-shrink: 0;
  }}
  .head h1 {{ font-size: 20px; font-weight: 600; letter-spacing: -0.01em; }}
  .head p {{ font-size: 12.5px; color: var(--ink-3); margin-top: 2px; }}

  .card {{
    background: var(--surface); border-radius: 18px; corner-shape: squircle;
    padding: 20px 22px; box-shadow: none;
    display: flex; flex-direction: column; gap: 16px; flex: 1;
  }}
  .field-label {{ font-size: 12.5px; color: var(--ink-3); margin-bottom: 6px; }}
  .path-row {{ display: flex; gap: 8px; }}
  .path-input {{
    flex: 1; height: 38px; padding: 0 12px; border-radius: 10px; border: none;
    background: var(--subtle); color: var(--ink-1); font-size: 13px; font-family: inherit;
    outline: none;
  }}
  .btn-flat {{
    height: 38px; padding: 0 16px; border-radius: 10px; border: none;
    background: var(--subtle); color: var(--ink-1); font-size: 13px; font-weight: 500;
    font-family: inherit; cursor: pointer;
  }}
  .btn-flat:hover {{ background: #E7EAF0; }}

  .checks {{ display: flex; flex-direction: column; gap: 11px; padding-top: 2px; }}
  .check-item {{
    display: flex; align-items: center; gap: 10px; font-size: 13.5px; color: var(--ink-1); cursor: pointer;
  }}
  .check-item input {{ width: 16px; height: 16px; accent-color: var(--accent); cursor: pointer; }}

  .prog-wrap {{ display: none; flex-direction: column; gap: 10px; margin: auto 0; }}
  .prog-track {{
    width: 100%; height: 10px; border-radius: 99px; background: rgba(0, 0, 0, 0.06); overflow: hidden;
  }}
  .prog-fill {{
    width: 0%; height: 100%; border-radius: 99px; background: var(--accent); transition: width 0.2s ease;
  }}
  .prog-msg {{ font-size: 13px; color: var(--ink-2); display: flex; justify-content: space-between; }}

  .done-box {{
    display: none; flex-direction: column; align-items: center; justify-content: center;
    gap: 10px; margin: auto 0; text-align: center;
  }}
  .done-badge {{
    width: 48px; height: 48px; border-radius: 50%; background: rgba(22, 179, 100, 0.12);
    color: var(--ok); display: flex; align-items: center; justify-content: center;
    font-size: 24px; font-weight: 700;
  }}
  .done-box h2 {{ font-size: 18px; font-weight: 600; }}
  .done-box p {{ font-size: 13px; color: var(--ink-3); }}
  .err-text {{ color: var(--err); font-size: 12.5px; display: none; }}

  .foot {{ display: flex; justify-content: flex-end; gap: 10px; }}
  .btn-primary {{
    height: 40px; padding: 0 26px; border-radius: 11px; border: none;
    background: var(--accent); color: #FFFFFF; font-size: 14px; font-weight: 600;
    font-family: inherit; cursor: pointer;
  }}
  .btn-primary:hover {{ background: var(--accent-hover); }}
  .btn-primary:disabled {{ opacity: 0.5; cursor: not-allowed; }}
</style>
</head>
<body>
  <div class="wrap">
    <div class="head">
      <div class="logo">
        <svg width="22" height="22" viewBox="0 0 24 24" fill="none">
          <rect x="6.5" y="2.8" width="11" height="18.4" rx="5.5" stroke="#FFFFFF" stroke-width="1.9" />
          <rect x="10.4" y="8.8" width="3.2" height="5.2" rx="1.6" fill="#FF6900" />
        </svg>
      </div>
      <div>
        <h1>安装 {html_lib.escape(APP_NAME)}</h1>
        <p>版本 v{APP_VERSION} · 小米小爱蓝牙语音鼠标系统级语音输入与四向手势</p>
      </div>
    </div>

    <div class="card">
      <div id="setupForm">
        <div class="field-label">安装位置</div>
        <div class="path-row">
          <input id="dirInput" class="path-input" type="text" readonly />
          <button class="btn-flat" type="button" onclick="pickFolder()">更改目录</button>
        </div>
        <div class="checks" style="margin-top: 16px;">
          <label class="check-item"><input id="chkDesktop" type="checkbox" checked />创建桌面快捷方式</label>
          <label class="check-item"><input id="chkStart" type="checkbox" checked />添加到 Windows 开始菜单</label>
          <label class="check-item"><input id="chkAuto" type="checkbox" />登录 Windows 时开机自动启动</label>
        </div>
      </div>

      <div id="progWrap" class="prog-wrap">
        <div class="prog-msg"><span id="progText">正在准备安装...</span><strong id="progPct">0%</strong></div>
        <div class="prog-track"><div id="progFill" class="prog-fill"></div></div>
      </div>

      <div id="doneBox" class="done-box">
        <div class="done-badge">✓</div>
        <h2>安装已完成</h2>
        <p id="doneDir"></p>
        <label class="check-item" style="margin-top: 6px;"><input id="chkLaunch" type="checkbox" checked />立即启动声鼠 VoxMouse</label>
      </div>

      <div id="errText" class="err-text"></div>
    </div>

    <div class="foot">
      <button id="btnInstall" class="btn-primary" type="button" onclick="doInstall()">立即安装</button>
      <button id="btnFinish" class="btn-primary" type="button" style="display:none;" onclick="doFinish()">完成</button>
    </div>
  </div>

<script>
  async function init() {{
    const info = await window.pywebview.api.get_init_info();
    document.getElementById('dirInput').value = info.install_dir;
  }}
  window.addEventListener('pywebviewready', init);

  async function pickFolder() {{
    const dir = await window.pywebview.api.browse_folder();
    document.getElementById('dirInput').value = dir;
  }}

  async function doInstall() {{
    document.getElementById('btnInstall').disabled = true;
    document.getElementById('setupForm').style.display = 'none';
    document.getElementById('progWrap').style.display = 'flex';
    document.getElementById('errText').style.display = 'none';

    await window.pywebview.api.start_install({{
      install_dir: document.getElementById('dirInput').value,
      desktop_shortcut: document.getElementById('chkDesktop').checked,
      start_menu: document.getElementById('chkStart').checked,
      autostart: document.getElementById('chkAuto').checked,
    }});

    const timer = setInterval(async () => {{
      const st = await window.pywebview.api.get_progress();
      document.getElementById('progText').textContent = st.message;
      document.getElementById('progPct').textContent = st.percent + '%';
      document.getElementById('progFill').style.width = st.percent + '%';
      if (st.phase === 'done') {{
        clearInterval(timer);
        document.getElementById('progWrap').style.display = 'none';
        document.getElementById('doneDir').textContent = '已安装至：' + st.install_dir;
        document.getElementById('doneBox').style.display = 'flex';
        document.getElementById('btnInstall').style.display = 'none';
        document.getElementById('btnFinish').style.display = 'inline-block';
      }} else if (st.phase === 'error') {{
        clearInterval(timer);
        document.getElementById('progWrap').style.display = 'none';
        document.getElementById('setupForm').style.display = 'block';
        document.getElementById('errText').textContent = '安装出错：' + st.error;
        document.getElementById('errText').style.display = 'block';
        document.getElementById('btnInstall').disabled = false;
      }}
    }}, 180);
  }}

  async function doFinish() {{
    await window.pywebview.api.finish_and_close(document.getElementById('chkLaunch').checked);
  }}
</script>
</body>
</html>
"""


def main() -> int:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        pass

    import webview

    bridge = SetupBridge()
    win = webview.create_window(
        title=f"安装 {APP_NAME} v{APP_VERSION}",
        html=SETUP_HTML,
        js_api=bridge,
        width=560,
        height=430,
        resizable=False,
    )
    bridge.bind_window(win)
    webview.start(debug=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
