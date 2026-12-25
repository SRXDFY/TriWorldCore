# -*- coding: utf-8 -*-
"""
memory_manager.py —— 多逻辑线关系图谱 + 情绪味道（记忆世界）

保留的旧地基：
- 短期窗口：logs 原文 + summary 摘要；滑动压缩；压缩失败保留原文并打“待重试”；保留数按 config。
- staging 缓冲：记忆格抽出的逻辑线先进入 staging，攒够字数/条数再批量落长期图谱。
- 边权底层：存裸值 raw；读取按半衰期惰性结算；命中回血；低于遗忘阈值遗忘；
           同键去重 + 出边上限剪最弱。
- 三层分：S1 起点命中 / S2 路径 / S3 核心保底，加权封顶。
- 持久化：原子写 + jsonl 追加 + 启动重放恢复。

新架构（多逻辑线并行）：
- 同一对主体/对象允许存在多条不同逻辑类型的线（逻辑 / 因果 / 矛盾 / 关系）。
- 抽取输入必须是原文（由五格提取从原文抽取），禁止扩写稿/摘要进入记忆抽取。
- 同逻辑类型重复出现：对应边加权重/刷新回血（负向不强化）。
- 不同逻辑类型：独立画新线，不合并。
- 态度反转/矛盾：旧线不删除，降到养老水平 raw=PENSION_WEIGHT(0.1)，status="pension"；
                  新线 raw=EDGE_FULL_WEIGHT(1.0) 拉满。养老线读取时用 PENSION_SCORE_FLOOR(0.06)
                  托底（> FORGET_THRESHOLD=0.05），可被检索但不抢戏；且豁免出边上限剪枝。

权重口径（统一，详见 config.py）：
  FORGET_THRESHOLD(0.05) < PENSION_SCORE_FLOOR(0.06) < PENSION_WEIGHT(0.1)
  < EDGE_BASE_WEIGHT(0.5) < EDGE_FULL_WEIGHT(1.0) == EDGE_CAP == SCORE_CAP
- 写入 raw 统一 clamp 到 [0, EDGE_FULL_WEIGHT]；读取/评分统一 clamp 到 SCORE_CAP。
"""
import hashlib
import json
import math
import os
import re
import threading
import time
import uuid
import tick_clock
from collections import deque

from openai import AsyncOpenAI

import config
import source_trust

# ================= 线程锁（所有状态/文件写入都走同一把可重入锁） =================
_file_lock = threading.RLock()
_cache_lock = threading.RLock()

# ================= 内存前台状态（启动时重放 jsonl 恢复） =================
_state = {
    "anchors": {},        # anchor -> {type, is_core, appearance}
    "edges": {},          # edge_id -> edge dict
    "active_index": {},   # dedup_key -> edge_id（只指向 status == active 的线）
    "adj": {},            # from_anchor -> [edge_id, ...]
    "rev_adj": {},        # to_anchor -> [edge_id, ...]（反向邻接，供反向边遍历）
    "verb_index": {},     # to_anchor -> [from_anchor, ...]（旧动词反查兼容）
}

_graph_loaded = False
_cloud_client = None


# ================= 基础工具 =================
def _get_cloud():
    global _cloud_client
    if _cloud_client is None and config.CLOUD_API_KEY:
        _cloud_client = AsyncOpenAI(api_key=config.CLOUD_API_KEY, base_url=config.CLOUD_BASE_URL)
    return _cloud_client


def _load(path, default):
    if not path.exists():
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        print(f"[记忆世界] 读取失败 {path}: {e}")
        return default


def _save_atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _append_jsonl(path, record):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


# ================= 轻量清洗 + 同义组（仅检索/反转用，不再改写写入原文） =================
_DEFAULT_ALIAS_CLUSTERS = [
    ("导师", "导员", "辅导员", "老师", "老板"),
    ("女朋友", "女友", "对象"),
]

# 情绪标签别名兜底（保留情绪枚举校验）
_EMOTION_ALIASES = {
    "生气": "愤怒", "恼火": "愤怒", "不爽": "愤怒",
    "烦死": "烦躁", "烦": "烦躁",
    "高兴": "开心", "快乐": "开心",
    "难受": "难过",
    "担心": "担忧", "怕": "担忧",
    "累": "疲惫", "困": "疲惫",
}


def _build_alias_index():
    clusters = list(getattr(config, "SYNONYM_CLUSTERS", []) or [])
    if not clusters:
        clusters = _DEFAULT_ALIAS_CLUSTERS
    idx = {}
    for cluster in clusters:
        group = frozenset(str(x).strip() for x in cluster if str(x).strip())
        for term in group:
            idx[term] = group
    return idx


_ALIAS_INDEX = _build_alias_index()


def _expand_synonyms(term):
    term = str(term or "").strip()
    if not term:
        return []
    group = _ALIAS_INDEX.get(term)
    if not group:
        return [term]
    return sorted(group)


def _anchor_group_key(anchor):
    anchor = str(anchor or "").strip()
    group = _ALIAS_INDEX.get(anchor)
    if group:
        return "grp:" + min(group)
    return "one:" + anchor


def _select_diverse_hits(sorted_hits, limit=5, per_group_cap=2):
    """top_hits 多样性上限：同一同义组最多占 per_group_cap 个名额，防单个核心锚点霸屏。"""
    picked = []
    group_counts = {}
    for h in sorted_hits:
        gk = _anchor_group_key(h.get("anchor"))
        if group_counts.get(gk, 0) >= per_group_cap:
            continue
        group_counts[gk] = group_counts.get(gk, 0) + 1
        picked.append(h)
        if len(picked) >= limit:
            break
    return picked


def _select_diverse_edges(sorted_edges, limit=5, per_group_cap=2):
    """edge_results 多样性上限：同一同义组对或同一主体组最多占 per_group_cap 条。"""
    picked = []
    pair_counts = {}
    subject_counts = {}
    for item in sorted_edges:
        fg = _anchor_group_key(item.get("from"))
        tg = _anchor_group_key(item.get("to"))
        pair_key = (fg, tg) if fg <= tg else (tg, fg)
        if pair_counts.get(pair_key, 0) >= per_group_cap:
            continue
        if subject_counts.get(fg, 0) >= per_group_cap or subject_counts.get(tg, 0) >= per_group_cap:
            continue
        pair_counts[pair_key] = pair_counts.get(pair_key, 0) + 1
        subject_counts[fg] = subject_counts.get(fg, 0) + 1
        subject_counts[tg] = subject_counts.get(tg, 0) + 1
        picked.append(item)
        if len(picked) >= limit:
            break
    return picked


def _normalize_emotion_tag(tag):
    t = str(tag or "").strip()
    t = _EMOTION_ALIASES.get(t, t)
    return t if t in config.EMOTION_LABELS else "平静"


def normalize_text(text):
    """写入/检索只做轻量清洗，不再硬替换同义词。"""
    if not text:
        return ""
    return str(text).strip()


# ================= 权重口径辅助（tick 时间轴） =================
def _to_tick(value, default=None):
    if value is None:
        return int(tick_clock.current_tick() if default is None else default)
    try:
        v = float(value)
    except Exception:
        return int(tick_clock.current_tick() if default is None else default)
    if v > 100_000_000:  # 旧版 Unix 秒时间戳，回退到默认 tick
        return int(tick_clock.current_tick() if default is None else default)
    return max(0, int(v))


def _clamp_raw(v):
    try:
        v = float(v)
    except Exception:
        v = 0.0
    return max(0.0, min(float(config.EDGE_FULL_WEIGHT), v))


def _clamp_score(v):
    try:
        v = float(v)
    except Exception:
        v = 0.0
    return max(0.0, min(float(config.SCORE_CAP), v))


def _half_life_ticks(e):
    if e.get("is_constitutional"):
        return int(getattr(config, "HALF_LIFE_CONSTITUTIONAL_TICKS", 360))
    frm, to = e.get("from_anchor"), e.get("to_anchor")
    if (frm in config.CORE_ANCHORS or to in config.CORE_ANCHORS
            or _state["anchors"].get(frm, {}).get("is_core")
            or _state["anchors"].get(to, {}).get("is_core")):
        return int(getattr(config, "HALF_LIFE_CORE_TICKS", 120))
    return int(getattr(config, "HALF_LIFE_NORMAL_TICKS", 28))


