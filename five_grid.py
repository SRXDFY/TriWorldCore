# -*- coding: utf-8 -*-
"""
five_grid.py —— 后台五格提取调度（串行执行，主生成结束后由 background_worker 调用）

五格：
1. 物理格：人 + 地点 + 物体 + 状态 + 时间戳 → physics_manager 短期缓冲，攒批落长期。
2. 事件格：事件总结 + 短/长期 + 情绪 → event_manager 短期缓冲，攒批落长期。
3. 记忆格：按多逻辑线规则从“原文”抽逻辑关系 → memory_manager staging，攒够再落长期。
4. 情绪格：当时情绪标签 / 强度 / 极性 → emotion_engine 记录（并已绑定到事件/记忆边）。
5. 时间戳格：统一打底，所有落盘记录使用同一个 turn_ts。

关键约束：
- 只接收原文对话（用户原话 + 器灵原始回复），绝不接收前台扩写/理解稿。
- 一次模型调用输出五格 JSON；解析/校验失败返回 None，调用方可重试；不写脏长期数据。
"""
import json
import re
import time

import agents
import config
import emotion_engine
import memory_manager
import persona_self_notes
import source_trust
import tick_clock
from event_world import event_manager
from physics_world import physics_manager


def _s(v):
    return str(v or "").strip()


def _physical_supported(rec, user_msg):
    """物理格硬校验：实体（物/地点/人）或状态必须在主人原话里有依据。"""
    user_norm = source_trust._norm_text(user_msg)
    if not user_norm:
        return False
    obj = _s(rec.get("object"))
    place = _s(rec.get("place"))
    person = _s(rec.get("person"))
    state = _s(rec.get("state"))
    unknown = set(getattr(config, "PHYSICS_UNKNOWN_STATES", {"未知", "无状态", ""}))
    anchor_ok = False
    if obj and source_trust.term_in_user(obj, user_norm):
        anchor_ok = True
    if not anchor_ok and place and source_trust.term_in_user(place, user_norm):
        anchor_ok = True
    if not anchor_ok and person and not source_trust.is_self_ref(person):
        anchor_ok = source_trust.term_in_user(person, user_norm)
    if not anchor_ok:
        return False
    if state and state not in unknown and not source_trust.is_self_ref(state):
        # 谓语/状态串只判“不与用户原话矛盾”，不再要求逐字被原话覆盖（锚点命中即可）
        if source_trust.conflicts_with_user(state, user_msg):
            return False
    return True


def _event_supported(rec, user_msg):
    """事件格硬校验：事件摘要须在主人原话里有依据（原词或同义组扩展，统一阈值）。"""
    summary = _s(rec.get("summary"))
    if not summary:
        return False
    return source_trust.text_supported_by_user(summary, user_msg)


def _memory_supported(rec, user_msg):
    """记忆格硬校验（锚点级）：两端锚点须命中主人原话（原词/同义组扩展词），
    关系描述只判不与原话矛盾（谓语允许合理抽象/同义改写）。
    """
    user_norm = source_trust._norm_text(user_msg)
    if not user_norm:
        return False
    frm, to = _s(rec.get("from_anchor")), _s(rec.get("to_anchor"))
    anchors = [a for a in (frm, to) if a and not source_trust.is_self_ref(a)]
    if not anchors:
        # 两端都是“器灵/主人/我”等自指，无法证明来自用户侧事实 → persona
        return False
    if not all(source_trust.term_in_user(a, user_norm) for a in anchors):
        return False
    content = _s(rec.get("content"))
    if content and source_trust.conflicts_with_user(content, user_msg):
        return False
    return True


def _resolve_record_role(rec, kind, user_msg):
    """
    代码侧硬校验来源角色（唯一入口；抽取时点不再查“下一轮是否确认”，
    确认晋升只走主链路 source_trust.promote_previous_turn）：
    - 模型自己标 persona → 强制 persona；
    - 模型标 user/缺省 → 必须通过主人原话校验才算 user，否则强制 persona；
    - 拿不准一律保守标 persona；confirmed 仅 user 侧为 True。
    """
    model_role = source_trust.normalize_role(rec.get("source_role"), default="")
    if model_role in (source_trust.ROLE_PERSONA, source_trust.ROLE_MIXED):
        supported = False
    elif kind == "physical":
        supported = _physical_supported(rec, user_msg)
    elif kind == "event":
        supported = _event_supported(rec, user_msg)
    else:
        supported = _memory_supported(rec, user_msg)
    if supported:
        return source_trust.ROLE_USER, True
    return source_trust.ROLE_PERSONA, False


