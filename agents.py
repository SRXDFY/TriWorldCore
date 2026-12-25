# -*- coding: utf-8 -*-
"""
agents.py —— 多智能体协作层（模型调用全在这里；路由/温度判定查 config，不内联）
- compress_turns：轻、高频，本地 8B（代词还原 + 摘要），不进路由池
- extract_triples：重、低频，本地 14B（严格 JSON schema + 强校验），不进路由池
- 侦察兵 / 搜索 / 云端兜底 / 逻辑层 / 情绪层
"""
import asyncio
import json
import re
import time

import httpx
from openai import AsyncOpenAI

import config
import prompts

cloud_client = (AsyncOpenAI(api_key=config.CLOUD_API_KEY, base_url=config.CLOUD_BASE_URL)
                if config.CLOUD_API_KEY else None)


# ================= 失败判定 / 日志 =================
def _blank(text):
    return not (text or "").strip()


def log_cloud_failure(tag, detail=""):
    try:
        with open(config.CLOUD_ERROR_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": time.time(), "tag": tag, "detail": detail},
                               ensure_ascii=False) + "\n")
    except Exception:
        pass


def log_pronoun_result(rec):
    try:
        with open(config.BASE_DIR / "pronoun_log.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def log_bad_sample(kind, raw, reason):
    try:
        with open(config.BASE_DIR / "bad_samples.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": time.time(), "kind": kind, "reason": reason,
                                "raw": str(raw)[:500]}, ensure_ascii=False) + "\n")
    except Exception:
        pass


# ================= 本地 Ollama 通用调用（model 查 config 分工表） =================
async def _ollama_stream(messages, temperature, model=None, disable_think=False):
    payload = {
        "model": model or config.LOCAL_MODEL,
        "messages": messages,
        "stream": True,
        "options": {
            "temperature": temperature,
            "repeat_penalty": 1.15,
            "num_ctx": 8192,
            # 放开输出上限：长度靠提示词与自然表达控制，num_predict 只是安全上限，严禁当字数限制硬截断
            "num_predict": int(getattr(config, "LOCAL_NUM_PREDICT", 4096)),
        },
    }
    # 思考过程按 config 开关（默认开启 qwen3:14b 思考）；流里的 thinking 字段只作思考，不输出给用户
    payload["think"] = bool(getattr(config, "ENABLE_LOCAL_THINKING", True)) and not disable_think
    timeout = httpx.Timeout(config.OLLAMA_READ_TIMEOUT, connect=config.OLLAMA_CONNECT_TIMEOUT)
    async with httpx.AsyncClient(timeout=timeout) as client:
        async with client.stream("POST", config.OLLAMA_API, json=payload) as resp:
            resp.raise_for_status()
            async for line in resp.aiter_lines():
                if not line:
                    continue
                try:
                    chunk = json.loads(line)
                except json.JSONDecodeError:
                    continue
                msg = chunk.get("message") or {}
                content = msg.get("content")
                if content:
                    yield content

async def ollama_chat_full(messages, temperature, model=None, disable_think=False):
    parts = []
    async for p in _ollama_stream(messages, temperature, model, disable_think=disable_think):
        parts.append(p)
    return "".join(parts)


# ================= compress_turns（轻、高频，本地 8B，不进路由池） =================
async def compress_turns(evicted, recent_window=""):
    # 只压缩主人原话；器灵回复绝不进入摘要（防自身输出回流成长期记忆）
    user_turns = [str(e.get("content") or "").strip() for e in (evicted or [])
                  if isinstance(e, dict) and e.get("role") == "user" and str(e.get("content") or "").strip()]
    if not user_turns:
        return ""
    turns = "\n".join(f"主人: {t}" for t in user_turns)
    prompt = prompts.COMPRESS_TURNS_PROMPT.format(recent_window=recent_window or "无", turns=turns)
    messages = [{"role": "system", "content": "你是窗口摘要器，只整理主人原话，只输出摘要正文，绝不写入器灵说过的话。"},
                {"role": "user", "content": prompt}]
    model = config.MODEL_ROUTING["compress_turns"]["model"]
    try:
        return (await ollama_chat_full(messages, config.TEMP_COMPRESS, model=model)).strip()
    except Exception as e:
        log_cloud_failure("compress_turns", str(e))
        return ""


