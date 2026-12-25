# 器灵 · 三世界长期记忆与状态框架

面向本地大模型（Qwen3-14B）的三世界长期记忆与状态框架：短期滑窗 + 五格批量抽取 + 多逻辑线图谱 + 物理台账 + 事件状态机 + 双通道来源标记 + 注意力瘦身 + 防重复护栏，解决失忆、无物理/事件概念、幻觉回流与角色扮演失控。

---

## 它解决什么问题

| 问题 | 对应机制 |
| --- | --- |
| 容易失忆 | 短期窗口 / 压缩摘要（≤400 字，只保留能在主人原话中找到依据的句子）/ 长期图谱（tick 半衰期衰减 + 命中回血；矛盾反转旧线降为养老线，不删除）/ 虚拟时钟衰减 |
| 没有物理概念 | 物理世界台账：动产 / 不动产 / 人物地点 / 状态；动产未知或过期会标待询问，但**主动追问默认关闭**，事实卡只给“最后一次确认过”的记录 |
| 没有事件感 | 事件与待办状态机：short / long × ongoing / suspend / done / abandon；短期任务超时养老、不删历史，长期任务不自动结束；每轮到点巡检 |
| 幻觉回流 | 双通道来源：批量五格只喂主人原话，每条须有 `source_seq` + 逐字 `evidence` 才收；器灵自述单独旁路存 JSONL，注入时明确标“自述非事实”；主人明确肯定上一轮时，可把上一轮关联的 persona 记录 / 自述晋升为 `confirmed` |
| 注意力稀释 | 窗口只留最近 6 条（主人原话逐字，器灵侧仅保留 ≤24 字主题标签）、事实卡 ≤80 字、净化掉权重 / 箭头 / tick / JSON 字段名等机器文本 |
| 重复追问 | 终态关键词直接关闭事项 + 输出层防复读 / 防重复提醒（最多重生成 1 次）；询问上限 2 次 + 冷却 2 tick 已实现，但主动追问模板默认关闭（`ENABLE_PROACTIVE_INQUIRY_IN_FACT_CARD = False`） |
| 角色扮演 / 舞台腔 | Prompt 底线约束 + 清理括号内的神态 / 动作描写（关键词启发式，只能抑制） |
| 情绪机械 / 只复读主人 | 情绪状态机：主人情绪与器灵情绪分离，5 维 + 12 标签、tick 衰减、反应矩阵；通过 `/emotion` 与每轮 `[[META]]` 暴露 |

---

## 架构简图

```text
POST /chat
   │
   ▼
预处理：唤醒短句判定（≤2 字不推进 tick、不入窗口、不入队）
        → tick 推进（有效对话每轮 +1，1 tick = 6 虚拟小时）
        → 情绪状态机更新
   │
   ▼
路由：FORCE_LOCAL_ROUTE=True 时全走本地；否则云端语义路由 local / search / hard
   │
   ▼
事实卡（用户侧事实，≤80 字） + 自述卡（器灵承诺 / 设定 / 立场，旁路）
   │
   ▼
极简 Prompt（身份底线 + 时间锚点/情绪一行 + 最近原文 + 可选事实卡 + 当前原话）
   │
   ▼
Qwen3-14B 本地生成（Ollama 流式读取；收齐后过护栏，再整段返回）
   │
   ▼
输出护栏（清括号舞台动作、防复读 / 防重复提醒；命中最多重生成 1 次）
   │
   ▼
入队（后台串行 worker，后台模型调用与主生成共用本地模型锁）
   │
   ├─▶ 窗口压缩（被挤出原文 → 摘要；仅保留可追溯到主人原话的句子）
   ├─▶ 五格批量抽取（攒满 FIVE_GRID_BATCH_TURNS=4 轮或空闲 20s 触发；
   │                 输入只含主人原话 + 活跃事件摘要，不送器灵原句；
   │                 每条产出须 source_seq + 逐字 evidence 命中主人原话，失败重试 ≤2 次）
   │       ├─▶ 记忆格 → 记忆世界：实体 / 感受锚点 + 多逻辑线图谱（逻辑 / 因果 / 矛盾 / 关系）
   │       ├─▶ 物理格 → 物理世界：动产 / 不动产 / 状态（含黑名单与模糊状态词过滤）
   │       ├─▶ 事件格 → 事件世界：事件 / 待办（short / long；ongoing / suspend / done / abandon）
   │       ├─▶ 情绪格 → 情绪引擎（主人 / 器灵双状态）
   │       ├─▶ 时间戳格 → 统一 turn_ts
   │       └─▶ 自述旁路 → persona_self_notes.jsonl（只收承诺 / 自我设定 / 立场）
   └─▶ 巡检（每轮按 turn_ts 触发 + 后台每 30 分钟真实时间兜底：
             只处理短期事件超时养老；长期 / 人工改过 / 白名单跳过，不删历史）
```