def _trust_fields(role, confirmed, source_ptr, origin_seq):
    return {
        "source_role": role,
        "confirmed": bool(confirmed),
        "trust": source_trust.trust_for(role, confirmed),
        "origin_seq": list(origin_seq or []),
    }


def _normalize_emotion(rec):
    tag = _s(rec.get("emotion_tag") or rec.get("tag"))
    if tag not in config.EMOTION_LABELS:
        tag = "平静"
    intensity = _s(rec.get("emotion_intensity") or rec.get("intensity")) or "轻微"
    if intensity not in config.EMOTION_INTENSITY_LEVELS:
        intensity = "轻微"
    polarity = _s(rec.get("emotion_polarity") or rec.get("polarity"))
    if polarity not in ("positive", "negative", "neutral"):
        if tag in config.NEGATIVE_EMOTIONS:
            polarity = "negative"
        elif tag in config.POSITIVE_EMOTIONS:
            polarity = "positive"
        else:
            polarity = "neutral"
    return tag, intensity, polarity


def _new_validate_stats():
    return {k: {"seen": 0, "model_user": 0, "code_user": 0, "downgraded": 0, "dropped": 0}
            for k in ("physical", "event", "memory")}


def _count_validate(stats, kind, rec, role):
    """校验出口误杀度量：模型标 user、代码确认 user、被降级为 persona 的条数。"""
    s = stats.get(kind)
    if s is None:
        return
    s["seen"] += 1
    model_role = source_trust.normalize_role(rec.get("source_role"), default="")
    if model_role == source_trust.ROLE_USER:
        s["model_user"] += 1
    if role == source_trust.ROLE_USER:
        s["code_user"] += 1
    elif model_role == source_trust.ROLE_USER:
        s["downgraded"] += 1


