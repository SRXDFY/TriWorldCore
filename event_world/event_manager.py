# -*- coding: utf-8 -*-
"""
event_world/event_manager.py —— 事件世界 + 待办状态机

规则（不可违反）：
1. 事件总结、生命周期状态、起始/最近活跃时间；结束事件只养老降权，不删除历史。
2. 待办状态机：ongoing（进行中）/ suspend（搁置中）/ done（已完成）/ abandon（已放弃）。
3. 短期任务（kind="short"）超过 EVENT_SHORT_TASK_TTL_TICKS 个 tick 没有活动 →
   巡检自动清理（标 done + 权重 0.1 养老，不删历史）。
4. 长期任务（kind="long"）只要没人主动说结束，巡检绝不主动结束。
5. manual_modify（人工改过）/ whitelist / 摘要命中 EVENT_WHITELIST_SUMMARIES 的
   绝不自动清理。
6. 事件格先写短期缓冲 EVENT_BUFFER_FILE，攒够条数/字符数再批量合并进
   EVENT_HISTORY_FILE 与 TODO_TASKS_FILE（v2 结构，原子写 + 锁）。
7. 事件记录绑定当时情绪标签 / 强度 / 极性（来自情绪格）。

数据格式（v2）：
event_history.json: {"version": 2, "events": {event_id: {...}}}
todo_tasks.json:    {"version": 2, "todos": {todo_id: {...}}}
兼容旧格式：直接 {id: {...}}（读取时自动适配）。
"""
import json
import os
import re
import threading
import uuid
from pathlib import Path

import config
import source_trust
import tick_clock

LOCK = threading.RLock()


def _to_tick(value, default=None):
    if value is None:
        return int(tick_clock.current_tick() if default is None else default)
    try:
        v = float(value)
    except Exception:
        return int(tick_clock.current_tick() if default is None else default)
    if v > 100_000_000:  # 旧 Unix 秒时间戳，回退默认 tick
        return int(tick_clock.current_tick() if default is None else default)
    return max(0, int(v))


def _format_tick(ts):
    t = _to_tick(ts, default=tick_clock.current_tick())
    per_day = int(getattr(config, "TICKS_PER_DAY", 4))
    slots = ("上午", "下午", "晚上", "深夜")
    return f"第{t // per_day + 1}天{slots[t % per_day]}"


def _safe_int(value, default=0):
    try:
        return int(value)
    except Exception:
        return default


def _inquiry_allowed(rec, now):
    """待询问过滤：已关闭 / 超过最多次数 / 冷却中 → 不再输出提醒。"""
    if not isinstance(rec, dict):
        return False
    if not getattr(config, "ENABLE_REPEAT_GUARD", True):
        return True
    if bool(rec.get("inquiry_closed", False)):
        return False
    if _safe_int(rec.get("inquiry_count"), 0) >= int(getattr(config, "INQUIRY_MAX_TIMES", 2)):
        return False
    last = _safe_int(rec.get("last_inquiry_tick"), 0)
    cooldown = int(getattr(config, "INQUIRY_COOLDOWN_TICKS", 2))
    if last > 0 and (int(now) - last) < cooldown:
        return False
    return True


def _terminal_state_from_msg(user_msg):
    t = str(user_msg or "")
    rules = (
        (("喝完", "喝光", "喝掉"), "已喝完"),
        (("扔", "丢"), "已扔掉"),
        (("盖好", "盖上"), "已盖好"),
        (("收好", "收起来", "放好"), "已收好"),
        (("还了", "还回去", "归还"), "已归还"),
        (("修好", "搞定", "弄好", "处理"), "已处理完毕"),
    )
    for keys, state in rules:
        if any(k in t for k in keys):
            return state
    return "已处理完毕"


def _is_dismiss_msg(user_msg):
    t = str(user_msg or "")
    return any(k in t for k in ("知道了", "不用管", "不用问", "不用再问", "别问", "别再提", "别再问", "别管了", "没事了", "已经好了"))
# 模块级路径（测试/调用方会重定向这些变量，必须保留）
EVENT_FILE = config.EVENT_HISTORY_FILE
TODO_FILE = config.TODO_TASKS_FILE
BUFFER_FILE = config.EVENT_BUFFER_FILE
INSPECT_LOG_FILE = config.EVENT_INSPECT_LOG_FILE

ACTIVE_STATUSES = ("ongoing", "suspend")
NEGATIVE_EMOTIONS = set(config.NEGATIVE_EMOTIONS)
POSITIVE_EMOTIONS = set(config.POSITIVE_EMOTIONS)


# ================= 基础文件工具 =================
def _schema_version():
    return int(getattr(config, "EVENT_SCHEMA_VERSION", 2))


def _read_json(path, default):
    try:
        path = Path(path)
        if path.exists():
            with open(path, "r", encoding="utf-8-sig") as f:
                return json.load(f)
    except Exception as e:
        print(f"[事件世界] 读取失败 {path}: {e}")
    return default


