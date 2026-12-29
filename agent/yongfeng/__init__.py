"""永锋钢铁：烧结矿颗粒度报表、废钢检判原图下载、废钢视觉/人工对齐、K305 视频采集彼此独立。

检判原图 CLI：python -m agent.yongfeng.downloader --start --end --output
K305 视频采集 CLI：python -m agent.yongfeng.k305_video --message "..." --dataset "http://pre-athena-mv.cisdigital.cn/#/dataset/28345?namespace=1"
采集会用块矿返矿粉识别系统的检测周期核对画面是否有料运动，静止时段不下载。
烧结矿报表不要占用这些 CLI。
"""