# ================= extract_triples（重、低频，本地 14B，严格 schema） =================
def _parse_json_array(raw):
    try:
        obj = json.loads(raw)
        if isinstance(obj, list):
            return obj
    except Exception:
        pass
    s, e = raw.find("["), raw.rfind("]")
    if s != -1 and e > s:
        try:
            obj = json.loads(raw[s:e + 1])
            if isinstance(obj, list):
                return obj
        except Exception:
            pass
    return []


def _validate_triple(t):
    if not isinstance(t, dict):
        return False
    for f in config.SCHEMA_REQUIRED_FIELDS:
        v = t.get(f)
        if f in ("subject", "predicate", "source_ptr") and not str(v).strip():
            return False
    emo = str(t.get("emotion_tag", "")).strip()
    if emo and emo not in config.EMOTION_LABELS:
        return False
    return True


async def extract_triples(staging_summaries):
    if not staging_summaries:
        return []
    lines = []
    for i, s in enumerate(staging_summaries):
        lines.append(f"[{i}] source_ptr={s.get('source_ptr', '')}\n{s.get('text', '')}")
    prompt = prompts.EXTRACT_TRIPLES_PROMPT.format(
        labels="、".join(config.EMOTION_LABELS), summaries="\n\n".join(lines))
    messages = [{"role": "system", "content": "你是三元组抽取器，只输出 JSON 数组。"},
                {"role": "user", "content": prompt}]
    model = config.MODEL_ROUTING["extract_triples"]["model"]
    try:
        raw = (await ollama_chat_full(messages, config.TEMP_EXTRACT, model=model)).strip()
    except Exception as e:
        log_cloud_failure("extract_triples", str(e))
        return []
    arr = _parse_json_array(raw)
    good = []
    for item in arr:
        if _validate_triple(item):
            good.append(item)
        else:
            log_bad_sample("bad_triple", item, "缺字段或情绪标签非法")
    return good


# ================= 前台扩写/理解（仅前台使用，绝不进入长期记忆抽取） =================
async def front_understand(user_msg, recent_context):
    """前台理解稿：只给最终回复做参考，不落盘、不进五格/记忆抽取。"""
    if not getattr(config, "ENABLE_FRONT_UNDERSTANDING", True):
        return ""
    prompt = prompts.FRONT_UNDERSTAND_PROMPT.format(
        recent_context=recent_context or "无", user_msg=user_msg)
    messages = [
        {"role": "system", "content": "你是前台对话理解助手，只输出一行简短理解摘要。"},
        {"role": "user", "content": prompt},
    ]
    model = config.MODEL_ROUTING["front_understand"]["model"]
    try:
        out = await ollama_chat_full(messages, config.TEMP_EXTRACT, model=model)
        return " ".join((out or "").strip().splitlines())[:200]
    except Exception as e:
        log_cloud_failure("front_understand", str(e))
        return ""


# ================= 后台五格提取（一次调用输出五格 JSON；输入仅原文） =================
def _empty_five_grid():
    return {"physical": [], "event": [], "memory": [],
            "emotion": {"tag": "平静", "intensity": "轻微", "polarity": "neutral"}}


def _strip_code_fence(raw):
    s = (raw or "").strip()
    if s.startswith("```"):
        s = re.sub(r"^```[a-zA-Z0-9_]*\s*", "", s)
        s = re.sub(r"\s*```$", "", s)
    return s.strip()


def _parse_json_object(raw):
    s = _strip_code_fence(raw)
    try:
        obj = json.loads(s)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass
    a, b = s.find("{"), s.rfind("}")
    if a != -1 and b > a:
        try:
            obj = json.loads(s[a:b + 1])
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
    return None


