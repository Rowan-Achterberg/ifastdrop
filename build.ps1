<#
    在 Windows 11 上打包成单个 exe。

    用法（PowerShell，不需要管理员权限）：
        .\build.ps1

    产物在 dist\iFastDrop.exe，可以直接拷给别人用 —— 但对方机器上
    仍然需要装 Apple Devices（或 iTunes），因为 iPhone 的 USB 驱动和
    usbmux 服务是 Apple 提供的，没法打进 exe 里。
#>

$ErrorActionPreference = "Stop"

Write-Host "==> 检查 Python" -ForegroundColor Cyan
$py = Get-Command python -ErrorAction SilentlyContinue
if (-not $py) { throw "没找到 python。请先从 python.org 安装 Python 3.11 以上版本，安装时勾选 Add to PATH。" }
$ver = (python -c "import sys; print('%d.%d' % sys.version_info[:2])")
Write-Host "    Python $ver"

Write-Host "==> 建立虚拟环境 .venv" -ForegroundColor Cyan
if (-not (Test-Path ".venv")) { python -m venv .venv }
$pip = ".\.venv\Scripts\pip.exe"
$python = ".\.venv\Scripts\python.exe"

Write-Host "==> 安装依赖" -ForegroundColor Cyan
& $pip install --upgrade pip --quiet
& $pip install -r requirements.txt --quiet
& $pip install pyinstaller --quiet

Write-Host "==> 先跑一遍自测" -ForegroundColor Cyan
& $python tests\test_engine.py
if ($LASTEXITCODE -ne 0) { throw "自测没通过，先别打包。" }

Write-Host "==> 打包" -ForegroundColor Cyan
# pymobiledevice3 有一堆靠运行时查找的子模块和数据文件，
# 不 collect-all 的话打出来的 exe 一跑就 ModuleNotFoundError。
& $python -m PyInstaller `
    --noconfirm `
    --clean `
    --onefile `
    --windowed `
    --name iFastDrop `
    --collect-all pymobiledevice3 `
    --collect-submodules construct `
    --hidden-import ifastdrop.gui `
    ifastdrop\__main__.py

if (Test-Path "dist\iFastDrop.exe") {
    $size = [math]::Round((Get-Item "dist\iFastDrop.exe").Length / 1MB, 1)
    Write-Host ""
    Write-Host "完成：dist\iFastDrop.exe  ($size MB)" -ForegroundColor Green
    Write-Host "运行前确认已安装 Apple Devices 或 iTunes，并在 iPhone 上点过「信任此电脑」。"
} else {
    throw "打包失败，没有生成 exe。"
}
