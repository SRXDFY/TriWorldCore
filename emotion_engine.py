# -*- coding: utf-8 -*-
"""
emotion_engine.py —— 情感状态机 v2（用户情绪与器灵情绪分离）

修复旧版问题：
1. 旧版把“读到的用户情绪”直接写进器灵自己的状态 → 器灵只是镜子。
   现在拆成两个独立状态：
   - user_emotion：检测到的主人情绪（只作输入/参考，不覆盖器灵）
   - spirit_emotion：器灵自己的情绪（反应模型 + 时间需求 + 衰减，不是复制）
2. 反应矩阵：主人难过 → 器灵更多是“担心/心疼”，只跟着一点点难过，不照搬。
3. 情绪标签与记忆树 emotion_tag 对齐：开心/难过/焦虑/疲惫/兴奋/平静/傲娇/关心/担忧。
"""
import json
import threading

import jieba

import config
import tick_clock

_emotion_lock = threading.RLock()


def _to_tick(value, default=None):
    if value is None:
        return int(tick_clock.current_tick() if default is None else default)
    try:
        v = float(value)
    except Exception:
        return int(tick_clock.current_tick() if default is None else default)
    if v > 100_000_000:
        return int(tick_clock.current_tick() if default is None else default)
    return max(0, int(v))


def _format_tick(ts):
    t = _to_tick(ts, default=tick_clock.current_tick())
    per_day = int(getattr(config, "TICKS_PER_DAY", 4))
    slots = ("上午", "下午", "晚上", "深夜")
    return f"第{t // per_day + 1}天{slots[t % per_day]}"

try:
    jieba.setLogLevel(20)
    jieba.initialize()
except Exception:
    pass

EMOTION_KEYS = ["happy", "sad", "anxious", "tired", "excited"]
BASELINE = {"happy": 0.30, "sad": 0.10, "anxious": 0.10, "tired": 0.20, "excited": 0.20}
DECAY_HALF_LIFE_TICKS = 1

EMOTION_CN = {"happy": "开心", "sad": "难过", "anxious": "焦虑", "tired": "疲惫", "excited": "兴奋"}

# 事件词表（本地轻量检测用户情绪用）
LEXICON = {
    "happy":   ["开心", "高兴", "哈哈", "笑死", "成功", "搞定", "通过", "夸", "喜欢", "爽", "棒", "好玩", "赢了", "不错", "太好了"],
    "sad":     ["难过", "想哭", "哭", "委屈", "失恋", "失败", "挂科", "被拒", "遗憾", "苦", "发苦", "心碎", "难受", "惨", "失落"],
    "anxious": ["焦虑", "担心", "怎么办", "截止", "考试", "面试", "报错", "出错", "bug", "崩溃", "来不及", "慌", "急", "压力", "deadline", "ddl"],
    "tired":   ["累", "困", "熬夜", "通宵", "加班", "疲惫", "没睡", "头疼", "烦死", "无聊", "乏", "没精神"],
    "excited": ["兴奋", "激动", "期待", "新", "好玩", "冲", "来了", "牛", "厉害", "666", "迫不及待", "爽到"],
}

NEG_WORDS = ["不", "没", "别", "莫", "未", "非"]

# 主人情绪 → 器灵情绪的反应矩阵（共情但有自己偏向，不是复制）
REACTION = {
    "happy":   {"happy": 0.15, "excited": 0.10},
    "sad":     {"sad": 0.05, "anxious": 0.20, "tired": 0.05},   # 更多是担心，只跟着一点点难过
    "anxious": {"anxious": 0.20, "tired": 0.05},
    "tired":   {"tired": 0.15, "sad": 0.05},                     # 心疼
    "excited": {"excited": 0.15, "happy": 0.10},
}


