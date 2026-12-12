"""支持 `python -m ifastdrop`。

打包入口在仓库根目录的 run_ifastdrop.py，不是这里 —— 原因见那个文件的说明。
这里也用绝对导入：相对导入只在有包上下文时才成立，少一个踩坑的地方。
"""

from ifastdrop.gui import main

if __name__ == "__main__":
    raise SystemExit(main())
