# FieldLab · 荒野暗房

> **索尼微单随身计算摄影暗房** — 边拍 · 边存卡 · 边对齐预处理 · 自动输出 **16-bit 无损 TIFF**（供 Lightroom / Capture One 精修）+ **直出 JPEG**（手机立即可发）。

专为户外风光摄影打造：调好索尼相机（如 A7M3 / A7M4 / A7R5 等）参数后按下快门，照片一边保存到机身 SD 卡、一边通过 USB-C 传入 FieldLab，后台立即对齐并流式合成，同时支持网页端远程修改相机参数、LiveView 自动测光与一键场景拍摄。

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
| `panorama`（全景接片合成） | 多张手持/三脚架宽幅扫拍无缝接片 | SIFT + 焦距自标定 + 球面/圆柱全局优化 + 多频段无缝融合 + 自动裁黑边，支持 **6 种投影实时切换**（Auto / Panini / Rectilinear / Cylindrical / Equirectangular / Stereographic） |

### 2. AutoPilot 自动版（远程控参 + 自动测光 + 一键场景）
- **索尼机身 / 镜头参数库**：内置主流索尼 E 卡口机身与索尼/适马镜头规格，USB 实时同步与修改 ISO / 光圈 / 快门 / EV 补偿。
- **LiveView 自动测光诊断**：零机械快门损耗抓取取景器画面，实时分析亮度直方图、高光溢出与暗部死黑，并按优先级自动微调参数。
- **8 大一键场景预设**：日出日落 HDR、极端逆光 HDR、丝滑水流慢门、暗光纯净降噪、景区去路人、星空星轨、创意二次曝光、超宽全景接片。

### 3. 暗房级交互体验
- **中英文完整双语界面**，一键切换（含全部模式、场景、设置与上下文 `?` 使用指南）。
- **8 套定制暗房/浅色主题**（暗夜绯红、霓虹玫影、薄荷落日、樱花绯红、深海瓷白、紫金波普、英伦学院、丝绒红酒），带三层同步圆形扩散动效与浅色高对比语义适配。
- **零拷贝本地文件夹批量导入**：支持直接原地流式合成已有 `.ARW` / `.JPG` 照片目录。
- **手机局域网访问**：内置局域网 IP 检测，同一 Wi-Fi 下手机扫码/打开网址即可远程看图、控参、保存成片。

---

## 快速开始

### 环境准备
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```
> 如需 USB 直连索尼相机，请先安装 `gphoto2`（macOS：`brew install gphoto2`；树莓派 / Linux：`sudo apt install gphoto2`）。

### 1. 启动流式引擎 + Web 控制台（文件夹监听 / 本地体验）
```bash
python -m fieldlab run --source watch
```
打开浏览器访问 **http://localhost:8765**：
- 可直接把 `.ARW` 或 `.JPG` 拖入 `data/incoming/` 目录触发流式合成；
- 或使用页面底部的「本地照片文件夹批量导入合成」直接原地处理本地照片夹。

### 2. 连接索尼微单实拍（USB-C 联机）
先在相机菜单设置一次：
1. `设置` → `USB 连接` → **`电脑遥控`（PC Remote）**
2. `设置` → `电脑遥控设置` → `静止影像保存目的地` → **`电脑 + 相机`**

插上 Type-C 数据线后运行：
```bash
python -m fieldlab run --source gphoto2
```

### 3. 命令行离线批量处理
```bash
python -m fieldlab process --mode hdr /path/to/your/bracket_folder/
python -m fieldlab process --mode mean /path/to/your/waterfall_arws/
python -m fieldlab process --mode panorama /path/to/your/pano_shots/
```

---

## Phase 2：移植到树莓派 5 便携外拍盒
本项目全部依赖均为跨平台 Python + ARM64 原生轮子，无重型 Web 框架：
1. 在树莓派安装 `sudo apt install gphoto2 python3-venv` 并 `pip install -r requirements.txt`
2. 开启树莓派 Wi-Fi 热点（AP 模式）并将 `python -m fieldlab run --source gphoto2` 配置为 `systemd` 开机自启
3. 手机连上树莓派热点，访问 `http://<pi-ip>:8765` 即可在户外零延迟选模式、控参数、看进度并下载成片到相册。

---

## 运行测试
```bash
python -m unittest tests.test_pipeline
```