def _load_state():
    now_tick = tick_clock.current_tick()
    if config.EMOTION_FILE.exists():
        with open(config.EMOTION_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    else:
        data = {"user": {}, "spirit": {}, "last_updated": now_tick, "history": []}
    for part in ("user", "spirit"):
        state = data.setdefault(part, {})
        for k in EMOTION_KEYS:
            state.setdefault(k, BASELINE[k])
    data["last_updated"] = _to_tick(data.get("last_updated"), default=now_tick)
    data.setdefault("history", [])
    return data


def _save_state(data):
    tmp = config.EMOTION_FILE.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    tmp.replace(config.EMOTION_FILE)


def _decay(state, elapsed_ticks):
    half = float(getattr(config, "EMOTION_DECAY_HALF_LIFE_TICKS", DECAY_HALF_LIFE_TICKS))
    factor = 0.5 ** (max(0.0, float(elapsed_ticks)) / max(1e-6, half))
    return {k: BASELINE[k] + (state.get(k, BASELINE[k]) - BASELINE[k]) * factor for k in EMOTION_KEYS}


def _detect_user_emotion(text):
    """本地轻量检测主人情绪（带否定词保护），返回 5 维向量。"""
    res = {k: 0.0 for k in EMOTION_KEYS}
    words = [w.strip() for w in jieba.cut(text) if w.strip()]
    for k in EMOTION_KEYS:
        for w in words:
            if w not in LEXICON[k]:
                continue
            idx = text.find(w)
            # 检查该词前最多 2 个字符内是否含否定词（如“不太开心”“没难过”）
            prefix = text[max(0, idx - 2):idx]
            if any(n in prefix for n in NEG_WORDS):
                continue
            res[k] += 0.25
    for k in res:
        res[k] = min(1.0, res[k])
    return res


def _time_needs(tick):
    """器灵自己的生理需求（由虚拟 tick 时段驱动，极简）。"""
    slot = int(tick) % int(getattr(config, "TICKS_PER_DAY", 4))
    if slot == 3:
        return {"tired": 0.15}      # 深夜犯困
    if slot == 0:
        return {"happy": 0.05}      # 上午精神
    if slot == 1:
        return {"tired": 0.08}      # 下午犯困
    return {}


def _clamp(v):
    return max(0.0, min(1.0, v))


def apply_event(user_text: str, hour: int = None, turn_ts=None):
    """
    每条主人消息调用一次：
    1. 检测主人情绪 → 存 user 状态（只作输入）
    2. 器灵按“反应矩阵”回应（不是复制）
    3. 器灵按时间需求微调
    4. 器灵情绪随时间衰减
    """
    now = _to_tick(turn_ts, default=tick_clock.current_tick())
    data = _load_state()
    spirit = data["spirit"]

    elapsed_ticks = now - _to_tick(data.get("last_updated"), default=now)
    spirit = _decay(spirit, elapsed_ticks)

    # 1) 主人情绪（独立状态，不覆盖器灵）
    user_state = _detect_user_emotion(user_text)

    # 2) 反应矩阵：主人的情绪是“输入”，器灵用自己的方式回应
    for k in EMOTION_KEYS:
        if user_state[k] > 0:
            for sk, delta in REACTION[k].items():
                spirit[sk] = _clamp(spirit.get(sk, BASELINE[sk]) + delta)

    # 3) 时间需求
    for sk, delta in _time_needs(now).items():
        spirit[sk] = _clamp(spirit.get(sk, BASELINE[sk]) + delta)

    # 4) 记录主人情绪事件轨迹
    dom_user = max(user_state, key=user_state.get)
    if user_state[dom_user] > 0:
        data["history"].append({"time": now, "emotion": dom_user, "trigger": user_text[:30]})
        data["history"] = data["history"][-20:]

    data["user"] = user_state
    data["spirit"] = spirit
    data["last_updated"] = now
    _save_state(data)


def dominant_emotion():
    """返回器灵自己的主导情绪（前端情绪条用）。只读，不落盘。"""
    now = tick_clock.current_tick()
    data = _load_state()
    spirit = data["spirit"]
    last_tick = _to_tick(data.get("last_updated"), default=now)
    spirit = _decay(spirit, max(0, now - last_tick))
    dom = max(spirit, key=spirit.get)
    return dom, spirit[dom], spirit


def _level(v):
    if v < 0.25:
        return "很轻微，几乎不影响语气"
    if v < 0.5:
        return "中等"
    return "强烈"


def emotion_prompt_fragment():
    """注入 System Prompt：只描述器灵自己的情绪；主人情绪作为“观察输入”单独一句。"""
    now = tick_clock.current_tick()
    data = _load_state()
    spirit = data["spirit"]
    user_state = data["user"]
    last_tick = _to_tick(data.get("last_updated"), default=now)
    spirit = _decay(spirit, max(0, now - last_tick))

    dom = max(spirit, key=spirit.get)
    parts = "、".join(f"{EMOTION_CN[k]}{spirit[k]:.2f}" for k in EMOTION_KEYS)

    dom_user = max(user_state, key=user_state.get)
    user_line = ""
    if user_state[dom_user] > 0.3:
        user_line = (f"\n主人此刻看起来有点{EMOTION_CN[dom_user]}"
                     f"（这只是你的观察，别跟着变成一样，按你自己的性子反应）。")

    return (f"当前器灵自己的情绪：主导 {EMOTION_CN[dom]}"
            f"（强度：{_level(spirit[dom])}，数值 {spirit[dom]:.2f}）。\n"
            f"各维度：{parts}。{user_line}\n"
            f"注意：这是你自己的情绪，会随时间衰减；别被主人情绪直接覆盖。")


# ================= 情绪人脑化扩展（事件/记忆绑定 + 回血 + EMOTION_MULTIPLIER 接线） =================
def _numeric_to_level(value):
    """数值强度 → config 情绪强度分档（平淡/轻微/强烈/极端）。"""
    try:
        v = float(value)
    except Exception:
        return "轻微"
    for threshold, level in config.EMOTION_NUMERIC_THRESHOLDS:
        if v < threshold:
            return level
    return "极端"


def _polarity_for_tag(tag):
    if tag in config.NEGATIVE_EMOTIONS:
        return "negative"
    if tag in config.POSITIVE_EMOTIONS:
        return "positive"
    return "neutral"


def emotion_multiplier(intensity="轻微", tag=None):
    """统一情绪乘数入口：真正读取 config.EMOTION_MULTIPLIER。
    intensity 可以是分档名（平淡/轻微/强烈/极端）或 0~1 数值；无法识别时使用 1.0。
    只影响检索/回血强度，不改变情绪标签本身。
    """
    level = intensity
    if isinstance(intensity, (int, float)):
        level = _numeric_to_level(intensity)
    if level not in config.EMOTION_MULTIPLIER:
        level = "轻微"
    return float(config.EMOTION_MULTIPLIER.get(level, 1.0))


def current_snapshot():
    """当前心情状态快照（主导情绪/强度/时间），供检索与生成使用；只读不落盘。"""
    now = tick_clock.current_tick()
    data = _load_state()
    last_tick = _to_tick(data.get("last_updated"), default=now)
    spirit = _decay(data["spirit"], max(0, now - last_tick))
    dom = max(spirit, key=spirit.get)
    dom_value = float(spirit[dom])
    return {
        "dominant_key": dom,
        "dominant_label": config.EMOTION_KEY_TO_LABEL.get(dom, EMOTION_CN.get(dom, dom)),
        "intensity": dom_value,
        "intensity_level": _numeric_to_level(dom_value),
        "updated_at": int(last_tick),
        "values": spirit,
    }


def record_emotion_event(tag, intensity="轻微", polarity=None, trigger="", ts=None):
    """五格情绪格入口：记录当时情绪标签/强度/极性（绑定由事件/记忆记录自身携带）。"""
    tag = tag if tag in config.EMOTION_LABELS else "平静"
    if intensity not in config.EMOTION_INTENSITY_LEVELS:
        intensity = _numeric_to_level(intensity) if isinstance(intensity, (int, float)) else "轻微"
    if polarity not in ("positive", "negative", "neutral"):
        polarity = _polarity_for_tag(tag)
    with _emotion_lock:
        data = _load_state()
        data.setdefault("bindings", [])
        data["bindings"].append({
            "ts": _to_tick(ts, default=tick_clock.current_tick()),
            "tag": tag,
            "intensity": intensity,
            "polarity": polarity,
            "trigger": str(trigger or "")[:60],
        })
        data["bindings"] = data["bindings"][-50:]
        _save_state(data)
    return {"tag": tag, "intensity": intensity, "polarity": polarity}


def reward_on_hit(tag, intensity="轻微", polarity=None):
    """检索命中事件/记忆边时带出情绪并回血：
    - 回血量 = 基础回血 * config.EMOTION_MULTIPLIER[强度分档]；
    - 久不提由原有 6h 半衰期衰减负责；
    - 态度反转时旧线降权养老、新线拉满由 memory_manager 处理，这里只承接命中回血。
    """
    if not tag or tag not in config.EMOTION_LABELS:
        return 0.0
    key = config.EMOTION_LABEL_TO_KEY.get(tag)
    if not key:
        return 0.0
    mult = emotion_multiplier(intensity, tag)
    delta = 0.05 * mult
    with _emotion_lock:
        now = tick_clock.current_tick()
        data = _load_state()
        last_tick = _to_tick(data.get("last_updated"), default=now)
        spirit = _decay(data["spirit"], max(0, now - last_tick))
        spirit[key] = _clamp(spirit.get(key, BASELINE[key]) + delta)
        data["spirit"] = spirit
        data["last_updated"] = now
        _save_state(data)
    return delta


def apply_attitude_reversal(old_tag, new_tag, new_intensity="强烈"):
    """态度反转：旧情绪降权养老（只记录一次回退），新情绪按乘数拉满。
    注意：记忆边的养老/拉满由 memory_manager 执行；这里维护器灵心情层。
    """
    with _emotion_lock:
        data = _load_state()
        old_key = config.EMOTION_LABEL_TO_KEY.get(old_tag)
        new_key = config.EMOTION_LABEL_TO_KEY.get(new_tag)
        spirit = data["spirit"]
        if old_key and old_key in spirit:
            spirit[old_key] = max(BASELINE[old_key], spirit[old_key] * config.PENSION_WEIGHT)
        if new_key and new_key in spirit:
            spirit[new_key] = _clamp(BASELINE[new_key] + 0.35 * emotion_multiplier(new_intensity, new_tag))
        data["spirit"] = spirit
        data["last_updated"] = tick_clock.current_tick()
        _save_state(data)
    return {"old": old_tag, "new": new_tag}
