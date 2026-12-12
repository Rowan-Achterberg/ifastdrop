; iFastDrop 安装包脚本（Inno Setup 6.3 以上）
;
; 一份脚本出两个独立安装包，架构由命令行传入：
;   iscc /DMyArch=amd64 /DMyVersion=1.0.0 installer\iFastDrop.iss
;   iscc /DMyArch=arm64 /DMyVersion=1.0.0 installer\iFastDrop.iss
;
; 每个包只装对应架构，装错架构会被安装程序直接拒绝并说明原因 ——
; 比装上去再崩要好。

#ifndef MyArch
  #define MyArch "amd64"
#endif
#ifndef MyVersion
  #define MyVersion "1.0.0"
#endif

#define MyAppName "iFastDrop"
#define MyAppExeName "iFastDrop.exe"
#define MyAppPublisher "Rowan Achterberg"
#define MyAppURL "https://github.com/Rowan-Achterberg/ifastdrop"

[Setup]
AppId={{9E4C1B7A-5D23-4F86-9C1E-7A6B2D8F4E11}
AppName={#MyAppName}
AppVersion={#MyVersion}
AppVerName={#MyAppName} {#MyVersion} ({#MyArch})
AppPublisher={#MyAppPublisher}
AppPublisherURL={#MyAppURL}
AppSupportURL={#MyAppURL}/issues
AppUpdatesURL={#MyAppURL}/releases

DefaultDirName={autopf}\{#MyAppName}
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
OutputDir=..\dist
OutputBaseFilename={#MyAppName}-{#MyVersion}-{#MyArch}-setup
SetupIconFile=..\ifastdrop\app.ico
UninstallDisplayIcon={app}\{#MyAppExeName}
UninstallDisplayName={#MyAppName} {#MyVersion} ({#MyArch})

Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern

; 默认装到当前用户，不需要管理员权限；用户也可以在向导里选择为所有人安装
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog

; 架构门禁。arm64 包不会装到 x64 机器上，反之亦然。
; 注意 amd64 包故意用 x64compatible 而不是 x64os：ARM64 Windows 能模拟执行
; x64 用户态程序，所以 amd64 包在 ARM 机器上装得上、也跑得起来 ——
; 装不装得上和能不能读到 iPhone 是两件事（见 README 里关于驱动的说明）。
#if MyArch == "arm64"
ArchitecturesAllowed=arm64
ArchitecturesInstallIn64BitMode=arm64
#else
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
#endif

; Inno Setup 本体只自带 Default.isl（英文），简体中文要额外的 .isl。
; 存在就用，不存在就退回英文 —— 不能因为少一个翻译文件就打不出包。
; 注意：条件必须同时罩住 [Languages] 和 [CustomMessages]。
; 只罩前者的话，zh.XXX 会变成没有对应语言的孤儿条目，
; 编译直接报 Unknown language name "zh"。
#define ChineseIsl AddBackslash(CompilerPath) + "Languages\ChineseSimplified.isl"
#define HaveChinese FileExists(ChineseIsl)

[Languages]
#if HaveChinese
Name: "zh"; MessagesFile: "compiler:Languages\ChineseSimplified.isl"
#endif
Name: "en"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"

[Files]
Source: "..\dist\{#MyArch}\{#MyAppExeName}"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\README.md"; DestDir: "{app}"; DestName: "README.md"; Flags: ignoreversion

[Icons]
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchProgram,{#MyAppName}}"; Flags: nowait postinstall skipifsilent

[Messages]
; 把前置条件写在欢迎页上。装完才发现缺 Apple Devices 是最浪费时间的失败方式。
en.WelcomeLabel2=This will install {#MyAppName} {#MyVersion} ({#MyArch}) on your computer.%n%nREQUIRED: Apple Devices (or iTunes) must be installed. Apple supplies the iPhone USB driver and the usbmux service; no third-party tool can replace them.%n%nNote for ARM64 PCs: Apple's USB driver is x64-only and Windows drivers cannot be emulated, so iPhone detection may not work on ARM64 regardless of which build you install.

[CustomMessages]
en.ArmDriverNote=This is an ARM64 PC. Apple's iPhone USB driver is x64-only and cannot be emulated, so your iPhone may not be detected at all. Check whether the "Apple Devices" app itself can see your iPhone before blaming iFastDrop.
#if HaveChinese
zh.ArmDriverNote=这是一台 ARM64 电脑。Apple 的 iPhone USB 驱动只有 x64 版本，而 Windows 驱动无法被模拟执行，所以 iPhone 可能根本无法被识别。先确认「Apple 设备」应用本身能不能看到你的 iPhone，再判断是否是 iFastDrop 的问题。
#endif

[Code]
function InitializeSetup(): Boolean;
begin
  Result := True;
  // 装在 ARM64 机器上就提醒一次，无论装的是哪个包 —— 障碍在驱动，不在本程序
  if IsArm64 then
    MsgBox(ExpandConstant('{cm:ArmDriverNote}'), mbInformation, MB_OK);
end;
