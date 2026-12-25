# -*- coding: utf-8 -*-
"""
config.py —— 全局配置中心
集中管理：同义词归一表 / 锚点参数 / 情绪标签枚举 / 半衰期 / 打分系数 / 声明式路由表 / 模型分工表。
所有敏感信息从环境变量读取；所有"调参"只动这里。
"""
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
STATIC_DIR.mkdir(exist_ok=True)


def _load_dotenv():
    env_file = BASE_DIR / ".env"
    if not env_file.exists():
        return
    with open(env_file, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_dotenv()

# ================= 模型（本地 Ollama） =================
OLLAMA_API = os.getenv("OLLAMA_API", "http://localhost:11434/api/chat")
OLLAMA_CONNECT_TIMEOUT = float(os.getenv("OLLAMA_CONNECT_TIMEOUT", "10"))   # 连不上快速失败
OLLAMA_READ_TIMEOUT = float(os.getenv("OLLAMA_READ_TIMEOUT", "300"))        # 流式读取超时，防永久挂起
LOCAL_MODEL = os.getenv("LOCAL_MODEL", "qwen3:14b")            # 生成回答/反问（本地档）暂时改的为了训练数据
COMPRESS_MODEL = os.getenv("COMPRESS_MODEL", "qwen3:14b")       # compress_turns（轻、高频）
EXTRACT_MODEL = os.getenv("EXTRACT_MODEL", "qwen3:14b")        # extract_triples（旧，仅兼容保留）这个也是暂时改一下
EXTRACT_MODEL_FALLBACK = os.getenv("EXTRACT_MODEL_FALLBACK", "qwen3:14b")   # 显存不足降级
FIVE_GRID_MODEL = os.getenv("FIVE_GRID_MODEL", EXTRACT_MODEL)  # 后台五格提取（串行、低频）
FRONT_UNDERSTAND_MODEL = os.getenv("FRONT_UNDERSTAND_MODEL", COMPRESS_MODEL)  # 前台扩写/理解（仅前台，禁止进长期抽取）
# === 世界框架（直觉检索） ===
WORLD_FRAMEWORK_PATH = "./data/world_framework.jsonl"
WORLD_INTUITION_MODEL = COMPRESS_MODEL  # 复用已有的 8b 小模型
# ================= 云端（DS FLASH：检索 query 抽三元组 + 生成回答云端档） =================
CLOUD_API_KEY = os.getenv("CLOUD_API_KEY", "")
CLOUD_BASE_URL = os.getenv("CLOUD_BASE_URL", "https://api.deepseek.com/v1")
CLOUD_MODEL = os.getenv("CLOUD_MODEL", "deepseek-flash")
CLOUD_FLASH_MODEL = os.getenv("CLOUD_FLASH_MODEL", "deepseek-flash")
   # 检索三元组专用轻量档

TAVILY_API_KEY = os.getenv("TAVILY_API_KEY", "")

# ================= 温度分层（声明式，代码只引用不内联） =================
TEMP_LOGIC = 0.1
TEMP_EMOTION = 0.65
TEMP_CLOUD = 0.3
TEMP_COMPRESS = 0.2
TEMP_EXTRACT = 0.1

# ================= 轻量检索同义簇（只供检索扩展和反转降养老，不做写入替换） =================
SYNONYM_CLUSTERS = [
    ("导员", "辅导员"),
    ("女朋友", "女友", "对象"),
]
# ================= 锚点分类（0.1） =================
ENTITY_ANCHOR_MAX_EDGES = 5         # 实体锚点连线上限（建议 3~5）
FEELING_ANCHOR_MAX_EDGES = 10       # 感受锚点连线上限（建议 8~12）
FEELING_HIT_DISCOUNT = 0.6          # 感受锚点命中打折系数
FEELING_NOT_IN_TABLE_DOWNGRADE = True   # 感受词未命中词表 → 降级为原子字段，不建节点

# ================= 情绪标签枚举（全链路唯一来源；纯离散标签，无五维映射） =================
EMOTION_LABELS = [
    "开心", "难过", "焦虑", "疲惫", "兴奋",
    "平静", "傲娇", "关心", "担忧", "愤怒", "委屈", "烦躁",
]
NEGATIVE_EMOTIONS = {"愤怒", "烦躁", "委屈", "难过", "焦虑", "疲惫", "担忧"}
POSITIVE_EMOTIONS = {"开心", "兴奋", "关心", "傲娇"}
EMOTION_MULTIPLIER = {"平淡": 1.0, "轻微": 1.1, "强烈": 1.3, "极端": 1.5}

# ================= 半衰期（惰性结算 + 命中回血） =================
HALF_LIFE_NORMAL_DAYS = 7.0
HALF_LIFE_CORE_DAYS = 30.0
HALF_LIFE_CONSTITUTIONAL_DAYS = 90.0
DECAY_STAGE_MAX = 8

# ================= 虚拟时间轴（tick：1 tick = 6小时） =================
TICK_HOURS = 6
TICKS_PER_DAY = 4                  # 4 tick = 1天
TICKS_PER_WEEK = 28                # 28 tick = 1周
TICKS_PER_MONTH = 120              # 120 tick = 1月

# 半衰期统一换算成 tick
HALF_LIFE_NORMAL_TICKS = 28          # 7天
HALF_LIFE_CORE_TICKS = 120           # 30天
HALF_LIFE_CONSTITUTIONAL_TICKS = 360 # 90天

# 过期/巡检换算成 tick（1 tick = 6 虚拟小时；4 tick = 1 虚拟天；28 tick = 1 周）
# 标定对照：4 tick=1天，8 tick=2天，20 tick=5天。改阈值前先按这个换算成“几轮对话”。
EVENT_SHORT_TASK_TTL_TICKS = 6       # 6 tick = 36 虚拟小时（约 6 轮有效对话）
PHYSICS_EXPIRE_TICKS = 8             # 8 tick = 48 虚拟小时（约 8 轮有效对话）
EMOTION_DECAY_HALF_LIFE_TICKS = 1    # 6 虚拟小时

# ================= 边权（统一口径，必须一起看） =================
# 数值关系（禁止再出现“存储封顶 5.0、读取封顶 1.0”的混乱）：
#   FORGET_THRESHOLD(0.05) < PENSION_SCORE_FLOOR(0.06) < PENSION_WEIGHT(0.1)
#   < EDGE_BASE_WEIGHT(0.5) < EDGE_FULL_WEIGHT(1.0)
#   EDGE_FULL_WEIGHT == EDGE_CAP == SCORE_CAP == 1.0
#
# 统一规则：
# 1) 存储的 raw 是裸值，写入时统一 clamp 到 [0, EDGE_FULL_WEIGHT]，读写同一把尺子；
# 2) 读取/评分统一 clamp 到 SCORE_CAP（=1.0）；
# 3) 普通新线 raw = EDGE_BASE_WEIGHT；态度反转/矛盾后的新线 raw = EDGE_FULL_WEIGHT（拉满）；
# 4) 同逻辑类型重复/命中回血：先按半衰期结算当前 raw，再 + EDGE_EVIDENCE_BOOST，
#    最后 clamp 到 EDGE_FULL_WEIGHT；负向重复不加强（NEGATIVE_REPEAT_NO_BOOST）；
# 5) 养老线（矛盾/态度反转的旧线）：raw 固定 PENSION_WEIGHT(0.1)，读取时经衰减后用
#    PENSION_SCORE_FLOOR(0.06) 托底，永远高于 FORGET_THRESHOLD(0.05)，可被检索但不抢戏；
#    养老线豁免出边上限剪枝，旧线永不删除。
EDGE_FULL_WEIGHT = 1.0               # 边权拉满裸值，也是所有写入/回血的上限
SCORE_CAP = 1.0                      # 读取/评分封顶（与 EDGE_FULL_WEIGHT 一致）
EDGE_CAP = EDGE_FULL_WEIGHT          # 兼容旧名：等价 EDGE_FULL_WEIGHT，不再使用 5.0
EDGE_BASE_WEIGHT = 0.5               # 新边初始权重（探索保底分）
EDGE_EVIDENCE_BOOST = 0.3            # 同逻辑线重复/命中回血单次增量
REPEAT_CAP_K = 0.2                   # 重复升权：min(1.0, log2(N+1)*k)（保留旧参数）
NEGATIVE_REPEAT_NO_BOOST = True      # 负向重复不得当作正向强化
FORGET_THRESHOLD = 0.05              # 读取权重低于此 → 视为遗忘（养老线由 floor 托底豁免）
PENSION_WEIGHT = 0.1                 # 养老线裸值（态度反转/矛盾的旧线降到这）
PENSION_SCORE_FLOOR = 0.06           # 养老线读取托底值：> FORGET_THRESHOLD 且 < PENSION_WEIGHT

# 权重不变式：任何调参破坏以下关系都会在导入 config 时立刻报错
assert FORGET_THRESHOLD < PENSION_SCORE_FLOOR < PENSION_WEIGHT <= EDGE_FULL_WEIGHT
assert EDGE_FULL_WEIGHT == SCORE_CAP == EDGE_CAP

# ================= 多逻辑线图谱 =================
LOGIC_LINE_TYPES = ("逻辑", "因果", "矛盾", "关系")   # 同一对主体允许并行多条不同类型线
LEGACY_RELATION_TO_LOGIC = {"指向": "逻辑", "伴随": "关系", "引发": "关系"}  # 旧 relation_type 迁移映射
PENSION_PRUNE_EXEMPT = True          # 养老线不参与出边上限剪枝（必须为 True：保证旧线不删）

# ================= 三层分数（加权和，封顶，各算各的；SCORE_CAP 在上方权重口径中统一） =================
SCORE_W_S1 = 0.5     # 起点命中分权重
SCORE_W_S2 = 0.35    # 路径分权重
SCORE_W_S3 = 0.15    # 节点保底分权重
HOP_LIMIT = 3        # 顺边爬行跳数硬上限（仅保险）

# ================= 动词反向锁定打分（3′） =================
PRONOUN_W1 = 0.5          # 归一化边权
PRONOUN_W2 = 0.3          # 时效衰减函数
PRONOUN_W3 = 0.2          # 近三句命中(0/1)
PRONOUN_MARGIN = 0.15     # top1 - top2 >= margin 才判定成功
PRONOUN_RECENT_N = 3

# ================= 核心实体白名单（S3 保底；逆词频在此换岗） =================
CORE_ANCHORS = []                        # 例：["导师", "女朋友"]
CORE_APPEARANCE_THRESHOLD = 20          # 出现次数超过阈值 → 识别为核心实体（从 8 提高到 20，防高频词过早封核心霸屏）

# ================= 宪法记忆 =================
CONSTITUTIONAL_ANCHORS = []              # 与长期目标相关，权重锁定、长半衰期

# ================= 时间锚点 =================
TIME_ANCHOR_TTL_SECONDS = 6 * 3600   # 6 小时刷新一次

# ================= 滑动窗口（注意力瘦身：只给前台最近约 3 轮原文） =================
# WINDOW_ORIGINAL_KEEP = 6 → 最近约 3 轮（3 条 user + 3 条 assistant），既防注意力稀释，
# 又让模型能看到“上轮已提醒过 / 主人已说结束”。
WINDOW_ORIGINAL_KEEP = 6     # 原文区保留句数（主人原话逐字保留；器灵回复只留极短主题标签）
SUMMARY_MAX_CHARS = 400      # 前段摘要硬上限：超过时只保留尾部，防长跑膨胀
SUMMARY_MIN_USER_SUPPORT = 0.45  # 摘要句必须与用户原话有一定字面/同义重合，否则丢弃
ASSISTANT_TOPIC_MAX_CHARS = 24   # 短期窗口里器灵侧只保留主题标签的最大长度
STAGING_MAX_CHARS = 500      # 记忆 staging 批量落盘触发字数（按待落图逻辑线内容的 JSON 字符数）
STAGING_FLUSH_COUNT = 200    # 记忆 staging 条数兜底阈值（防止长文本一直不落盘）

# ================= 增量画线 =================
# 多逻辑线去重键：同一对主体 + 同一逻辑类型 + 同方向才合并；不同逻辑类型独立开线
EDGE_DEDUP_KEYS = ("from_anchor", "to_anchor", "logic_type", "direction")
TEMP_EDGE_EXPLORE_WEIGHT = 0.5           # 临时边探索保底分

# ================= 三元组质量闭环 =================
SAMPLE_N = 5                             # 每批随机抽样导出条数
SCHEMA_REQUIRED_FIELDS = ["subject", "predicate", "modifier", "emotion_tag", "source_ptr"]

# ================= 持久化（其余路径统一在底部三世界配置中定义） =================
EMOTION_FILE = BASE_DIR / "emotion_state.json"
TRIPLET_CACHE_DIR = BASE_DIR / "triplet_cache"      # 云端检索三元组缓存分片
TRIPLET_CACHE_SHARD_SIZE = int(os.getenv("TRIPLET_CACHE_SHARD_SIZE", "200"))
CLOUD_ERROR_LOG = BASE_DIR / "cloud_error.jsonl"

# ================= 声明式模型分工表（0.5；app.py 只查表） =================
MODEL_ROUTING = {
    "normalize":        {"engine": "code"},
    "scoring":          {"engine": "code"},
    "edge_weight":      {"engine": "code"},
    "compress_turns":   {"engine": "local", "model": COMPRESS_MODEL},
    "extract_triples":  {"engine": "local", "model": EXTRACT_MODEL, "fallback": EXTRACT_MODEL_FALLBACK},  # 旧，仅兼容
    "five_grid_extract": {"engine": "local", "model": FIVE_GRID_MODEL, "fallback": EXTRACT_MODEL_FALLBACK},
    "front_understand": {"engine": "local", "model": FRONT_UNDERSTAND_MODEL},
    "generate_answer":  {"engine": "router"},   # 唯一进路由池
    "counter_question": {"engine": "router"},
}

# ================= 声明式生成路由表（app.py 只查表，不写内联条件） =================
GENERATE_ROUTING = {
    "search": {
        "triggers": ["最新", "新闻", "热搜", "实时", "查一下", "帮我查", "搜索",
                     "资讯", "行情", "天气", "股价", "排名", "发生什么"],
        "engine": "cloud", "model": CLOUD_MODEL, "temperature": TEMP_CLOUD,
    },
    "hard": {
        "triggers": ["重构", "debug", "报错", "数学题", "微积分", "微分", "积分", "证明", "推导",
                     "算法", "复杂度", "leetcode", "栈溢出", "exception", "traceback", "代码",
                     "函数", "优化", "配置", "部署", "端口", "编译", "驱动",
                     "linux", "docker", "命令", "教程", "环境变量", "依赖", "原理",
                     "防火墙", "路由"],
        "engine": "cloud", "model": CLOUD_MODEL, "temperature": TEMP_CLOUD,
    },
    "local": {
        "engine": "local", "model": LOCAL_MODEL,
        "logic_temperature": TEMP_LOGIC, "emotion_temperature": TEMP_EMOTION,
    },
}

# ================= 三世界路径配置 =================
MEMORY_DIR = BASE_DIR / "memory_world"
PHYSICS_DIR = BASE_DIR / "physics_world"
EVENT_DIR = BASE_DIR / "event_world"

# 确保文件夹存在
for d in [MEMORY_DIR, PHYSICS_DIR, EVENT_DIR]:
    d.mkdir(exist_ok=True)

# --- 记忆世界路径 ---
MEMORY_FILE = MEMORY_DIR / "memory_graph.jsonl"
SHORT_TERM_FILE = MEMORY_DIR / "short_term.json"
STAGING_FILE = MEMORY_DIR / "long_term_staging.json"
MEMORY_LEGACY_STAGING_FILE = MEMORY_DIR / "legacy_staging_summaries.json"

# --- 物理世界路径 ---
PHYSICS_STATE_FILE = PHYSICS_DIR / "physics_state.json"
PHYSICS_BUFFER_FILE = PHYSICS_DIR / "physics_buffer.jsonl"
PHYSICS_STATE_SCHEMA_VERSION = 2
PHYSICS_BUFFER_FLUSH_COUNT = 10          # 物理缓冲攒够这么多条 → 批量落长期（恢复批量语义）
PHYSICS_BUFFER_FLUSH_CHARS = 500         # 或缓冲字符数达到阈值 → 批量落长期
PHYSICS_EXPIRE_HOURS = 24.0              # 动产超过 24 小时未更新 → 生成待询问事项
PHYSICS_UNKNOWN_STATES = {"未知", "无状态", ""}
PHYSICS_IMMOVABLE_OBJECTS = {"床", "书桌", "宿舍", "墙", "电脑主机"}   # 不动产：不随便改状态
PHYSICS_MOVABLE_OBJECTS = {"显卡坞", "矿泉水", "手机", "钥匙", "书", "笔"}  # 动产

# --- 事件世界路径 ---
EVENT_HISTORY_FILE = EVENT_DIR / "event_history.json"
TODO_TASKS_FILE = EVENT_DIR / "todo_tasks.json"
EVENT_BUFFER_FILE = EVENT_DIR / "event_buffer.jsonl"
EVENT_INSPECT_LOG_FILE = EVENT_DIR / "inspect_log.jsonl"
EVENT_SCHEMA_VERSION = 2
EVENT_BUFFER_FLUSH_COUNT = 10            # 事件缓冲攒够这么多条 → 批量落长期（恢复批量语义）
EVENT_BUFFER_FLUSH_CHARS = 800           # 或缓冲字符数达到阈值 → 批量落长期
EVENT_SHORT_TASK_TTL_HOURS = 6.0         # 短期任务超过 6 小时无动静 → 巡检清理（养老，不删历史）
EVENT_INSPECT_INTERVAL_HOURS = 6.0       # 6 小时巡检一次
EVENT_KINDS = ("short", "long")           # 短期任务 / 长期任务
TODO_STATUSES = ("ongoing", "suspend", "done", "abandon")
EVENT_WHITELIST_SUMMARIES = []            # 事件摘要白名单关键词；命中则永不自动清理

# ================= 情绪人脑化（乘数与强度分档） =================
# EMOTION_MULTIPLIER 已在上方定义；这里补数值强度 → 分档的统一映射
EMOTION_INTENSITY_LEVELS = ("平淡", "轻微", "强烈", "极端")
EMOTION_NUMERIC_THRESHOLDS = ((0.25, "平淡"), (0.50, "轻微"), (0.75, "强烈"), (1.01, "极端"))
# 5 维连续情绪键 ↔ config 12 个中文标签（用于事件/记忆边绑定与展示）
EMOTION_KEY_TO_LABEL = {"happy": "开心", "sad": "难过", "anxious": "焦虑", "tired": "疲惫", "excited": "兴奋"}
EMOTION_LABEL_TO_KEY = {
    "开心": "happy", "兴奋": "excited", "难过": "sad", "焦虑": "anxious", "疲惫": "tired",
    "担忧": "anxious", "关心": "happy", "傲娇": "happy", "平静": "happy",
    "愤怒": "anxious", "委屈": "sad", "烦躁": "anxious",
}

# ================= 代词兜底（不抢答，最多给候选提示） =================
PRONOUN_TOKENS = ("它", "他", "她", "这个", "那个")
PRONOUN_FALLBACK_ORDER = ("short_term", "physics", "event", "memory")
PRONOUN_ALLOW_FORCE_COUNTER_QUESTION = False   # 禁止框架强制截胡反问
PRONOUN_MAX_HINTS = 2                          # 拿不准时最多给几个候选提示

# ================= 记忆防污染：双通道 + 来源标记 =================
# 事实卡只放行 source_role == "user" 或 confirmed == True 的记录；可单关回滚
ENABLE_SOURCE_ROLE_FILTER = True
# 器灵自述旁路（承诺/自我设定/立场），只保持前后一致，不进事实卡
ENABLE_SELF_CARD_CHANNEL = True
SELF_NOTE_MAX_CHARS = 40              # 自述单条最大长度（过长建议/故事不得进 self_card）
SELF_NOTE_BAD_MARKERS = ("劝你", "上次", "之前", "某云", "每天", "这波不亏")  # 带旧事例/说教口吻的句子不入自述
SOURCE_TRUST_USER = 1.0                 # user 侧可信度（仅诊断/预留，当前不参与检索打分）
SOURCE_TRUST_PERSONA = 0.2              # persona 侧可信度（0.0~0.3；仅诊断/预留，未接入排序乘数）
# 来源可信度硬校验统一阈值：物理/事件/记忆三处共用同一个字面+同义二元组重合率阈值
SOURCE_VALIDATE_MIN_RATIO = 0.3
# 事件去重：关键词重合率阈值（低于则新建事件）+ 同一事件摘要变体上限（原摘要不覆盖）
EVENT_DEDUP_OVERLAP_RATIO = 0.6
EVENT_MAX_SUMMARY_VARIANTS = 3

# ================= 输出饱满度与防重复 =================
LOCAL_NUM_PREDICT = 4096            # 本地 14B 输出上限（只是上限，严禁当字数限制硬截断）
ENABLE_LOCAL_THINKING = True        # 本地 qwen3:14b 思考过程开关（显存不足可显式关）
INQUIRY_MAX_TIMES = 2               # 同一实体/事项最多追问次数
INQUIRY_COOLDOWN_TICKS = 2          # 两次追问之间至少冷却 tick 数
ENABLE_REPEAT_GUARD = True          # 输出层防复读/防重复提醒开关
ENABLE_PROACTIVE_INQUIRY_IN_FACT_CARD = False  # 物理世界降为“确认型辅佐”：不再主动把待询问模板塞进事实卡
# 物理状态词质量：动作词/过长描述不得当状态（避免“放置/悬挂/标上去了”进入事实卡）
PHYSICS_VAGUE_STATES = {
    "放置", "悬挂", "放在", "放到", "挪到", "被放到", "被挪到", "标上去了",
    "贴着", "拿着", "使用中", "被使用", "被移动", "移动", "摆放", "存放",
}
PHYSICS_MAX_STATE_CHARS = 24
# ================= 批量五格提取 =================
FIVE_GRID_BATCH_TURNS = 4           # 攒够几轮用户有效对话才做一次五格抽取（减少调用/提高事件上下文）
FIVE_GRID_BATCH_IDLE_SECONDS = 20   # 队列空闲多久后自动落最后一批（防尾巴丢失）
EVENT_DONE_RECALL_TICKS = 40        # 已完成事件可被事实卡回忆的 tick 窗口（约 10 虚拟天）
# 物理格黑名单：比喻/身体部位/抽象名词不得当作物件写入物理世界
PHYSICS_BLOCKED_OBJECTS = {
    "脑子", "脑袋", "身体", "人", "主人", "模型", "清单", "任务", "问题", "时间",
    "状态", "情绪", "计划", "目标", "事情", "东西", "方案", "办法", "资料", "参考",
    "考试", "跨考", "焦虑", "压力", "复习", "消息", "信息", "内容", "情况", "结果",
    "重点", "难点", "概念", "原理", "经验", "教训", "表情包", "纪念品",
}
# 用户明确结束/处理完/无需再管的关键词（命中且来源为用户侧/已确认时关闭追问）
INQUIRY_TERMINAL_KEYWORDS = (
    "喝完了", "喝光了", "喝掉了", "喝掉", "喝光",
    "扔了", "扔掉了", "丢掉", "丢了",
    "盖好了", "盖好", "盖上了", "收起来了", "收好了", "放好了",
    "还了", "还回去", "归还了", "处理了", "处理完", "处理掉了",
    "搞定了", "弄好了", "修好了", "关了", "关掉了", "结束了", "找到了", "找着了",
    "知道了", "不用管了", "不用管", "不用问了", "不用再问", "别问了", "别再提了", "别再提", "别再问", "别管了", "没事了", "已经好了",
)
# 五格物理格抽到这些终态词 + 用户侧来源时，也直接关闭追问
INQUIRY_TERMINAL_STATE_KEYWORDS = (
    "已处理", "处理完", "已完成", "已结束", "已扔掉", "已丢弃", "已经扔了", "扔了",
    "已喝完", "喝完", "喝光", "已盖好", "盖好了", "已收好", "收好了", "已归还", "还了",
    "没了", "失效", "已关闭", "终止", "已解决", "找到了", "找着了", "被归还", "已归还", "归还了", "被扔掉",
)
PERSONA_SELF_NOTES_FILE = MEMORY_DIR / "persona_self_notes.jsonl"
SELF_CARD_MAX_ITEMS = 2                 # 自述卡最多注入条数
SELF_CARD_MAX_CHARS = 160               # 自述卡总长上限（防撑胖人格 Prompt）
SELF_NOTES_MAX_KEEP = 300               # 自述旁路读取最近 N 条
PENDING_PROMOTE_TICKS = 20              # persona 猜测的待确认观察窗口（tick）

# ================= 后台串行队列 =================
BACKGROUND_QUEUE_MAXSIZE = 256
BACKGROUND_LOG_FILE = BASE_DIR / "background_worker.jsonl"
FORCE_LOCAL_ROUTE = True                      # 测试喂料期全走本地；测完语义路由再改 False
ENABLE_FRONT_UNDERSTANDING = False            # 测试期关闭前台理解，减少一次本地模型调用和脑补
FIVE_GRID_MAX_RETRIES = 2                     # 五格提取失败重试次数（失败不污染长期数据）