> 可选云端链路（`FORCE_LOCAL_ROUTE = False` 且配置了 `CLOUD_API_KEY`）：语义路由为 `search` 时走 Tavily 检索 + 云端合成，为 `hard` 时云端答案在本地开场白之后原样附在回复末尾。默认 `FORCE_LOCAL_ROUTE = True`，不走云端。

### 三世界目录

| 世界 | 目录 | 内容 |
| --- | --- | --- |
| 记忆世界 | `memory_world/` | `memory_graph.jsonl` 多逻辑线图谱、`short_term.json` 短期窗口与摘要、`long_term_staging.json` 记忆格待落盘缓冲、`persona_self_notes.jsonl` 自述旁路、`clock.json` 虚拟时钟 |
| 物理世界 | `physics_world/` | `physics_state.json` 台账（动产 / 不动产 / 人物地点 / 状态 / 来源与待询问字段）、`physics_buffer.jsonl` 批量缓冲 |
| 事件世界 | `event_world/` | `event_history.json` 事件历史、`todo_tasks.json` 待办、`event_buffer.jsonl` 缓冲、`inspect_log.jsonl` 巡检日志 |

根目录运行时数据还有：`emotion_state.json`（情绪状态）、`background_worker.jsonl`（后台日志）、`pronoun_log.jsonl`（代词诊断）、`feed_log.jsonl`（喂料日志）、`triplet_cache/`（云端检索三元组缓存）、`backup/`（迁移 / 重建前的备份）。

---

## 快速开始