async def extract_five_grids(raw_text, source_ptr=""):
    """
    五格提取：物理格 / 事件格 / 记忆格 / 情绪格 / 时间戳格（时间戳由框架统一打底）。
    入参必须是原文对话（用户原话 + 器灵原始回复），禁止扩写稿/摘要。
    成功返回 dict；失败返回 None（调用方保留原文可重试，不污染长期数据）。
    """
    if not raw_text or not str(raw_text).strip():
        return _empty_five_grid()
    prompt = prompts.FIVE_GRID_PROMPT.format(
        raw_text=str(raw_text)[:4000], labels="、".join(config.EMOTION_LABELS))
    messages = [
        {"role": "system", "content": "你是五格提取器，只依据原文输出一个 JSON 对象，不要任何解释。"},
        {"role": "user", "content": prompt},
    ]
    model = config.MODEL_ROUTING["five_grid_extract"]["model"]
    try:
        raw = await ollama_chat_full(messages, config.TEMP_EXTRACT, model=model)
    except Exception as e:
        log_cloud_failure("five_grid_extract", str(e))
        return None
    obj = _parse_json_object(raw)
    if obj is None:
        log_bad_sample("five_grid", raw, "JSON 解析失败")
        return None
    grid = _empty_five_grid()
    for key in ("physical", "event", "memory"):
        val = obj.get(key)
        if isinstance(val, list):
            grid[key] = [x for x in val if isinstance(x, dict)]
    emo = obj.get("emotion")
    if isinstance(emo, dict):
        grid["emotion"] = emo
    return grid


# ================= 后台批量五格提取（输入仅主人原话+已有事件） =================
async def extract_five_grids_batch(batch_text, active_events_text=""):
    if not batch_text or not str(batch_text).strip():
        return _empty_five_grid()
    prompt = prompts.FIVE_GRID_BATCH_PROMPT.format(
        batch_text=str(batch_text)[:6000],
        active_events=active_events_text or "无",
        labels="、".join(config.EMOTION_LABELS))
    messages = [
        {"role": "system", "content": "你是批量五格提取器，只依据主人原话输出一个 JSON 对象，不要任何解释。"},
        {"role": "user", "content": prompt},
    ]
    model = config.MODEL_ROUTING["five_grid_extract"]["model"]
    try:
        raw = await ollama_chat_full(messages, config.TEMP_EXTRACT, model=model)
    except Exception as e:
        log_cloud_failure("five_grid_batch_extract", str(e))
        return None
    obj = _parse_json_object(raw)
    if obj is None:
        log_bad_sample("five_grid_batch", raw, "JSON 解析失败")
        return None
    grid = _empty_five_grid()
    for key in ("physical", "event", "memory"):
        val = obj.get(key)
        if isinstance(val, list):
            grid[key] = [x for x in val if isinstance(x, dict)]
    emo = obj.get("emotion")
    if isinstance(emo, dict):
        grid["emotion"] = emo
    return grid


# ================= 最终人格纯文本流式输出（首字优先） =================
async def persona_stream(user_msg, final_prompt, temperature=None):
    """
    最终人格回复：边生成边 yield 文本 chunk，不收集完整 JSON，满足首字优先。
    结尾 [[META]] 由 app 层在流结束后统一追加。
    """
    messages = [
        {"role": "system", "content": "你有情绪、有长期记忆。只输出要开口说的纯文本，不要 JSON、不要 [[META]]。"},
        {"role": "user", "content": final_prompt},
    ]
    async for chunk in _ollama_stream(messages, temperature or config.TEMP_EMOTION,
                                      model=config.LOCAL_MODEL, disable_think=False):
        if chunk:
            yield chunk


# ================= 语义路由（云端 Flash，超时/异常自动降级 local） =================
async def route_intent(user_msg, recent_context=""):
    """语义意图路由：只输出 local / search / hard；任何异常都降级 local。"""
    # 测试喂料期强制本地路由：直接短路，不调云端、不拖首字
    if getattr(config, "FORCE_LOCAL_ROUTE", False):
        return {"route": "local", "keywords": "", "reason": "force_local"}
    if not cloud_client:
        return {"route": "local", "keywords": "", "reason": "fallback_local"}
    try:
        prompt = prompts.ROUTER_PROMPT.format(
            recent_context=recent_context or "无", user_msg=user_msg)
        resp = await asyncio.wait_for(
            cloud_client.chat.completions.create(
                model=config.CLOUD_FLASH_MODEL,
                messages=[
                    {"role": "system", "content": "你是意图路由器，只输出 JSON，不要解释。"},
                    {"role": "user", "content": prompt},
                ],
                temperature=0.1,
                response_format={"type": "json_object"},
            ),
            timeout=4.0,
        )
        raw = (resp.choices[0].message.content or "").strip()
        obj = _parse_json_object(raw)
        if not isinstance(obj, dict):
            obj = json.loads(raw)
        route = str(obj.get("route") or "local").strip().lower()
        if route not in ("local", "search", "hard"):
            route = "local"
        keywords = str(obj.get("keywords") or "").strip() if route in ("search", "hard") else ""
        reason = str(obj.get("reason") or "")
        return {"route": route, "keywords": keywords, "reason": reason}
    except Exception as e:
        log_cloud_failure("route_intent", str(e))
        return {"route": "local", "keywords": "", "reason": "fallback_local"}


