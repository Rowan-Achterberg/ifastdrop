# iFastDrop

Windows 11 上通过 USB 把文件拖进 iPhone 的小工具。拖进去就传，不经过 iTunes 同步。

```
┌─ 设备 ─────────────────────────────┬─────────────────────────────┐
│ 落点：VLC（org.videolan.vlc-ios）  │                             │
│ /Documents/影片                    │   ⬇  把文件或文件夹拖到这里  │
│   📁 2026                          │      将落到：/Documents/影片 │
│   📄 a.mkv        4.21 GB          │                             │
│ [上一级][新建文件夹]                │ ████████░░░░  46.3 MB/s     │
│ 在途 40 块 × 2 MiB ≈ 80 MiB        │ 剩余 1 分 12 秒              │
└────────────────────────────────────┴─────────────────────────────┘
```

---

## 先说清楚两件事

动手之前这两件事必须知道，否则会对结果有错误的期待。

### 一、速度慢的主因是硬件，不是软件

**只有 Pro 机型的 USB-C 口是 USB 3。** 非 Pro 机型（iPhone 15 / 16 / 17 / 17 Air / 16e）
全部只有 USB 2，上限 480 Mb/s，也就是理论 60 MB/s、实际约 40~50 MB/s。
这个数字跟换什么软件、装什么驱动都没关系。

| 机型 | 接口 | 实际可达 |
|---|---|---|
| iPhone 15/16/17 Pro、Pro Max | USB 3.2 Gen2，10 Gb/s | 几百 MB/s |
| iPhone 15/16/17、Plus、Air、16e | USB 2.0，480 Mb/s | 约 40~50 MB/s |

还有一个很多人踩的坑：**Pro 机型原装盒内那根 C-C 线也只支持 USB 2。**
要跑出 USB 3 的速度，必须另外用一根标明 10 Gb/s 的 USB 3.2 Gen2 线或雷雳线。

所以"iPhone 传文件都慢"里，一半是上面这个硬件事实，另一半才是软件的问题 ——
后者本工具解决，前者谁都解决不了。软件能做的是让实际速度贴近链路上限，
不是突破它。界面上的「测一下实际速度」会直接告诉你当前到底跑在什么水平。

### 二、iOS 不允许往任意文件夹写

没越狱的 iPhone 通过 USB 只有两个可写入的地方：

1. **媒体目录** —— `DCIM`、`Downloads`、`Books`、`Recordings` 等。
   放进 `DCIM` 的照片视频，「照片」App 在部分 iOS 版本会识别，但不保证。
   其余目录「文件」App 看不到。
2. **开启了文件共享的 App 的文档目录** —— 写进去的文件会出现在
   「文件」App → 我的 iPhone → 对应 App 名下。**这是传任意文件的正路。**

**不存在第三种方式。** 没有任何工具能通过 USB 往「我的 iPhone」根目录写东西 ——
声称能做到的，用的也是上面两条之一。

所以如果你想把文件传到「文件」App 里随便翻，先在手机上装一个支持文件共享的 App
（VLC、Documents by Readdle、各类文件管理器都行），本工具会自动把它列为可选落点。

---

## 快在哪里

AFC 是一问一答的协议。朴素实现是发一块、等设备确认、再发下一块。
一次往返按 1 ms 算，用 64 KB 的块就只能跑到 64 MB/s —— 而很多工具用的块更小，
于是速度被往返延迟锁死在十几 MB/s，**跟链路带宽完全无关**。

本工具同时做四件事消除等待：

| 手段 | 作用 |
|---|---|
| 单文件内深度流水线 | 一次塞 N 个按偏移写的请求进链路，不等确认。往返延迟被藏到带宽后面 |
| 每条流水线独立读盘 | 读和写都并行，两级互不阻塞 |
| 多条 AFC 连接 | 每条是独立的 usbmux 通道，有独立收发缓冲 |
| 小文件高并发 | 小文件成本几乎全是 open/close 往返，同时开几十个让往返互相重叠 |

在途内存有全局上限（默认 192 MiB），所以把并发调高不会吃爆内存 ——
界面上会实时告诉你内存预算把在途块数限到了多少。

模拟测试（注入 10 ms 往返延迟，`tests/test_engine.py`）的实测结果：

```
depth=1    写入阶段 356 ms   平均并发 0.7    67 MB/s
depth=4    写入阶段  84 ms   平均并发 3.3   284 MB/s
depth=16   写入阶段  37 ms   平均并发 8.5   648 MB/s      → 9.6×

120 个小文件：并发 1 → 875 ms，并发 24 → 55 ms           → 15.9×
```

这里量的是协议层并发度，不是真机速度；真机速度由链路上限决定。
意义在于：**往返延迟不再是瓶颈，瓶颈回到硬件本身。**

---

## 安装