def _atomic_write_json(path, data):
    """写临时文件 + os.replace 原子替换，避免半截文件。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


# ================= 情绪归一辅助 =================
def _intensity_label(value):
    levels = tuple(getattr(config, "EMOTION_INTENSITY_LEVELS", ("平淡", "轻微", "强烈", "极端")))
    s = str(value or "").strip()
    if s in levels:
        return s
    try:
        num = float(s)
    except (TypeError, ValueError):
        return levels[1] if len(levels) > 1 else "轻微"
    for threshold, label in getattr(config, "EMOTION_NUMERIC_THRESHOLDS", ()):
        if num < threshold:
            return label
    return levels[-1] if levels else "极端"


def _normalize_emotion(rec):
    """统一成 {"tag", "intensity", "polarity"}，兼容嵌套 emotion 与顶层平铺字段。"""
    if not isinstance(rec, dict):
        rec = {}
    nested = rec.get("emotion") if isinstance(rec.get("emotion"), dict) else {}
    tag = str(rec.get("emotion_tag") or nested.get("tag") or "").strip()
    labels = list(getattr(config, "EMOTION_LABELS", []))
    if tag not in labels:
        tag = "平静" if "平静" in labels or not labels else labels[0]
    intensity = _intensity_label(
        rec.get("emotion_intensity") or nested.get("intensity") or "轻微")
    polarity = str(rec.get("emotion_polarity") or nested.get("polarity") or "").strip()
    if polarity not in ("positive", "negative", "neutral"):
        if tag in NEGATIVE_EMOTIONS:
            polarity = "negative"
        elif tag in POSITIVE_EMOTIONS:
            polarity = "positive"
        else:
            polarity = "neutral"
    return {"tag": tag, "intensity": intensity, "polarity": polarity}


def _is_whitelisted_summary(summary):
    s = str(summary or "")
    words = getattr(config, "EVENT_WHITELIST_SUMMARIES", []) or []
    if isinstance(words, str):
        words = [words]
    return any(str(w) and str(w) in s for w in words)


# ================= 旧格式兼容读取 =================
def _extract_map(raw, primary, aliases=()):
    """从 v2 / 旧格式 / 列表中抽取 id->dict 映射。"""
    if isinstance(raw, dict):
        if isinstance(raw.get(primary), dict):
            return raw[primary]
        for alias in aliases:
            if isinstance(raw.get(alias), dict):
                return raw[alias]
        if isinstance(raw.get(primary), list):
            return _list_to_map(raw[primary])
        return {k: v for k, v in raw.items() if isinstance(v, dict)}
    if isinstance(raw, list):
        return _list_to_map(raw)
    return {}


def _list_to_map(items):
    out = {}
    for i, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        key = item.get("event_id") or item.get("todo_id") or item.get("id") or str(i)
        out[str(key)] = item
    return out


def _normalize_event_fields(eid, ev):
    if not isinstance(ev, dict):
        return None
    now = tick_clock.current_tick()
    status = str(ev.get("status") or "ongoing")
    kind = ev.get("kind")
    if kind not in config.EVENT_KINDS:
        kind = "long" if status in ACTIVE_STATUSES else "short"
    start_ts = _to_tick(ev.get("start_ts") or ev.get("created_ts") or ev.get("ts"), default=now)
    last_active = _to_tick(ev.get("last_active_ts") or ev.get("ts"), default=start_ts)
    weight = ev.get("weight")
    try:
        weight = float(weight)
    except (TypeError, ValueError):
        weight = 1.0 if status in ACTIVE_STATUSES else float(getattr(config, "PENSION_WEIGHT", 0.1))
    emo = _normalize_emotion(ev)
    source_ptr = str(ev.get("source_ptr") or "")
    source_role = str(ev.get("source_role") or "").strip().lower()
    if source_role not in source_trust.VALID_ROLES:
        source_role = source_trust.resolve_legacy_role(source_ptr)
    source_role = source_trust.normalize_role(source_role)
    if "confirmed" in ev and ev.get("confirmed") is not None:
        confirmed = bool(ev.get("confirmed"))
    else:
        confirmed = source_role == source_trust.ROLE_USER
    try:
        trust = float(ev.get("trust", source_trust.trust_for(source_role, confirmed)))
    except Exception:
        trust = source_trust.trust_for(source_role, confirmed)
    return {
        "event_id": ev.get("event_id") or eid,
        "summary": str(ev.get("summary") or ev.get("event") or ev.get("content") or ""),
        "summary_variants": [str(v) for v in (ev.get("summary_variants") or []) if str(v or "").strip()],
        "subject_anchors": _norm_anchor_list(ev.get("subject_anchors")),
        "kind": kind,
        "status": status,
        "start_ts": start_ts,
        "last_active_ts": last_active,
        "end_ts": ev.get("end_ts"),
        "weight": weight,
        "manual_modify": bool(ev.get("manual_modify", False)),
        "whitelist": bool(ev.get("whitelist", False)) or _is_whitelisted_summary(ev.get("summary", "")),
        "emotion": emo,
        "source_ptr": source_ptr,
        "source_role": source_role,
        "confirmed": confirmed,
        "trust": trust,
        "origin_seq": source_trust.parse_origin_seq(ev.get("origin_seq")) or source_trust.parse_origin_seq(source_ptr),
        "pending_question": bool(ev.get("pending_question", False)),
        "inquiry_count": _safe_int(ev.get("inquiry_count"), 0),
        "inquiry_closed": bool(ev.get("inquiry_closed", False)),
        "last_inquiry_tick": _safe_int(ev.get("last_inquiry_tick"), 0),
    }


def _normalize_todo_fields(tid, td):
    if not isinstance(td, dict):
        return None
    now = tick_clock.current_tick()
    status = str(td.get("status") or "ongoing")
    kind = td.get("kind")
    if kind not in config.EVENT_KINDS:
        kind = "long" if status in ACTIVE_STATUSES else "short"
    created = _to_tick(td.get("created_ts") or td.get("ts"), default=now)
    last_active = _to_tick(td.get("last_active_ts") or td.get("ts"), default=created)
    try:
        query_count = int(td.get("query_count", 0))
    except (TypeError, ValueError):
        query_count = 0
    todo_role = source_trust.normalize_role(td.get("source_role"), default=source_trust.ROLE_USER)
    ndeclared = td.get("confirmed")
    todo_confirmed = bool(ndeclared) if ndeclared is not None else (todo_role == source_trust.ROLE_USER)
    return {
        "todo_id": td.get("todo_id") or tid,
        "event_id": td.get("event_id") or "",
        "status": status,
        "kind": kind,
        "created_ts": created,
        "last_active_ts": last_active,
        "manual_modify": bool(td.get("manual_modify", False)),
        "whitelist": bool(td.get("whitelist", False)),
        "query_count": query_count,
        "source_role": todo_role,
        "confirmed": todo_confirmed,
        "trust": float(td.get("trust", source_trust.trust_for(todo_role, todo_confirmed))),
        "source_ptr": str(td.get("source_ptr") or ""),
        "origin_seq": source_trust.parse_origin_seq(td.get("origin_seq")) or source_trust.parse_origin_seq(td.get("source_ptr")),
        "inquiry_count": _safe_int(td.get("inquiry_count"), 0),
        "inquiry_closed": bool(td.get("inquiry_closed", False)),
        "last_inquiry_tick": _safe_int(td.get("last_inquiry_tick"), 0),
    }


def _normalize_events(raw):
    src = _extract_map(raw, "events", ("history", "event_history"))
    events = {}
    for eid, ev in src.items():
        norm = _normalize_event_fields(str(eid), ev)
        if norm is not None:
            events[str(eid)] = norm
    return {"version": _schema_version(), "events": events}


def _normalize_todos(raw):
    src = _extract_map(raw, "todos", ("tasks", "todo_tasks", "history"))
    todos = {}
    for tid, td in src.items():
        norm = _normalize_todo_fields(str(tid), td)
        if norm is not None:
            todos[str(tid)] = norm
    return {"version": _schema_version(), "todos": todos}


def _load_all():
    with LOCK:
        events = _normalize_events(_read_json(EVENT_FILE, None))
        todos = _normalize_todos(_read_json(TODO_FILE, None))
        return events, todos


def _save_all(events, todos):
    with LOCK:
        events = events if isinstance(events, dict) else {"version": _schema_version(), "events": {}}
        todos = todos if isinstance(todos, dict) else {"version": _schema_version(), "todos": {}}
        events["version"] = _schema_version()
        todos["version"] = _schema_version()
        events.setdefault("events", {})
        todos.setdefault("todos", {})
        _atomic_write_json(EVENT_FILE, events)
        _atomic_write_json(TODO_FILE, todos)


def _append_buffer(record):
    path = Path(BUFFER_FILE)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
        f.flush()


def _read_buffer():
    path = Path(BUFFER_FILE)
    if not path.exists():
        return [], 0
    records, chars = [], 0
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                chars += len(line)
                try:
                    obj = json.loads(line)
                    if isinstance(obj, dict):
                        records.append(obj)
                except Exception:
                    # 坏行跳过，不阻塞其他记录
                    continue
    except Exception as e:
        print(f"[事件世界] 读取缓冲失败 {path}: {e}")
        return [], 0
    return records, chars


def _clear_buffer():
    """原子清空缓冲：先写临时空文件再 os.replace。"""
    path = Path(BUFFER_FILE)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".clear.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("")
            f.flush()
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _append_inspect_log(record):
    try:
        path = Path(INSPECT_LOG_FILE)
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
            f.flush()
    except Exception as e:
        print(f"[事件世界] 写巡检日志失败：{e}")


# ================= 核心接口 1：写入短期缓冲（五格事件格入口） =================
def write_event_grid(record):
    """写入一条事件格记录到短期缓冲；不直接写长期。"""
    if not isinstance(record, dict):
        return False
    summary = str(record.get("summary") or "").strip()
    if not summary:
        return False
    kind = record.get("kind") if record.get("kind") in config.EVENT_KINDS else "short"
    status = record.get("status") if record.get("status") in config.TODO_STATUSES else None
    if status is None:
        status = "done" if record.get("done") else "ongoing"
    emo = _normalize_emotion(record)
    ts = _to_tick(record.get("ts"), default=tick_clock.current_tick())
    source_ptr = str(record.get("source_ptr") or "")
    source_role = source_trust.normalize_role(
        record.get("source_role"), default=source_trust.resolve_legacy_role(source_ptr))
    confirmed_raw = record.get("confirmed")
    confirmed = bool(confirmed_raw) if confirmed_raw is not None else (source_role == source_trust.ROLE_USER)
    if confirmed and source_role != source_trust.ROLE_USER:
        source_role = source_trust.ROLE_USER
    item = {
        "op": "grid",
        "summary": summary,
        "kind": kind,
        "status": status,
        "ts": ts,
        "source_ptr": source_ptr,
        "source_role": source_role,
        "confirmed": confirmed,
        "trust": source_trust.trust_for(source_role, confirmed),
        "origin_seq": source_trust.parse_origin_seq(record.get("origin_seq")) or source_trust.parse_origin_seq(source_ptr),
        "emotion_tag": emo["tag"],
        "emotion_intensity": emo["intensity"],
        "emotion_polarity": emo["polarity"],
        "manual_modify": bool(record.get("manual_modify", False)),
        "whitelist": bool(record.get("whitelist", False)) or _is_whitelisted_summary(summary),
        "target_event_id": str(record.get("target_event_id") or "").strip(),
        "subject_anchors": _norm_anchor_list(record.get("subject_anchors")),
    }
    with LOCK:
        try:
            _append_buffer(item)
        except Exception as e:
            print(f"[事件世界] 写入缓冲失败：{e}")
            return False
    return True


def buffer_ready():
    """缓冲是否达到落长期阈值（条数或字符数）。"""
    with LOCK:
        records, chars = _read_buffer()
        return (len(records) >= int(getattr(config, "EVENT_BUFFER_FLUSH_COUNT", 10))
                or chars >= int(getattr(config, "EVENT_BUFFER_FLUSH_CHARS", 800)))


def _event_match_text(ev):
    """检索匹配用：原摘要 + 同事件摘要变体 + 核心实体锚点（锚点只用于匹配，不直接展示）。"""
    if not isinstance(ev, dict):
        return ""
    parts = [str(ev.get("summary") or "")]
    parts.extend(str(v) for v in (ev.get("summary_variants") or []) if v)
    parts.extend(str(a) for a in (ev.get("subject_anchors") or []) if a)
    return " ".join(p for p in parts if p)


def _norm_anchor_list(values):
    """规范化事件核心实体锚点：保序去重、过滤过长/空/整句。"""
    if isinstance(values, str):
        values = [values]
    out, seen = [], set()
    for v in (values or []):
        s = str(v or "").strip().strip("，,。；;：:")
        if not s or len(s) > 16:
            continue
        key = source_trust._norm_text(s)
        if key and key not in seen:
            seen.add(key)
            out.append(s)
    return out


def _anchor_same(a, b):
    a, b = source_trust._norm_text(a), source_trust._norm_text(b)
    if not a or not b:
        return False
    return a == b or (len(a) >= 2 and len(b) >= 2 and (a in b or b in a))


def _anchor_relation(old_anchors, new_anchors):
    """返回 'compatible' / 'incompatible' / 'unknown'。
    第一个锚点约定为动作主体，其后为关键对象；只共享主体（如老张）不算同一事件。
    """
    old = _norm_anchor_list(old_anchors)
    new = _norm_anchor_list(new_anchors)
    if not old or not new:
        return "unknown"
    if not _anchor_same(old[0], new[0]):
        return "incompatible"
    old_obj, new_obj = old[1:], new[1:]
    if old_obj and new_obj:
        if any(_anchor_same(a, b) for a in old_obj for b in new_obj):
            return "compatible"
        return "incompatible"
    if not old_obj and not new_obj:
        return "compatible"
    return "incompatible"


def _merge_anchor_lists(existing, incoming):
    out = _norm_anchor_list(existing)
    for a in _norm_anchor_list(incoming):
        if not any(_anchor_same(a, b) for b in out):
            out.append(a)
    return out


def _summary_variants(ev):
    out = []
    for v in (ev.get("summary_variants") or []):
        v = str(v or "").strip()
        if v and v not in out:
            out.append(v)
    return out


def _overlap_ratio(a_tokens, b_tokens):
    """关键词重合率（重合数 / 较短侧词数），比双向子串包含更不容易把不同事件并成一条。"""
    if not a_tokens or not b_tokens:
        return 0.0
    return len(a_tokens & b_tokens) / float(min(len(a_tokens), len(b_tokens)))


def _find_similar_active_event(events_map, summary, subject_anchors=None):
    """同事件判定：摘要/变体完全相同，或关键词重合率达阈值；锚点不相容绝不合并；
    旧事件缺锚点时采用更保守的 0.85 重合率，避免“等待老张返回”吸收还书事件。"""
    s = str(summary or "").strip()
    if not s:
        return None
    s_tokens = _tokens(s)
    threshold = float(getattr(config, "EVENT_DEDUP_OVERLAP_RATIO", 0.6))
    max_variants = int(getattr(config, "EVENT_MAX_SUMMARY_VARIANTS", 3))
    best_ratio, best_eid = 0.0, None
    for eid, ev in events_map.items():
        if not isinstance(ev, dict):
            continue
        if ev.get("status") not in ACTIVE_STATUSES:
            continue
        old = str(ev.get("summary") or "").strip()
        if not old:
            continue
        variants = _summary_variants(ev)
        relation = _anchor_relation(ev.get("subject_anchors"), subject_anchors)
        if relation == "incompatible":
            continue
        if s == old or s in variants:
            return eid
        if len(variants) >= max_variants:
            continue
        ratio = max(_overlap_ratio(s_tokens, _tokens(t)) for t in ([old] + variants))
        eff_threshold = 0.85 if relation == "unknown" else threshold
        if ratio >= eff_threshold and ratio > best_ratio:
            best_ratio, best_eid = ratio, eid
    return best_eid


def _linked_todos(todos_map, event_id):
    return [td for td in todos_map.values()
            if isinstance(td, dict) and td.get("event_id") == event_id]


def _new_todo(event_id, status, kind, ts, manual, whitelist,
              source_role=source_trust.ROLE_USER, confirmed=True, trust=None,
              source_ptr="", origin_seq=None):
    tid = uuid.uuid4().hex[:8]
    try:
        trust_val = float(trust) if trust is not None else source_trust.trust_for(source_role, confirmed)
    except Exception:
        trust_val = source_trust.trust_for(source_role, confirmed)
    return tid, {
        "todo_id": tid,
        "event_id": event_id,
        "status": status,
        "kind": kind,
        "created_ts": ts,
        "last_active_ts": ts,
        "manual_modify": bool(manual),
        "whitelist": bool(whitelist),
        "query_count": 0,
        "source_role": source_role,
        "confirmed": bool(confirmed),
        "trust": trust_val,
        "source_ptr": source_ptr,
        "origin_seq": list(origin_seq or []),
        "inquiry_count": 0,
        "inquiry_closed": False,
        "last_inquiry_tick": 0,
    }


def _merge_event_record(events, todos, rec):
    """把一条事件格记录合并进 event_history / todo_tasks。返回合并条数（0/1）。
    来源保护：
    - 未确认 persona 不得覆盖已确认事件状态，不得触发 done/abandon/降权，不得新建待办/事实事件；
    - 未确认 persona 只以低权未确认记录存在（pending_question=True），永不进事实卡；
    - 用户侧（user / confirmed）来源遇到未确认旧事件时升级为 confirmed。
    """
    events_map = events.setdefault("events", {})
    todos_map = todos.setdefault("todos", {})
    summary = str(rec.get("summary") or "").strip()
    if not summary:
        return 0
    ts = _to_tick(rec.get("ts"), default=tick_clock.current_tick())
    kind = rec.get("kind") if rec.get("kind") in config.EVENT_KINDS else "short"
    status = rec.get("status") if rec.get("status") in config.TODO_STATUSES else "ongoing"
    emo = _normalize_emotion(rec)
    manual = bool(rec.get("manual_modify", False))
    whitelist = bool(rec.get("whitelist", False)) or _is_whitelisted_summary(summary)
    source_ptr = str(rec.get("source_ptr") or "")
    source_role = source_trust.normalize_role(
        rec.get("source_role"), default=source_trust.resolve_legacy_role(source_ptr))
    confirmed_raw = rec.get("confirmed")
    confirmed = bool(confirmed_raw) if confirmed_raw is not None else (source_role == source_trust.ROLE_USER)
    trusted = source_role == source_trust.ROLE_USER or confirmed
    if trusted:
        source_role, confirmed = source_trust.ROLE_USER, True
    trust = source_trust.trust_for(source_role, confirmed)
    origin_seq = source_trust.parse_origin_seq(rec.get("origin_seq")) or source_trust.parse_origin_seq(source_ptr)

    target_event_id = str(rec.get("target_event_id") or "").strip()
    anchors = _norm_anchor_list(rec.get("subject_anchors"))
    eid = None
    if target_event_id and target_event_id in events_map:
        target = events_map.get(target_event_id)
        if isinstance(target, dict) and _anchor_relation(target.get("subject_anchors"), anchors) == "compatible":
            eid = target_event_id
    if not eid:
        eid = _find_similar_active_event(events_map, summary, subject_anchors=anchors)

    def _remember_anchors(ev):
        merged = _merge_anchor_lists(ev.get("subject_anchors"), anchors)
        if merged:
            ev["subject_anchors"] = merged

    def _remember_summary(ev):
        """合并时保留原摘要不覆盖，新说法只记入变体（有上限）。"""
        if not summary or summary == str(ev.get("summary") or "").strip():
            return
        variants = _summary_variants(ev)
        if summary not in variants:
            variants.append(summary)
        cap = int(getattr(config, "EVENT_MAX_SUMMARY_VARIANTS", 3))
        if variants:
            ev["summary_variants"] = variants[-cap:]

    if eid:
        ev = events_map[eid]
        ev_trusted = source_trust.is_trusted_record(ev)
        if not trusted and ev_trusted:
            # 未确认 persona：不覆盖已确认事件（含状态机/降权/摘要）
            return 0
        if not trusted:
            # 未确认 persona 更新未确认事件：只刷新活跃时间/情绪，不触发状态机结束与降权
            ev["last_active_ts"] = max(_to_tick(ev.get("last_active_ts"), default=0), ts)
            ev["emotion"] = emo
            if source_ptr:
                ev["source_ptr"] = source_ptr
            ev["source_role"] = source_trust.ROLE_PERSONA
            ev["confirmed"] = False
            ev["trust"] = trust
            ev["pending_question"] = True
            if origin_seq:
                ev["origin_seq"] = source_trust.merge_origin_seq(ev.get("origin_seq"), origin_seq)
            _remember_summary(ev)
            _remember_anchors(ev)
            return 1
        # 可信用户侧记录：正常合并；若旧事件是未确认记录则升级
        ev["last_active_ts"] = max(_to_tick(ev.get("last_active_ts"), default=0), ts)
        ev["start_ts"] = min(_to_tick(ev.get("start_ts"), default=ts), ts)
        if status in ("done", "abandon"):
            ev["status"] = status
            ev["end_ts"] = ts
            ev["weight"] = float(getattr(config, "PENSION_WEIGHT", 0.1))
            ev["inquiry_closed"] = True
        elif status == "suspend" and ev.get("status") in ACTIVE_STATUSES:
            ev["status"] = "suspend"
        if kind == "long":
            ev["kind"] = "long"
        ev["manual_modify"] = bool(ev.get("manual_modify")) or manual
        ev["whitelist"] = bool(ev.get("whitelist")) or whitelist
        ev["emotion"] = emo
        if source_ptr:
            ev["source_ptr"] = source_ptr
        if origin_seq:
            ev["origin_seq"] = source_trust.merge_origin_seq(ev.get("origin_seq"), origin_seq)
        _remember_summary(ev)
        _remember_anchors(ev)
        if not ev_trusted:
            ev["source_role"] = source_trust.ROLE_USER
            ev["confirmed"] = True
            ev["trust"] = source_trust.trust_for(source_trust.ROLE_USER, True)
            ev["pending_question"] = False

        linked = _linked_todos(todos_map, eid)
        for td in linked:
            td["last_active_ts"] = max(_to_tick(td.get("last_active_ts"), default=0), ts)
            td["manual_modify"] = bool(td.get("manual_modify")) or manual
            td["whitelist"] = bool(td.get("whitelist")) or whitelist
            if kind == "long":
                td["kind"] = "long"
            if status in ("done", "abandon", "suspend"):
                td["status"] = status
            if status in ("done", "abandon"):
                td["inquiry_closed"] = True
            if not source_trust.is_trusted_record(td):
                td["source_role"] = source_trust.ROLE_USER
                td["confirmed"] = True
                td["trust"] = source_trust.trust_for(source_trust.ROLE_USER, True)
        if not linked and ev.get("status") in ACTIVE_STATUSES:
            tid, todo = _new_todo(eid, ev.get("status"), ev.get("kind", kind), ts, manual, whitelist,
                                  source_role=source_trust.ROLE_USER, confirmed=True,
                                  trust=source_trust.trust_for(source_trust.ROLE_USER, True),
                                  source_ptr=ev.get("source_ptr", ""), origin_seq=origin_seq)
            todos_map[tid] = todo
        return 1

    new_eid = uuid.uuid4().hex[:8]
    while new_eid in events_map:
        new_eid = uuid.uuid4().hex[:8]
    active = status in ACTIVE_STATUSES
    ev = {
        "event_id": new_eid,
        "summary": summary,
        "kind": kind,
        "status": status,
        "start_ts": ts,
        "last_active_ts": ts,
        "end_ts": ts if status in ("done", "abandon") else None,
        "weight": (1.0 if active else float(getattr(config, "PENSION_WEIGHT", 0.1))) if trusted else trust,
        "manual_modify": manual,
        "whitelist": whitelist,
        "emotion": emo,
        "source_ptr": source_ptr,
        "source_role": source_role,
        "confirmed": bool(confirmed),
        "trust": trust,
        "origin_seq": origin_seq,
        "subject_anchors": anchors,
        "pending_question": not trusted,
        "inquiry_count": _safe_int(rec.get("inquiry_count"), 0),
        "inquiry_closed": bool(trusted and status in ("done", "abandon")) or bool(rec.get("inquiry_closed", False)),
        "last_inquiry_tick": _safe_int(rec.get("last_inquiry_tick"), 0),
    }
    events_map[new_eid] = ev
    # 未确认 persona 不新建待办（不驱动状态机）；只保留低权未确认事件记录（不进事实卡）
    if active and trusted:
        tid, todo = _new_todo(new_eid, status, kind, ts, manual, whitelist,
                              source_role=source_role, confirmed=confirmed, trust=trust,
                              source_ptr=source_ptr, origin_seq=origin_seq)
        todos_map[tid] = todo
    return 1


def flush_event_buffer(force=False):
    """把事件短期缓冲批量合并进 event_history / todo_tasks，原子替换后清空缓冲。返回合并条数。"""
    with LOCK:
        records, chars = _read_buffer()
        if not records:
            return 0
        ready = (len(records) >= int(getattr(config, "EVENT_BUFFER_FLUSH_COUNT", 10))
                 or chars >= int(getattr(config, "EVENT_BUFFER_FLUSH_CHARS", 800)))
        if not force and not ready:
            return 0
        events, todos = _load_all()
        merged = 0
        for rec in records:
            if not isinstance(rec, dict):
                continue
            if rec.get("op", "grid") != "grid":
                continue
            merged += _merge_event_record(events, todos, rec)
        if merged:
            _save_all(events, todos)
        _clear_buffer()
        return merged


def flush_if_ready():
    return flush_event_buffer(force=False)


# ================= 兼容旧接口 =================
def create_or_update_event(summary: str, is_ongoing: bool = True, kind: str = "short",
                           emotion: dict = None, manual_modify: bool = False,
                           whitelist: bool = False):
    """兼容旧签名：转成事件格写入短期缓冲，达阈值批量落长期。"""
    rec = {
        "summary": summary,
        "kind": kind,
        "status": "ongoing" if is_ongoing else "done",
        "manual_modify": manual_modify,
        "whitelist": whitelist,
    }
    if isinstance(emotion, dict):
        rec.update({
            "emotion_tag": emotion.get("tag"),
            "emotion_intensity": emotion.get("intensity"),
            "emotion_polarity": emotion.get("polarity"),
        })
    write_event_grid(rec)
    flush_if_ready()
    return ""


# ================= 核心接口 2：输出侧（逻辑脑检索，只出简短总结） =================
def _tokens(text):
    """轻量关键词切分：英文/数字词 + 连续中文，再补中文二元组。"""
    text = str(text or "")
    raw = re.findall(r"[A-Za-z0-9_]{2,}|[\u4e00-\u9fff]{2,}", text)
    tokens = set(raw)
    for seg in re.findall(r"[\u4e00-\u9fff]{2,}", text):
        for i in range(len(seg) - 1):
            tokens.add(seg[i:i + 2])
    return {t for t in tokens if len(t) >= 2}


def _match_event(summary, context_text="", keywords=None):
    tokens = set()
    if keywords:
        if isinstance(keywords, str):
            keywords = [keywords]
        tokens.update(str(k) for k in keywords if k and len(str(k)) >= 2)
    tokens |= _tokens(context_text)
    if not tokens:
        return True
    s = str(summary or "")
    return any(tok in s for tok in tokens)


def get_matched_active_events(context_text="", keywords=None, limit=3, only_confirmed=False,
                             include_done=False, done_within_ticks=None):
    """返回匹配的活跃事件记录（每条必带 emotion 字典），供逻辑脑短总结与情绪回血使用。
    only_confirmed=True：只返回 source_role==user / confirmed==True 的事件（供事实卡）。
    include_done=True：同时召回近期已完成/放弃事件（供事实卡回忆“钥匙还了吗”类问题）。"""
    events, todos = _load_all()
    events_map = events.get("events", {})
    todos_map = todos.get("todos", {})
    now = tick_clock.current_tick()
    linked_by_event = {}
    for todo in todos_map.values():
        if not isinstance(todo, dict):
            continue
        eid = todo.get("event_id")
        if eid:
            linked_by_event.setdefault(eid, []).append(todo)

    matched = []
    for eid, ev in events_map.items():
        if not isinstance(ev, dict):
            continue
        status = ev.get("status")
        if status not in ACTIVE_STATUSES:
            if not include_done or status not in ("done", "abandon"):
                continue
            if done_within_ticks is not None:
                last_ts = _to_tick(ev.get("last_active_ts") or ev.get("end_ts") or ev.get("start_ts"), default=0)
                if (now - last_ts) > float(done_within_ticks):
                    continue
        if only_confirmed and source_trust.source_filter_enabled() \
                and not source_trust.is_trusted_record(ev):
            continue
        linked = linked_by_event.get(eid) or []
        if status in ACTIVE_STATUSES and linked and not any(td.get("status") in ACTIVE_STATUSES for td in linked):
            continue  # 待办已结束，事件不再算活跃
        if not _match_event(_event_match_text(ev), context_text, keywords):
            continue
        item = dict(ev)
        item["event_id"] = ev.get("event_id") or eid
        item["emotion"] = _normalize_emotion(ev)
        if linked:
            item["todo_id"] = linked[0].get("todo_id") or ""
        matched.append(item)

    matched.sort(key=lambda e: _to_tick(e.get("last_active_ts") or e.get("start_ts"), default=0), reverse=True)
    if limit is None:
        return matched
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        limit = 3
    if limit <= 0:
        return []
    return matched[:limit]


def get_events_for_extraction(limit=20):
    """给批量五格提取用的当前/最近事件列表（含近期 done，便于模型把“归还钥匙”更新到旧事件）。"""
    events, _ = _load_all()
    events_map = events.get("events", {})
    now = tick_clock.current_tick()
    recall = float(getattr(config, "EVENT_DONE_RECALL_TICKS", 40))
    rows = []
    for eid, ev in events_map.items():
        if not isinstance(ev, dict):
            continue
        status = ev.get("status")
        last_ts = _to_tick(ev.get("last_active_ts") or ev.get("end_ts") or ev.get("start_ts"), default=0)
        if status not in ACTIVE_STATUSES:
            if status not in ("done", "abandon") or (now - last_ts) > recall:
                continue
        rows.append({
            "event_id": ev.get("event_id") or eid,
            "summary": ev.get("summary", ""),
            "summary_variants": list(ev.get("summary_variants") or []),
            "subject_anchors": list(ev.get("subject_anchors") or []),
            "status": status,
            "kind": ev.get("kind", "short"),
            "last_active_ts": last_ts,
        })
    rows.sort(key=lambda x: x.get("last_active_ts") or 0, reverse=True)
    try:
        limit = int(limit)
    except Exception:
        limit = 20
    return rows[:max(0, limit)]


def query_events(context_text="", keywords=None, limit=8, only_confirmed=False):
    """返回活跃事件简短总结（带状态/类型/情绪）；没有则返回“无相关活跃事件。”。"""
    matched = get_matched_active_events(context_text=context_text, keywords=keywords, limit=limit,
                                        only_confirmed=only_confirmed)
    if not matched:
        return "无相关活跃事件。"
    now = tick_clock.current_tick()
    status_cn = {"ongoing": "进行中", "suspend": "搁置中", "done": "已完成", "abandon": "已放弃"}
    ttl_ticks = float(getattr(config, "EVENT_SHORT_TASK_TTL_TICKS", 6))
    tick_hours = float(getattr(config, "TICK_HOURS", 6))
    results, inquiry_prompts = [], []
    for ev in matched:
        kind_cn = "长期" if ev.get("kind") == "long" else "短期"
        emo = ev.get("emotion") or _normalize_emotion(ev)
        emo_txt = ""
        if emo.get("tag"):
            emo_txt = f"，情绪：{emo.get('tag')}/{emo.get('intensity', '轻微')}"
        started = _format_tick(ev.get("start_ts") or now)
        stale = ""
        if ev.get("kind") == "short":
            delta_ticks = now - _to_tick(ev.get("last_active_ts"), default=now)
            if delta_ticks >= ttl_ticks:
                stale = f"，已 {delta_ticks * tick_hours:.1f} 小时无动静"
                if _inquiry_allowed(ev, now):
                    inquiry_prompts.append(
                        f"「{ev.get('summary')}」已经 {delta_ticks * tick_hours:.1f} 小时没动静，可自然问一句现在怎么样了。")
        results.append(
            f"[{status_cn.get(ev.get('status'), ev.get('status'))}]（{kind_cn}）{ev.get('summary')}"
            f"（开始于 {started}{emo_txt}{stale}）")
    parts = ["【事件世界】\n" + "\n".join(results)]
    if inquiry_prompts:
        parts.append("【待询问事项（自然带出，不要生硬追问）】\n" + "\n".join(inquiry_prompts))
    return "\n".join(parts)


def record_inquiry(event_id, turn_ts=None):
    """本轮输出确实含某事件待询问提醒后调用：inquiry_count += 1，刷新冷却起点。"""
    eid = str(event_id or "").strip()
    if not eid:
        return False
    now = _to_tick(turn_ts, default=tick_clock.current_tick())
    with LOCK:
        try:
            events, todos = _load_all()
            events_map = events.setdefault("events", {})
            todos_map = todos.setdefault("todos", {})
            ev = events_map.get(eid)
            if not isinstance(ev, dict):
                for k, v in events_map.items():
                    if isinstance(v, dict) and eid in str(v.get("summary") or ""):
                        ev = v
                        break
            if not isinstance(ev, dict):
                return False
            ev["inquiry_count"] = _safe_int(ev.get("inquiry_count"), 0) + 1
            ev["last_inquiry_tick"] = now
            for td in _linked_todos(todos_map, ev.get("event_id")):
                td["inquiry_count"] = _safe_int(td.get("inquiry_count"), 0) + 1
                td["last_inquiry_tick"] = now
            _save_all(events, todos)
            return True
        except Exception as e:
            print(f"[事件世界] 记录追问次数失败（忽略）：{e}")
            return False


def _text_clauses(text):
    return [c.strip() for c in re.split(r"[，,。；;！!？?\n]+", str(text or "")) if c.strip()]


def close_inquiries_from_user(user_msg, turn_ts=None):
    """用户原话明确结束/处理完/无需再管：只关闭“终止子句”点名到的事件/待办，绝不批量误关。"""
    msg = str(user_msg or "")
    if not msg:
        return 0
    keywords = getattr(config, "INQUIRY_TERMINAL_KEYWORDS", ())
    clauses = _text_clauses(msg)
    action_clauses = [c for c in clauses if any(k and k in c for k in keywords)]
    if not action_clauses:
        return 0
    now = _to_tick(turn_ts, default=tick_clock.current_tick())
    dismissed = _is_dismiss_msg(msg)
    closed = 0
    with LOCK:
        try:
            events, todos = _load_all()
            events_map = events.setdefault("events", {})
            todos_map = todos.setdefault("todos", {})
            changed = False
            target_ids = set()
            for eid, ev in events_map.items():
                if not isinstance(ev, dict) or not source_trust.is_trusted_record(ev):
                    continue
                ev_blob = _event_match_text(ev)
                ev_tokens = _tokens(ev_blob)
                if any(len(_tokens(c) & ev_tokens) > 0 and _match_event(ev_blob, c) for c in action_clauses):
                    target_ids.add(eid)
            if not target_ids:
                # 未点名（如“知道了/别再提了”）：最多只关最近一条进入过追问的事件
                candidates = []
                for eid, ev in events_map.items():
                    if not isinstance(ev, dict) or not source_trust.is_trusted_record(ev):
                        continue
                    if _safe_int(ev.get("inquiry_count"), 0) > 0 or _safe_int(ev.get("last_inquiry_tick"), 0) > 0:
                        candidates.append((_safe_int(ev.get("last_inquiry_tick"), 0), eid))
                if candidates and dismissed:
                    candidates.sort(reverse=True)
                    target_ids.add(candidates[0][1])
            for eid in target_ids:
                ev = events_map.get(eid)
                if not isinstance(ev, dict):
                    continue
                ev["inquiry_closed"] = True
                ev["pending_question"] = False
                if ev.get("status") in ACTIVE_STATUSES:
                    ev["status"] = "done"
                    ev["end_ts"] = now
                    ev["weight"] = float(getattr(config, "PENSION_WEIGHT", 0.1))
                ev.setdefault("inquiry_count", 0)
                ev.setdefault("last_inquiry_tick", 0)
                for td in _linked_todos(todos_map, eid):
                    td["inquiry_closed"] = True
                    if td.get("status") in ACTIVE_STATUSES:
                        td["status"] = "done"
                closed += 1
                changed = True
            # 无主孤儿待办：只处理“未点名且明确结束”的最近一条
            if not target_ids and dismissed:
                orphan = []
                for tid, td in todos_map.items():
                    if not isinstance(td, dict) or not source_trust.is_trusted_record(td):
                        continue
                    if td.get("event_id") in events_map or td.get("inquiry_closed"):
                        continue
                    if _safe_int(td.get("inquiry_count"), 0) > 0 or _safe_int(td.get("last_inquiry_tick"), 0) > 0:
                        orphan.append((_safe_int(td.get("last_inquiry_tick"), 0), tid))
                if orphan:
                    orphan.sort(reverse=True)
                    td = todos_map.get(orphan[0][1])
                    if isinstance(td, dict):
                        td["inquiry_closed"] = True
                        if td.get("status") in ACTIVE_STATUSES:
                            td["status"] = "done"
                        changed = True
            if changed:
                _save_all(events, todos)
        except Exception as e:
            print(f"[事件世界] 关闭追问失败（忽略）：{e}")
            return 0
    return closed


def get_blocked_inquiry_summaries():
    """已关闭或超过最大追问次数的事件摘要（输出护栏用）。"""
    try:
        events, _ = _load_all()
    except Exception:
        return []
    max_times = int(getattr(config, "INQUIRY_MAX_TIMES", 2))
    out = []
    for ev in (events.get("events") or {}).values():
        if not isinstance(ev, dict):
            continue
        if bool(ev.get("inquiry_closed", False)) or _safe_int(ev.get("inquiry_count"), 0) >= max_times:
            s = str(ev.get("summary") or "").strip()
            if s:
                out.append(s)
    return out


def lookup_event(text, only_confirmed=False):
    """代词兜底：按关键词粗匹配活跃事件，返回最相关摘要；找不到返回 None。"""
    tokens = _tokens(text)
    if not tokens:
        return None
    events, _ = _load_all()
    events_map = events.get("events", {})
    best, best_score, best_ts = None, 0, -1.0
    for eid, ev in events_map.items():
        if not isinstance(ev, dict):
            continue
        if ev.get("status") not in ACTIVE_STATUSES:
            continue
        if only_confirmed and source_trust.source_filter_enabled() \
                and not source_trust.is_trusted_record(ev):
            continue
        s = str(ev.get("summary") or "").strip()
        blob = _event_match_text(ev)
        if not s or not blob:
            continue
        score = sum(1 for tok in tokens if tok in blob)
        if score <= 0:
            continue
        ts = _to_tick(ev.get("last_active_ts") or ev.get("start_ts"), default=0)
        if score > best_score or (score == best_score and ts > best_ts):
            best, best_score, best_ts = s, score, ts
    return best


# ================= 核心接口 3：6 小时巡检 =================
def inspect_events(now=None, authoritative_ts=None):
    """
    巡检逻辑（只处理短期任务，不碰长期/人工/白名单）：
    - manual_modify / whitelist / 摘要命中 EVENT_WHITELIST_SUMMARIES → 跳过。
    - kind == "long" → 永不自动结束。
    - kind == "short" 且 (now - last_active_ts) >= EVENT_SHORT_TASK_TTL_TICKS →
      标 done、权重降为 PENSION_WEIGHT(0.1 养老)，不删除历史。
    返回统计 dict，并写 EVENT_INSPECT_LOG_FILE。
    """
    now = float(now if now is not None else tick_clock.current_tick())
    if authoritative_ts is not None:
        now = max(now, float(_to_tick(authoritative_ts, default=now)))
    ttl_ticks = float(getattr(config, "EVENT_SHORT_TASK_TTL_TICKS", 6))
    pension_weight = float(getattr(config, "PENSION_WEIGHT", 0.1))

    with LOCK:
        events, todos = _load_all()
        events_map = events.setdefault("events", {})
        todos_map = todos.setdefault("todos", {})
        linked_by_event = {}
        for tid, td in todos_map.items():
            if not isinstance(td, dict):
                continue
            eid = td.get("event_id")
            if eid:
                linked_by_event.setdefault(eid, []).append(td)

        checked, cleaned_ids, skipped_manual, kept_long = 0, [], 0, 0
        changed = False

        # 1) 以事件为主表巡检（同时同步关联待办）
        for eid, ev in list(events_map.items()):
            if not isinstance(ev, dict):
                continue
            if ev.get("status") not in ACTIVE_STATUSES:
                continue
            # 巡检与 TTL 判定只对 confirmed/user 事件生效，避免用器灵编造事件驱动状态机
            if not source_trust.is_trusted_record(ev):
                continue
            checked += 1
            linked = linked_by_event.get(eid) or []
            summary = ev.get("summary", "")
            protected = (
                bool(ev.get("manual_modify")) or bool(ev.get("whitelist"))
                or _is_whitelisted_summary(summary)
                or any(bool(td.get("manual_modify")) or bool(td.get("whitelist")) for td in linked)
            )
            if protected:
                skipped_manual += 1
                continue
            kind = ev.get("kind") or "short"
            if kind != "long" and any(td.get("kind") == "long" for td in linked):
                kind = "long"
            if kind == "long":
                kept_long += 1
                continue  # 长期任务：不主动说结束就不结束

            last_active = _to_tick(ev.get("last_active_ts") or ev.get("start_ts"), default=0)
            for td in linked:
                last_active = max(last_active, _to_tick(td.get("last_active_ts") or td.get("created_ts"), default=0))
            if (now - last_active) >= ttl_ticks:
                ev["status"] = "done"
                ev["end_ts"] = now
                ev["weight"] = pension_weight
                for td in linked:
                    td["status"] = "done"
                cleaned_ids.append(ev.get("event_id") or eid)
                changed = True

        # 2) 孤儿待办（没有对应事件）也按规则处理，避免状态机卡死
        for tid, td in list(todos_map.items()):
            if not isinstance(td, dict):
                continue
            if td.get("status") not in ACTIVE_STATUSES:
                continue
            if not source_trust.is_trusted_record(td):
                continue
            eid = td.get("event_id")
            if eid and eid in events_map:
                continue  # 已由事件主表处理
            checked += 1
            if bool(td.get("manual_modify")) or bool(td.get("whitelist")):
                skipped_manual += 1
                continue
            if td.get("kind") == "long":
                kept_long += 1
                continue
            last_active = _to_tick(td.get("last_active_ts") or td.get("created_ts"), default=0)
            if (now - last_active) >= ttl_ticks:
                td["status"] = "done"
                cleaned_ids.append(td.get("todo_id") or tid)
                changed = True

        if changed:
            _save_all(events, todos)
        stats = {
            "ts": now,
            "checked": checked,
            "cleaned": len(cleaned_ids),
            "cleaned_ids": cleaned_ids,
            "skipped_manual_or_whitelist": skipped_manual,
            "kept_long": kept_long,
        }
        _append_inspect_log(stats)
        return stats


# ================= 来源晋升（主人明确确认后） =================
def _promote_buffer_records(seqs):
    path = Path(BUFFER_FILE)
    if not path.exists():
        return 0
    changed = 0
    out = []
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    out.append(line)
                    continue
                if isinstance(rec, dict) and not source_trust.is_trusted_record(rec) \
                        and source_trust.record_matches_seqs(rec, seqs):
                    rec["source_role"] = source_trust.ROLE_USER
                    rec["confirmed"] = True
                    rec["trust"] = source_trust.trust_for(source_trust.ROLE_USER, True)
                    changed += 1
                    out.append(json.dumps(rec, ensure_ascii=False))
                else:
                    out.append(json.dumps(rec, ensure_ascii=False) if isinstance(rec, dict) else line)
        if changed:
            tmp = path.with_name(path.name + ".promote.tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                for line in out:
                    f.write(line + "\n")
            os.replace(tmp, path)
    except Exception as e:
        print(f"[事件世界] 缓冲晋升失败（忽略）：{e}")
        return 0
    return changed


def promote_persona_records(seqs, turn_ts=None):
    """主人明确确认后，把关联的 persona 事件/待办晋升为 confirmed/user。返回晋升条数。"""
    target = set()
    for s in seqs or []:
        try:
            target.add(int(s))
        except Exception:
            continue
    if not target:
        return 0
    promoted = _promote_buffer_records(target)
    now = _to_tick(turn_ts, default=tick_clock.current_tick())
    with LOCK:
        try:
            events, todos = _load_all()
            events_map = events.setdefault("events", {})
            todos_map = todos.setdefault("todos", {})
            changed = False
            promoted_events = set()
            for eid, ev in events_map.items():
                if not isinstance(ev, dict) or source_trust.is_trusted_record(ev):
                    continue
                if not source_trust.record_matches_seqs(ev, target):
                    continue
                ev["source_role"] = source_trust.ROLE_USER
                ev["confirmed"] = True
                ev["trust"] = source_trust.trust_for(source_trust.ROLE_USER, True)
                ev["pending_question"] = False
                ev["promoted_at_tick"] = now
                if ev.get("status") in ACTIVE_STATUSES:
                    ev["weight"] = 1.0
                promoted_events.add(eid)
                promoted += 1
                changed = True
            for tid, td in todos_map.items():
                if not isinstance(td, dict) or source_trust.is_trusted_record(td):
                    continue
                if td.get("event_id") in promoted_events or source_trust.record_matches_seqs(td, target):
                    td["source_role"] = source_trust.ROLE_USER
                    td["confirmed"] = True
                    td["trust"] = source_trust.trust_for(source_trust.ROLE_USER, True)
                    changed = True
            if changed:
                _save_all(events, todos)
            # 确认后的活跃事件若还没有待办，补建（与正常用户侧一致）
            for eid in promoted_events:
                ev = events_map.get(eid)
                if not isinstance(ev, dict) or ev.get("status") not in ACTIVE_STATUSES:
                    continue
                if _linked_todos(todos_map, eid):
                    continue
                tid, todo = _new_todo(eid, ev.get("status"), ev.get("kind", "short"), now,
                                      False, False, source_role=source_trust.ROLE_USER,
                                      confirmed=True, trust=source_trust.trust_for(source_trust.ROLE_USER, True),
                                      source_ptr=ev.get("source_ptr", ""), origin_seq=ev.get("origin_seq") or [])
                todos_map[tid] = todo
                _save_all(events, todos)
        except Exception as e:
            print(f"[事件世界] 晋升失败（忽略）：{e}")
    return promoted


# ================= 调试/兼容查询 =================
def get_active_events():
    """调试/测试用：返回活跃事件列表。"""
    events, _ = _load_all()
    return [ev for ev in events.get("events", {}).values()
            if isinstance(ev, dict) and ev.get("status") in ACTIVE_STATUSES]


def get_all_events():
    events, _ = _load_all()
    return events.get("events", {})


def get_all_todos():
    _, todos = _load_all()
    return todos.get("todos", {})