def _log_validate_stats(turn_ts, source_ptr, stats):
    """按轮写一条 source_validate_stats 到后台日志文件（不改任何长期数据）。"""
    try:
        agg = {f: sum(stats[k][f] for k in stats) for f in ("seen", "model_user", "code_user", "downgraded", "dropped")}
        agg["downgraded_ratio"] = round(agg["downgraded"] / float(agg["seen"]), 4) if agg["seen"] else 0.0
        rec = {"ts": time.time(), "event": "source_validate_stats", "turn_ts": turn_ts,
               "source_ptr": source_ptr, "by_kind": stats, **agg}
        with open(config.BACKGROUND_LOG_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def dispatch_five_grids(grid, *, user_msg="", assistant_msg="", turn_ts=None, source_ptr="",
                        user_seq=None, assistant_seq=None):
    """把五格结果分发到三世界缓冲区/情绪引擎；返回各格计数。
    每条 physical/event/memory 记录在分发前经代码侧硬校验打 source_role / confirmed / trust / origin_seq。
    """
    turn_ts = int(turn_ts) if turn_ts is not None else tick_clock.current_tick()
    counts = {"physical": 0, "event": 0, "memory": 0, "emotion": 0, "timestamp": turn_ts}
    if not isinstance(grid, dict):
        return counts
    if assistant_seq is None and user_seq is None:
        seqs = source_trust.parse_origin_seq(source_ptr)
        if len(seqs) >= 2:
            user_seq, assistant_seq = seqs[0], seqs[1]
        elif len(seqs) == 1:
            assistant_seq = seqs[0]
    origin_seq = [int(x) for x in (user_seq, assistant_seq) if x is not None]
    stats = _new_validate_stats()

    # ---- 情绪格（先归一，供事件/记忆/情绪引擎共用当时情绪） ----
    emo_raw = grid.get("emotion") if isinstance(grid.get("emotion"), dict) else {}
    emo_tag, emo_intensity, emo_polarity = _normalize_emotion(emo_raw)
    if emo_raw:
        emotion_engine.record_emotion_event(emo_tag, emo_intensity, emo_polarity,
                                            trigger=(user_msg or assistant_msg)[:60], ts=turn_ts)
        counts["emotion"] = 1

    # ---- 物理格 → 物理短期缓冲 ----
    for rec in grid.get("physical") or []:
        if not isinstance(rec, dict):
            continue
        person, place, obj, state = _s(rec.get("person")), _s(rec.get("place")), _s(rec.get("object")), _s(rec.get("state"))
        if not (person or place or obj):
            continue
        object_type = _s(rec.get("object_type"))
        if object_type not in ("动产", "不动产"):
            object_type = ""
        role, confirmed = _resolve_record_role(rec, "physical", user_msg)
        _count_validate(stats, "physical", rec, role)
        payload = {
            "person": person, "place": place, "object": obj,
            "object_type": object_type, "state": state if state else "未知",
            "ts": turn_ts, "source_ptr": source_ptr,
        }
        payload.update(_trust_fields(role, confirmed, source_ptr, origin_seq))
        ok = physics_manager.write_physics_grid(payload)
        if ok:
            counts["physical"] += 1

    # ---- 事件格 → 事件短期缓冲 ----
    for rec in grid.get("event") or []:
        if not isinstance(rec, dict):
            continue
        summary = _s(rec.get("summary"))
        if not summary:
            continue
        kind = _s(rec.get("kind"))
        if kind not in config.EVENT_KINDS:
            kind = "short"
        status = _s(rec.get("status"))
        if status not in config.TODO_STATUSES:
            status = "done" if rec.get("done") else "ongoing"
        tag, intensity, polarity = _normalize_emotion(rec)
        if not (rec.get("emotion_tag") or rec.get("emotion_intensity")):
            tag, intensity, polarity = emo_tag, emo_intensity, emo_polarity
        role, confirmed = _resolve_record_role(rec, "event", user_msg)
        _count_validate(stats, "event", rec, role)
        payload = {
            "summary": summary, "kind": kind, "status": status,
            "ts": turn_ts, "source_ptr": source_ptr,
            "emotion_tag": tag, "emotion_intensity": intensity, "emotion_polarity": polarity,
        }
        payload.update(_trust_fields(role, confirmed, source_ptr, origin_seq))
        ok = event_manager.write_event_grid(payload)
        if ok:
            counts["event"] += 1

    # ---- 记忆格 → 记忆 staging（只进缓冲，攒够字数/条数才落长期图谱） ----
    mem_lines = []
    persona_mem_lines = []
    for rec in grid.get("memory") or []:
        if not isinstance(rec, dict):
            continue
        frm = _s(rec.get("from_anchor"))
        to = _s(rec.get("to_anchor"))
        if not frm or not to:
            continue
        tag, intensity, polarity = _normalize_emotion(rec)
        if not (rec.get("emotion_tag") or rec.get("emotion_intensity")):
            tag, intensity, polarity = emo_tag, emo_intensity, emo_polarity
        role, confirmed = _resolve_record_role(rec, "memory", user_msg)
        _count_validate(stats, "memory", rec, role)
        item = dict(rec)
        item.update({
            "from_anchor": frm,
            "to_anchor": to,
            "emotion_tag": tag,
            "emotion_intensity": intensity,
            "emotion_polarity": polarity,
            "ts": turn_ts,
            "source_ptr": source_ptr,
        })
        item.update(_trust_fields(role, confirmed, source_ptr, origin_seq))
        mem_lines.append(item)
        if role == source_trust.ROLE_PERSONA:
            persona_mem_lines.append(item)
    if mem_lines:
        memory_manager.append_memory_lines(mem_lines)
        counts["memory"] = len(mem_lines)

    # ---- 器灵自述旁路：承诺/自我设定/立场单独存，不进事实图谱 ----
    if getattr(config, "ENABLE_SELF_CARD_CHANNEL", True) and (assistant_msg or persona_mem_lines):
        try:
            counts["self_notes"] = persona_self_notes.extract_from_turn(
                assistant_msg, persona_mem_lines, turn_ts=turn_ts,
                source_ptr=source_ptr, seq=assistant_seq)
        except Exception as e:
            agents.log_cloud_failure("self_notes", str(e))
            counts["self_notes"] = 0

    # ---- 攒批落长期：达到阈值才写长期，避免频繁扫盘 ----
    try:
        physics_manager.flush_if_ready()
    except Exception as e:
        agents.log_cloud_failure("physics_flush", str(e))
    try:
        event_manager.flush_if_ready()
    except Exception as e:
        agents.log_cloud_failure("event_flush", str(e))
    try:
        memory_manager.flush_memory_staging()
    except Exception as e:
        agents.log_cloud_failure("memory_flush", str(e))

    _log_validate_stats(turn_ts, source_ptr, stats)
    return counts


def build_raw_turn_text(user_msg, assistant_msg):
    """构造原文对话（只含用户原话与器灵原始回复，不含任何扩写/理解稿）。"""
    return f"主人：{user_msg}\n器灵：{assistant_msg}"


async def extract_and_dispatch(raw_text, *, user_msg="", assistant_msg="", turn_ts=None, source_ptr="",
                               user_seq=None, assistant_seq=None):
    """
    旧单轮接口（兼容保留）：一次模型调用输出五格 JSON → 分发。
    新主链路使用 extract_and_dispatch_batch（批量 + evidence 校验）。
    """
    grid = await agents.extract_five_grids(raw_text, source_ptr=source_ptr)
    if grid is None:
        return None
    turn_ts = int(turn_ts) if turn_ts is not None else tick_clock.current_tick()
    counts = dispatch_five_grids(
        grid, user_msg=user_msg, assistant_msg=assistant_msg,
        turn_ts=turn_ts, source_ptr=source_ptr,
        user_seq=user_seq, assistant_seq=assistant_seq)
    return counts


# ================= 批量五格提取（主人原话 + evidence 校验） =================
def _evidence_in_user(evidence, user_msg):
    ev = str(evidence or "").strip()
    if not ev:
        return False
    evn = re.sub(r"\s+", "", ev).strip("，。！？、；：,.!?;:…")
    un = re.sub(r"\s+", "", str(user_msg or ""))
    return len(evn) >= 2 and evn in un


def _resolve_batch_turn(rec, turns, seq_map):
    """定位这条产出对应的主人原话轮次，并要求 evidence 在该轮用户原话中逐字命中。"""
    evidence = _s(rec.get("evidence"))
    if not evidence:
        return None
    turn = None
    seq_raw = rec.get("source_seq") if rec.get("source_seq") is not None else rec.get("user_seq")
    if seq_raw is not None:
        try:
            turn = seq_map.get(int(str(seq_raw).strip()))
        except Exception:
            turn = None
    if turn is None:
        matches = [t for t in turns if _evidence_in_user(evidence, t.get("user_msg"))]
        if len(matches) == 1:
            turn = matches[0]
    if not turn:
        return None
    if not _evidence_in_user(evidence, turn.get("user_msg")):
        return None
    return turn


def _turn_origin_seq(turn):
    out = []
    for k in ("user_seq", "assistant_seq"):
        v = turn.get(k)
        if v is not None:
            try:
                out.append(int(v))
            except Exception:
                pass
    if not out:
        out = source_trust.parse_origin_seq(turn.get("source_ptr"))
    return out


def build_batch_text(turns):
    """批量输入只放主人原话（带 source_seq），绝不把器灵原句送回抽取模型。"""
    blocks = []
    for i, t in enumerate(turns or [], 1):
        if not isinstance(t, dict):
            continue
        seq = t.get("user_seq")
        blocks.append(f"[轮次 {i}] source_seq={seq}\n主人：{str(t.get('user_msg') or '').strip()}")
    return "\n\n".join(blocks)


def _active_events_text(limit=20):
    try:
        rows = event_manager.get_events_for_extraction(limit=limit)
    except Exception:
        return "无"
    lines = []
    for r in rows or []:
        variants = r.get("summary_variants") or []
        anchors = r.get("subject_anchors") or []
        extra = (" | 变体: " + " / ".join(str(v) for v in variants)) if variants else ""
        extra += (" | 锚点: " + " / ".join(str(a) for a in anchors)) if anchors else ""
        lines.append(f"event_id={r.get('event_id')} | {r.get('summary')} | status={r.get('status')} | kind={r.get('kind')}{extra}")
    return "\n".join(lines) if lines else "无"


def dispatch_five_grids_batch(grid, *, turns):
    """批量分发：每条产出必须有 source_seq + 逐字 evidence 才允许入库（事实层只收用户侧可追溯内容）。"""
    turns = [t for t in (turns or []) if isinstance(t, dict)]
    counts = {"physical": 0, "event": 0, "memory": 0, "emotion": 0,
              "self_notes": 0, "dropped": 0, "turns": len(turns)}
    if not isinstance(grid, dict) or not turns:
        return counts
    seq_map = {}
    for t in turns:
        try:
            if t.get("user_seq") is not None:
                seq_map[int(t.get("user_seq"))] = t
        except Exception:
            continue
    last_turn = turns[-1]
    batch_ts = int(last_turn.get("turn_ts")) if last_turn.get("turn_ts") is not None else tick_clock.current_tick()
    stats = _new_validate_stats()

    def _handle_stat(kind, rec, accepted):
        s = stats.get(kind)
        if s is None:
            return
        s["seen"] += 1
        model_role = source_trust.normalize_role(rec.get("source_role"), default="")
        if model_role == source_trust.ROLE_USER:
            s["model_user"] += 1
        if accepted:
            s["code_user"] += 1
        else:
            s["dropped"] += 1
            counts["dropped"] += 1

    # ---- 情绪格（一批一条；挂在最后一条时间戳上） ----
    emo_raw = grid.get("emotion") if isinstance(grid.get("emotion"), dict) else {}
    emo_tag, emo_intensity, emo_polarity = _normalize_emotion(emo_raw)
    if emo_raw:
        emotion_engine.record_emotion_event(
            emo_tag, emo_intensity, emo_polarity,
            trigger=str(last_turn.get("user_msg") or "")[:60], ts=batch_ts)
        counts["emotion"] = 1

    blocked = set(getattr(config, "PHYSICS_BLOCKED_OBJECTS", set()) or set())
    vague_states = set(getattr(config, "PHYSICS_VAGUE_STATES", set()) or set())
    max_state_chars = int(getattr(config, "PHYSICS_MAX_STATE_CHARS", 24))
    # ---- 物理格 ----
    for rec in grid.get("physical") or []:
        if not isinstance(rec, dict):
            continue
        person, place, obj, state = _s(rec.get("person")), _s(rec.get("place")), _s(rec.get("object")), _s(rec.get("state"))
        turn = _resolve_batch_turn(rec, turns, seq_map)
        model_role = source_trust.normalize_role(rec.get("source_role"), default="")
        state_bad = bool(state and (state in vague_states or len(state) > max_state_chars))
        accepted = bool(turn and (person or place or obj) and obj not in blocked and not state_bad
                        and model_role not in (source_trust.ROLE_PERSONA, source_trust.ROLE_MIXED))
        _handle_stat("physical", rec, accepted)
        if not accepted:
            continue
        object_type = _s(rec.get("object_type"))
        if object_type not in ("动产", "不动产"):
            object_type = ""
        origin_seq = _turn_origin_seq(turn)
        payload = {
            "person": person, "place": place, "object": obj,
            "object_type": object_type, "state": state if state else "未知",
            "ts": turn.get("turn_ts"), "source_ptr": turn.get("source_ptr", ""),
        }
        payload.update(_trust_fields(source_trust.ROLE_USER, True, turn.get("source_ptr", ""), origin_seq))
        if physics_manager.write_physics_grid(payload):
            counts["physical"] += 1

    # ---- 事件格（支持 target_event_id 更新旧事件） ----
    for rec in grid.get("event") or []:
        if not isinstance(rec, dict):
            continue
        summary = _s(rec.get("summary"))
        turn = _resolve_batch_turn(rec, turns, seq_map)
        model_role = source_trust.normalize_role(rec.get("source_role"), default="")
        accepted = bool(summary and turn
                        and model_role not in (source_trust.ROLE_PERSONA, source_trust.ROLE_MIXED))
        _handle_stat("event", rec, accepted)
        if not accepted:
            continue
        kind = _s(rec.get("kind"))
        if kind not in config.EVENT_KINDS:
            kind = "short"
        status = _s(rec.get("status"))
        if status not in config.TODO_STATUSES:
            status = "done" if rec.get("done") else "ongoing"
        tag, intensity, polarity = _normalize_emotion(rec)
        if not (rec.get("emotion_tag") or rec.get("emotion_intensity")):
            tag, intensity, polarity = emo_tag, emo_intensity, emo_polarity
        origin_seq = _turn_origin_seq(turn)
        turn_norm = source_trust._norm_text(turn.get("user_msg"))
        raw_anchors = rec.get("subject_anchors")
        if isinstance(raw_anchors, str):
            raw_anchors = [raw_anchors]
        anchors = []
        if isinstance(raw_anchors, list):
            for a in raw_anchors:
                s = _s(a)
                if 2 <= len(s) <= 16 and turn_norm and source_trust.term_in_user(s, turn_norm) \
                        and s not in anchors:
                    anchors.append(s)
        payload = {
            "summary": summary, "kind": kind, "status": status,
            "ts": turn.get("turn_ts"), "source_ptr": turn.get("source_ptr", ""),
            "emotion_tag": tag, "emotion_intensity": intensity, "emotion_polarity": polarity,
            "target_event_id": _s(rec.get("target_event_id")),
            "subject_anchors": anchors,
        }
        payload.update(_trust_fields(source_trust.ROLE_USER, True, turn.get("source_ptr", ""), origin_seq))
        if event_manager.write_event_grid(payload):
            counts["event"] += 1

    # ---- 记忆格 ----
    mem_lines = []
    for rec in grid.get("memory") or []:
        if not isinstance(rec, dict):
            continue
        frm, to = _s(rec.get("from_anchor")), _s(rec.get("to_anchor"))
        turn = _resolve_batch_turn(rec, turns, seq_map)
        model_role = source_trust.normalize_role(rec.get("source_role"), default="")
        accepted = bool(frm and to and turn
                        and model_role not in (source_trust.ROLE_PERSONA, source_trust.ROLE_MIXED))
        _handle_stat("memory", rec, accepted)
        if not accepted:
            continue
        tag, intensity, polarity = _normalize_emotion(rec)
        if not (rec.get("emotion_tag") or rec.get("emotion_intensity")):
            tag, intensity, polarity = emo_tag, emo_intensity, emo_polarity
        origin_seq = _turn_origin_seq(turn)
        item = dict(rec)
        item.update({
            "from_anchor": frm, "to_anchor": to,
            "emotion_tag": tag, "emotion_intensity": intensity, "emotion_polarity": polarity,
            "ts": turn.get("turn_ts"), "source_ptr": turn.get("source_ptr", ""),
        })
        item.update(_trust_fields(source_trust.ROLE_USER, True, turn.get("source_ptr", ""), origin_seq))
        mem_lines.append(item)
    if mem_lines:
        memory_manager.append_memory_lines(mem_lines)
        counts["memory"] = len(mem_lines)

    # ---- 器灵自述旁路：只收严格模式匹配的承诺/立场/自我设定句子（不进事实世界） ----
    if getattr(config, "ENABLE_SELF_CARD_CHANNEL", True):
        added = 0
        for t in turns:
            assistant_msg = t.get("assistant_msg", "")
            if not assistant_msg:
                continue
            try:
                added += persona_self_notes.extract_from_turn(
                    assistant_msg, [], turn_ts=t.get("turn_ts"),
                    source_ptr=t.get("source_ptr", ""), seq=t.get("assistant_seq"))
            except Exception as e:
                agents.log_cloud_failure("self_notes", str(e))
        counts["self_notes"] = added

    # ---- 攒批落长期 ----
    for fn, label in ((physics_manager.flush_if_ready, "physics_flush"),
                      (event_manager.flush_if_ready, "event_flush"),
                      (memory_manager.flush_memory_staging, "memory_flush")):
        try:
            fn()
        except Exception as e:
            agents.log_cloud_failure(label, str(e))

    ptrs = ",".join(str(t.get("source_ptr") or "") for t in turns)
    _log_validate_stats(batch_ts, ptrs, stats)
    return counts


async def extract_and_dispatch_batch(turns):
    """一次模型调用处理一批（约 4 轮）主人原话 → evidence 校验分发。失败返回 None（调用方可重试）。"""
    turns = [t for t in (turns or []) if isinstance(t, dict) and str(t.get("user_msg") or "").strip()]
    if not turns:
        return {"physical": 0, "event": 0, "memory": 0, "emotion": 0,
                "self_notes": 0, "dropped": 0, "turns": 0}
    batch_text = build_batch_text(turns)
    active_text = _active_events_text()
    grid = await agents.extract_five_grids_batch(batch_text, active_events_text=active_text)
    if grid is None:
        return None
    return dispatch_five_grids_batch(grid, turns=turns)
