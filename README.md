# FieldLab

> **面向索尼微单的实时计算摄影 Web 暗房** — 边拍 · 边存卡 · 边对齐预处理 · 自动输出 **16-bit 无损 TIFF**（供 Lightroom / Capture One 精修）+ **直出 JPEG**（手机立即可发）。

🌐 **[在线交互演示（无需安装，直接点开体验）](https://jingzhuoyi.github.io/FieldLab/)**

[核心功能](#核心功能) · [第一次使用（Mac）](#第一次使用macos-分步说明) · [第一次使用（Windows）](#第一次使用windows-分步说明) · [手机访问与安全](#手机访问与安全) · [项目结构](#项目结构) · [运行测试](#运行测试)

---

## 核心功能

### 1. 六大实时计算摄影合成模式（「手动拍摄」板块）

| 模式 | 适用风光场景 | 算法与内存特性 |
| :--- | :--- | :--- |
| `mean`（均值慢门 / 降噪） | 白天无 ND 滤镜拉丝水流/流云、夜景高 ISO 降噪 | Welford 在线均值，**O(1) 恒定内存**，拍完秒出片 |
| `hdr`（大光比 HDR 合成） | 日出日落、逆光窗景包围曝光 | 全 32-bit 浮点物理线性合并 + Mertens 融合，无黑圈 |
| `max`（星轨 / 车轨变亮） | 星空旋转弧线、立交桥车轨、多朵烟花 | 逐张最大值叠加，**O(1) 恒定内存**，实时看着光轨生长 |
| `median`（中位数去路人） | 热门景区自动抹除走动游客 | 16-bit 磁盘缓存 + 分条带流式计算，低内存不爆仓 |
| `double`（二次 / 多重曝光） | 滤色 Screen / 透明叠化 Average / 正片叠底 Multiply | **O(1) 恒定内存**，3 种经典创意融合方式 |
| `panorama`（全景接片合成，**实验性**） | 多张手持/三脚架宽幅扫拍无缝接片（复杂场景可能拼接失败，界面中标注为「不成熟」） | SIFT + 焦距自标定 + 圆柱全局优化 + 多频段无缝融合 + 自动裁黑边，支持 **6 种投影实时切换**（Auto / Panini / Rectilinear / Cylindrical / Equirectangular / Stereographic） |

### 2. 「自动拍摄」板块（远程控参 + 自动测光 + 一键场景）
- **索尼机身 / 镜头参数库**：内置主流索尼 E 卡口机身与索尼/适马镜头规格，USB 实时同步与修改 ISO / 光圈 / 快门 / EV 补偿。
- **LiveView 自动测光诊断**：零机械快门损耗抓取取景器画面，实时分析亮度直方图、高光溢出与暗部死黑，并按优先级自动微调参数。
- **8 大一键场景预设**：日出日落 HDR、极端逆光 HDR、丝滑水流慢门、暗光纯净降噪、景区去路人、星空星轨、创意二次曝光、超宽全景接片。

### 3. 暗房级 Web 交互体验
- **中英文完整双语界面**，一键切换（含全部模式、场景、设置与上下文 `?` 使用指南）。
- **8 套定制暗房 / 浅色主题**（暗夜绯红、霓虹玫影、薄荷落日、樱花绯红、深海瓷白、紫金波普、英伦学院、丝绒红酒），带三层同步圆形扩散动效与浅色高对比语义适配。
- **「批量导入」板块**：选择本地照片文件夹，浏览缩略图、勾选要合成的照片，零拷贝原地流式合成已有 `.ARW` / `.JPG` / `.TIFF` 照片，带实时进度。
- **户外手机版**：双击 `Start_FieldLab_户外手机版.command`，电脑弹出二维码，手机扫码即可远程看图、控参、保存成片到相册；可添加到手机主屏幕，像 App 一样一点就开；户外可用手机热点。默认关闭，开启后有访问口令保护，详见[手机访问与安全](#手机访问与安全)。

---

## 第一次使用（macOS 分步说明）

下面以 Mac 为例，从零开始一步步来。**第 1～4 步只需要做一次，而且要在有网络的地方做**（要下载几百 MB 的依赖包）。

### 第 1 步：确认电脑上有 Python 3.9 或更新版本
> 💡 如果电脑上已经有 Python 3.9 或更新版本，可以跳过这一步。不确定的话按下面的方法查一下。

打开「终端」（启动台里搜索“终端”），输入：
```bash
python3 --version
```
- 显示 `Python 3.9.x` 或更高（如 3.12、3.13）就可以，直接进入第 2 步；
- 如果弹出“需要安装命令行开发者工具”，点「安装」，装完再输入一次；
- 也可以到 [python.org](https://www.python.org/downloads/) 下载安装最新版 Python。

### 第 2 步（可选）：安装 gphoto2，用于 USB 直连索尼相机
只想导入已有照片、不需要连相机的话可以跳过。需要连相机时，先安装 [Homebrew](https://brew.sh/)，再在终端输入：
```bash
brew install gphoto2
```
> 如果已经装了 Homebrew 但没装 gphoto2，双击启动器时也会自动帮你安装。

### 第 3 步：用 git 下载 FieldLab（推荐，不要下载 ZIP）
在终端输入：
```bash
cd ~/Desktop
git clone https://github.com/JingzhuoYi/FieldLab.git
```
桌面上会多出一个 `FieldLab` 文件夹。用 git 下载的好处是：以后更新只需要在这个文件夹里运行一次 `git pull`，你的照片和设置都不会丢。
> 用 ZIP 下载的文件可能被 macOS 打上“隔离”标记，导致启动器双击打不开，所以不推荐。

### 第 4 步：第一次启动（需要联网）
打开 `FieldLab` 文件夹，**双击 `Start_FieldLab.command`**：
- 如果提示“无法打开，因为来自身份不明的开发者”：**右键（或按住 Control 点按）→ 打开 → 打开**，只需要确认这一次；
- 第一次会自动创建 Python 环境并下载依赖，大约 1～3 分钟，终端窗口里会显示进度；
- 完成后浏览器会自动打开 **http://localhost:8765**，看到 FieldLab 页面就说明安装成功了。

这一步启动的是**仅本机模式**：只有这台电脑能打开网页，最安全。用完直接关闭终端窗口即可。

### 第 5 步：用手机连接（户外手机版）
想在户外用手机看图、控参时，**双击 `Start_FieldLab_户外手机版.command`**：

1. **系统弹窗请点「允许」**：第一次运行时，macOS 可能会弹出「是否允许 Python 接受传入网络连接？」和/或「允许查找本地网络上的设备？」，**都点「允许」**，否则手机连不上电脑。
   - 如果不小心点了拒绝：`系统设置 → 网络 → 防火墙 → 选项`，把 Python 改为「允许传入连接」；以及 `系统设置 → 隐私与安全性 → 本地网络`，打开「终端」。
2. **扫码**：电脑上会自动弹出一个扫码页，手机和电脑连在**同一个 Wi-Fi** 下，用 iPhone 自带的相机对准二维码，点弹出的链接即可打开 FieldLab。
   - 户外没有 Wi-Fi：打开手机的「个人热点」，让电脑连上这个热点，再扫码。
3. **添加到主屏幕**：在手机 Safari 里点底部的「分享」按钮 →「添加到主屏幕」→「添加」。以后手机上直接点这个 FieldLab 图标就能打开，**不用再扫码**。

> 运行期间电脑不会自动休眠（但合上盖子仍会休眠）。用完关闭终端窗口即可退出。

### 以后每次使用（Mac）
- 只用电脑：双击 `Start_FieldLab.command`；
- 要用手机：双击 `Start_FieldLab_户外手机版.command`，然后在手机上点主屏幕的 FieldLab 图标；
- 更新到最新版：在终端进入 `FieldLab` 文件夹，运行 `git pull`。

---

## 第一次使用（Windows 分步说明）

适用于 Windows 10 / 11。和 Mac 一样，**第 1～4 步只需要做一次，而且要在有网络的地方做**。

> Windows 上暂时**不能用 USB 直连相机**（gphoto2 不支持 Windows），也就用不了「自动拍摄」板块。「批量导入」、手机访问，以及配合相机官方软件的「手动拍摄」都可以正常使用。

### 第 1 步：安装 Python 3.9 或更新版本
> 💡 如果电脑上已经装过 Python 3.9 或更新版本，可以跳过安装，直接看下面第 3 条检查一下即可（显示 3.9 及以上就进入第 2 步）。

1. 打开 [python.org/downloads](https://www.python.org/downloads/)，点黄色的「Download Python 3.x」按钮下载安装包；
2. 双击安装包，**在第一页最下面勾选「Add python.exe to PATH」**，再点「Install Now」；
3. 装完后检查一下：按 `Win + R`，输入 `cmd` 回车，在黑色窗口里输入：
   ```bat
   python --version
   ```
   显示 `Python 3.x.x` 就说明装好了。
> 如果输入后弹出了 Microsoft Store，或者提示“找不到 Python”，说明没装好或者没勾 PATH，重新运行安装包，选「Modify」把 PATH 勾上即可。

### 第 2 步：安装 Git
打开 [git-scm.com/download/win](https://git-scm.com/download/win) 下载 Git for Windows，安装时一路点「Next」用默认选项即可。

### 第 3 步：用 git 下载 FieldLab（推荐，不要下载 ZIP）
1. 打开「文件资源管理器」，进入你想放 FieldLab 的位置（比如「桌面」或 `D:\`）；
2. 点一下窗口上方的**地址栏**，输入 `cmd` 回车，会在这个位置打开一个命令窗口；
3. 输入：
   ```bat
   git clone https://github.com/JingzhuoYi/FieldLab.git
   ```
这里会多出一个 `FieldLab` 文件夹。以后更新只要在这个文件夹里用同样的方法打开命令窗口，运行 `git pull` 即可。
> 如果一定要下载 ZIP：解压**之前**先右键 ZIP →「属性」→ 勾选「解除锁定」→「确定」，否则双击启动文件时会被 Windows 拦截。

### 第 4 步：第一次启动（需要联网）
打开 `FieldLab` 文件夹，**双击 `Start_FieldLab.bat`**：
- 如果出现蓝色的「Windows 已保护你的电脑」：点「更多信息」→「仍要运行」；
- 第一次会自动创建 Python 环境并下载依赖，大约 1～3 分钟，黑色窗口里会显示进度；
- 完成后浏览器会自动打开 **http://localhost:8765**，看到 FieldLab 页面就说明安装成功了。

这一步是**仅本机模式**，只有这台电脑能打开网页。确认能打开后，**先关闭这个黑色窗口**，再做第 5 步（如果忘了关，户外手机版启动器也会自动把它关掉）。
> 文件扩展名默认是隐藏的，`Start_FieldLab.bat` 可能只显示为 `Start_FieldLab`，类型为「Windows 批处理文件」。

### 第 5 步：用手机连接（户外手机版）
**双击 `Start_FieldLab_户外手机版.bat`**：

1. **防火墙弹窗请点「允许访问」**：第一次运行时会弹出「Windows 安全中心已阻止此应用的部分功能」。**把「专用网络」和「公用网络」两个勾都勾上**，再点「允许访问」。手机热点常常被 Windows 当成公用网络，不勾的话手机会连不上（不用担心安全，没有访问口令的设备一律会被拒绝）。
   - 如果不小心点了取消：开始菜单搜索「允许应用通过 Windows 防火墙」→ 点「更改设置」→ 找到 Python，把「专用」「公用」都勾上 →「确定」。
2. **扫码**：浏览器会自动打开扫码页。手机和电脑连在**同一个 Wi-Fi** 下，用手机相机扫二维码，点弹出的链接。
   - 户外没有 Wi-Fi：打开手机的「个人热点」，让电脑连上这个热点，再扫码。
3. **添加到主屏幕**：iPhone 在 Safari 里点「分享」→「添加到主屏幕」；安卓在 Chrome 右上角「⋮」→「添加到主屏幕」。以后点主屏幕图标即可，不用再扫码。

> 运行期间电脑不会自动睡眠，但合上笔记本盖子仍可能睡眠。

### 在 Windows 上边拍边合成（不用 USB 联机）
用 USB 线连接相机（相机设为「电脑遥控」），用索尼官方软件 **Imaging Edge Desktop** 的 Remote 功能拍摄，并把它的照片保存位置设为 `FieldLab\data\incoming` 文件夹。每传来一张照片，FieldLab 的「手动拍摄」板块就会自动接收并实时合成。

### 以后每次使用（Windows）
- 只用电脑：双击 `Start_FieldLab.bat`；
- 要用手机：双击 `Start_FieldLab_户外手机版.bat`，然后在手机上点主屏幕的 FieldLab 图标；
- 更新到最新版：在 `FieldLab` 文件夹的地址栏输入 `cmd` 回车，运行 `git pull`。

---

## 手机访问与安全

为了安全，FieldLab **默认只允许本机访问**（只监听 `127.0.0.1`），同一网络里的其他设备打不开。需要用手机时有两种开法：

- **在电脑网页里开**：点右上角 `⚙` 设置 →「📱 开启手机访问」，不用重启；用完点「⏹ 关闭手机访问」。这个开关只在电脑上显示，手机上看不到也点不了；
- **用启动器开**：双击「户外手机版」启动器（或 `python run.py --lan`、`config.yaml` 里设 `web.allow_lan: true`）。

开启后：

- 会生成一个**访问口令**，保存在 FieldLab 文件夹里的 `.fieldlab_lan_token` 文件中（已被 git 忽略，不会上传）。口令长期有效，手机扫码一次后就会记住，重启电脑也不用重新扫码；
- **没有口令的请求一律拒绝**。扫码页和网页 `⚙` 设置里显示的网址都带着口令，请不要发给别人；
- 如果担心口令泄露，在网页 `⚙` 设置里点「♻️ 重置口令」，其他手机需要重新扫码；
- 别的网页不能偷偷调用 FieldLab 的接口；缩略图与照片信息接口只能读取你在「批量导入」中扫描过的文件夹（以及输入/输出目录），读不到电脑上的其他文件。

> 建议只在自己的手机热点或家庭网络中使用手机访问，避免在咖啡馆、酒店等公共 Wi-Fi 下开启。

---

## 其他启动方式与平台

### 命令行手动安装与启动
```bash
# macOS / Linux
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python run.py          # 仅本机
python run.py --lan    # 允许手机访问

# Windows (PowerShell)
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python run.py
```
- 已安装 `gphoto2` 时自动进入 USB 相机联机模式；未安装时自动使用本地文件夹监听模式（`--source watch`）。两种模式下「批量导入」都可用。
- Linux 安装 gphoto2：`sudo apt install gphoto2`。

### 平台支持说明

| 平台 | 支持情况 |
| :--- | :--- |
| **macOS / Linux** | 完整支持（USB 联机 + 远程控参 + 文件夹监听 + 批量导入） |
| **Windows 10 / 11** | Web 控制台、批量导入、手机访问、文件夹实时监听（暂不支持 USB 联机和「自动拍摄」），见上方 Windows 分步说明 |
| **iPhone / iPad / 安卓手机** | 作为**浏览器访问端**使用（手机上不能运行 Python），见上方「第 5 步」 |

### 连接索尼微单实拍前的相机设置（仅需一次）
在相机菜单设置：
1. `设置` → `USB 连接` → **`电脑遥控`（PC Remote）**
2. `设置` → `电脑遥控设置` → `静止影像保存目的地` → **`电脑 + 相机`**

插上 Type-C 数据线后双击启动器（或运行 `python run.py`）即可，需先完成上面的第 2 步安装 gphoto2。

### 命令行离线批量处理
```bash
python -m fieldlab process --mode hdr /path/to/your/bracket_folder/
python -m fieldlab process --mode mean /path/to/your/waterfall_arws/
python -m fieldlab process --mode panorama /path/to/your/pano_shots/
```

---

## 项目结构

重要入口放在根目录，核心代码按功能分类在 [`fieldlab/`](fieldlab/) 内：

```text
FieldLab/
├── README.md              # 项目主页与使用说明
├── Start_FieldLab.command # macOS 双击启动（仅本机）
├── Start_FieldLab_户外手机版.command  # macOS 双击启动（手机扫码访问 + 防休眠）
├── Start_FieldLab.bat     # Windows 双击启动（仅本机）
├── Start_FieldLab_户外手机版.bat      # Windows 双击启动（手机扫码访问 + 防睡眠）
├── run.py                 # 命令行启动入口（python run.py [--lan]）
├── config.yaml            # 全局配置文件（输出目录、端口、默认模式等）
├── requirements.txt       # Python 依赖清单
├── fieldlab/              # 核心源码包
│   ├── cli.py             # 命令行入口
│   ├── core/              # 核心流水线、图像 I/O、微抖对齐、配置与模型
│   ├── camera/            # 相机远程控制、自动测光/自动拍摄、模拟器
│   ├── processors/        # 6 大计算摄影合成算法（均值/HDR/星轨/中位数/重曝/全景）
│   ├── sources/           # 照片输入源（gphoto2 USB 联机 / 文件夹监听）
│   └── web/               # Web 控制台界面（index.html）、HTTP API 服务、手机扫码页与二维码生成
└── tests/                 # 自动化单元测试
```

快捷跳转：[配置文件](config.yaml) · [启动脚本](run.py) · [合成算法目录](fieldlab/processors/) · [相机与自动测光](fieldlab/camera/) · [Web 前端界面](fieldlab/web/index.html) · [测试套件](tests/test_pipeline.py)

---

## 运行测试
```bash
python -m unittest tests.test_pipeline
```