# ================= 侦察兵（云端，规则拿不准时调用；仅兼容保留） =================
async def scout(user_msg, recent_context):
    if not cloud_client:
        return False, user_msg
    prompt = prompts.SCOUT_PROMPT.format(recent_context=recent_context, user_msg=user_msg)
    try:
        resp = await cloud_client.chat.completions.create(
            model=config.CLOUD_MODEL,
            messages=[{"role": "user", "content": prompt}],
            response_format={"type": "json_object"}, temperature=0.1)
        result = json.loads(resp.choices[0].message.content.strip())
        return result.get("need_search", False), result.get("keywords", user_msg)
    except Exception as e:
        print(f"[侦察兵] 出错：{e}")
        return False, user_msg


# ================= 联网搜索 =================
async def search_web(query):
    if not config.TAVILY_API_KEY:
        return ""
    url = "https://api.tavily.com/search"
    payload = {"api_key": config.TAVILY_API_KEY, "query": query,
               "search_depth": "basic", "max_results": 3}
    try:
        async with httpx.AsyncClient() as client:
            res = await client.post(url, json=payload, timeout=15.0)
            res.raise_for_status()
            data = res.json()
            return "\n".join(f"来源：{r.get('url', '')}\n内容：{r.get('content', '')}"
                             for r in data.get("results", []))
    except Exception as e:
        print(f"[搜索] 失败：{e}")
        return ""


# ================= 云端合成 / 硬核兜底 =================
async def cloud_answer(user_msg, search_result="", mode="synthesize"):
    if not cloud_client:
        return ""
    if mode == "synthesize":
        prompt = prompts.CLOUD_SYNTHESIZE_PROMPT.format(user_msg=user_msg, search_result=search_result)
    else:
        prompt = prompts.CLOUD_HARD_PROMPT.format(user_msg=user_msg)
    try:
        resp = await cloud_client.chat.completions.create(
            model=config.CLOUD_MODEL,
            messages=[{"role": "user", "content": prompt}],
            temperature=config.TEMP_CLOUD, max_tokens=800)
        return resp.choices[0].message.content.strip()
    except Exception as e:
        print(f"[云端] 出错：{e}")
        return ""


# ================= 逻辑层（本地，温度 0.1） =================
async def logic_skeleton(user_msg, recent_context, tree_context, time_anchor):
    context = f"【时间】{time_anchor}\n【近期】{recent_context}\n【记忆】{tree_context}"
    prompt = prompts.LOGIC_SKELETON_PROMPT.format(context=context, user_msg=user_msg)
    messages = [
        {"role": "system", "content": "你是逻辑层。只输出事实与结论，不要任何情绪、语气词、人格。最多 3 行。"},
        {"role": "user", "content": prompt},
    ]
    return (await ollama_chat_full(messages, config.TEMP_LOGIC)).strip()


# ================= 情绪层（本地，温度 0.75，输出 JSON） =================
async def emotion_rewrite(skeleton, user_msg, persona, extra=""):
    # TODO(P2-人格保护)：重写后校验人格特征词，不含则回退第一趟结果
    prompt = prompts.EMOTION_REWRITE_PROMPT.format(
        persona=persona, skeleton=skeleton, extra=extra or "无", user_msg=user_msg)
    messages = [
        {"role": "system", "content": "你是一个会说话、有情绪、腹黑傲娇的赛博器灵。严格遵守输出 JSON 格式。"},
        {"role": "user", "content": prompt},
    ]
    raw = (await ollama_chat_full(messages, config.TEMP_EMOTION)).strip()
    return parse_emotion_json(raw)


def parse_emotion_json(raw):
    """三级容错：json.loads → 掐头去尾 → 正则捞 text。全失败时以原文兜底。"""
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
    m = re.search(r'"text"\s*:\s*"((?:[^"\\]|\\.)*)"', raw, re.S)
    text = m.group(1) if m else raw
    return {"text": text, "action": "[动作: 发呆]", "emotion": "平静"}
