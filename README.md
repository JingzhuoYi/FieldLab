# FieldLab · 荒野暗房

> **面向索尼微单的实时计算摄影 Web 暗房** — 边拍 · 边存卡 · 边对齐预处理 · 自动输出 **16-bit 无损 TIFF**（供 Lightroom / Capture One 精修）+ **直出 JPEG**（手机立即可发）。

🌐 **[在线交互演示（无需安装，直接点开体验）](https://jingzhuoyi.github.io/FieldLab/)**

[核心功能](#核心功能) · [快速开始](#快速开始) · [项目结构](#项目结构) · [运行测试](#运行测试)

---

## 核心功能

### 1. 六大实时计算摄影合成模式（手动版）

| 模式 | 适用风光场景 | 算法与内存特性 |
| :--- | :--- | :--- |
| `mean`（均值慢门 / 降噪） | 白天无 ND 滤镜拉丝水流/流云、夜景高 ISO 降噪 | Welford 在线均值，**O(1) 恒定内存**，拍完秒出片 |
| `hdr`（大光比 HDR 合成） | 日出日落、逆光窗景包围曝光 | 全 32-bit 浮点物理线性合并 + Mertens 融合，无黑圈 |
| `max`（星轨 / 车轨变亮） | 星空旋转弧线、立交桥车轨、多朵烟花 | 逐张最大值叠加，**O(1) 恒定内存**，实时看着光轨生长 |
| `median`（中位数去路人） | 热门景区自动抹除走动游客 | 16-bit 磁盘缓存 + 分条带流式计算，低内存不爆仓 |
| `double`（二次 / 多重曝光） | 滤色 Screen / 透明叠化 Average / 正片叠底 Multiply | **O(1) 恒定内存**，3 种经典创意融合方式 |
| `panorama`（全景接片合成） | 多张手持/三脚架宽幅扫拍无缝接片 | SIFT + 焦距自标定 + 圆柱全局优化 + 多频段无缝融合 + 自动裁黑边，支持 **6 种投影实时切换**（Auto / Panini / Rectilinear / Cylindrical / Equirectangular / Stereographic） |

### 2. AutoPilot 自动版（远程控参 + 自动测光 + 一键场景）
- **索尼机身 / 镜头参数库**：内置主流索尼 E 卡口机身与索尼/适马镜头规格，USB 实时同步与修改 ISO / 光圈 / 快门 / EV 补偿。
- **LiveView 自动测光诊断**：零机械快门损耗抓取取景器画面，实时分析亮度直方图、高光溢出与暗部死黑，并按优先级自动微调参数。
- **8 大一键场景预设**：日出日落 HDR、极端逆光 HDR、丝滑水流慢门、暗光纯净降噪、景区去路人、星空星轨、创意二次曝光、超宽全景接片。

### 3. 暗房级 Web 交互体验
- **中英文完整双语界面**，一键切换（含全部模式、场景、设置与上下文 `?` 使用指南）。
- **8 套定制暗房 / 浅色主题**（暗夜绯红、霓虹玫影、薄荷落日、樱花绯红、深海瓷白、紫金波普、英伦学院、丝绒红酒），带三层同步圆形扩散动效与浅色高对比语义适配。
- **零拷贝本地文件夹批量导入**：直接原地流式合成已有 `.ARW` / `.JPG` 照片目录。
- **手机同局域网访问（需手动开启）**：用 `python run.py --lan` 启动后，同一 Wi-Fi 下手机浏览器打开带访问口令的网址，即可远程看图、控参、保存成片到相册。详见[手机访问与安全](#手机访问与安全)。

---

## 快速开始

### 方式一：双击一键启动（最推荐，无需敲命令）

下载或克隆仓库后，直接**双击**对应系统的启动文件即可：
- **macOS**：双击 `Start_FieldLab.command`（首次若提示“来自身份不明的开发者”，右键 → 打开 确认一次即可）
- **Windows**：双击 `Start_FieldLab.bat`

一键启动器会自动完成：
1. 若服务已在后台运行，直接为你重新打开浏览器页面；
2. 首次自动创建 `.venv` 并检测安装缺失的 Python 依赖包；
3. macOS 上如缺少 `gphoto2` 且已装 Homebrew，自动执行 `brew install gphoto2`（否则自动以本地/导入模式启动）；
4. 服务就绪后自动在默认浏览器打开 **http://localhost:8765**。

### 方式二：命令行手动安装与启动
```bash
# macOS / Linux
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# Windows (PowerShell)
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```
> 如需在 macOS / Linux 上 USB 直连索尼相机，请先安装 [gphoto2](http://www.gphoto.org/)（macOS：`brew install gphoto2`；Linux：`sudo apt install gphoto2`）。

### 平台支持说明

| 平台 | 支持情况 | 使用方式 |
| :--- | :--- | :--- |
| **macOS / Linux** | 完整支持（USB 联机 + 远程控参 + 文件夹监听 + 批量导入） | 安装 `gphoto2` 后直接 `python run.py` |
| **Windows** | 支持 Web 控制台、本地批量导入、原生选文件夹弹窗、文件夹实时监听 | 直接 `python run.py`（自动进入 `watch` 监听模式）；如需边拍边合成，可配合索尼官方 Imaging Edge Desktop 将照片存入 `data/incoming/` 目录 |
| **iOS (iPhone / iPad)** | 作为**浏览器访问端**完整支持（不可在手机本地运行 Python） | 电脑端以 `python run.py --lan` 启动后，同一 Wi-Fi 下用 Safari 打开 `⚙` 中显示的带口令网址，即可远程看图、控参、保存成片到相册 |

### 1. 一键启动 Web 控制台（推荐）
```bash
python run.py
```
- **智能识别模式**：已安装 `gphoto2` 时自动进入 USB 相机联机模式（插上相机即可开拍，网页底部的「本地照片文件夹批量导入」同样可用）；未安装 `gphoto2` 时自动回退到本地文件夹监听模式（`--source watch`）。
- 打开浏览器访问 **http://localhost:8765** 即可使用。

### 手机访问与安全

为了安全，FieldLab **默认只允许本机访问**（只监听 `127.0.0.1`），同一网络里的其他设备打不开。需要用手机看图或控参时：

```bash
python run.py --lan
```

或在 `config.yaml` 中设置 `web.allow_lan: true`（双击启动器也会生效）。开启后：
- 启动时会生成一个**随机访问口令**，终端和网页 `⚙` 设置里显示的手机网址形如 `http://192.168.x.x:8765/?token=...`，口令已包含在网址中；
- 手机打开一次后口令会记在浏览器里，之后直接刷新即可；**没有口令的请求一律拒绝**，所以请不要把这个网址发给别人；
- 每次重启口令都会变化。如需固定口令，可在 `config.yaml` 填写 `web.access_token`；
- 缩略图与照片信息接口只能读取你在 BatchLab 中扫描过的目录（以及输入/输出目录），不能读取电脑上的其他文件。

> 建议只在自己的家庭 / 个人热点网络中开启手机访问，避免在咖啡馆、酒店等公共 Wi-Fi 下使用 `--lan`。

### 2. 连接索尼微单实拍前的相机设置（仅需一次）
在相机菜单设置：
1. `设置` → `USB 连接` → **`电脑遥控`（PC Remote）**
2. `设置` → `电脑遥控设置` → `静止影像保存目的地` → **`电脑 + 相机`**

插上 Type-C 数据线后直接运行 `python run.py`（或显式指定 `python -m fieldlab run --source gphoto2`）。

### 3. 命令行离线批量处理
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
├── run.py                 # 一键启动入口（python run.py）
├── config.yaml            # 全局配置文件（输出目录、端口、默认模式等）
├── requirements.txt       # Python 依赖清单
├── fieldlab/              # 核心源码包
│   ├── cli.py             # 命令行入口
│   ├── core/              # 核心流水线、图像 I/O、微抖对齐、配置与模型
│   ├── camera/            # 相机远程控制、AutoPilot 自动测光/拍摄、模拟器
│   ├── processors/        # 6 大计算摄影合成算法（均值/HDR/星轨/中位数/重曝/全景）
│   ├── sources/           # 照片输入源（gphoto2 USB 联机 / 文件夹监听）
│   └── web/               # Web 控制台界面（index.html）与 HTTP API 服务
└── tests/                 # 自动化单元测试
```

快捷跳转：[配置文件](config.yaml) · [启动脚本](run.py) · [合成算法目录](fieldlab/processors/) · [相机与自动测光](fieldlab/camera/) · [Web 前端界面](fieldlab/web/index.html) · [测试套件](tests/test_pipeline.py)

---

## 运行测试
```bash
python -m unittest tests.test_pipeline
```
