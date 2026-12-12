<#
    在 Windows 上本地打包。

        .\build.ps1              # 打成 exe
        .\build.ps1 -Installer   # 再做成安装包（需要 Inno Setup 6.3+）

    架构不是参数：PyInstaller 不能交叉编译，产出的架构 = 当前 Python 的架构。
    要两个架构的包，要么在两台机器上各跑一次，要么直接用 GitHub Actions
    （打个 v1.0.0 的 tag，CI 会同时出 amd64 和 arm64 两个安装包）。
#>

param(
    [switch]$Installer,
    [switch]$SkipTests
)

$ErrorActionPreference = "Stop"

Write-Host "==> 检查 Python" -ForegroundColor Cyan
if (-not (Get-Command python -ErrorAction SilentlyContinue)) {
    throw "没找到 python。请先从 python.org 安装 Python 3.11 以上版本，安装时勾选 Add to PATH。"
}
$arch = (python -c "import platform; print({'AMD64':'amd64','ARM64':'arm64'}.get(platform.machine(), platform.machine().lower()))")
$pyver = (python -c "import sys; print('%d.%d' % sys.version_info[:2])")
Write-Host "    Python $pyver / $arch"
Write-Host "    产出的包就是 $arch 架构的 —— 换架构需要换一个对应架构的 Python" -ForegroundColor DarkGray

Write-Host "==> 虚拟环境 .venv" -ForegroundColor Cyan
if (-not (Test-Path ".venv")) { python -m venv .venv }
$pip = ".\.venv\Scripts\pip.exe"
$python = ".\.venv\Scripts\python.exe"

Write-Host "==> 安装依赖" -ForegroundColor Cyan
& $pip install --upgrade pip --quiet
& $pip install -r requirements.txt --quiet
& $pip install pyinstaller --quiet

if (-not $SkipTests) {
    Write-Host "==> 自测" -ForegroundColor Cyan
    & $python tests\test_engine.py
    if ($LASTEXITCODE -ne 0) { throw "自测没通过，先别打包。" }
}

# 直接 import，别在 PowerShell 里写带引号的正则，转义会被解析器切坏
$version = (& $python -c "import ifastdrop; print(ifastdrop.__version__)")
if (-not $version) { throw "读不到版本号。" }
Write-Host "==> 打包 iFastDrop $version ($arch)" -ForegroundColor Cyan

# --collect-all pymobiledevice3：它有大量运行时才查找的子模块和数据文件，
# 不全量收集的话 exe 一跑就 ModuleNotFoundError
& $python -m PyInstaller `
    --noconfirm --clean --onefile --windowed `
    --name iFastDrop `
    --icon ifastdrop\app.ico `
    --add-data "ifastdrop\app.ico;ifastdrop" `
    --collect-all pymobiledevice3 `
    --collect-submodules construct `
    --hidden-import ifastdrop.gui `
    --distpath "dist\$arch" `
    --workpath "build\$arch" `
    run_ifastdrop.py

$exe = "dist\$arch\iFastDrop.exe"
if (-not (Test-Path $exe)) { throw "打包失败，没有生成 exe。" }
$size = [math]::Round((Get-Item $exe).Length / 1MB, 1)
Write-Host "    $exe  ($size MB)" -ForegroundColor Green

# 源码能跑不等于 exe 能跑：入口脚本的导入方式、打包进去的资源文件，
# 都只有真的运行产物才验得到
Write-Host "==> 自检打出来的 exe" -ForegroundColor Cyan
$env:IFASTDROP_SELFCHECK_OUT = "$PWD\selfcheck.txt"
$proc = Start-Process -FilePath $exe -ArgumentList "--selfcheck" -PassThru -NoNewWindow
if (-not $proc.WaitForExit(90000)) {
    $proc.Kill()
    throw "exe 启动后 90 秒没退出，多半卡在未捕获异常的对话框上。"
}
if ($proc.ExitCode -ne 0) { throw "exe 自检失败，退出码 $($proc.ExitCode)。" }
Get-Content selfcheck.txt | ForEach-Object { Write-Host "    $_" }
Remove-Item selfcheck.txt -ErrorAction SilentlyContinue

if ($Installer) {
    Write-Host "==> 生成安装包" -ForegroundColor Cyan
    $iscc = "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe"
    if (-not (Test-Path $iscc)) { $iscc = "$env:ProgramFiles\Inno Setup 6\ISCC.exe" }
    if (-not (Test-Path $iscc)) {
        throw "找不到 ISCC.exe。装一下 Inno Setup 6.3 以上：winget install JRSoftware.InnoSetup"
    }
    & $iscc /DMyArch=$arch /DMyVersion=$version installer\iFastDrop.iss
    if ($LASTEXITCODE -ne 0) { throw "Inno Setup 编译失败。" }

    $setup = "dist\iFastDrop-$version-$arch-setup.exe"
    $size = [math]::Round((Get-Item $setup).Length / 1MB, 1)
    Write-Host ""
    Write-Host "完成：$setup  ($size MB)" -ForegroundColor Green
}

Write-Host ""
Write-Host "运行前确认已安装 Apple Devices 或 iTunes，并在 iPhone 上点过「信任此电脑」。"
