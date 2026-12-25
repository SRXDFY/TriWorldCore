# -*- coding: utf-8 -*-
"""
tick_clock.py —— 单调递增虚拟时间轴
1 tick = 6小时；4 tick = 1天；28 tick = 1周；120 tick = 1月
持久化到 memory_world/clock.json，重启不倒退。
"""
import json
import os
import threading

import config

_lock = threading.RLock()
_CLOCK_FILE = config.MEMORY_DIR / "clock.json"


def _load_tick_unlocked():
    try:
        if _CLOCK_FILE.exists():
            with open(_CLOCK_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            return int(data.get("tick", 0))
    except Exception as e:
        print(f"[时钟] 读取失败，重置为 0: {e}")
    return 0


def _save_tick_unlocked(tick):
    _CLOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = _CLOCK_FILE.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"tick": int(tick)}, f, ensure_ascii=False, indent=2)
        f.flush()
        try:
            os.fsync(f.fileno())
        except OSError:
            pass
    os.replace(tmp, _CLOCK_FILE)


def current_tick() -> int:
    """只读当前 tick，不推进。"""
    with _lock:
        return _load_tick_unlocked()


def advance_tick(step: int = 1) -> int:
    """推进 tick 并落盘，返回新 tick（有效对话轮调用一次）。"""
    with _lock:
        t = _load_tick_unlocked() + int(step)
        _save_tick_unlocked(t)
        return t


def reset_tick(start: int = 0) -> int:
    """测试清库用。"""
    with _lock:
        _save_tick_unlocked(int(start))
        return int(start)


def elapsed_days(start_tick, end_tick=None) -> float:
    now_t = current_tick() if end_tick is None else int(end_tick)
    delta = max(0, int(now_t) - int(start_tick or 0))
    return delta / float(getattr(config, "TICKS_PER_DAY", 4))


def elapsed_hours(start_tick, end_tick=None) -> float:
    now_t = current_tick() if end_tick is None else int(end_tick)
    delta = max(0, int(now_t) - int(start_tick or 0))
    return delta * float(getattr(config, "TICK_HOURS", 6))


def format_time_anchor(tick=None) -> str:
    """从 tick 推导虚拟日期与时段，避免喂料快跑时和真实日历矛盾。"""
    t = current_tick() if tick is None else max(0, int(tick))
    per_day = int(getattr(config, "TICKS_PER_DAY", 4))
    day = t // per_day + 1
    slot_idx = t % per_day
    slots = ("上午", "下午", "晚上", "深夜")
    slot = slots[slot_idx] if 0 <= slot_idx < len(slots) else "深夜"
    return f"[系统状态：虚拟历第 {day} 天，现在是{slot}（tick={t}）]"