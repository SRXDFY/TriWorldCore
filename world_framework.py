# -*- coding: utf-8 -*-
"""
world_framework.py —— 兼容空壳（原文件只剩 1 字节 'h'，无法导入）

说明：
- 保留 app.py 依赖的三个接口：_load / intuition_search / daily_consolidate。
- 在拿到完整版实现之前，全部安全降级为空结果，不阻塞主服务启动。
- 如后续恢复真实实现，直接替换本文件即可，调用方不需要改动。
"""
from pathlib import Path

import config

_DATA_FILE = Path(getattr(config, "WORLD_FRAMEWORK_PATH", "./data/world_framework.jsonl"))
if not _DATA_FILE.is_absolute():
    _DATA_FILE = config.BASE_DIR / _DATA_FILE

# 空壳状态：读取不到任何世界直觉规则
_rules = []


def _load():
    """兼容接口：尝试加载规则文件，损坏/为空时返回空列表，不抛异常。"""
    global _rules
    _rules = []
    try:
        if _DATA_FILE.exists():
            with open(_DATA_FILE, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line:
                        _rules.append(line)
    except Exception as e:
        print(f"[世界框架空壳] 读取失败，降级为空规则：{e}")
        _rules = []
    return _rules


def intuition_search(query_text: str) -> str:
    """兼容接口：空壳阶段不提供世界直觉，返回空串。"""
    return ""


def daily_consolidate(dialogues) -> int:
    """兼容接口：空壳阶段不提炼规则，返回新增 0 条。"""
    return 0