到 [Releases](https://github.com/Rowan-Achterberg/ifastdrop/releases) 下载，**两个安装包按架构选一个**：

| 文件 | 适用机器 |
|---|---|
| `iFastDrop-x.y.z-amd64-setup.exe` | 普通 Intel / AMD 电脑（绝大多数情况） |
| `iFastDrop-x.y.z-arm64-setup.exe` | 骁龙 / ARM 芯片的电脑（Surface Pro ARM 等） |

不确定自己是哪种：**设置 → 系统 → 系统信息 → 系统类型**。
装错架构的话安装程序会直接拒绝并说明原因，不会装上去再崩。

默认装到当前用户，不需要管理员权限；向导里可以改成给所有人装。

### ARM64 电脑请先看这段

**程序自身是 amd64 还是 arm64，不影响能不能读到 iPhone。** 本程序只是连接
Apple 的 usbmux 服务（`127.0.0.1:27015`），纯用户态 TCP 客户端。

真正的障碍在 Apple 的 USB 内核驱动：**它只有 x64 版本，而 Windows 的驱动
不能被模拟执行**——用户态程序可以，驱动不行。已经有不少 ARM64 Windows 上
iPhone 完全无法被识别的报告。

所以在 ARM 机器上：先确认「Apple 设备」应用本身能不能看到你的 iPhone。
看不到的话，装本程序的哪个版本都没用，这不是本程序能解决的层面。
arm64 包的意义只是原生运行（启动更快、省电），不是解决识别问题。

## 准备工作

1. **装 Apple Devices（或 iTunes）**。iPhone 的 USB 驱动和 usbmux 服务由 Apple 提供，
   任何第三方工具都绕不开，也没法打包进 exe。
   Microsoft Store 搜「Apple Devices」即可。
2. **用数据线连上 iPhone**，在手机上点「信任此电脑」，输入锁屏密码。
3. 想跑 USB 3 速度的话，确认是 Pro 机型 **且** 用的是 10 Gb/s 的线。
4. 别接 USB hub、别用前置面板口，直插主板后置 USB 口。

## 从源码运行

```powershell
python -m pip install -r requirements.txt
python -m ifastdrop
```

## 自己打包

```powershell
.\build.ps1              # 只打 exe
.\build.ps1 -Installer   # 连安装包一起（需要 Inno Setup 6.3+）
```

**架构不是参数**：PyInstaller 不能交叉编译，打出来的架构就是当前 Python 的架构。
要同时拿到两个架构的安装包，推一个 tag 让 CI 做：

```powershell
git tag v1.0.0 && git push origin v1.0.0
```

`.github/workflows/build-installers.yml` 会在 `windows-latest` 和
`windows-11-arm` 上各跑一遍，产出两个安装包并发布到 Releases。
两个 job 互不牵连，一个挂了另一个照样出包。

图标由 `installer/make_icon.py` 用 cairo 矢量绘制生成，已经随仓库提交
（`ifastdrop/app.ico`），CI 不需要再装 cairo。改图标才需要重新跑它。

## 命令行

适合批量脚本，也适合排查问题（出错信息比界面详细）。

```powershell
python -m ifastdrop.cli devices                     # 列出 USB 设备和链路判断
python -m ifastdrop.cli targets                     # 列出可写入的落点
python -m ifastdrop.cli ls /Downloads               # 列目录
python -m ifastdrop.cli bench                       # 测实际写入速度
python -m ifastdrop.cli bench --profile "USB 3 (10 Gb/s)"

python -m ifastdrop.cli push D:\片子 E:\a.mkv --to /Downloads
python -m ifastdrop.cli push D:\片子 --app org.videolan.vlc-ios --to /Documents
```

## 调参

界面左下角可以改四个参数。默认值在绝大多数情况下够用，想手动榨一榨：

| 参数 | 含义 | 什么时候调 |
|---|---|---|
| 块大小 | 单次 AFC 写请求的字节数 | USB 3 机型调到 4~8 MiB；USB 2 保持 1~2 MiB |
| 在途 | 单文件内同时发出、未确认的请求数 | 速度上不去先调这个。调到并发不再增长为止 |
| 连接数 | 并行的 AFC 连接 | 文件数量多时有用 |
| 小文件并发 | 同时处理的小文件个数 | 传大量碎文件时往上调 |

注意「在途 × 连接数」会被内存预算压制，界面上会直接显示被限到多少。

## 速度不对的排查顺序

1. 点「测一下实际速度」拿到实测值，先确认到底慢在哪。
2. 实测接近 48 MB/s → 已经到 USB 2 上限了，软件层面没有空间。要更快只能换 Pro 机型。
3. 实测远低于 48 MB/s → 瓶颈不在链路。依次检查：
   源文件是不是在机械硬盘上、是不是接了 hub、线材是不是松、
   杀毒软件是不是在实时扫描、「在途」参数是不是太小。
4. Pro 机型但只有 40 多 MB/s → 几乎肯定是线的问题，换一根 10 Gb/s 的。

## 自测

```powershell
python tests\test_engine.py
```

用模拟 AFC（按请求注入往返延迟）验证：乱序并发写的字节级一致性、
流水线并发度是否真的随参数上升、内存预算是否生效、
设备不支持按偏移写时的降级路径、单文件失败隔离、取消响应、目录结构保留。
不需要接真机。

## 结构

```
ifastdrop/
  device_info.py   USB 代次判断、性能档位、速度预期
  backend.py       设备发现、落点枚举（媒体目录 / house_arrest）、目录操作
  engine.py        传输引擎：流水线、并发、内存预算、测速
  aiobridge.py     后台 asyncio 事件循环 ↔ Qt 主线程
  gui.py           拖拽界面
  cli.py           命令行
tests/
  test_engine.py   模拟 AFC 下的引擎测试
```

## 已知限制

- 只做上传（电脑 → iPhone）。往回拉文件用别的工具，或者自己调 `AfcService.pull`。
- 不支持 Wi-Fi 连接的设备 —— 本工具的目标就是跑满 USB，列表里会直接过滤掉，
  免得误选之后速度奇慢还不知道原因。
- 写进 `DCIM` 的照片不保证被「照片」App 导入，这取决于 iOS 版本。
- **媒体目录里除 `DCIM` 外的所有目录，iPhone 上任何 App 都看不到**。文件确实传上去了，
  但「文件」App 和「音乐」App 都访问不到（「音乐」只播媒体库数据库里登记过的内容，
  往 `/Music` 丢文件不会被登记）。要传能打开的文件，落点必须选一个 App。
  程序在这种目录下会把投放区变成橙色并弹窗确认。
- 同名文件直接覆盖，不提示。
