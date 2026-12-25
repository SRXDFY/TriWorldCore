# -*- coding: utf-8 -*-
"""
app.py —— FastAPI 主服务（三世界架构前台）

前台流程（首字优先；注意力瘦身）：
  用户输入
  → 取最近 1~2 轮原文窗口（WINDOW_ORIGINAL_KEEP=4）
  → retrieve_parallel 照跑（仅供后台日志/情绪回血，原始带权重总结不进前台）
  → build_fact_card：只针对当前句检索三世界，净化成 ≤80 字自然语言短事实（闲聊可为空串）
  → 套 FINAL_PERSONA_PROMPT（短身份底线 + 1 行状态 + 最近原文 + 可选事实卡 + 当前原话）
  → 纯文本流式输出（首字优先；结尾统一追加 [[META]]）
  → 主生成结束后，后台串行 worker 再跑：窗口压缩 → 五格提取（原文）→ 三世界攒批落盘 → 6h 巡检

验收提醒：最终发给本地 14B 的 Prompt 不含权重、箭头、养老、tick 数字、JSON 机器字段；
num_predict 保持放宽的 4096 安全上限，回答长度由提示词与自然表达控制，不用 num_predict 做字数硬截断。

保留的旧接口：
- GET  /         前端页面
- POST /chat     流式聊天（纯文本 + 结尾 [[META]]）
- GET  /emotion  当前主导情绪
"""
import asyncio
import json
import re

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import agents
import config
import emotion_engine
import memory_manager
import prompts
import retrieval
import source_trust
import tick_clock
from background_worker import worker
from event_world import event_manager
from physics_world import physics_manager

# world_framework 已损坏，按兼容空壳处理；不硬依赖，导入失败也安全降级
try:
    from world_framework import intuition_search
except Exception:
    def intuition_search(query_text):
        return ""


app = FastAPI()
app.mount("/static", StaticFiles(directory=str(config.STATIC_DIR)), name="static")

_time_anchor = {"tick": -1, "text": ""}

# local 路由的唯一软提示：只控聊天口吻与防重复，不压字数
LOCAL_EXTRA_INSTRUCTION = "直接回应主人最新这句，自然说完整、说透；不演、不复读，不重复已结束或已提醒过的事。"

# 输出层防重复护栏
_REPEAT_RETRY_INSTRUCTION = "本轮不要重复提醒已经提醒过或主人已说结束的事，只回应当前这句。"
_REPEAT_SAFE_FALLBACK = "嗯，我在听，你继续说。"


class ChatRequest(BaseModel):
    message: str


@app.get("/")
async def serve_ui():
    return FileResponse(str(config.BASE_DIR / "index.html"))


# ================= 时间锚点（虚拟历，来自 tick；tick 变了就刷新） =================
def _clean_time_anchor(text):
    """时间锚点只保留自然时间描述；去掉（tick=N）等机器数字，避免进最终人格 Prompt。"""
    s = str(text or "")
    s = re.sub(r"[（(]\s*tick\s*[:=]?\s*\d+\s*[)）]", "", s, flags=re.I)
    s = re.sub(r"\btick\s*[:=]?\s*\d+", "", s, flags=re.I)
    return s.strip()


def build_time_anchor(tick=None):
    """虚拟历时间锚点（兼容旧函数名，不再使用真实日历日期）。"""
    return _clean_time_anchor(tick_clock.format_time_anchor(
        tick if tick is not None else tick_clock.current_tick()))


def get_time_anchor(turn_ts=None, force=False):
    tick = int(turn_ts) if turn_ts is not None else tick_clock.current_tick()
    if not force and _time_anchor.get("tick") == tick and _time_anchor.get("text"):
        return _time_anchor["text"]
    text = _clean_time_anchor(tick_clock.format_time_anchor(tick))
    _time_anchor["tick"] = tick
    _time_anchor["text"] = text
    return text


# ================= 启动/关闭：重放恢复 + 启动后台串行 worker =================
@app.on_event("startup")
async def on_startup():
    try:
        memory_manager._replay_graph()
    except Exception as e:
        print(f"[启动] 记忆图谱重放失败（将继续启动）：{e}")
    await worker.start()
    print("[启动] 三世界就绪：memory_world / physics_world / event_world；后台串行 worker 已启动")


