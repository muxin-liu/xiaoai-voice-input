"""UI 预览：统一窗口 1024x700，三页（按键/连接/设置）静态演示，不连 BLE/音频。

注意：ui_main.html 现在是正式主窗（由 m2_app.py 通过 js_api 驱动）；
本脚本直接打开它时无后端，控件会提示"预览模式"。
"""
import os
import webview

HTML = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ui_main.html")

if __name__ == "__main__":
    webview.create_window(
        "小爱语音输入",
        url=HTML,
        width=1024,
        height=700,
        min_size=(900, 600),
        resizable=True,
    )
    webview.start()