def _decayed_raw(e, now=None):
    """惰性结算：按 tick 差值 + 半衰期 tick 折损。"""
    now = tick_clock.current_tick() if now is None else _to_tick(now)
    raw = _clamp_raw(e.get("raw", e.get("weight", 0.0)))
    if e.get("is_undecayable"):
        return raw
    last = _to_tick(e.get("last_active_time", e.get("created_at", now)), default=now)
    elapsed_ticks = max(0, now - last)
    return raw * (0.5 ** (elapsed_ticks / max(1e-6, float(_half_life_ticks(e)))))


def _current_weight(e):
    if not e:
        return None
    decayed = _decayed_raw(e)
    if e.get("status") == "pension":
        return _clamp_score(max(decayed, float(config.PENSION_SCORE_FLOOR)))
    if decayed < config.FORGET_THRESHOLD:
        return None
    return _clamp_score(decayed)


def _wake(e, boost=True):
    now = tick_clock.current_tick()
    if e.get("status") == "pension":
        e["raw"] = _clamp_raw(config.PENSION_WEIGHT)
        e["last_active_time"] = now
        e["decay_stage"] = 0
        return float(e["raw"])
    decayed = _decayed_raw(e, now)
    if decayed < config.FORGET_THRESHOLD:
        raw = float(config.EDGE_BASE_WEIGHT)
    else:
        raw = _clamp_raw(decayed)
    negative_guard = (config.NEGATIVE_REPEAT_NO_BOOST
                      and e.get("emotion_polarity") == "negative")
    if boost and not negative_guard:
        raw = _clamp_raw(raw + float(config.EDGE_EVIDENCE_BOOST))
    e["raw"] = raw
    e["last_active_time"] = now
    e["decay_stage"] = 0
    return raw


# ================= 锚点与边结构辅助 =================
def _anchor_type_for(anchor):
    if anchor in config.EMOTION_LABELS:
        return "feeling"
    return "entity"


def _ensure_anchor(anchor, atype=None):
    if not anchor:
        return
    atype = atype or _anchor_type_for(anchor)
    if anchor not in _state["anchors"]:
        _state["anchors"][anchor] = {
            "type": atype,
            "is_core": anchor in config.CORE_ANCHORS,
            "appearance": 0,
        }
    a = _state["anchors"][anchor]
    # 实体锚点优先级高于感受锚点（除非明确是情绪标签）
    if atype == "entity" and a.get("type") == "feeling" and anchor not in config.EMOTION_LABELS:
        a["type"] = "entity"
    a["appearance"] = int(a.get("appearance", 0)) + 1
    if a["appearance"] >= config.CORE_APPEARANCE_THRESHOLD:
        a["is_core"] = True


def _dedup_key(e):
    return "|".join(str(e.get(k, "")) for k in config.EDGE_DEDUP_KEYS)


def _edge_key(e):
    """兼容旧函数名：返回边的唯一键（优先 edge_id）。"""
    return e.get("edge_id") or ("legacy:" + hashlib.md5(_dedup_key(e).encode("utf-8")).hexdigest()[:12])


def _polarity_for(emotion_tag, polarity=None):
    if polarity in ("positive", "negative", "neutral"):
        return polarity
    if emotion_tag in config.NEGATIVE_EMOTIONS:
        return "negative"
    if emotion_tag in config.POSITIVE_EMOTIONS:
        return "positive"
    return "neutral"


def _normalize_line(line):
    """把一条记忆格逻辑线归一成图谱边所需字段；不合法返回 None。
    来源标记：source_role / confirmed / trust / origin_seq；缺省一律保守按 persona 未确认。
    """
    if not isinstance(line, dict):
        return None
    frm = normalize_text(line.get("from_anchor") or line.get("subject") or "")
    to = normalize_text(line.get("to_anchor") or line.get("object") or "")
    if not frm or not to or frm == to:
        return None
    logic_type = str(line.get("logic_type") or line.get("relation_type") or "关系").strip()
    logic_type = config.LEGACY_RELATION_TO_LOGIC.get(logic_type, logic_type)
    if logic_type not in config.LOGIC_LINE_TYPES:
        logic_type = "关系"
    direction = line.get("direction") if line.get("direction") in ("forward", "reverse") else "forward"
    attitude = str(line.get("attitude") or "normal").strip().lower()
    reversal = (attitude in ("reverse", "contradict") or logic_type == "矛盾")
    emotion_tag = _normalize_emotion_tag(line.get("emotion_tag") or "")
    intensity = str(line.get("emotion_intensity") or "轻微").strip()
    if intensity not in config.EMOTION_INTENSITY_LEVELS:
      intensity = "轻微"
    polarity = _polarity_for(emotion_tag, line.get("emotion_polarity"))
    content = str(line.get("content") or "").strip() or f"{frm} --{logic_type}--> {to}"
    source_role = source_trust.normalize_role(line.get("source_role"), default=source_trust.ROLE_PERSONA)
    confirmed_raw = line.get("confirmed")
    confirmed = bool(confirmed_raw) if confirmed_raw is not None else (source_role == source_trust.ROLE_USER)
    if confirmed and source_role != source_trust.ROLE_USER:
        source_role = source_trust.ROLE_USER
    origin_seq = source_trust.parse_origin_seq(line.get("origin_seq"))
    if not origin_seq:
        origin_seq = source_trust.parse_origin_seq(line.get("source_ptr"))
    return {
     "from_anchor": frm,
     "to_anchor": to,
     "logic_type": logic_type,
     "direction": direction,
     "attitude": attitude,
     "reversal": reversal,
     "emotion_tag": emotion_tag,
     "emotion_intensity": intensity,
     "emotion_polarity": polarity,
     "content": content,
     "source_ptr": str(line.get("source_ptr") or ""),
     "source_role": source_role,
     "confirmed": confirmed,
     "trust": source_trust.trust_for(source_role, confirmed),
     "origin_seq": origin_seq,
     "ts": _to_tick(line.get("ts"), default=tick_clock.current_tick()),
}

def _new_edge(norm, raw, now):
    logic_type = norm["logic_type"]
    edge = {
        "edge_id": "e_" + uuid.uuid4().hex[:12],
        "from_anchor": norm["from_anchor"],
        "to_anchor": norm["to_anchor"],
        "logic_type": logic_type,
        "relation_type": logic_type,          # 兼容旧字段名
        "direction": norm["direction"],
        "content": norm["content"],
        "raw": _clamp_raw(raw),
        "status": "active",
        "last_active_time": now,
        "created_at": now,
        "decay_stage": 0,
        "is_constitutional": (norm["from_anchor"] in config.CONSTITUTIONAL_ANCHORS
                              or norm["to_anchor"] in config.CONSTITUTIONAL_ANCHORS),
        "is_undecayable": False,
        "cooccur": 1,
        "emotion_tag": norm["emotion_tag"],
        "emotion_intensity": norm["emotion_intensity"],
        "emotion_polarity": norm["emotion_polarity"],
        "source_ptr": norm["source_ptr"],
        "source_role": norm.get("source_role", source_trust.ROLE_PERSONA),
        "confirmed": bool(norm.get("confirmed", False)),
        "trust": float(norm.get("trust", source_trust.trust_for(norm.get("source_role")))),
        "origin_seq": list(norm.get("origin_seq") or []),
    }
    edge["dedup_key"] = _dedup_key(edge)
    return edge


def _persist_edge(edge):
    now = tick_clock.current_tick()
    edge["last_persist_time"] = _to_tick(edge.get("last_active_time"), default=now)
    _append_jsonl(config.MEMORY_FILE, {"op": "edge", "edge": edge, "ts": now})


def _index_edge(edge):
    """把边放进内存结构（edges / adj / active_index / verb_index）。"""
    eid = edge["edge_id"]
    _state["edges"][eid] = edge
    frm = edge.get("from_anchor", "")
    _state["adj"].setdefault(frm, [])
    if eid not in _state["adj"][frm]:
        _state["adj"][frm].append(eid)
    rev_adj = _state.setdefault("rev_adj", {})
    to_anchor = edge.get("to_anchor", "")
    rev_adj.setdefault(to_anchor, [])
    if eid not in rev_adj[to_anchor]:
        rev_adj[to_anchor].append(eid)
    dk = edge.get("dedup_key") or _dedup_key(edge)
    edge["dedup_key"] = dk
    if edge.get("status", "active") == "active":
        _state["active_index"][dk] = eid
    elif _state["active_index"].get(dk) == eid:
        _state["active_index"].pop(dk, None)
    # 旧动词反查索引：逻辑线 from -> to 保留
    if edge.get("logic_type") == "逻辑" and frm and edge.get("to_anchor"):
        _state["verb_index"].setdefault(edge["to_anchor"], [])
        if frm not in _state["verb_index"][edge["to_anchor"]]:
            _state["verb_index"][edge["to_anchor"]].append(frm)
    _ensure_anchor(frm, "entity")
    _ensure_anchor(edge.get("to_anchor", ""), _anchor_type_for(edge.get("to_anchor", "")))