@app.on_event("shutdown")
async def on_shutdown():
    await worker.stop()


# ================= 路由（语义路由，不再用触发词硬判） =================
def classify(user_msg):
    """兼容旧调用：硬触发规则已停用，默认 local；实际路由由 decide_route 语义决定。"""
    return "local"


async def decide_route(user_msg, recent_context=""):
    if getattr(config, "FORCE_LOCAL_ROUTE", False):
        return "local", None
    try:
        res = await agents.route_intent(user_msg, recent_context)
    except Exception as e:
        agents.log_cloud_failure("decide_route", str(e))
        return "local", None
    res = res if isinstance(res, dict) else {}
    route = res.get("route", "local")
    if route not in ("local", "search", "hard"):
        route = "local"
    keywords = res.get("keywords") or user_msg
    return route, (keywords if route in ("search", "hard") else None)


# ================= 路由补充材料（云端/联网，不占本地模型锁） =================
async def prepare_route_material(kind, keywords, user_msg):
    """返回 (extra_instruction, verbatim)。verbatim 为云端硬核答案原文，流尾原样拼接。"""
    if kind == "search":
        search_result = await agents.search_web(keywords)
        if not search_result:
            return prompts.PHRASES["search_no_result"], ""
        material = await agents.cloud_answer(user_msg, search_result, mode="synthesize")
        if agents._blank(material):
            agents.log_cloud_failure("search_synthesize", f"keywords={keywords}")
            return prompts.PHRASES["search_no_result"], ""
        return ("这是刚联网查到的资料，请用你自己的口吻自然总结给主人，事实必须准确，"
                "不要照抄、不要像念稿子：\n" + material), ""
    if kind == "hard":
        answer = await agents.cloud_answer(user_msg, mode="hard")
        if agents._blank(answer):
            agents.log_cloud_failure("cloud_hard", f"user={user_msg[:60]}")
            return "云端暂时不可用，按你自己的能力自然回应，不会就傲娇地摆烂，别硬编。", ""
        return (f"这是硬核技术问题：你只负责说一句傲娇/摆烂的开场白（比如"
                f"{prompts.PHRASES['cloud_kick']}），告诉主人下面附上云端答案；"
                f"不要自己写答案、解释或复述，系统会在你的话后面原样附上云端答案。"), answer
    return LOCAL_EXTRA_INSTRUCTION, ""


# ================= 最终人格 Prompt 拼装 =================
def build_final_prompt(*, user_msg, time_anchor, emotion_desc, recent_context,
                       fact_card, extra_instruction, persona_self_card=""):
    """注意力瘦身后的最终人格 Prompt：只含短身份底线 + 1 行状态 + 最近 1~2 轮原文 + 可选≤80字事实卡 + 当前原话。
    不再把 logic_summary / memory_summary / pronoun_hint / front_understanding 的原样长文本塞进模板。
    双通道：fact_card 只放用户侧可确认事实（空则空卡提示）；persona_self_card 仅作自述/立场一致性参考。
    """
    if fact_card and str(fact_card).strip():
        fact_text = prompts.FACT_CARD_RULE + str(fact_card).strip()
    else:
        fact_text = prompts.EMPTY_FACT_CARD
    return prompts.FINAL_PERSONA_PROMPT.format(
        time_anchor=time_anchor,
        emotion_desc=emotion_desc,
        recent_context=recent_context,
        fact_card=fact_text,
        persona_self_card=persona_self_card or "无",
        user_msg=user_msg,
        extra_instruction=extra_instruction or LOCAL_EXTRA_INSTRUCTION,
        give_up=prompts.PHRASES["give_up"],
    )


