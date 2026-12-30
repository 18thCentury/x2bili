"""Curated Bilibili leaf partition IDs (tid) for automatic AI categorization."""

BILIBILI_PARTITIONS: dict[int, str] = {
    138: "生活 - 搞笑",
    21: "生活 - 日常",
    201: "知识 - 科学科普",
    207: "知识 - 财经商业",
    208: "知识 - 校园学习",
    124: "知识 - 社科·法律·心理",
    95: "科技 - 数码",
    230: "科技 - 软件应用",
    231: "科技 - 计算机技术",
    233: "科技 - 科工机械",
    17: "游戏 - 单机游戏",
    171: "游戏 - 电子竞技",
    172: "游戏 - 手机游戏",
    24: "动画 - MAD·AMV",
    27: "动画 - 综合",
    183: "影视 - 影视剪辑",
    184: "影视 - 预告·资讯",
    28: "音乐 - 原创音乐",
    130: "音乐 - 音乐综合",
    217: "动物圈 - 动物综合",
    212: "美食 - 美食侦探",
    76: "美食 - 美食制作",
    235: "运动 - 运动综合",
    249: "运动 - 足球",
    164: "运动 - 健身",
    238: "时尚 - 美妆护肤",
    227: "知识 - 野生技能协会",
    176: "汽车 - 汽车生活",
    203: "资讯 - 热点",
    204: "资讯 - 环球",
    205: "资讯 - 社会",
    206: "资讯 - 综合",
}


def format_partitions_for_prompt() -> str:
    return "\n".join(f"- {tid}: {name}" for tid, name in BILIBILI_PARTITIONS.items())


def resolve_tid(tid: int | None, default_tid: int) -> int:
    if tid is not None and tid in BILIBILI_PARTITIONS:
        return tid
    if default_tid in BILIBILI_PARTITIONS:
        return default_tid
    return 138


def get_partition_name(tid: int) -> str:
    return BILIBILI_PARTITIONS.get(tid, f"分区 {tid}")
