# 🏭 BriefMe · 多场景数据统计助手

[业务架构与流程图](https://lawssss.github.io/BriefMe_Agent/) · [HTML 源文件](docs/index.html)

![BriefMe 界面预览](docs/images/briefme-ui.png)

[▶ 盛隆废钢原图复核与模型更新 · 1 分 28 秒](#shenglong-review)

## 📖 项目简介

BriefMe 是面向工业现场的数据统计助手。它根据自然语言指令调用相应的业务系统 API 实时取数，在本机清洗、计算数据，生成 Excel 报表、PPT 和异常监控图片。

盛隆废钢原图支持离线初筛和批量复核。确认导出后，BriefMe 会把人工改判和待复核定稿的原图及记录保存在本机，供后续训练使用。

## 🚀 快速开始

### 环境要求

- Python 3.12+
- 访问业务系统时需要对应的现场网络或 VPN
- 使用对话模型需要 OpenAI 兼容的 API Key。盛隆原图本地筛选可独立离线运行
- **腾讯文档自动上传依赖 Microsoft Edge 与 Excel**：现有腾讯文档自动上传、双表回读验收与周报高清截图功能（永锋烧结矿、镔鑫废钢检判）**均基于 Microsoft Edge 浏览器（Playwright `channel="msedge"`）和本地标准 Excel（`.xlsx`）文件实现**。使用其他替代浏览器（如 Chrome、Firefox）或其他办公套件（如 WPS、LibreOffice）编辑/打开表格时，是否能够正常兼容**尚未验证，不确定可行**。

### 安装与启动

```bash
git clone -b master https://github.com/LAWSSSS/BriefMe_Agent.git
cd BriefMe_Agent

python -m venv .venv

# Windows PowerShell
.\.venv\Scripts\Activate.ps1

# macOS / Linux
source .venv/bin/activate

python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

复制环境变量模板并填写本机配置：

```bash
# Windows PowerShell
Copy-Item .env.example .env

# macOS / Linux
cp .env.example .env
```

使用对话模型时请配置 `DEEPSEEK_API_KEY`。现场业务站点账号密码可通过页面顶部「**账号密码**」统一管理（也兼容 `.env` 兜底）；各现场地址、腾讯文档 ID、Token 和 SCP 参数通过 `.env` 注入。

```bash
python app.py
```

默认访问地址：`http://127.0.0.1:7860`

> `.env`、`.venv`、下载产物、日志和历史记录均已被 `.gitignore` 排除，不应提交到仓库。

### 🔐 本地账号密码管理（凭据系统）

BriefMe 提供独立的本机凭据管理模块（`agent/credentials.py`），无需在 `.env` 中明文维护全部现场账号密码：

- **集中管理范围**：页面顶部「**账号密码**」弹窗支持管理 7 个业务系统登录——赛迪废钢（镔鑫）、用友智能判级（镔鑫）、盛隆废钢、永锋废钢检判、永锋烧结矿分析、永锋烧结矿视觉、金睛视觉 AI 平台。（VPN、大模型 API Key、腾讯文档 ID 与 SSH 参数仍由 `.env` 管理。）
- 勾选「自动保存密码」后，BriefMe 默认将凭据写入 `~/.briefme/credentials.json`。Windows 优先使用当前用户的 DPAPI 加密。DPAPI 不可用时，密码仅以 Base64 编码保存，读取文件即可还原。macOS 和 Linux 会尝试将文件权限设为 `0600`。
- 不勾选「自动保存密码」时，本次输入的凭据仅供当前任务使用，不写入凭据文件。
- 程序依次读取当前会话的临时凭据、本地保存的凭据、环境配置和系统默认值。
- **真实验证与失效重登**：保存前可直连目标系统验证账号密码（用友走无头 Edge 真实验证）；执行任务若遇 401/403 或密码过期，会自动清除本地失效密码、保留账号名预填并重新弹出登录框，验证通过后自动续跑挂起任务。

## 🛠️ 技术栈与依赖

* **核心语言**: Python 3.12+
* **前端交互**: `gradio` (构建 Web UI 界面)
* **大语言模型**: DeepSeek（`DEEPSEEK_API_KEY`，OpenAI 兼容接口；负责自然语言理解与 Function Calling）
* **网络请求**: `httpx` (对接各类现场专网 API)
* **对象存储直传**: `boto3` (永锋数据集上传金睛平台 MinIO，AWS SigV4)
* **自动化办公**: `openpyxl` (生成数据核对表), `python-pptx` (生成自动化汇报 PPT), `tencent docs upload` (生成报表后自动上传腾讯文档在线表格)
* **质量保证**: `pytest`, `flake8` (自动化测试与静态检查)

---

## 🏭 接入场景与核心业务规则

本项目严禁跨场景复用业务逻辑，各现场规则完全独立：

### 1. 永锋钢铁

永锋专网用于烧结矿颗粒度、废钢检判原图和 K305 视频采集。顶部状态灯默认探测永锋废钢系统。

#### 1.1 烧结矿颗粒度 📦
* **功能**：生成人工筛分 vs 视觉准确率报表，按日对齐并计算各粒径误差 / MAE，导出 Excel 结果，并可自动上传到腾讯文档在线表格。
* **数据规则**：人工数据按 `inspectResult=Y` 保留；视觉 1# / 2# 对应指定站点与页面路径，取 `(T-4h, T]` 的视觉窗口后计算均值。
* **输出目录**：JSON 中间结果写入 `agent/yongfeng/output/`，Excel 报表默认输出到 `downloads/yongfeng/`。
* **网络前置**：需连接永锋专网并保证视觉 / 人工系统可访问。

**腾讯文档正式表**

在本机 `.env` 中填写 `YONGFENG_SHEET_ID` 后重启应用。只填链接中 `/sheet/` 与 `?` 之间的文档 ID。未配置时仍可生成本地报表。请勿将实际地址、账号、密码或令牌提交到仓库。

在生成烧结矿报表的指令中加上「并上传」即可同步到指定的正式表。同步前会导出完整备份，随后向两张主表追加新记录，并按差异更新两张当期副表。备份、续传记录和尾行缓存按文档隔离。极速同步期间请暂停使用剪贴板。

> **环境限制**：该自动上传与副表截图链路基于 **Microsoft Edge** 和标准 **Excel（`.xlsx`）** 验证实现，不确定其他替代浏览器或办公软件是否可行。

#### 1.2 检判原图下载（只走 srape-steel，不走盛隆 3000）

从 `http://vision.lg.china-yongfeng.com/srape-steel` 拉「智能判级照片」原图，按日、按车立刻写到本机。指令必须带【永锋】。**左侧「图像保存路径」必填**，例如 `/Users/你的用户名/Desktop/永锋图像`。不要把烧结矿报表、盛隆 3000 混进这条链路。照片 URL 里的 MinIO `origin` 只是原图 HTTP 源，下载 API 仍是 srape-steel。

* **料型命名**：按人工「废钢主料型」落盘；2026-12 起支持新料型「轻薄料」（接口 code=7），图片英文名为 `qingboliao`。
* **目录**（车次文件夹带当天日期；默认同车牌不加 `_N`，仅第二辆同车牌同料型才加）：

```text
<保存路径>/
  download_progress.log
  YYYY-MM-DD/
    YYYY-MM-DD_车牌_重废1/
      20260901_zhongfei1_1_1_1.jpg
    datasets/
      废钢分类数据集.zip
      废钢杂质数据集.zip          # 分类包副本，供杂质分割入口
      重废1_实例分割数据集.zip
      重废1_边缘分割数据集.zip
```

* **规则**：
  * 单日 / `A 到 B` / 顿号枚举；顿号**不补中间天**。文中无 `YYYY-MM-DD` 时，「昨天/昨日」「近 7 天/近一周」按手册展开（近 7 天不含今天）。
  * 已有非空 JPEG 跳过，可续传。0 车当天不建空 `datasets/`。
  * 每天下完后 scp 到  
    `cisdi@10.233.224.206:/mnt/data01/embedded/projects/wangyutai/yf_feigang/test_images_full_car/<日期>/`  
    只拷车次文件夹，不拷 `datasets/`，**禁止写入盛隆 `sl_feigang`**。scp 失败只记总结，**不中断下载**。
  * 自动打「废钢分类数据集」并复制「废钢杂质数据集」；实例/边缘包按主料型打。**废钢多标签分类数据集不会自动打**。
#### 1.3 永锋检判原图下载与金睛补传

选择「下载检判原图并上传金睛」，默认昨天。日期可改为单日、用「到」连接的区间或用「、」分隔的多个日期。删掉日期后发送，按提示回复日期。

下载完成后，自动上传本次生成的杂质包、按料型的实例包和边缘包。如需补传本地包，可在对话框直接输入日期和上传指令。上传前核对金睛数据集名称和命名空间 1，按目标检查已有图名。

| 料型 | 实例分割 | 边缘标注 |
| --- | --- | --- |
| 重废 1、2、3 | 28422、28423、28424 | 28428、28429、28430 |
| 统料、统料 1、统料 2 | 28425、28426、28427 | 28431、28432（统料 1 厚剪）、28433 |
| 轻薄料 | 28842 | 29057 |
| 平均料型 | 29059 | 29058 |

废钢杂质包上传至 28392。分类包仅保留在本地。永锋废钢实例分割入口 27942 暂不上传。

* **导入方式**：**只用无标注模式**（不传 `annotation_format`）；
  **手动导入**——程序先把 zip 直传平台 MinIO，再显式创建导入任务并等待完成，
  不用自动导入。
* **失败处理（两轮制）**：多日一次编排（跨日共用入口锁）。首轮某个 zip
  传不上（网络失败 / 导入任务超时 / 入口被占）先暂存，不打断其他入口；
  全部日期传完后**统一重试一次**。重试前重查平台任务：
  * 自己超时的任务已成功 → 补记成功，不重传；
  * 自己的任务仍在等待或运行 → 保留任务和待确认记录，稍后重查；
  * 别人会话留下的在跑任务 → **不 stop、不抢入口**，本轮记失败，稍后重发即可。
  登录与平台 API 对 502/503/504、网络抖动会有限次退避重试。
* **直传卡死监督**：MinIO 直传有概率卡死，单个 zip 超过
  `upload_timeout`（默认 5 分钟）就终止该上传（abort + 短读超时），
  先传其他 zip，全部传完后统一重试。
* **平台并发约束**：同一数据集入口一次只能上传/导入一个压缩包，
  同时多个会中断之前的；不同入口互不影响。程序全程串行；上传前还会查
  该入口有没有在跑任务，有就暂存到最后统一重试。
* **防重复导入**：平台不去重（重复导入会叠图）。
  * 每次上传前都按目标入口的实际图片名核对，仅提交缺少的图片。
  * 创建任务前将 ZIP 的对象存储键记入 `upload_pending.txt`。遇到 502 或回执丢失时，按该键查找原任务。
  * 平台导入数量与提交的图片数一致且文件名核对成功后才记入 `uploaded.txt`。部分导入会显示实际成功数量，重跑时核对原任务和已入库图片后补传。
* **上传结果核对**：每次上传将日期、逐日结果和最终汇总写入保存路径下的
  `upload_progress.log`。缺少日期目录或压缩包、平台数据集不存在、任务状态无法
  确认时计为失败；平台任务在等待或运行时继续轮询，不重复导入。关闭页面后可
  查看日志和各日期的上传记录。
* **凭据**：`config/settings.py` 的 `YongfengDatasetUploadConfig`
  （可用 `.env` 的 `YONGFENG_UPLOAD_*` 覆盖）。
* **对话框补传示例**：
  * `上传 2026-09-01 的【永锋】数据集`
  * `上传 2026-08-31、2026-09-01 的【永锋】数据集`
  * `上传 2026-08-01到2026-10-27 的【永锋】数据集`
  * 下载后自动提交金睛导入任务；补传时无需重新下载。

### 2. 镔鑫钢铁 · 废钢检判 ♻️
* **功能**：生成单日/区间文本汇总、报表与周报（`inlet` / `outlet` 统计表 + `周报.txt`），下载错判图，**自动生成包含趋势图与 KPI 的汇报 PPT**，并支持将统计表自动同步至腾讯文档双表且自动生成周报高清截图。
* **业务规则**：主料型为“杂摸 / 中废”的不计入主料准确率（不写入 `inlet`，保留在 `outlet` 对应行及「整体」汇总中）；AI 视觉报“重废”与人工报“重废1/2/3”视为一致。

**腾讯文档正式表自动上传与周报截图**

* 在本机 `.env` 中配置 `BINXIN_SCRAP_SHEET_ID`（仅填链接中 `/sheet/` 与 `?` 之间的文档 ID，不可与永锋共用）后重启应用；未配置时仍可生成本地统计表与周报。请勿将正式文档 ID、账号或密码提交到仓库。
* 在指令中包含「并上传」（如快捷指令「近 7 天废钢检判统计表+周报」）即可触发双表自动同步：
  * 本地 `inlet`（21 列）自动对齐写入 `每日项目群发送表格`（A–W 列，跳过并保持隐藏列 M、S 为空），延续 A 列序号公式与按日合并格式；
  * 本地 `outlet`（9 行）自动追加写入 `10月份统计表格镔鑫格式` 新一期并递增期号；
  * 双表验收通过后，自动按日期范围及 4 类主料型（全量、精炉料一/二/三、重废；无车次的料型自动跳过）截取最多 5 张 2× 高清 PNG，并在 localhost 聊天卡片与输出中心「图片」页展示（支持一键复制文案与图片）。
* **环境限制**：自动上传与高清截图功能**基于 Microsoft Edge 浏览器和标准 Excel（`.xlsx`）实现**，不确定其他替代浏览器或办公软件（如 WPS、LibreOffice 等）是否可行；用友取数存在失败日期时会自动暂停上传，避免写入残缺数据。

### 3. 盛隆钢铁 · 废钢检判 ⚙️（重点）

**检判统计出表**和**智能判级原图下载**使用 3000 业务系统，操作前请连接盛隆专网。原图已经在本地时，可以[离线筛图并打包多标签数据集](docs/shenglong-image-screening.md)。盛隆指令都要带【盛隆】。

#### 3.1 检判统计

* 单周期检判报表默认导出昨天的数据。修改待发送内容中的日期，或删掉日期发送后按提示回复。
* **统计口径**：
  * 主料正确 = 料型名字一致 **且** 占比差异 **&lt; 11%**（10.xx% 算对，刚好 11% 不算）。并列主料时，任一料型命中且差异 &lt; 11% 即算对。
  * 扣杂符合 = `0.5 ≤ AI/人工 ≤ 1.5` **或** `|AI−人工| &lt; 0.151 吨`（未到 151kg 算对）。
  * 「近 N 天」从昨天往前取 N 个自然日，不含今天。顿号分隔的日期只统计所列日期，合成一份 Excel。
  * **黑名单**：施宏波、冉星明、周倩、王宇泰、王重阳不参与人工合并；剔除后无人，则该车人工视为缺失，不进识别率/扣杂分母。
  * **单位防御**：人工扣重 &gt; 10 吨视为按 kg 录入忘换算，自动 `/1000` 转吨。
* **页面用法**（左侧选「盛隆钢铁 → 废钢检判」，点指令填入后回车）：
  * `导出近 5 天的【盛隆】废钢检判报表`
  * `导出 2026-04-23 到 2026-04-29 的【盛隆】废钢检判报表`
  * `导出 2026-04-23、2026-04-29 的【盛隆】废钢检判报表`
* 本地文件保存在 `downloads/shenglong/` 下，按所选日期分目录。

#### 3.2 检判原图下载（只走 3000，不走 MinIO）

从 3000「智能判级照片」按日、按车立刻写到本机。**左侧「图像保存路径」必填**，例如 `/Users/你的用户名/Desktop/盛隆图像`。

* **目录**（每个车次文件夹都带当天日期）：

```text
<保存路径>/
  download_progress.log
  YYYY-MM-DD/
    YYYY-MM-DD_车牌_中废(40)、重废1(30).../
      20260827_medium_40_zhongfei1_30_zhongfei3_20_houjian_10_53_1_10.jpg
    datasets/
      重废1_实例分割数据集.zip
      重废1_边缘分割数据集.zip
      平均料型_实例分割数据集.zip   # 主次料差 ≤15 个百分点时打这个
```

* **规则**：
  * 单日 / `A 到 B` 连续区间 / 顿号枚举多个日期都支持；顿号枚举**不补中间天**。
  * 已有非空文件跳过，可续传。旧文件夹没有日期前缀时，重跑会改成新名字，不重下。
  * 每天下完车次后，**原样 scp** 到推理测试机  
    `cisdi@10.180.34.16:/mnt/data01/embedded/projects/wangyutai/sl_feigang/test_images_full_car/<日期>/`  
    只拷车次文件夹，不拷 `datasets/`。scp 失败只记总结，**不中断下载**。
  * 在「盛隆钢铁 → 检判原图下载」按下表操作。两个步骤使用同一个原图保存目录。

| 顺序 | 快捷指令 | 处理范围及去向 |
| --- | --- | --- |
| 1 | 下载检判原图并上传金睛 | 按指定日期下载原图。按天上传杂质、实例分割和边缘标注数据，分类图留待复核 |
| 2 | 本地初筛、复核并上传分类图 | 扫描保存目录下全部日期的原图，弹出本地复核页。核对后按天打包，上传金睛分类库 26999 或只导出 ZIP |

第 1 步默认昨天，支持把日期改成连续区间或用顿号列出多天。确认下载和金睛入库结果后，再选第 2 步。已经有本地原图时可直接复核。

<a id="shenglong-review"></a>

#### 3.3 自动筛图与多标签打包

[![播放盛隆废钢原图复核演示，从人工改判到模型更新，时长 1 分 28 秒](docs/media/shenglong-review.jpg)](docs/media/shenglong-review.mp4?raw=true)

[观看或下载视频](docs/media/shenglong-review.mp4?raw=true) · [旁白字幕](docs/media/shenglong-review.zh-CN.srt?raw=true) · [操作时间表](docs/shenglong-image-screening.md#demo)

视频录制于单机版，从已下载的原图开始，演示如何批量选图、确认导出，以及人工改判的照片怎样用于训练。画面使用三维示意图和模拟审核意见，配有普通话旁白和中文字幕。下载仓库后，打开 `docs/media/index.html` 可按步骤跳转。

在左侧选择「盛隆钢铁 → 检判原图下载」，在「文件下载路径」中选择原图目录。团队使用时先[接入共享审核中心](docs/shenglong-central-learning.md)，首连会自动下载缺少的基础模型。独立使用时可[手动安装模型和筛图依赖](docs/shenglong-image-screening.md)。本地筛图只用 CPU，不需要业务登录或大模型密钥。

**复核分类图**。选择「本地初筛、复核并上传分类图」。先检查待复核图片，再抽查入包和不入包两组。可全选本页，取消勾选例外，再批量标记。点「核对分类图」查看所有日期的最终数量，包括未修改的预选入包图。待复核和待补料型的图片默认留在包外。

**上传或只存本机**。点「确认打包并上传金睛」后先保存每日 ZIP，再到金睛 26999 核对图名并补传缺图。结果页和输出中心会区分已导出和已核对入库。离线时点「只导出 ZIP」，联网后从原复核页的「查看上次导出」确认上传。改选不会删除金睛已有图片。

**审核回流与训练**。接入后，确认导出会把你明确标注的图片和意见先存到本机，再同步到内网。断网时仍可复核、导出。BriefMe 运行中会自动补传，退出后下次启动继续。服务器汇总全员样本，按车次验证新分类器。通过后各台电脑自动更新，从下一批生效。复核页可查看当前版本、训练时间和待补传批数。未接入的电脑仍在本机独立训练。[查看样本要求和启用规则](docs/shenglong-image-screening.md#审核回流与模型更新)

[查看其他手输指令和离线用法](docs/shenglong-image-screening.md)。原来的「确认打包」读取手工整理后目录里的全部原图，不能用于上传网页复核结果。

---

## 🚀 快速启动 (Quick Start)

### 1. 克隆项目与配置环境
强烈建议使用纯净的虚拟环境隔离依赖：
```bash
git clone https://github.com/LAWSSSS/BriefMe_Agent.git
cd BriefMe_Agent

# 创建并激活虚拟环境
python -m venv venv
source venv/bin/activate  # Windows 用户请使用 venv\Scripts\activate

# 安装核心依赖
pip install -r requirements.txt
pip install python-pptx
```

### 2. 配置密钥与网络联通性自检
**⚠️ 严禁将真实 Key 或密码硬编码写入代码库！**
启动前，请根据你当前使用的终端类型，临时设置环境变量：

本地也可把密钥写进项目根目录 `.env`（已加入 `.gitignore`，不要提交）：

```bash
DEEPSEEK_API_KEY="<向负责人索取的 DeepSeek API Key>"
```

或在终端临时设置：

```bash
# 【如果你使用 Windows CMD 命令提示符】
set DEEPSEEK_API_KEY="<向负责人索取的 DeepSeek API Key>"

# 【如果你使用 Windows PowerShell】
$env:DEEPSEEK_API_KEY="<向负责人索取的 DeepSeek API Key>"

# 【如果你使用 Mac / Linux / Git Bash】
export DEEPSEEK_API_KEY="<向负责人索取的 DeepSeek API Key>"
```
启动前，必须连接对应现场的专网 VPN。请通过浏览器访问以下地址验证连通性：

永锋检判原图: http://vision.lg.china-yongfeng.com/srape-steel/
（检判原图业务页：http://vision.lg.china-yongfeng.com/srape-steel ，同一张永锋专网）

镔鑫废钢: http://172.31.1.102:8081/fcs-web/

盛隆废钢: http://172.16.16.101:3000/

### 3. 启动交互界面
```bash
python app.py
```

在浏览器中打开终端 `Running on local URL` 显示的地址即可开始对话。默认使用 7860；端口已占用时会自动尝试后续端口。也可以在终端用 `GRADIO_SERVER_PORT=7880 python app.py` 指定起始端口，或用 `BRIEFME_PORT` 固定端口。页面只监听本机，不对外分享。左侧提供快捷指令按钮，点击填入后按回车发送。

## 💻 命令行批量导出模式 (CLI)

不开页面也可以运行 CLI，适合后台批量导出或排查问题：

```bash
# 导出永锋烧结矿准确率报表
python tools/yongfeng_export.py --start 2026-05-15 00:00:00 --end 2026-05-21 23:59:59

# 导出镔鑫区间报表 (不带错判图)
python tools/scrap_export.py --start 2026-04-22 --end 2026-04-28 --no-images

# 导出盛隆单周期报表
python tools/shenglong_export.py --start 2026-04-23 --end 2026-04-29

# 导出盛隆多周期重废归一化主表 (+ 号表示前后两段日期合并为一个统计周期)
python tools/shenglong_master_export.py --heavy-normalized \
  2026-04-14:2026-04-22 \
  2026-04-23:2026-04-29 \
  2026-04-30:2026-05-06+ \
  2026-05-07:2026-05-13

# 下载永锋检判原图（须永锋 VPN；不要写成 python -m agent.yongfeng）
python -m agent.yongfeng.downloader --start 2026-09-01 --end 2026-09-01 \
  --output /Users/你的用户名/Desktop/永锋图像
```

## 📁 核心代码结构

```text
BriefMe_Agent/
├── app.py                         # Web UI 入口
├── .env.example                   # 环境变量模板（不含真实凭据）
├── requirements.txt               # 运行依赖
├── requirements-dev.txt           # 测试与静态检查依赖
├── config/settings.py             # 各场景 URL、阈值与凭据读取
├── agent/                         # Agent 核心逻辑层
│   ├── core.py                    # LLM 路由、工具调用分发
│   ├── credentials.py             # 本地凭据管理与 8 个站点的登录校验
│   ├── tools.py                   # 给大模型看的 Function Calling Schema
│   ├── image_download_route.py    # 盛隆/永锋检判原图 Gradio 拦截（互斥）
│   ├── llm_client.py              # DeepSeek / OpenAI 兼容客户端
│   ├── tencent_docs/              # 腾讯文档共用 Edge 网格读写与剪贴板隔离层
│   ├── scrap/                     # 镔鑫废钢子包（含 sheet_sync/ 双表同步与周报截图）
│   ├── shenglong/                 # 盛隆检判统计、3000 原图、离线筛图与分类包
│   └── yongfeng/                  # 永锋烧结矿 + 检判原图（scrap_* 独立，禁止 import 盛隆 dict）
│       ├── downloader.py          # srape-steel 原图按日按车下载
│       ├── scrap_client.py        # 登录 Cookie satoken；列表 current/size
│       ├── scrap_uploader.py      # datasets zip 上传金睛平台
│       ├── scrap_naming.py / scrap_packager.py / scrap_remote_sync.py
├── tools/                         # CLI 批量导出
├── tests/
├── docs/                          # 使用手册与界面截图
└── downloads/                     # 运行时生成，不入库
```

---

## ✨ 当前版本亮点

- 重构 Web UI 标题栏、快捷指令、对话区与输出中心。
- 加入统一的按钮悬浮、按压与短回弹动效。
- 支持流式展示 Agent 操作状态、终止对话和“对话已终止”提示。
- 输出中心提供产物、图片、日志三种视图。
- 下载任务按任务归档，显示进度、状态、大小、时间和所在文件夹。
- 下载路径、界面偏好与任务历史支持跨会话记忆。
- 完整保留永锋、镔鑫、盛隆三条业务链路及现有自动化测试。

提交前建议运行：

```bash
python -m compileall -q app.py agent config tools tests
python -m pytest -q
python -c "import app; app.build_ui(); print('UI OK')"
```

## 🧑‍💻 开发者交接与协同规范 (Git Workflow)

为了保证工业级代码的稳定，后续维护人员请遵守以下开发规范：

### 1. 核心铁律
* **业务隔离**：不同现场的数据结构不同，切勿生搬硬套。永锋检判原图不要 import 盛隆 `dict` / `ShenglongClient`，也不要写入 `sl_feigang`。
* **脱敏原则**：**严禁提交 `venv` 文件夹**，严禁提交真实 Token 或将 `downloads/` 里的客户真实报表 Push 到云端。

### 2. 测试驱动开发 (TDD)
任何涉及 **准确率计算、扣重口径、多周期合并逻辑、人员黑名单调整** 的代码变动，**必须**同步更新 `tests/` 目录下的测试用例。
提交代码前，必须在本地跑通验证命令：

```bash
# 运行全部业务逻辑断言 (必须全绿 PASSED)
python -m pytest tests/ -x --tb=short -q

# UI 构建冒烟测试
python -c "import app; app.build_ui(); print('UI OK')"
```

### 3. 标准化提交与自动合并流水线
本项目已配置 GitHub Actions 强管控，严禁在 `master` 分支直接修改代码。请遵循以下标准流转：

```bash
# 1. 获取最新主干代码
git checkout master
git pull origin master

# 2. 切出新分支进行开发 (不要直接在 master 上改代码)
git checkout -b fix-xxx-bug

# 3. 本地自测通过后，提交你的修改
git add .
git commit -m "feat/fix: 简要说明你的修改内容"

# 4. 推送到云端的对应分支
git push -u origin fix-xxx-bug
```

*推送到云端后，请在 GitHub 网页端发起 **Pull Request (PR)**。此时云端机器会自动进行测试，当流水线全部通过（变绿）后，系统将自动把你的代码安全合入主干。*

---

## 📚 文档

- [BriefMe 使用手册](docs/BriefMe使用手册.md)