_ROLEPLAY_MARKERS = (
    "翻白眼", "翻个白眼", "翻了个白眼", "白眼", "托腮", "托着腮", "叹气", "挑眉",
    "推眼镜", "推了推眼镜", "耸肩", "摊手", "皱眉", "歪头", "揉太阳穴", "打哈欠",
    "撇嘴", "眯眼", "瞪", "笑", "抱臂", "抱胸", "双手抱胸", "指尖", "敲桌", "瞥",
    "低头", "摇头", "点头", "突然想起", "揪", "拽", "凑近", "伸手", "拿", "递",
    "敲", "推", "拍", "摸", "抱", "指了指", "指了指空气", "翻看掌心", "拍你",
)


def _strip_roleplay_actions(text):
    """去掉模型自带的括号神态/舞台动作，神态动作交给 META 启发式。"""
    s = str(text or "")
    if not s:
        return ""

    def _repl(m):
        inner = m.group(1)
        if any(k in inner for k in _ROLEPLAY_MARKERS):
            return ""
        return m.group(0)

    s = re.sub(r"[（(]([^（）()\n]{1,28})[）)]", _repl, s)
    s = re.sub(r"^\s*[\[【]?动作[:：][^\]】\n]*[\]】]?\s*", "", s)
    s = re.sub(r"[ \t]{2,}", " ", s)
    s = re.sub(r"\s+([，。！？!；;])", r"\1", s)
    s = re.sub(r"^\s*[，,、；;：:]\s*", "", s).strip()
    return s


def _repeat_guard_on():
    return bool(getattr(config, "ENABLE_REPEAT_GUARD", True))


def _cmp_norm(text):
    return re.sub(r"[\s，。！？、；：,.!?;:~～\"'“”‘’（）()【】\[\]…—\-]+", "", str(text or "")).lower()


def _bigram_set(norm_text):
    s = str(norm_text or "")
    if len(s) < 2:
        return {s} if s else set()
    return {s[i:i + 2] for i in range(len(s) - 1)}


def _sim_ratio(a_norm, b_norm):
    if not a_norm or not b_norm:
        return 0.0
    if a_norm == b_norm:
        return 1.0
    sa, sb = _bigram_set(a_norm), _bigram_set(b_norm)
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / float(min(len(sa), len(sb)))


def _jaccard_ratio(a_norm, b_norm):
    """对称 Jaccard：整段复读判定用，避免“新回复里夹一句旧话”被当成整段重复。"""
    if not a_norm or not b_norm:
        return 0.0
    if a_norm == b_norm:
        return 1.0
    sa, sb = _bigram_set(a_norm), _bigram_set(b_norm)
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / float(len(sa | sb))


def _split_sentences(text):
    return [s for s in re.split(r"(?<=[。！？!?；;\n])", str(text or "")) if s.strip()]


def _is_reminder_sentence(sentence):
    s = str(sentence or "")
    if "？" in s or "?" in s:
        return True
    return any(m in s for m in ("怎么样", "还在", "哪去了", "没更新", "是不是", "问一句", "问问", "状态"))