def _remove_edge_from_state(edge_id):
    e = _state["edges"].pop(edge_id, None)
    if not e:
        return
    frm = e.get("from_anchor", "")
    if edge_id in _state["adj"].get(frm, []):
        _state["adj"][frm].remove(edge_id)
    to_anchor = e.get("to_anchor", "")
    rev_adj = _state.setdefault("rev_adj", {})
    if edge_id in rev_adj.get(to_anchor, []):
        rev_adj[to_anchor].remove(edge_id)
    dk = e.get("dedup_key") or _dedup_key(e)
    if _state["active_index"].get(dk) == edge_id:
        _state["active_index"].pop(dk, None)
    # 清理悬空主语：删掉逻辑边后，若已没有其它同 from/to 的活跃逻辑边，
    # 则把 from_anchor 从 verb_index[to_anchor] 移除
    if e.get("logic_type") == "逻辑":
        still_active = any(
            other.get("status", "active") == "active"
            and other.get("logic_type") == "逻辑"
            and other.get("from_anchor") == frm
            and other.get("to_anchor") == to_anchor
            for other in _state["edges"].values()
        )
        if not still_active:
            idx = _state.get("verb_index", {}).get(to_anchor, [])
            if frm in idx:
                idx.remove(frm)


# ================= 图谱：启动重放与旧格式迁移 =================
def _migrate_legacy_edge(rec):
    """旧单线三元组边 → 新多逻辑线边（指向→逻辑，伴随/引发→关系；raw 统一 clamp）。"""
    frm = str(rec.get("from_anchor") or "")
    to = str(rec.get("to_anchor") or "")
    if not frm or not to:
        return None
    old_rel = str(rec.get("relation_type") or "关系")
    logic_type = config.LEGACY_RELATION_TO_LOGIC.get(old_rel, old_rel)
    if logic_type not in config.LOGIC_LINE_TYPES:
        logic_type = "关系"
    direction = rec.get("direction") if rec.get("direction") in ("forward", "reverse") else "forward"
    raw_src = rec.get("raw", rec.get("weight", config.EDGE_BASE_WEIGHT))
    raw = _clamp_raw(raw_src)
    now = _to_tick(rec.get("last_active_time") or rec.get("created_at"), default=tick_clock.current_tick())
    emotion_tag = _normalize_emotion_tag(rec.get("emotion_tag") or "")
    intensity = str(rec.get("emotion_intensity") or "轻微").strip()
    if intensity not in config.EMOTION_INTENSITY_LEVELS:
        intensity = "轻微"
    edge = {
        "edge_id": "legacy:" + hashlib.md5(f"{frm}|{to}|{old_rel}|{logic_type}|{direction}".encode("utf-8")).hexdigest()[:12],
        "from_anchor": frm,
        "to_anchor": to,
        "logic_type": logic_type,
        "relation_type": logic_type,
        "direction": direction,
        "content": str(rec.get("content") or "").strip() or f"{frm} --{legacy_label(old_rel)}--> {to}",
        "raw": raw,
        "status": "active",
        "last_active_time": now,
        "created_at": _to_tick(rec.get("created_at"), default=now),
        "decay_stage": int(rec.get("decay_stage") or 0),
        "is_constitutional": bool(rec.get("is_constitutional", False)),
        "is_undecayable": bool(rec.get("is_undecayable", False)),
        "cooccur": int(rec.get("cooccur", 1)),
        "emotion_tag": emotion_tag,
        "emotion_intensity": intensity,
        "emotion_polarity": _polarity_for(emotion_tag, rec.get("emotion_polarity")),
        "source_ptr": str(rec.get("source_ptr") or ""),
        "source_role": source_trust.resolve_legacy_role(rec.get("source_ptr")),
        "confirmed": source_trust.resolve_legacy_role(rec.get("source_ptr")) == source_trust.ROLE_USER,
        "trust": source_trust.trust_for(source_trust.resolve_legacy_role(rec.get("source_ptr"))),
        "origin_seq": source_trust.parse_origin_seq(rec.get("source_ptr")),
    }
    edge["dedup_key"] = _dedup_key(edge)
    return edge


def legacy_label(old_rel):
    """旧 relation_type 展示用中文，保留原语义。"""
    return {"指向": "指向", "伴随": "伴随", "引发": "引发"}.get(old_rel, "关系")


def _apply_edge_record(edge):
    """重放/写入时应用一条完整边记录。"""
    if not isinstance(edge, dict):
        return
    if "edge_id" not in edge:
        legacy = _migrate_legacy_edge(edge)
        if not legacy:
            return
        edge = legacy
    else:
        edge.setdefault("dedup_key", _dedup_key(edge))
        edge["raw"] = _clamp_raw(edge.get("raw", edge.get("weight", config.EDGE_BASE_WEIGHT)))
        edge.setdefault("status", "active")
        edge.setdefault("logic_type", config.LEGACY_RELATION_TO_LOGIC.get(edge.get("relation_type", ""), "关系"))
        edge.setdefault("relation_type", edge.get("logic_type"))
        edge.setdefault("direction", "forward")
        cur_tick = tick_clock.current_tick()
        edge["last_active_time"] = _to_tick(edge.get("last_active_time") or edge.get("created_at"), default=cur_tick)
        edge["created_at"] = _to_tick(edge.get("created_at") or edge.get("last_active_time"), default=cur_tick)
        edge.setdefault("decay_stage", 0)
        edge.setdefault("is_constitutional", False)
        edge.setdefault("is_undecayable", False)
        edge.setdefault("cooccur", 1)
        edge.setdefault("emotion_tag", "平静")
        edge.setdefault("emotion_intensity", "轻微")
        edge.setdefault("emotion_polarity", "neutral")
        edge.setdefault("content", f"{edge.get('from_anchor', '')} --{edge.get('logic_type', '')}--> {edge.get('to_anchor', '')}")
        edge.setdefault("source_ptr", "")
        edge["last_persist_time"] = _to_tick(edge.get("last_persist_time") or edge.get("last_active_time") or edge.get("created_at"), default=cur_tick)
        # 来源标记：新数据缺字段时按 source_ptr 反查角色，无法回溯一律保守按 persona 未确认
        if str(edge.get("source_role") or "").strip().lower() not in source_trust.VALID_ROLES:
            edge["source_role"] = source_trust.resolve_legacy_role(edge.get("source_ptr"))
        edge["source_role"] = source_trust.normalize_role(edge.get("source_role"), default=source_trust.ROLE_PERSONA)
        if "confirmed" in edge and edge.get("confirmed") is not None:
            edge["confirmed"] = bool(edge.get("confirmed"))
        else:
            edge["confirmed"] = (edge["source_role"] == source_trust.ROLE_USER
                                 and source_trust.resolve_role_from_source_ptr(edge.get("source_ptr")) != source_trust.ROLE_MIXED)
        edge["trust"] = float(edge.get("trust", source_trust.trust_for(edge["source_role"], edge["confirmed"])))
        if not isinstance(edge.get("origin_seq"), list) or not edge.get("origin_seq"):
            edge["origin_seq"] = source_trust.parse_origin_seq(edge.get("source_ptr"))
    _index_edge(edge)


