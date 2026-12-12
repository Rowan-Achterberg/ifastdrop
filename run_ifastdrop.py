"""打包用的入口脚本。

为什么不直接拿 ifastdrop/__main__.py 去打包：PyInstaller 是把入口当**普通脚本**
执行的，不是 `python -m ifastdrop`。普通脚本没有包上下文，`__package__` 是空的，
于是 `from .gui import main` 这种相对导入直接抛
ImportError: attempted relative import with no known parent package。

源码运行（python -m ifastdrop）一路正常，只有打包出来的 exe 会炸，
所以这个坑只有真的去运行产物才会发现 —— CI 里为此加了 --selfcheck 这一步。

这里用绝对导入，与运行方式无关。
"""

from ifastdrop.gui import main

if __name__ == "__main__":
    raise SystemExit(main())