def _check_repeat_guard(text, recent_logs, released_inquiries=None):
    """输出层防复读/防重复提醒护栏。
    返回 (blocked, cleaned_text, reason)：blocked=True 时可能需要重生成；cleaned_text 为剔除重复句后的文本（可能为空）。
    """
    recent = [str(l.get("content") or "").strip() for l in (recent_logs or [])
              if isinstance(l, dict) and l.get("role") == "assistant"]
    recent = [r for r in recent[-4:] if r]
    t_norm = _cmp_norm(text)
    if not t_norm:
        return False, text, ""
    # 1) 与近期 assistant 整段高度重复/原样复读
    for r in recent:
        rn = _cmp_norm(r)
        if len(t_norm) >= 6 and len(rn) >= 6 and (t_norm == rn or _jaccard_ratio(t_norm, rn) >= 0.85):
            return True, "", "near_duplicate_reply"
    # 2) 句级复读 / 对已关闭或近期已提醒实体的重复提醒
    recent_sentence_norms = []
    for r in recent:
        for s in _split_sentences(r):
            sn = _cmp_norm(s)
            if sn:
                recent_sentence_norms.append(sn)
    recent_all_norm = _cmp_norm("".join(recent))
    closed_names, reminded_names, blocked_summaries = [], [], []
    if _repeat_guard_on():
        try:
            closed_names = physics_manager.get_blocked_inquiry_names()
        except Exception:
            closed_names = []
        try:
            reminded_names = retrieval.recent_reminded_entities(recent_logs, n=2)
        except Exception:
            reminded_names = []
        try:
            blocked_summaries = event_manager.get_blocked_inquiry_summaries()
        except Exception:
            blocked_summaries = []
    kept, removed = [], False
    for sent in _split_sentences(text):
        s = sent.strip()
        if not s:
            continue
        sn = _cmp_norm(s)
        if len(sn) < 4:
            kept.append(s)
            continue
        if any(rn and (sn == rn or _sim_ratio(sn, rn) >= 0.85) for rn in recent_sentence_norms):
            removed = True
            continue
        if len(sn) >= 6 and sn in recent_all_norm:
            removed = True
            continue
        if _is_reminder_sentence(s):
            if any(name and name in s for name in closed_names):
                removed = True
                continue
            if any(name and name in s for name in reminded_names):
                removed = True
                continue
            if any(sum and sum in s for sum in blocked_summaries):
                removed = True
                continue
        kept.append(s)
    if removed:
        cleaned = "".join(kept).strip()
        if len(_cmp_norm(cleaned)) < 2:
            cleaned = ""
        return True, cleaned, "repeated_sentence_or_reminder"
    return False, text, ""


def pick_meta_action(text):
    """[[META]] 动作：轻量启发式，避免要求模型在流里夹 JSON 破坏首字。"""
    t = text or ""
    if any(w in t for w in ("哈哈", "笑", "哼", "得意", "棒")):
        return "[动作: 挑眉笑]"
    if any(w in t for w in ("担心", "小心", "皱眉", "叹气", "摆烂", "不懂")):
        return "[动作: 皱眉]"
    if any(w in t for w in ("生气", "烦", "闭嘴", "瞪")):
        return "[动作: 抱臂]"
    return "[动作: 发呆]"


def build_meta(text):
    """情绪标签来自情绪引擎主导情绪（config 12 标签体系），动作来自轻量启发式。"""
    try:
        emo_label = emotion_engine.current_snapshot().get("dominant_label", "平静")
    except Exception:
        emo_label = "平静"
    if emo_label not in config.EMOTION_LABELS:
        emo_label = "平静"
    return json.dumps({"action": pick_meta_action(text), "emotion": emo_label}, ensure_ascii=False)