def _replay_graph():
    global _graph_loaded
    if _graph_loaded:
        return
    with _file_lock:
        if _graph_loaded:
            return
        completed = False
        try:
            if config.MEMORY_FILE.exists():
                with open(config.MEMORY_FILE, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            rec = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        op = rec.get("op")
                        if op == "prune":
                            _remove_edge_from_state(rec.get("edge_id", ""))
                        elif op == "edge":
                            edge = rec.get("edge") if isinstance(rec.get("edge"), dict) else rec
                            _apply_edge_record(edge)
                        elif rec.get("from_anchor"):
                            # 旧格式无 op 的裸边记录
                            _apply_edge_record(rec)
            completed = True
        except Exception as e:
            print(f"[记忆世界] 重放图谱失败，下次读取时重试：{e}")
        finally:
            # 读失败不要提前锁死：只有完整读取后才标记已加载
            if completed:
                _graph_loaded = True


# ================= 出边上限：剪最弱（养老线豁免） =================
def _enforce_edge_limit(anchor, protect_id=None):
    if not anchor:
        return
    atype = _state["anchors"].get(anchor, {}).get("type", "entity")
    limit = config.FEELING_ANCHOR_MAX_EDGES if atype == "feeling" else config.ENTITY_ANCHOR_MAX_EDGES
    keys = list(_state["adj"].get(anchor, []))
    # 养老线豁免剪枝（必须）：只统计 active 线
    active_keys = []
    for k in keys:
        e = _state["edges"].get(k)
        if not e:
            continue
        if e.get("status") == "pension" and getattr(config, "PENSION_PRUNE_EXEMPT", True):
            continue
        if e.get("status", "active") != "active":
            continue
        active_keys.append(k)
    if len(active_keys) <= limit:
        return
    active_keys.sort(key=lambda k: (_current_weight(_state["edges"].get(k)) or 0.0))
    overflow = len(active_keys) - limit
    removed = 0
    for k in active_keys:
        if removed >= overflow:
            break
        if protect_id and k == protect_id:
            continue
        e = _state["edges"].get(k)
        if not e:
            continue
        _remove_edge_from_state(k)
        _append_jsonl(config.MEMORY_FILE, {"op": "prune", "edge_id": k, "ts": tick_clock.current_tick()})
        removed += 1


# ================= 写入：多逻辑线应用 =================
def _record_evidence(edge, norm, now):
    """同逻辑线重复：衰减结算后回血/加权重，统一 clamp 到 EDGE_FULL_WEIGHT。"""
    if edge.get("status") == "pension":
        # 养老线不涨权，只刷新（起点序号仍要累积，否则确认晋升匹配不到）
        edge["last_active_time"] = now
        edge["raw"] = _clamp_raw(config.PENSION_WEIGHT)
        edge["cooccur"] = int(edge.get("cooccur", 0)) + 1
        if norm.get("origin_seq"):
            edge["origin_seq"] = source_trust.merge_origin_seq(edge.get("origin_seq"), norm.get("origin_seq"))
        return
    decayed = _decayed_raw(edge, now)
    raw = _clamp_raw(decayed) if decayed >= config.FORGET_THRESHOLD else float(config.EDGE_BASE_WEIGHT)
    if not (config.NEGATIVE_REPEAT_NO_BOOST and norm["emotion_polarity"] == "negative"):
        raw = _clamp_raw(raw + float(config.EDGE_EVIDENCE_BOOST))
    edge["raw"] = raw
    # 统一时间戳底座：使用逻辑线携带的 turn_ts，但不让旧记录把活跃时间倒退
    edge["last_active_time"] = max(float(edge.get("last_active_time") or 0.0), float(now))
    edge["decay_stage"] = 0
    edge["cooccur"] = int(edge.get("cooccur", 0)) + 1
    edge["emotion_tag"] = norm["emotion_tag"]
    edge["emotion_intensity"] = norm["emotion_intensity"]
    edge["emotion_polarity"] = norm["emotion_polarity"]
    edge["content"] = norm["content"] or edge.get("content", "")
    edge["source_ptr"] = norm["source_ptr"] or edge.get("source_ptr", "")
    # 起点序号累积：并入本轮新序号并去重（否则匹配函数看不到最新轮，确认晋升会漏）
    if norm.get("origin_seq"):
        edge["origin_seq"] = source_trust.merge_origin_seq(edge.get("origin_seq"), norm.get("origin_seq"))


def _demote_to_pension(edge, reason, now):
    """态度反转/矛盾：旧线不删除，降为养老线 raw=PENSION_WEIGHT，豁免剪枝。"""
    edge["status"] = "pension"
    edge["raw"] = _clamp_raw(config.PENSION_WEIGHT)
    edge["last_active_time"] = now
    edge["decay_stage"] = 0
    edge["demoted_at"] = now
    edge["demoted_reason"] = reason
    dk = edge.get("dedup_key") or _dedup_key(edge)
    if _state["active_index"].get(dk) == edge["edge_id"]:
        _state["active_index"].pop(dk, None)
    _persist_edge(edge)


def _apply_normal_line(norm, now):
    frm, to = norm["from_anchor"], norm["to_anchor"]

    probe = {"from_anchor": frm, "to_anchor": to,
             "logic_type": norm["logic_type"], "direction": norm["direction"]}
    dk = _dedup_key(probe)
    active_id = _state["active_index"].get(dk)
    old = _state["edges"].get(active_id) if active_id else None
    incoming_trusted = source_trust.is_trusted_role(norm.get("source_role"), norm.get("confirmed"))

    if old and old.get("status") == "active":
        old_trusted = source_trust.is_trusted_record(old)
        if not incoming_trusted and old_trusted:
            # 未确认 persona 不得加固/改写已确认的用户事实线
            return old, False
        # 同逻辑类型重复 → 同一条边回血/加权重
        _record_evidence(old, norm, now)
        if incoming_trusted and not old_trusted:
            # 用户原话再次确认同一条边 → 升级为 confirmed/user
            old["source_role"] = source_trust.ROLE_USER
            old["confirmed"] = True
            old["trust"] = source_trust.trust_for(source_trust.ROLE_USER, True)
        _persist_edge(old)
        return old, False

    # 不同逻辑类型（或同类型但旧线已不存在）→ 独立画新线
    edge = _new_edge(norm, config.EDGE_BASE_WEIGHT, now)
    _index_edge(edge)
    _persist_edge(edge)
    _enforce_edge_limit(frm, protect_id=edge["edge_id"])
    return edge, True


def _apply_reversal_line(norm, now):
    """态度反转/矛盾：按同义组匹配旧活跃线降养老（不删），新线拉满。
    防污染硬约束：只有 source_role=="user" 或 confirmed==True 的记录才允许
    降养老 + 新线 raw=1.0；未确认 persona 的反转/矛盾线不得动任何旧活跃事实线。
    """
    if not source_trust.is_trusted_role(norm.get("source_role"), norm.get("confirmed")):
        # 未确认 persona：不走反转降养老，只按普通低权未确认线处理
        return _apply_normal_line(norm, now)
    frm, to = norm["from_anchor"], norm["to_anchor"]
    now = _to_tick(now)

    probe = {"from_anchor": frm, "to_anchor": to,
             "logic_type": norm["logic_type"], "direction": norm["direction"]}
    dk = _dedup_key(probe)
    active_id = _state["active_index"].get(dk)
    old = _state["edges"].get(active_id) if active_id else None
    pending_upgrade_edge = None
    if old and old.get("status") == "active":
        if source_trust.is_trusted_record(old):
            _record_evidence(old, norm, now)
            _persist_edge(old)
            return old, False
        # 旧同名线是未确认 persona：不能靠它挡住用户确认的反转线；
        # 跳过下方降养老循环，最后直接把这条旧线升级为 confirmed/user 并拉满
        pending_upgrade_edge = old

    frm_group = set(_expand_synonyms(frm))
    to_group = set(_expand_synonyms(to))

    conflict_ids = []
    old_emotions = []
    for eid, e in list(_state["edges"].items()):
        if e.get("status") != "active":
            continue
        # 用户已确认/用户来源的事实线才可被用户原话反转降养老；
        # 未确认的旧 persona 线不参与“旧线降养老”
        if not source_trust.is_trusted_record(e):
            continue
        ef, et = e.get("from_anchor"), e.get("to_anchor")
        same_pair = (
            (ef in frm_group and et in to_group)
            or (ef in to_group and et in frm_group)
        )
        if not same_pair:
            continue
        # 同逻辑类型/同方向的活跃反转线已存在 → 回血，不自我降级
        if (e.get("logic_type") == norm["logic_type"]
                and e.get("direction") == norm["direction"]
                and ef in frm_group and et in to_group):
            _record_evidence(e, norm, now)
            _persist_edge(e)
            return e, False
        conflict_ids.append(eid)
        if e.get("emotion_tag") and e.get("emotion_tag") not in old_emotions:
            old_emotions.append(e.get("emotion_tag"))

    for eid in conflict_ids:
        e = _state["edges"].get(eid)
        if e:
            _demote_to_pension(e, reason="态度反转/矛盾", now=now)

    if pending_upgrade_edge is not None:
        edge = pending_upgrade_edge
        edge["content"] = norm["content"] or edge.get("content", "")
        edge["source_ptr"] = norm["source_ptr"] or edge.get("source_ptr", "")
        edge["emotion_tag"] = norm["emotion_tag"]
        edge["emotion_intensity"] = norm["emotion_intensity"]
        edge["emotion_polarity"] = norm["emotion_polarity"]
        edge["raw"] = _clamp_raw(config.EDGE_FULL_WEIGHT)
        edge["last_active_time"] = max(float(edge.get("last_active_time") or 0.0), float(now))
        edge["cooccur"] = int(edge.get("cooccur", 0)) + 1
        edge["source_role"] = source_trust.ROLE_USER
        edge["confirmed"] = True
        edge["trust"] = source_trust.trust_for(source_trust.ROLE_USER, True)
        if norm.get("origin_seq"):
            edge["origin_seq"] = source_trust.merge_origin_seq(edge.get("origin_seq"), norm.get("origin_seq"))
        _persist_edge(edge)
        _enforce_edge_limit(frm, protect_id=edge["edge_id"])
        return edge, False

    edge = _new_edge(norm, config.EDGE_FULL_WEIGHT, now)
    _index_edge(edge)
    _persist_edge(edge)
    _enforce_edge_limit(frm, protect_id=edge["edge_id"])

    if old_emotions:
        try:
            import emotion_engine
            emotion_engine.apply_attitude_reversal(old_emotions[0], norm["emotion_tag"], norm["emotion_intensity"])
        except Exception as exc:
            print(f"[记忆世界] 反转情绪同步失败（忽略）：{exc}")
    return edge, True


def promote_persona_records(seqs, turn_ts=None):
    """
    主人明确确认后，把关联的 persona 记忆条目晋升为 confirmed=True / source_role=user。
    同时处理 staging 缓冲与长期图谱；返回晋升条数。
    """
    target = set()
    for s in seqs or []:
        try:
            target.add(int(s))
        except Exception:
            continue
    if not target:
        return 0
    promoted = 0
    now = _to_tick(turn_ts, default=tick_clock.current_tick())
    with _file_lock:
        # 1) staging 内未落图的逻辑线
        try:
            st = _load_staging()
            items = st.get("items") or []
            changed_st = False
            for item in items:
                if not isinstance(item, dict):
                    continue
                if source_trust.is_trusted_record(item):
                    continue
                if source_trust.record_matches_seqs(item, target):
                    item["source_role"] = source_trust.ROLE_USER
                    item["confirmed"] = True
                    item["trust"] = source_trust.trust_for(source_trust.ROLE_USER, True)
                    item["promoted_at_tick"] = now
                    changed_st = True
                    promoted += 1
            if changed_st:
                st["current_chars"] = _staging_chars(items)
                _save_atomic(config.STAGING_FILE, st)
        except Exception as e:
            print(f"[记忆世界] staging 晋升失败（忽略）：{e}")

        # 2) 长期图谱边
        try:
            _replay_graph()
            for eid, e in list(_state["edges"].items()):
                if not isinstance(e, dict) or source_trust.is_trusted_record(e):
                    continue
                if not source_trust.record_matches_seqs(e, target):
                    continue
                e["source_role"] = source_trust.ROLE_USER
                e["confirmed"] = True
                e["trust"] = source_trust.trust_for(source_trust.ROLE_USER, True)
                e["promoted_at_tick"] = now
                _persist_edge(e)
                promoted += 1
        except Exception as e:
            print(f"[记忆世界] 图谱晋升失败（忽略）：{e}")
    return promoted


def apply_memory_lines(lines):
    """五格记忆格/记忆 staging 的输出写入图谱。返回 (新增条数, 合并/回血条数)。"""
    _replay_graph()
    if not lines:
        return 0, 0
    now = tick_clock.current_tick()
    added, merged = 0, 0
    with _file_lock:
        for raw_line in lines:
            norm = _normalize_line(raw_line)
            if not norm:
                continue
            line_now = _to_tick(norm.get("ts"), default=now)  # 统一时间戳格打底
            if norm["reversal"]:
                # _apply_reversal_line 内部已对未确认 persona 降级为普通低权线
                _, is_new = _apply_reversal_line(norm, line_now)
            else:
                _, is_new = _apply_normal_line(norm, line_now)
            if is_new:
                added += 1
            else:
                merged += 1
    return added, merged


# 兼容旧接口：旧三元组 → 新逻辑线（仅兼容保留，新流程不再使用）
def apply_triples(triples):
    lines = []
    for t in triples or []:
        if not isinstance(t, dict):
            continue
        subject = t.get("subject", "")
        predicate = t.get("predicate", "")
        modifier = t.get("modifier", "")
        emo = t.get("emotion_tag", "")
        src = t.get("source_ptr", "")
        if subject and predicate:
            lines.append({"from_anchor": subject, "to_anchor": predicate, "logic_type": "逻辑",
                          "content": f"{subject} {predicate}", "emotion_tag": emo, "source_ptr": src})
        if subject and modifier:
            lines.append({"from_anchor": subject, "to_anchor": modifier, "logic_type": "关系",
                          "content": f"{subject} {modifier}", "emotion_tag": emo, "source_ptr": src})
    added, merged = apply_memory_lines(lines)
    return added + merged


# ================= 窗口层（原文日志 + 摘要；保留旧地基） =================
def _empty_short_term():
    return {"logs": [], "next_seq": 1, "summary": "", "summary_chars": 0, "pending_retry": []}


def save_short_term(role: str, text: str, ts=None):
    """追加一条原文日志到短期窗口，返回 seq。

    短期窗口只保存 role + content 纯文本原文（seq/ts 仅用于滑窗与 tick 对齐）；
    不向 short_term 写入检索总结、思考链、权重或 JSON。
    """
    with _file_lock:
        data = _load(config.SHORT_TERM_FILE, _empty_short_term())
        for k, v in _empty_short_term().items():
            data.setdefault(k, v)
        seq = data.get("next_seq", 1)
        data["logs"].append({"seq": seq, "ts": _to_tick(ts, default=tick_clock.current_tick()),
                             "role": role, "content": text})
        data["next_seq"] = seq + 1
        _save_atomic(config.SHORT_TERM_FILE, data)
        return seq


def get_evicted():
    """返回待压缩的被挤出句子（优先重试 pending_retry）；无则 None。"""
    with _file_lock:
        data = _load(config.SHORT_TERM_FILE, _empty_short_term())
        if data.get("pending_retry"):
            return list(data["pending_retry"])
        logs = data.get("logs", [])
        if len(logs) > config.WINDOW_ORIGINAL_KEEP:
            return logs[:len(logs) - config.WINDOW_ORIGINAL_KEEP]
    return None


def _split_summary_sentences(text):
    return [s.strip() for s in re.split(r"(?<=[。！？!?；;\n])", str(text or "")) if s.strip()]


def _filter_traceable_summary(summary_piece, user_turns):
    """摘要只保留能在用户原话里找到依据的句子（同义组扩展也算）；器灵侧内容不得进摘要。"""
    if not str(summary_piece or "").strip():
        return ""
    user_blob = "\n".join(str(t or "") for t in (user_turns or []) if str(t or "").strip())
    if not user_blob:
        return ""
    min_ratio = float(getattr(config, "SUMMARY_MIN_USER_SUPPORT", 0.45))
    kept = []
    for sent in _split_summary_sentences(summary_piece):
        if source_trust.text_supported_by_user(sent, user_blob, min_ratio=min_ratio):
            kept.append(sent)
    return "".join(kept).strip()


def _fallback_user_summary(user_turns):
    """压缩结果全部不可追溯时的兑底：直接用用户原话拼摘要（只留尾部）。"""
    text = "；".join(str(t).strip() for t in (user_turns or []) if str(t or "").strip())
    max_chars = int(getattr(config, "SUMMARY_MAX_CHARS", 400))
    if len(text) > max_chars:
        text = text[-max_chars:]
    return text


def _topic_from_user_text(text):
    """从主人原话确定性地提取极短主题标签（不用模型，不引用器灵原句）。"""
    raw = str(text or "").strip()
    if not raw:
        return "主人上一句"
    max_chars = int(getattr(config, "ASSISTANT_TOPIC_MAX_CHARS", 24))
    segs = [s.strip() for s in re.split(r"[，。！？、；：,.!?;:\n]+", raw) if s.strip()]
    stop = {"对了", "嗯", "行", "好", "那个", "就是", "不过", "然后", "其实", "所以", "但是", "还有", "另外", "诶", "哦", "啊"}
    for seg in segs:
        s = re.sub(r"^(对了|嗯|行|好|那个|就是|不过|然后|其实|所以|但是|还有|另外)[，,、\s]*", "", seg).strip()
        if len(s) >= 2 and s not in stop:
            return s[:max_chars]
    return (segs[0][:max_chars] if segs else "主人上一句")


def commit_slide(evicted, summary_piece, ok):
    """
    窗口滑动结算：
    - ok=True：被挤出句已压进摘要 → 移出原文区，摘要追加。
               （注意：不再把摘要写进记忆 staging；长期记忆只从原文五格抽取。）
    - ok=False：禁止吞内容 → 原文保留并打“待重试”标记，下一轮再压。
    """
    with _file_lock:
        data = _load(config.SHORT_TERM_FILE, _empty_short_term())
        for k, v in _empty_short_term().items():
            data.setdefault(k, v)
        evicted_seqs = {e.get("seq") for e in evicted if isinstance(e, dict)}
        data["logs"] = [l for l in data.get("logs", []) if l.get("seq") not in evicted_seqs]
        data["pending_retry"] = [p for p in data.get("pending_retry", []) if p.get("seq") not in evicted_seqs]

        if ok:
            user_turns = [str(e.get("content") or "").strip() for e in (evicted or [])
                          if isinstance(e, dict) and e.get("role") == "user" and str(e.get("content") or "").strip()]
            piece = _filter_traceable_summary(summary_piece, user_turns)
            if not piece and user_turns:
                piece = _fallback_user_summary(user_turns)
            old_summary = str(data.get("summary", "") or "")
            merged_summary = (old_summary + "\n" + piece).strip("\n") if piece else old_summary
            max_chars = int(getattr(config, "SUMMARY_MAX_CHARS", 400))
            if len(merged_summary) > max_chars:
                merged_summary = merged_summary[-max_chars:]
            data["summary"] = merged_summary
            data["summary_chars"] = len(data["summary"])
            _save_atomic(config.SHORT_TERM_FILE, data)
        else:
            for e in evicted or []:
                if isinstance(e, dict):
                    item = dict(e)
                    item["retry_count"] = int(item.get("retry_count", 0)) + 1
                    item["retry_mark"] = "待重试"
                    data["pending_retry"].append(item)
            _save_atomic(config.SHORT_TERM_FILE, data)


def _window_context():
    with _file_lock:
        data = _load(config.SHORT_TERM_FILE, _empty_short_term())
        summary = data.get("summary", "")
        logs = data.get("logs", [])
        keep = int(getattr(config, "WINDOW_ORIGINAL_KEEP", 6))
        recent = logs[-keep:]
        filtered = []
        last_assistant_topic = None
        last_user_text = ""
        for l in recent:
            role = l.get("role")
            content = str(l.get("content") or "")
            if role == "user":
                last_user_text = content
                filtered.append(("user", content))
                last_assistant_topic = None
                continue
            # 器灵上一轮原句绝不回流：只用一个确定性主题标签表示“大概表达过什么”
            topic = _topic_from_user_text(last_user_text)
            if topic == last_assistant_topic:
                continue
            last_assistant_topic = topic
            filtered.append(("assistant_topic", topic))
        lines = [f"主人说：{content}" if kind == "user"
                 else f"你上轮大概表达了（主题标签，非原句、非事实）：{content}"
                 for kind, content in filtered]
    parts = []
    if summary:
        parts.append(f"【前段摘要】\n{summary}")
    parts.append("【近期原文】\n" + ("\n".join(lines) if lines else "无"))
    return "\n".join(parts)


def get_recent_logs(n=None):
    """返回最近 n 条原文日志（含 role/content/seq）。"""
    with _file_lock:
        data = _load(config.SHORT_TERM_FILE, _empty_short_term())
        logs = list(data.get("logs", []))
        if n is None:
            return logs
        return logs[-n:] if n > 0 else []


# ================= 记忆 staging（五格记忆格 → 攒批落长期图谱） =================
def _empty_staging():
    return {"items": [], "current_chars": 0}


def _staging_chars(items):
    return sum(len(json.dumps(it, ensure_ascii=False)) for it in items)


def _load_staging():
    raw = _load(config.STAGING_FILE, _empty_staging())
    if not isinstance(raw, dict):
        return _empty_staging()
    if isinstance(raw.get("items"), list):
        items = raw["items"]
        return {"items": items, "current_chars": _staging_chars(items)}
    # 旧格式只有 summaries：新版不再把摘要送进长期抽取，直接视为空队列
    return _empty_staging()


def append_memory_lines(lines):
    """记忆格抽取出的逻辑线进入 staging 缓冲（不直接扫盘写图谱）。"""
    if not lines:
        return 0
    with _file_lock:
        st = _load_staging()
        now = tick_clock.current_tick()
        for line in lines:
            if not isinstance(line, dict):
                continue
            item = dict(line)
            item.setdefault("ts", now)
            st["items"].append(item)
        st["current_chars"] = _staging_chars(st["items"])
        _save_atomic(config.STAGING_FILE, st)
        return len(st["items"])


def staging_ready():
    st = _load_staging()
    return (st["current_chars"] >= config.STAGING_MAX_CHARS
            or len(st["items"]) >= getattr(config, "STAGING_FLUSH_COUNT", 10 ** 9))


def get_staging_items():
    return _load_staging().get("items", [])


def clear_staging():
    with _file_lock:
        _save_atomic(config.STAGING_FILE, _empty_staging())


def flush_memory_staging(force=False):
    """攒够字数/条数 → 批量把 staging 逻辑线落进长期图谱。返回落图条数。"""
    with _file_lock:
        if not force and not staging_ready():
            return 0
        st = _load_staging()
        items = st.get("items", [])
        if not items:
            return 0
        added, merged = apply_memory_lines(items)
        _save_atomic(config.STAGING_FILE, _empty_staging())
        return added + merged


# ================= 检索：三层分（S1/S2/S3）+ 多逻辑线 + 情绪乘数 =================
def _best_path_score(start, query_terms, hops):
    """S2 路径分：从起点顺边爬，边权逐跳相乘，取最强路径。
    - 用 best_prod 记录到达每个节点的最大乘积，不因首次到达就丢弃后续更强路径。
    - 正向 adj[node] 只走 direction == "forward" 的边（nxt = to_anchor）。
    - 反向 rev_adj[node] 只走 direction == "reverse" 的边（nxt = from_anchor）。
    """
    best = 0.0
    frontier = deque([(start, 1.0, 0)])
    best_prod = {start: 1.0}
    rev_adj = _state.setdefault("rev_adj", {})
    while frontier:
        node, prod, depth = frontier.popleft()
        if depth >= hops:
            continue
        # 正向邻接
        for eid in _state["adj"].get(node, []):
            e = _state["edges"].get(eid)
            if not e or e.get("direction") != "forward":
                continue
            w = _current_weight(e)
            if w is None:
                continue
            nxt = e.get("to_anchor", "")
            np = prod * w
            if np <= best_prod.get(nxt, 0.0):
                continue
            best_prod[nxt] = np
            if nxt in query_terms:
                best = max(best, np)
            frontier.append((nxt, np, depth + 1))
        # 反向邻接
        for eid in rev_adj.get(node, []):
            e = _state["edges"].get(eid)
            if not e or e.get("direction") != "reverse":
                continue
            w = _current_weight(e)
            if w is None:
                continue
            nxt = e.get("from_anchor", "")
            np = prod * w
            if np <= best_prod.get(nxt, 0.0):
                continue
            best_prod[nxt] = np
            if nxt in query_terms:
                best = max(best, np)
            frontier.append((nxt, np, depth + 1))
    return best


def _emotion_multiplier_for_edge(e):
    """情绪乘数真正接入检索：按边上的情绪强度分档取 config.EMOTION_MULTIPLIER。"""
    level = e.get("emotion_intensity") or "轻微"
    try:
        return float(config.EMOTION_MULTIPLIER.get(level, 1.0))
    except Exception:
        return 1.0


def _matched_anchors(text):
    norm = normalize_text(text or "")
    if not norm:
        return []
    out = []
    for a in _state["anchors"].keys():
        if not a or a in out:
            continue
        aliases = _ALIAS_INDEX.get(a) or {a}
        if len(a) >= 2 and any(term and term in norm for term in aliases):
            out.append(a)
        elif len(a) == 1 and a in config.CORE_ANCHORS and a in norm:
            out.append(a)
    return out


def _text_terms(text):
    norm = normalize_text(text or "")
    if not norm:
        return []
    terms = []
    # 图中直接命中的锚点
    for a in _matched_anchors(norm):
        for x in _expand_synonyms(a):
            if x not in terms:
                terms.append(x)
    # 文本中出现但图中尚未建点的同义词
    for term, group in _ALIAS_INDEX.items():
        if term in norm:
            for x in group:
                if x not in terms:
                    terms.append(x)
    return terms


def retrieve_graph_sync(query_text, query_triplet=None, context_text="", heal=True, only_confirmed=False):
    """
    检索内核（同步）：
    - 输入：用户原话 + 短期窗口上下文（+ 可选 query_triplet 兼容旧调用）；不使用扩写稿。
    - 返回：{hits, edges, diagnosis, emotion}；只供记忆脑生成简短总结，不生成完整人格回复。
    - heal=False：只读查询（前台事实卡用），不触发命中回血/情绪回血等副作用。
    - only_confirmed=True：只保留 source_role==user / confirmed==True 的边（供事实卡，断回流）。
    """
    _replay_graph()
    with _file_lock:
        query_blob = f"{query_text or ''}\n{context_text or ''}"
        q_terms = []
        for t in (_text_terms(query_blob) + (list(query_triplet.values()) if isinstance(query_triplet, dict) else [])):
            t = normalize_text(t)
            if t and t not in q_terms:
                q_terms.append(t)

        hits = {}
        # S1 起点命中分
        for term in q_terms:
            if term in _state["anchors"]:
                a = _state["anchors"][term]
                s1 = 1.0 if a.get("type") == "entity" else float(config.FEELING_HIT_DISCOUNT)
                hits.setdefault(term, {"s1": 0.0, "s2": 0.0, "s3": 0.0})
                hits[term]["s1"] = max(hits[term]["s1"], s1)

        # S2 路径分
        term_set = set(q_terms)
        for start in list(hits.keys()):
            hits[start]["s2"] = _best_path_score(start, term_set, config.HOP_LIMIT)

        # S3 核心实体保底
        for term in q_terms:
            if term in config.CORE_ANCHORS or _state["anchors"].get(term, {}).get("is_core"):
                hits.setdefault(term, {"s1": 0.0, "s2": 0.0, "s3": 0.0})
                hits[term]["s3"] = 1.0

        results = []
        for anchor, sc in hits.items():
            total = _clamp_score(
                config.SCORE_W_S1 * sc["s1"] + config.SCORE_W_S2 * sc["s2"] + config.SCORE_W_S3 * sc["s3"])
            results.append({
                "anchor": anchor, "s1": sc["s1"], "s2": sc["s2"], "s3": sc["s3"], "score": total,
                "diagnosis": {"via": "s1" if sc["s1"] else ("s2" if sc["s2"] else "s3")},
            })

        # 按同义组聚合锚点分：组内 s1/s2/s3 取最大，不相加
        grouped = {}
        for r in results:
            gk = _anchor_group_key(r["anchor"])
            if gk not in grouped:
                grouped[gk] = dict(r)
            else:
                grouped[gk]["s1"] = max(grouped[gk]["s1"], r["s1"])
                grouped[gk]["s2"] = max(grouped[gk]["s2"], r["s2"])
                grouped[gk]["s3"] = max(grouped[gk]["s3"], r["s3"])
                if r["score"] > grouped[gk]["score"]:
                    grouped[gk]["anchor"] = r["anchor"]
                    grouped[gk]["diagnosis"] = r["diagnosis"]

        agg_results = []
        for sc in grouped.values():
            sc["score"] = _clamp_score(
                config.SCORE_W_S1 * sc["s1"] + config.SCORE_W_S2 * sc["s2"] + config.SCORE_W_S3 * sc["s3"])
            agg_results.append(sc)
        agg_results.sort(key=lambda x: x["score"], reverse=True)
        # 多样性上限：同一同义组最多占 2 个名额，防单个高频核心霸屏占满 top5
        top_hits = _select_diverse_hits(agg_results, limit=5, per_group_cap=2)

        # 收集 top_hits 同义组内全部真实锚点
        top_groups = {_anchor_group_key(h["anchor"]) for h in top_hits}
        hit_anchor_ids = {h["anchor"] for h in top_hits}
        for a in _state["anchors"].keys():
            if _anchor_group_key(a) in top_groups:
                hit_anchor_ids.add(a)

        edge_results = []
        if hit_anchor_ids:
            rev_adj = _state.setdefault("rev_adj", {})
            candidate_ids = []
            seen_candidates = set()
            for anchor in hit_anchor_ids:
                ids = list(_state["adj"].get(anchor, [])) + list(rev_adj.get(anchor, []))
                active_ids, pension_by_key = [], {}
                for eid in ids:
                    e = _state["edges"].get(eid)
                    if not e:
                        continue
                    if e.get("status") == "pension":
                        pk = (e.get("logic_type"), e.get("direction"))
                        pension_by_key.setdefault(pk, []).append(eid)
                    else:
                        active_ids.append(eid)
                for eid in active_ids:
                    if eid not in seen_candidates:
                        seen_candidates.add(eid)
                        candidate_ids.append(eid)
                # 单锚点养老边候选截断：每逻辑/方向最多带 3 条最近养老边
                for plist in pension_by_key.values():
                    plist.sort(key=lambda x: _to_tick(_state["edges"][x].get("last_active_time"), default=0), reverse=True)
                    for eid in plist[:3]:
                        if eid not in seen_candidates:
                            seen_candidates.add(eid)
                            candidate_ids.append(eid)

            grouped_edges = {}
            for eid in candidate_ids:
                e = _state["edges"].get(eid)
                if not e:
                    continue
                if e.get("from_anchor") not in hit_anchor_ids and e.get("to_anchor") not in hit_anchor_ids:
                    continue
                if only_confirmed and source_trust.source_filter_enabled() \
                        and not source_trust.is_trusted_record(e):
                    continue
                w = _current_weight(e)
                if w is None:
                    continue
                emo_mult = _emotion_multiplier_for_edge(e)
                fg = _anchor_group_key(e.get("from_anchor"))
                tg = _anchor_group_key(e.get("to_anchor"))
                matched_scores = [h["score"] for h in top_hits
                                  if _anchor_group_key(h["anchor"]) in (fg, tg)]
                base = float(w) * (1.0 + 0.5 * max(matched_scores or [0.0]))
                score = _clamp_score(base * emo_mult)
                ekey = (fg, tg, e.get("logic_type", "关系"), e.get("direction", "forward"))
                item = {
                    "edge_id": eid,
                    "from": e.get("from_anchor"),
                    "to": e.get("to_anchor"),
                    "logic_type": e.get("logic_type", "关系"),
                    "content": e.get("content", ""),
                    "status": e.get("status", "active"),
                    "weight": round(float(w), 4),
                    "emotion_tag": e.get("emotion_tag", ""),
                    "emotion_intensity": e.get("emotion_intensity", "轻微"),
                    "emotion_polarity": e.get("emotion_polarity", "neutral"),
                    "emotion_multiplier": emo_mult,
                    "score": round(score, 4),
                    "source_ptr": e.get("source_ptr", ""),
                    "source_role": e.get("source_role", source_trust.ROLE_PERSONA),
                    "confirmed": bool(e.get("confirmed", False)),
                    # trust 仅作诊断/预留回传，不参与检索打分（事实卡只放行 trusted 记录）
                    "trust": float(e.get("trust", source_trust.trust_for(e.get("source_role")))),
                    "origin_seq": list(e.get("origin_seq") or []),
                }
                if ekey not in grouped_edges or score > grouped_edges[ekey]["score"]:
                    grouped_edges[ekey] = item

            sorted_edges = sorted(grouped_edges.values(), key=lambda x: x["score"], reverse=True)
            # 多样性上限：同一同义组对/同一主体组最多占 2 条，防单个核心锚点占满 top5
            edge_results = _select_diverse_edges(sorted_edges, limit=5, per_group_cap=2)

        top_emo = next((e for e in edge_results if e.get("emotion_tag")), None)
        woken = []
        if heal:
            # 命中回血：只对 top 边续命/复活（boost=False，不额外加 raw），持久化按 1 tick 节流
            for er in edge_results[:3]:
                e = _state["edges"].get(er["edge_id"])
                if not e:
                    continue
                was_forgotten = _current_weight(e) is None
                prev_persist = _to_tick(e.get("last_persist_time") or e.get("created_at"), default=0)
                _wake(e, boost=False)
                new_last = _to_tick(e.get("last_active_time"), default=0)
                if was_forgotten or (new_last - prev_persist) >= 1:
                    _persist_edge(e)
                woken.append(er["edge_id"])

            # 情绪回血
            if top_emo:
                try:
                    import emotion_engine
                    emotion_engine.reward_on_hit(top_emo.get("emotion_tag"), top_emo.get("emotion_intensity") or "轻微")
                except Exception as exc:
                    print(f"[记忆世界] 命中情绪回血失败（忽略）：{exc}")

        return {
            "hits": top_hits,
            "edges": edge_results,
            "diagnosis": {"query_terms": q_terms, "graph_size": len(_state["edges"]), "woken": woken},
            "emotion": ({"tag": top_emo["emotion_tag"], "intensity": top_emo["emotion_intensity"],
                         "polarity": top_emo["emotion_polarity"]} if top_emo else None),
        }


def retrieve_memory_summary(query_text, context_text=""):
    """记忆脑短总结：只输出高权关系与情绪味道，不生成完整人格回复。"""
    graph = retrieve_graph_sync(query_text, query_triplet=None, context_text=context_text)
    edges = graph.get("edges", [])
    hits = graph.get("hits", [])
    lines = []
    for e in edges[:5]:
        pension = "·养老" if e.get("status") == "pension" else ""
        emo = ""
        if e.get("emotion_tag"):
            emo = f"，情绪：{e['emotion_tag']}/{e.get('emotion_intensity', '轻微')}" \
                  f"（×{e.get('emotion_multiplier', 1.0)}）"
        lines.append(f"[{e.get('logic_type', '关系')}{pension}] {e.get('from')} → {e.get('to')}："
                     f"{e.get('content', '')}（权 {e.get('weight')}，关联 {e.get('score')}{emo}）")
    summary_text = "【记忆世界 · 记忆脑短总结】\n" + "\n".join(lines) if lines else (
        ("【记忆世界 · 记忆脑短总结】\n命中锚点：" + "、".join(h["anchor"] for h in hits[:5])) if hits
        else "无相关记忆。")
    return {
        "summary_text": summary_text,
        "edges": edges,
        "hits": hits,
        "emotion": graph.get("emotion"),
        "diagnosis": graph.get("diagnosis", {}),
    }


async def retrieve_graph(query_text):
    """兼容旧异步接口。"""
    return retrieve_graph_sync(query_text)


async def retrieve_context(query_text):
    """兼容旧签名：返回 (recent_context, memory_summary_text)。"""
    summary = retrieve_memory_summary(query_text)
    return _window_context(), summary["summary_text"]


# ================= 代词兜底相关（不再强制截胡反问） =================
def get_graph_anchor_candidates(text, limit=None):
    """从图谱已知锚点里找出现在文本中的候选（供代词兜底提示）。"""
    _replay_graph()
    limit = limit or getattr(config, "PRONOUN_MAX_HINTS", 2)
    norm = normalize_text(text or "")
    found = []
    for anchor in _state["anchors"].keys():
        if not anchor or anchor in config.EMOTION_LABELS:
            continue
        if len(anchor) >= 2 and anchor in norm:
            found.append(anchor)
        if len(found) >= limit:
            break
    return found


# 旧云端 query 三元组缓存（仅兼容旧 verb_reverse_lookup，不再用于主检索）
def _cache_hit(text):
    with _cache_lock:
        key = hashlib.md5(text.encode("utf-8")).hexdigest()
        for shard in sorted(config.TRIPLET_CACHE_DIR.glob("triplet_cache_*.json")):
            data = _load(shard, {"entries": {}})
            if key in data.get("entries", {}):
                return data["entries"][key]["triplet"]
    return None


def _cache_put(text, triplet):
    with _cache_lock:
        config.TRIPLET_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        key = hashlib.md5(text.encode("utf-8")).hexdigest()
        shards = sorted(config.TRIPLET_CACHE_DIR.glob("triplet_cache_*.json"))
        target, data = None, None
        for shard in reversed(shards):
            d = _load(shard, {"entries": {}})
            if len(d.get("entries", {})) < config.TRIPLET_CACHE_SHARD_SIZE:
                target, data = shard, d
                break
        if target is None:
            target = config.TRIPLET_CACHE_DIR / f"triplet_cache_{len(shards) + 1:04d}.json"
            data = {"entries": {}}
        data.setdefault("entries", {})[key] = {"triplet": triplet, "ts": time.time()}
        _save_atomic(target, data)


def _parse_json(raw):
    try:
        return json.loads(raw)
    except Exception:
        pass
    try:
        s, e = raw.find("{"), raw.rfind("}")
        if s != -1 and e > s:
            return json.loads(raw[s:e + 1])
    except Exception:
        pass
    return {}


async def extract_query_triplet(text):
    cached = _cache_hit(text)
    if cached:
        return cached
    client = _get_cloud()
    if not client:
        return {}
    prompt = (f"从下面这句话提取三元组，只返回 JSON："
              f'{{"subject":"主体","predicate":"动作/关系","modifier":"修饰","emotion_tag":"情绪"}}\n{text}')
    try:
        resp = await client.chat.completions.create(
            model=config.CLOUD_FLASH_MODEL,
            messages=[{"role": "user", "content": prompt}],
            response_format={"type": "json_object"}, temperature=0.0)
        obj = _parse_json(resp.choices[0].message.content.strip())
        _cache_put(text, obj)
        return obj
    except Exception as e:
        print(f"[检索三元组] 失败：{e}")
        return {}


async def verb_reverse_lookup(query_text, query_triplet=None, recent_logs=None):
    """
    旧动词反查（兼容保留，仅作记忆兜底候选）：
    - 不再强制反问截胡：config.PRONOUN_ALLOW_FORCE_COUNTER_QUESTION=False（默认）时，counter_question 恒为空。
    - 返回候选与 hint，交由模型结合上下文自行判断或自然询问。
    """
    _replay_graph()
    qt = query_triplet or await extract_query_triplet(query_text)
    verb = normalize_text(qt.get("predicate", ""))
    recent_logs = recent_logs or []
    empty = {"candidates": [], "scores": [], "decision": "none", "hint": "",
             "counter_question": "", "verb": verb}
    if not verb:
        return empty
    subjects = _state["verb_index"].get(verb, [])
    if not subjects:
        return empty

    weights = {}
    for s in subjects:
        eid = _state["active_index"].get(f"{s}|{verb}|逻辑|forward")
        e = _state["edges"].get(eid) if eid else None
        w = _current_weight(e) if e else 0.0
        weights[s] = float(w) if w is not None else 0.0
    max_w = max(weights.values()) or 1.0
    recent_texts = [str(l.get("content", "")) for l in recent_logs[-config.PRONOUN_RECENT_N:]]

    scored = []
    for s in subjects:
        w_edge = weights[s] / max_w
        eid = _state["active_index"].get(f"{s}|{verb}|逻辑|forward")
        e = _state["edges"].get(eid) if eid else None
        raw = float(e.get("raw", 0.0)) if e else 0.0
        w_time = (weights[s] / raw) if raw else 0.0
        w_recent = 1.0 if any(s in t for t in recent_texts) else 0.0
        score = config.PRONOUN_W1 * w_edge + config.PRONOUN_W2 * w_time + config.PRONOUN_W3 * w_recent
        scored.append({"candidate": s, "score": round(score, 4),
                       "w_edge": round(w_edge, 4), "w_time": round(w_time, 4), "w_recent": w_recent})
    scored.sort(key=lambda x: x["score"], reverse=True)

    resolved = len(scored) == 1 or (scored[0]["score"] - scored[1]["score"] >= config.PRONOUN_MARGIN)
    decision = "resolved" if resolved else "ambiguous"
    hint = ""
    if not resolved and scored:
        names = [c["candidate"] for c in scored[:config.PRONOUN_MAX_HINTS]]
        hint = "可能指代：" + " / ".join(names)
    counter = ""
    if not resolved and getattr(config, "PRONOUN_ALLOW_FORCE_COUNTER_QUESTION", False):
        counter = "（反问）主人，你刚说的“它”，我拿不准是指哪个，能再指一下吗？"
    return {"candidates": scored, "scores": [s["score"] for s in scored],
            "decision": decision, "hint": hint, "counter_question": counter, "verb": verb}