环境：Windows，Python 3.12（实测 3.12.10），本地已安装并启动 [Ollama](https://ollama.com)。

```powershell
# 1. 安装依赖（requirements.txt 为本机完整环境快照；最小依赖见下方）
pip install -r requirements.txt

# 2. 配置环境变量
copy .env.example .env
# 打开 .env，填 CLOUD_API_KEY（云端路由用，纯本地可留空）和 TAVILY_API_KEY（联网搜索用，可留空）

# 3. 拉取本地模型
ollama pull qwen3:14b

# 4. 启动服务（监听 0.0.0.0:8000）
python app.py
# 浏览器打开 http://127.0.0.1:8000

# 5.（可选）批量喂料，观察三世界落盘与日志
python feed_script.py
# 常用参数：--base http://127.0.0.1:8000 --delay 1.5 --wait 3 --file my_feed.jsonl --dry-run

# 6.（可选）旧数据迁移 / 归档重建（都会先备份到 backup/）
python migration.py                   # 旧目录数据 → 三世界目录，可重复执行
python rebuild_legacy_data.py --yes   # 归档后从空库重建（不加 --yes 只预览）
```

最小依赖（只跑本地链路）：`fastapi`、`uvicorn`、`pydantic`、`httpx`、`openai`、`jieba`。
不想维护整份 `requirements.txt` 时可直接 `pip install fastapi uvicorn pydantic httpx openai jieba`。

> 注：`.env` 中 `CLOUD_API_KEY` 仅在 `FORCE_LOCAL_ROUTE = False` 切到语义路由 / 云端档时才会使用；喂料与测试期可保持本地。

---

## 配置说明

敏感信息放 `.env`；调参项和功能开关在 `config.py`（当前没有做成环境变量）。

| 配置项 | 位置 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `FORCE_LOCAL_ROUTE` | `config.py` | `True` | 全部请求强制走本地 14B；改 `False` 才启用云端语义路由（local / search / hard） |
| `ENABLE_FRONT_UNDERSTANDING` | `config.py` | `False` | 前台扩写 / 理解（只在当前轮参考，不进长期抽取）；关闭可省一次本地调用并减少脑补 |
| `ENABLE_SOURCE_ROLE_FILTER` | `config.py` | `True` | 来源过滤：事实卡只放行 `source_role == user` 或 `confirmed == True` 的记录 |
| `ENABLE_SELF_CARD_CHANNEL` | `config.py` | `True` | 器灵自述旁路开关（承诺 / 自我设定 / 立场，独立 JSONL，不进事实卡） |
| `ENABLE_REPEAT_GUARD` | `config.py` | `True` | 输出层防复读 / 防重复提醒；同时控制询问计数与冷却是否生效 |
| `ENABLE_PROACTIVE_INQUIRY_IN_FACT_CARD` | `config.py` | `False` | 是否把“待询问”模板主动塞进事实卡；当前关闭，物理世界只做确认型辅佐 |
| `WINDOW_ORIGINAL_KEEP` | `config.py` | `6` | 短期窗口保留条数（约 3 轮，主人原话逐字，器灵侧只留主题标签） |
| `LOCAL_NUM_PREDICT` | `config.py` | `4096` | 本地输出 token 上限，只是安全阀，不做字数硬截断 |
| `ENABLE_LOCAL_THINKING` | `config.py` | `True` | Qwen3 思考过程开关；显存不足时可关 |
| `FIVE_GRID_BATCH_TURNS` | `config.py` | `4` | 攒够几轮有效对话做一次五格批量抽取；空闲 20s（`FIVE_GRID_BATCH_IDLE_SECONDS`）也会落最后一批 |
| `INQUIRY_MAX_TIMES` | `config.py` | `2` | 同一实体 / 事项最多询问次数（另有冷却 `INQUIRY_COOLDOWN_TICKS = 2`；主动追问关闭时该上限基本不触发） |

`.env` 支持项：`OLLAMA_API`、`OLLAMA_CONNECT_TIMEOUT`、`OLLAMA_READ_TIMEOUT`、`LOCAL_MODEL`、`COMPRESS_MODEL`、`EXTRACT_MODEL`、`EXTRACT_MODEL_FALLBACK`、`FIVE_GRID_MODEL`、`FRONT_UNDERSTAND_MODEL`、`CLOUD_API_KEY`、`CLOUD_BASE_URL`、`CLOUD_MODEL`、`CLOUD_FLASH_MODEL`、`TAVILY_API_KEY`、`TRIPLET_CACHE_SHARD_SIZE`。完整说明见 `.env.example`。

---

## 目录结构

```text
.
├── app.py                  # FastAPI 主服务：/chat、/emotion、/ 前端
├── config.py               # 全局配置中心：路径、阈值、路由表、开关
├── prompts.py              # 前台 / 后台 Prompt 模板
├── agents.py               # 模型调用：本地 Ollama 流式读取、云端路由 / Tavily 搜索 / 五格 JSON 解析
├── retrieval.py            # 事实卡构建、后台双脑检索、代词兜底（当前只写诊断日志）
├── memory_manager.py       # 记忆世界：图谱、短窗口、压缩摘要、逻辑线 staging
├── five_grid.py            # 五格批量抽取调度（物理 / 事件 / 记忆 / 情绪 / 时间戳）+ 自述旁路分发
├── source_trust.py         # 双通道来源：角色判定、主人原话逐字校验、确认晋升
├── persona_self_notes.py   # 自述旁路：正则抽取自述句、读写、自述卡构建
├── background_worker.py    # 后台串行队列：压缩、批量抽取、巡检
├── emotion_engine.py       # 情绪状态机：主人 / 器灵双状态 + 5 维 + 12 标签
├── tick_clock.py           # 虚拟时钟（有效对话每轮 +1 tick；1 tick = 6 虚拟小时，4 tick = 1 天）
├── migration.py            # 旧目录 → 三世界迁移脚本（先备份）
├── rebuild_legacy_data.py  # 旧数据归档 + 空库重建（需显式 --yes）
├── feed_script.py          # 三世界喂料 / 冒烟脚本
├── world_framework.py      # 旧接口兼容空壳（安全降级）
├── index.html              # 前端页面
├── static/                 # 前端静态资源（头像、图标等）
├── requirements.txt
├── .env.example
├── memory_world/           # *.py 为代码；其余为运行时数据，不进仓库
├── physics_world/          # physics_manager.py 为代码；其余为运行时数据
└── event_world/            # event_manager.py 为代码；其余为运行时数据
```

`memory_world/`、`physics_world/`、`event_world/` 下的 `*.json` / `*.jsonl` 运行数据以及 `persona_self_notes.jsonl` 已在 `.gitignore` 中排除；目录里的 `*.py` 代码仍会提交。根目录的 `emotion_state.json`、`*_log.jsonl`、`background_worker.jsonl`、`triplet_cache/`、`backup/` 以及迁移用的旧目录同样不进仓库。

---

## 当前状态 / 已知限制

诚实说明：这是个人实验项目，不是生产级框架。

- 本地 14B 仍有基础幻觉与角色扮演倾向，抽取不稳定、长输出可能复读；角色扮演抑制靠 Prompt 底线 + 括号动作清理，只能压制，不能根治。
- 前台 Prompt 是软约束；真正的防污染靠代码层——批量五格只喂主人原话、每条要 `source_seq` + 逐字 `evidence`、来源按主人原话校验，不通过直接丢。但里面的黑名单、阈值、正则仍是启发式，会有误杀和漏抽。
- `/chat` 目前不是逐 token 流式：本地模型输出先收齐、过完防复读护栏（可能重生成一次）再整段返回，长回答首字延迟明显。
- 防重复兜底句（“嗯，我在听，你继续说。”）和空白兜底句目前**仍会**写入短期窗口并参与后台抽取；只有异常兜底和客户端中途断开不落库。这是一个待修的小污染源。
- 事件 / 物理是后台攒批落盘（4 轮或空闲 20s），有延迟；主动追问注入默认关闭，物理世界目前只做“确认型”事实卡辅佐，询问次数 / 冷却机制保留了但基本不触发。
- 代词兜底目前只写 `pronoun_log.jsonl` 诊断，不进 Prompt；自述旁路是正则 + 长度 / 口吻黑名单筛句，不是语义判定。
- 旧数据缺来源字段时按保守策略判为不可信（旧库事实卡可能近乎空白），可用 `migration.py` / `rebuild_legacy_data.py` 迁移或归档重建；schema 仍在演化，迁移规则尚未完全收敛。
- 巡检按每轮 `turn_ts` + 后台每 30 分钟真实时间兜底驱动；`config.py` 里的 `EVENT_INSPECT_INTERVAL_HOURS` 目前未被实际使用。`world_framework.py` 为兼容空壳，检索恒返回空。

---

## 后续方向

- 往模型层沉：用 LoRA / SFT 做专用五格抽取器与角色口吻适配，替代大部分 prompt + 关键词补丁；
- 推理系统层：KV Cache 复用 / 量化 / 多 LoRA 切换，降低抽取延迟与显存占用；
- 不改外挂框架核心：保持三世界数据模型、来源标记和护栏为稳定底座，模型可替换；
- 补齐评测与解耦：固定评测集 + 指标（事实召回率、证据误杀率、事件误并率、重复率、回应饱满度、响应延迟）；抽离可配置的提取器 / 校验器 / 存储接口，并收敛 schema 与迁移规则。

---

## 许可证 / 隐私说明

- 本项目暂无开源许可证文件，默认建议以 **Private 仓库** 保存；
- **不要提交** `.env`、任何 API Key、三世界记忆数据、对话 / 喂料 / 后台日志、`emotion_state.json`、`backup/`；
- `python app.py` 默认监听 `0.0.0.0:8000`（局域网可访问），不要直接暴露到公网；
- API Key 请在本地 `.env` 中自行填写，仓库中只保留 `.env.example` 占位符；
- 记忆数据包含真实个人对话内容，分享截图或日志前请先脱敏。
