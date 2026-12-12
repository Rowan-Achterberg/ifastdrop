"""把控制台输出切到 UTF-8。

Windows 上 Python 的 stdout 默认跟随系统 ANSI 代码页（简体中文系统是 cp936，
英文系统是 cp1252），而本程序的提示信息全是中文。在 cp1252 的控制台里
`print("降级路径")` 会直接抛 UnicodeEncodeError 把程序打断 ——
不是显示成乱码，是崩溃。

CI 的 Windows runner 就是 cp1252，第一次跑就被这个打挂了。
用户在 cmd.exe 里跑命令行同样会撞上，所以修在程序里，而不是只在 CI 里
设一个 PYTHONIOENCODING 了事。

errors="replace"：万一某个终端连 UTF-8 都处理不好，宁可显示成问号，
也不要因为一条提示信息让整个传输中断。
"""

from __future__ import annotations

import sys


def enable_utf8_console() -> None:
    for stream_name in ("stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue  # 被重定向成了不支持 reconfigure 的对象，放过
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (ValueError, OSError):
            # 某些宿主环境里 stdout 不可重配置。能力探测失败不该让程序起不来。
            continue
