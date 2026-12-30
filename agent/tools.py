"""GLM function calling 工具定义"""
from __future__ import annotations

TOOLS = [
    # =========================================================
    # 废钢检判系统（scrap_ 前缀）
    # =========================================================
    {
        "type": "function",
        "function": {
            "name": "scrap_inlet_outlet",
            "description": (
                "【废钢检判项目 · 仅镔鑫】下载赛迪检判明细写入 inlet，再按车牌和日期"
                "从用友记录表补料型、占比、扣杂，生成废钢检判统计表（inlet/outlet）以及周报.txt。"
                "outlet 的开始日期、统计日期必须使用本工具的 start_date / end_date"
                "（用户指令中的日期范围），不要改成实际有车的日期。"
                "适用：用户说【废钢检判统计表 / 统计表+周报 / 赛迪用友料型表 / inlet outlet / 料型进表出表 / 进表出表】。"
                "「生成并上传…废钢检判统计表+周报」仍只调用本工具，回复后界面接管腾讯文档上传和周报截图。"
                "禁止在工具返回时声称已上传成功或向用户索要腾讯文档链接。"
                "不要用于各料型周报 Excel，也不要用于用友图片下载。"
                "账号和密码由系统本地凭证库与登录弹窗自动管理，不要在对话中向用户索要账号密码，直接调用即可。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "start_date": {
                        "type": "string",
                        "description": "起始日期 YYYY-MM-DD",
                    },
                    "end_date": {
                        "type": "string",
                        "description": "结束日期 YYYY-MM-DD",
                    },
                },
                "required": ["start_date", "end_date"],
            },
        },
    },
    # =========================================================
    # 盛隆废钢检判系统（shenglong_ 前缀）- 与镔鑫完全隔离
    # 部署于盛隆钢铁现场，人工检判为 3 人平均
    # =========================================================
    {
        "type": "function",
        "function": {
            "name": "shenglong_get_range_summary",
            "description": (
                "【盛隆废钢检判项目】查询多天盛隆废钢检判统计，按日文本汇总。"
                "适用于用户询问多天或一段时间的盛隆废钢检判情况。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "start_date": {
                        "type": "string",
                        "description": "起始日期，格式 YYYY-MM-DD",
                    },
                    "end_date": {
                        "type": "string",
                        "description": "结束日期，格式 YYYY-MM-DD",
                    },
                },
                "required": ["start_date", "end_date"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "shenglong_export_report",
            "description": (
                "【盛隆废钢检判项目】导出指定日期/日期范围的盛隆废钢检判统计 xlsx 报表。"
                "报表含三个 sheet：Sheet1「统计周期概括」(识别准确率 / 扣重符合率 / "
                "价格差异分布，无环比)，Sheet2「累计统计」(截图式总览 + Tol 合计)，"
                "Sheet3「检判统计详情」(37 列单车明细)。"
                "如果用户给出『上周期』『上次』『环比』『对比上周期』等线索，"
                "把上周期日期范围分别填到 prev_start_date / prev_end_date，"
                "Sheet1 会自动写入上周期数值并算出环比公式。"
                "若用户只让看本周期，则 prev_* 留空。"
                "试运行阶段不下载图像。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "dates": {
                        "type": "array", "items": {"type": "string"},
                        "description": "不连续日期逐个填 YYYY-MM-DD，仅统计所列日期。",
                    },
                    "start_date": {
                        "type": "string",
                        "description": "本周期起始日期 YYYY-MM-DD。若只查一天，start_date=end_date",
                    },
                    "end_date": {
                        "type": "string",
                        "description": "本周期结束日期 YYYY-MM-DD",
                    },
                    "prev_start_date": {
                        "type": "string",
                        "description": (
                            "上周期起始日期 YYYY-MM-DD（可选）；"
                            "提供后会写入 Sheet1 F/G 列做环比对比，不提供则 F/G 留空"
                        ),
                    },
                    "prev_end_date": {
                        "type": "string",
                        "description": "上周期结束日期 YYYY-MM-DD（可选；与 prev_start_date 配套）",
                    },
                },
                "required": ["start_date", "end_date"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "yongfeng_export_accuracy_report",
            "description": (
                "【永锋烧结矿统计】生成指定日期范围的烧结矿颗粒度人工筛分 vs 视觉准确率报表。"
                "该报表逻辑与原始脚本一致：按人工筛分样本时间对齐视觉数据，"
                "对每条样本取 (T-4h, T] 窗口内视觉记录均值，再计算各粒径区间误差和每行 MAE，"
                "最后导出 Excel 报表。"
                "适用于用户说【生成/生成并上传指定日期范围的烧结矿颗粒度准确率报表】、"
                "【导出某一段时间的人工筛分 vs 视觉准确率】、"
                "【做永锋烧结矿准确率统计】等指令。"
                "若指令包含「并上传」，本工具生成本地 Excel 后由系统界面自动同步到腾讯文档，无需额外上传工具；"
                "切勿回复没有上传功能或只生成到本地。"
                "若用户只说【指定区间/最近】但未给出日期，不得复用旧示例日期；"
                "应使用昨天往前共 7 个完整自然日（含昨天、不含今天）。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "start_time": {
                        "type": "string",
                        "description": "起始时间，格式 YYYY-MM-DD HH:MM:SS",
                    },
                    "end_time": {
                        "type": "string",
                        "description": "结束时间，格式 YYYY-MM-DD HH:MM:SS",
                    },
                    "mat_code_1": {
                        "type": "string",
                        "description": "料号 1，默认 12031001",
                    },
                    "mat_code_2": {
                        "type": "string",
                        "description": "料号 2，默认 12031002",
                    },
                    "output": {
                        "type": "string",
                        "description": "输出 xlsx 路径（可选）",
                    },
                    "verbose": {
                        "type": "boolean",
                        "description": "是否输出更详细日志，默认 false",
                    },
                },
                "required": ["start_time", "end_time"],
            },
        },
    },
        # 盛隆图像下载工具（只走 3000 业务系统，不走 MinIO）
    {
        "type": "function",
        "function": {
            "name": "download_shenglong_images",
            "description": (
                "【盛隆检判原图下载】从盛隆废钢智能质检系统（172.16.16.101:3000）"
                "下载指定日期、多个不连续日期、或连续日期区间的「智能判级照片」原图。"
                "用户用顿号/逗号列出的多个日期必须放进 dates，不要当成连续区间补中间天。"
                "用户说 A 到 B 时用 start_date/end_date。"
                "必须使用用户给出的本地保存路径；没有路径时 output_dir 传空字符串。"
                "从盛隆业务系统取原图，按天自动上传杂质、实例分割和边缘标注数据至金睛，不上传分类包。"
                "下载前请确保盛隆 VPN 已连接。"
                "每个日期的车次文件夹下完后会原样 scp 到推理测试机；scp 失败只记总结，不中断下载。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "start_date": {
                        "type": "string",
                        "description": "起始日期 YYYY-MM-DD；单日或连续区间时填写"
                    },
                    "end_date": {
                        "type": "string",
                        "description": "结束日期 YYYY-MM-DD；单日时与 start_date 相同"
                    },
                    "dates": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "不连续的多个日期，如 [\"2026-08-01\",\"2026-08-03\"]。有此字段时按列表下载，不补中间天"
                    },
                    "output_dir": {
                        "type": "string",
                        "description": "本机保存目录的绝对路径。必须从用户消息或页面「保存路径」提取，例如 /Users/xxx/Desktop/盛隆图像"
                    }
                },
                "required": ["start_date", "end_date"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "pack_shenglong_multilabel",
            "description": (
                "【盛隆废钢多标签分类数据集打包】仅在用户人工筛完不合格图、并明确确认打包后调用。"
                "自动筛图由本地程序执行，此工具不会读取筛图清单，禁止代替自动筛图。"
                "扫描保存目录里各日期/各车次还剩下的原图，生成「废钢多标签分类数据集.zip」。"
                "不要在下载刚结束时自动调用。没有保存路径时 output_dir 传空字符串。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "output_dir": {
                        "type": "string",
                        "description": "本机保存目录，须与下载时同一路径",
                    },
                    "dates": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "可选。只打包这些日期；不填则打包目录下全部日期文件夹",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "download_yongfeng_images",
            "description": (
                "【永锋检判原图下载】从永锋废钢智能质检系统"
                "（http://vision.lg.china-yongfeng.com/srape-steel）"
                "下载指定日期、多个不连续日期、或连续日期区间的「智能判级照片」原图。"
                "用户用顿号/逗号列出的多个日期必须放进 dates，不要当成连续区间补中间天。"
                "用户说 A 到 B 时用 start_date/end_date。"
                "必须使用用户给出的本地保存路径；没有路径时 output_dir 传空字符串。"
                "车次文件夹和原图文件名用详情页废钢主料型"
                "（重废Ⅰ/Ⅱ/Ⅲ、统料、统料Ⅰ/Ⅱ、轻薄料），"
                "不写占比。不要走盛隆 3000、不要走烧结矿报表、不要引用盛隆字典。"
                "完成后自动上传杂质、料型实例和边缘包到金睛，分类包只保存本地。下载前请确保永锋 VPN 已连接。"
                "未配置 scp 则跳过；scp 失败只记总结，不中断下载。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "start_date": {
                        "type": "string",
                        "description": "起始日期 YYYY-MM-DD；单日或连续区间时填写"
                    },
                    "end_date": {
                        "type": "string",
                        "description": "结束日期 YYYY-MM-DD；单日时与 start_date 相同"
                    },
                    "dates": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "不连续的多个日期，如 [\"2026-08-31\",\"2026-09-01\"]。有此字段时按列表下载，不补中间天"
                    },
                    "output_dir": {
                        "type": "string",
                        "description": "本机保存目录的绝对路径。必须从用户消息或页面「保存路径」提取"
                    }
                },
                "required": ["start_date", "end_date"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "upload_yongfeng_datasets",
            "description": (
                "【永锋数据集上传】把已下载产物 <保存路径>/<日期>/datasets/ 里的 zip 压缩包"
                "上传到赛信金睛视觉AI开发平台（pre-athena-mv.cisdigital.cn）的永锋数据集。"
                "按固定目标补传杂质、料型实例与边缘包，跳过分类包。"
                "无标注模式导入，每个 zip 传完自动建导入任务并等待结果。"
                "仅当用户单独明确说【上传/导入】+【永锋】+【数据集/zip/压缩包/金睛平台】时调用；"
                "下载原图时不要调用本工具；「下载并上传」也先只走下载。"
                "dates 填日期数组（对应 datasets 文件夹所在的日期目录）；"
                "output_dir 必须与下载时同一个保存路径，没有路径时传空字符串。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "dates": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "要上传的日期列表 YYYY-MM-DD，如 [\"2026-09-01\"]"
                    },
                    "output_dir": {
                        "type": "string",
                        "description": "本机保存目录的绝对路径，须与下载时同一路径"
                    }
                },
                "required": ["dates"]
            }
        }
    },
    # =========================================================
    # 镔鑫球机图像下载与打包（bxsteel_ 前缀）
    # =========================================================
    {
        "type": "function",
        "function": {
            "name": "bxsteel_download_images",
            "description": (
                "【镔鑫球机图像下载与打包】从镔鑫赛迪废钢系统"
                "（http://172.31.1.102:8081/fcs-web/#/process/process-home）"
                "按日、按车下载球机原图并按人工判级命名，每天下完自动按主料型生成实例分割包和边缘分割包。"
                "支持单日、连续区间（A 到 B）和多个不连续日期（顿号/逗号分隔放进 dates，不补中间天）。"
                "不传 output_dir 时自动使用界面「文件下载路径」或默认目录，并在其下创建「镔鑫球机原图」子目录存放。"
                "不要在下载结束时自动打多标签包；登录凭证由系统自动管理，不要向用户索要账号密码。"
                "适用场景：用户说【下载镔鑫球机原图 / 下载昨天的球机图 / 镔鑫球机图像下载】等指令。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "start_date": {
                        "type": "string",
                        "description": "起始日期 YYYY-MM-DD；单日时与 end_date 相同"
                    },
                    "end_date": {
                        "type": "string",
                        "description": "结束日期 YYYY-MM-DD"
                    },
                    "dates": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "不连续日期列表，例如 [\"2026-12-01\",\"2026-12-03\"]；提供此字段时只下载所列日期",
                    },
                    "output_dir": {
                        "type": "string",
                        "description": "可选。本机保存目录绝对路径；留空时使用界面「文件下载路径」或默认目录"
                    },
                },
                "required": ["start_date", "end_date"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "pack_bxsteel_multilabel",
            "description": (
                "【镔鑫筛图后打包】在用户人工删完不合格图片后，扫描保存目录里各日期/各车次剩余的球机原图，"
                "生成「废钢多标签分类数据集.zip」与按料型分组的实例/边缘分割包（剔除已删废图）。"
                "默认按天分别打包到各日期的 datasets/；当用户要求日期合并/合并打包（重废1/2/3合并为单项「重废」，其余料型独立成包）时，"
                "传 merge_dates=true，统一输出到「合并数据集_<首日>至<末日>/」。不要在下载刚结束时自动调用。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "output_dir": {
                        "type": "string",
                        "description": "可选。保存目录，须与下载时同一路径；留空时使用界面「文件下载路径」或默认目录",
                    },
                    "dates": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "可选。只打包这些日期；留空则打包目录下全部日期",
                    },
                    "merge_dates": {
                        "type": "boolean",
                        "description": "可选，默认 false。设为 true 时将所选/全部日期合并打包，重废1/2/3合并为单项「重废」，其余料型各自独立成 .zip",
                    },
                },
            },
        },
    },
    # =========================================================
    # 用友检判结果图片下载（yongyou_ 前缀）
    # =========================================================
    {
        "type": "function",
        "function": {
            "name": "yongyou_download_images",
            "description": (
                "【用友检判结果图片下载】从用友智能判级系统下载指定日期或日期区间的"
                "检判结果原始图片（包括原图、判级识别图、危险物图、夹杂物图、饼图）。"
                "没有明确日期时先询问日期。不连续日期只填 dates。登录凭证由本地凭证库和登录弹窗管理。"
                "适用场景：用户说"
                "【下载用友检判结果图 / 用友图片下载 / 用友检判图 / "
                "下载用友质检判级图】等指令。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "start_date": {
                        "type": "string",
                        "description": "起始日期 YYYY-MM-DD。单日只填起始日期。"
                    },
                    "dates": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "指定多日的 YYYY-MM-DD 列表，只下载列表中的日期。"
                    },
                    "end_date": {
                        "type": "string",
                        "description": "结束日期 YYYY-MM-DD"
                    },
                    "output_dir": {
                        "type": "string",
                        "description": "下载目录路径（可选），用户不指定则使用默认目录"
                    },
                },
                "required": [],
            },
        },
    },
]