# ================= 主对话端点 =================
@app.post("/chat")
async def chat(req: ChatRequest, request: Request):
    user_msg = req.message.strip()
    if not user_msg:
        async def empty_gen():
            yield "……"
            yield f"\n[[META]]{json.dumps({'action': '[动作: 发呆]', 'emotion': '平静'}, ensure_ascii=False)}"
        return StreamingResponse(empty_gen(), media_type="text/plain; charset=utf-8")

    # 唤醒轮（≤2 字短句或唤醒词）：不推进 tick、不保存用户原话、不入队后台提取；
    # 但窗口压缩仍由后台照常执行（行为自洽：唤醒不产生新记忆，只做旧数据维护）。
    is_wakeup = "请开始向我提问吧" in user_msg or len(user_msg) <= 2
    # 有效对话轮推进 tick（唤醒不推进），本轮所有写入共用同一个 turn_ts
    turn_ts = tick_clock.current_tick() if is_wakeup else tick_clock.advance_tick()
    time_anchor = get_time_anchor(turn_ts=turn_ts, force=is_wakeup)

    # 情绪状态机：唤醒/超短消息只读，不污染情绪
    if not is_wakeup:
        emotion_engine.apply_event(user_msg, turn_ts=turn_ts)
    emotion_desc = emotion_engine.emotion_prompt_fragment()

    # 先取历史原文窗口（不含当前句），用于并行检索与代词短期判断
    recent_logs = memory_manager.get_recent_logs()
    recent_context = memory_manager._window_context()

    # 防重复：用户原话明确结束/处理完/无需再管 → 将对应实体/事件标记 inquiry_closed，之后绝不再提醒
    if _repeat_guard_on():
        try:
            closed = physics_manager.close_inquiries_from_user(user_msg, turn_ts=turn_ts)
            if closed:
                print(f"[防重复] 已关闭 {closed} 个物理实体追问")
        except Exception as e:
            agents.log_cloud_failure("close_inquiries_physics", str(e))
        try:
            event_manager.close_inquiries_from_user(user_msg, turn_ts=turn_ts)
        except Exception as e:
            agents.log_cloud_failure("close_inquiries_event", str(e))

    # 代词兜底仅作诊断：写 pronoun_log.jsonl，结果不进最终人格 Prompt（注意力瘦身）
    retrieval.pronoun_fallback(user_msg, recent_logs)

    # 防污染晋升：主人本轮明确肯定/承接/执行上一轮时，把上一轮关联的 persona 记录晋升为 confirmed
    # 注意：不再要求非唤醒。单字确认（“对”“嗯”“行”）本身就是 wakeup，确认与否交给显式确认判定
    if (source_trust.source_filter_enabled()
            and source_trust.is_explicit_confirmation(user_msg)):
        prev_assistant_seq = None
        for log in reversed(recent_logs or []):
            if isinstance(log, dict) and log.get("role") == "assistant":
                prev_assistant_seq = log.get("seq")
                break
        if prev_assistant_seq is not None:
            try:
                promoted = source_trust.promote_previous_turn(
                    prev_assistant_seq, turn_ts=turn_ts, user_msg=user_msg)
                if promoted:
                    print(f"[来源晋升] 上一轮 persona 记录已确认：{promoted}")
            except Exception as e:
                agents.log_cloud_failure("promote_previous_turn", str(e))

    # 前台主链路优先：标记主生成进行中，后台 worker 在整轮主流程期间让路
    worker.begin_generation()
    try:
        # 1) 扩写/理解（仅前台参考；严禁进入长期记忆抽取）—— 使用本地模型锁，保证与后台串行
        understanding = ""
        if config.ENABLE_FRONT_UNDERSTANDING and not is_wakeup:
            try:
                async with worker.llm_lock:
                    understanding = await agents.front_understand(user_msg, recent_context)
            except Exception as e:
                agents.log_cloud_failure("front_understand", str(e))

        # 2) 语义路由（云端）与本地检索并行，拿 route 后再准备云材料，避免拖首字
        # 2) 语义路由（测试期 FORCE_LOCAL_ROUTE=True 直接 local）
        kind, keywords = await decide_route(user_msg, recent_context)
        # 3) 前台只使用净化后的事实卡（普通闲聊无命中就是空串）；
        #    同时拿回本轮实际放出的待询问实体清单（供输出后计数）
        fact_detail = retrieval.build_fact_card_detail(user_msg, recent_logs)
        fact_card = fact_detail.get("card", "")
        released_inquiries = fact_detail.get("released_inquiries", [])
        # 器灵自述旁路：只保持前后口吻/态度一致，明确标注自述非事实证据
        persona_self_card = "" if is_wakeup else retrieval.build_self_card(user_msg)

        # 4) search/hard 才准备云端材料；local 只传一句软提示
        extra_instruction, verbatim = await prepare_route_material(kind, keywords, user_msg)

        # 可选的世界直觉（兼容空壳返回空串）：返回值有意丢弃，只并入后台日志，不进前台 Prompt
        try:
            intuition_search(user_msg)
        except Exception:
            pass

        # 保存用户原文（唤醒不污染窗口）
        user_seq = None
        if not is_wakeup:
            user_seq = memory_manager.save_short_term("user", user_msg, ts=turn_ts)
    except Exception:
        worker.end_generation()
        raise

    # 4) 净化事实卡 + 人格模板 → 最终纯文本流式输出（首字优先）
    async def generate():
        acquired = False
        assistant_text = ""
        assistant_seq = None
        try:
            # 主生成独占本地模型锁：后台五格/压缩不会抢本地模型；后台同时等待 _generating == 0
            await worker.llm_lock.acquire()
            acquired = True

            guard_on = _repeat_guard_on()

            async def _collect(extra_text):
                prompt = build_final_prompt(
                    user_msg=user_msg, time_anchor=time_anchor, emotion_desc=emotion_desc,
                    recent_context=recent_context, fact_card=fact_card,
                    extra_instruction=extra_text, persona_self_card=persona_self_card)
                collected = []
                async for chunk in agents.persona_stream(user_msg, prompt):
                    if chunk:
                        collected.append(chunk)
                return _strip_roleplay_actions("".join(collected).strip())

            # 先收齐主生成文本再过护栏；不用 num_predict 硬截断
            text = await _collect(extra_instruction)
            if not text:
                text = "……我刚刚脑子空白了，主人再说一遍？"

            # 输出护栏：与近期回复高度重复/原样复读，或重复提醒已结束/已提醒过的实体 → 最多重生成 1 次
            if guard_on and text:
                blocked, cleaned, reason = _check_repeat_guard(text, recent_logs, released_inquiries)
                if blocked:
                    retry_text = await _collect(_REPEAT_RETRY_INSTRUCTION)
                    if retry_text:
                        blocked2, cleaned2, _ = _check_repeat_guard(retry_text, recent_logs, released_inquiries)
                        if blocked2:
                            text = cleaned2 or _REPEAT_SAFE_FALLBACK
                        else:
                            text = retry_text
                    else:
                        text = cleaned or _REPEAT_SAFE_FALLBACK

            # 主文案收齐后再输出（重生成不会重复吐给前端，也不硬砍内容）
            yield text

            # 云端硬核答案原样附在最后
            if verbatim:
                tail = "\n\n" + verbatim
                yield tail
                text = text + tail

            # 结尾 meta：纯文本流 + [[META]]
            yield f"\n[[META]]{build_meta(text)}"

            # 输出确认后：本轮确实包含了某待询问提醒 → 记次数与冷却起点（不只查不记）
            if guard_on and released_inquiries and text:
                for item in released_inquiries:
                    try:
                        if item.get("type") == "physics" and item.get("name") in text:
                            physics_manager.record_inquiry(item.get("name"), turn_ts=turn_ts)
                        elif item.get("type") == "event" and item.get("id"):
                            event_manager.record_inquiry(item.get("id"), turn_ts=turn_ts)
                    except Exception as e:
                        agents.log_cloud_failure("record_inquiry", str(e))

            # 保存器灵原文（不含 [[META]]）
            if not is_wakeup:
                assistant_text = text
                assistant_seq = memory_manager.save_short_term("assistant", assistant_text, ts=turn_ts)
                source_ptr = f"short_term:{user_seq},{assistant_seq}"
                # 主生成结束后才入队：后台压缩 + 五格提取（只拿原文）
                await worker.enqueue_turn(
                    user_msg=user_msg,
                    assistant_msg=assistant_text,
                    turn_ts=turn_ts,
                    source_ptr=source_ptr,
                    user_seq=user_seq,
                    assistant_seq=assistant_seq,
                )
        except asyncio.CancelledError:
            # 客户端断开：不保存半截回复、不入队，避免污染记忆
            raise
        except Exception as e:
          err = str(e)
          print(f"[生成] 异常：{err}")
          try:
            yield prompts.PHRASES["brain_short"].format(e=err)
            yield f"\n[[META]]{json.dumps({'action': '[动作: 冒烟]', 'emotion': '焦虑'}, ensure_ascii=False)}"
          except Exception:
           pass
    
        finally:
            if acquired:
                try:
                    worker.llm_lock.release()
                except Exception:
                    pass
            worker.end_generation()

    return StreamingResponse(generate(), media_type="text/plain; charset=utf-8")


@app.get("/emotion")
async def get_emotion():
    dom, intensity, state = emotion_engine.dominant_emotion()
    snap = emotion_engine.current_snapshot()
    return {"dominant": dom, "intensity": intensity, "state": state,
            "dominant_label": snap.get("dominant_label"),
            "intensity_level": snap.get("intensity_level"),
            "updated_at": snap.get("updated_at")}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
