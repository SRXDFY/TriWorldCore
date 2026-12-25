# -*- coding: utf-8 -*-
"""
background_worker.py —— 后台串行调度器（首字优先保护 + 单消费者队列 + 6h 巡检）

设计目标：
1. 主生成优先：/chat 的最终人格回复先流式输出；压缩、五格提取、长期落盘、巡检全部
   在主生成结束后入队，由本 worker 串行执行。
2. 本地模型串行：所有后台模型调用（compress_turns / five_grid_extract）共用 llm_lock；
   主生成也使用同一把锁，避免并发把本地 Ollama/CPU 抢死。
3. 五格提取只接收原文对话（user_msg + assistant_msg），不接收任何扩写/理解稿。
4. 失败可重试：五格提取解析失败不写长期数据，原文留在队列重试（最多 FIVE_GRID_MAX_RETRIES 次）。
5. 6 小时巡检：event_manager.sinspect_event（短期 6h 清理、长期不自动结束、人工/白名单不碰）。
"""
import asyncio
import json
import time

import agents
import config
import five_grid
import memory_manager
import tick_clock
from event_world import event_manager


def _log(record):
    try:
        with open(config.BACKGROUND_LOG_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": time.time(), **record}, ensure_ascii=False) + "\n")
    except Exception:
        pass


class BackgroundWorker:
    def __init__(self):
        self.queue = asyncio.Queue(maxsize=getattr(config, "BACKGROUND_QUEUE_MAXSIZE", 64))
        self.llm_lock = asyncio.Lock()      # 后台模型调用与主生成共用，保证本地模型串行
        self._run_task = None
        self._inspect_task = None
        self._generating = 0                # 主生成进行中计数：>0 时后台让路
        self._running = False
        self._pending_batch = []            # 批量五格待抽取轮次

    # ---------- 生命周期 ----------
    async def start(self):
        if self._running:
            return
        self._running = True
        self.queue = asyncio.Queue(maxsize=getattr(config, "BACKGROUND_QUEUE_MAXSIZE", 64))
        self._run_task = asyncio.create_task(self._consumer_loop(), name="bg-worker")
        self._inspect_task = asyncio.create_task(self._inspect_loop(), name="bg-inspect")
        _log({"event": "worker_started"})

    async def stop(self):
        self._running = False
        # 停服前把未满批的最后几轮落盘，避免尾巴永久丢失
        try:
            if self._pending_batch:
                await self._wait_generation_idle()
                await self._flush_five_grid_batch()
        except Exception as e:
            _log({"event": "batch_flush_on_stop_error", "error": str(e)})
        for task in (self._run_task, self._inspect_task):
            if task and not task.done():
                task.cancel()
        for task in (self._run_task, self._inspect_task):
            if task:
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
        self._run_task = None
        self._inspect_task = None
        _log({"event": "worker_stopped"})

    # ---------- 主生成优先级标记 ----------
    def begin_generation(self):
        self._generating += 1

    def end_generation(self):
        self._generating = max(0, self._generating - 1)

    async def _wait_generation_idle(self):
        while self._generating > 0:
            await asyncio.sleep(0.05)

    # ---------- 入队 ----------
    async def enqueue_turn(self, *, user_msg, assistant_msg, turn_ts=None, source_ptr="",
                           user_seq=None, assistant_seq=None):
        """主生成结束后调用：把本轮原文交给后台压缩 + 五格提取。"""
        turn_ts = int(turn_ts) if turn_ts is not None else tick_clock.current_tick()
        item = {
            "type": "post_turn",
            "user_msg": user_msg,
            "assistant_msg": assistant_msg,
            "turn_ts": turn_ts,
            "source_ptr": source_ptr,
            "user_seq": user_seq,
            "assistant_seq": assistant_seq,
            "retry": 0,
            "enqueued_at": time.time(),
        }
        await self._put(item)

    async def enqueue_inspection(self):
        await self._put({"type": "inspect", "enqueued_at": time.time()})

    async def _put(self, item):
        try:
            self.queue.put_nowait(item)
        except asyncio.QueueFull:
            _log({"event": "queue_full_drop", "item_type": item.get("type")})
            # 队列满时不能阻塞主链路；丢失的后台任务由短期窗口原文兜底

    # ---------- 串行消费 ----------
    async def _consumer_loop(self):
        idle_seconds = float(getattr(config, "FIVE_GRID_BATCH_IDLE_SECONDS", 20))
        while True:
            try:
                item = await asyncio.wait_for(self.queue.get(), timeout=max(1.0, idle_seconds))
            except asyncio.TimeoutError:
                # 队列空闲：若还有未满批的轮次，自动落最后一批（防尾巴丢失）
                if self._pending_batch:
                    try:
                        await self._wait_generation_idle()
                        await self._flush_five_grid_batch()
                    except Exception as e:
                        _log({"event": "batch_idle_flush_error", "error": str(e)})
                continue
            try:
                await self._wait_generation_idle()
                await self._process_item(item)
            except asyncio.CancelledError:
                self.queue.task_done()
                raise
            except Exception as e:
                _log({"event": "item_error", "item_type": item.get("type"), "error": str(e)})
                agents.log_cloud_failure("background_worker", f"{item.get('type')}: {e}")
            finally:
                try:
                    self.queue.task_done()
                except Exception:
                    pass

    async def _process_item(self, item):
        kind = item.get("type")
        if kind == "post_turn":
            await self._process_post_turn(item)
        elif kind == "batch_extract":
            await self._process_batch_extract(item)
        elif kind == "inspect":
            stats = event_manager.inspect_events()
            _log({"event": "inspect_done", **stats})
        else:
            _log({"event": "unknown_item", "item_type": kind})

    async def _process_post_turn(self, item):
        # 1) 窗口压缩（仅当有被挤出原文时；失败保留原文并打待重试由 commit_slide 负责）
        try:
            evicted = memory_manager.get_evicted()
            if evicted:
                async with self.llm_lock:
                    summary_piece = await agents.compress_turns(evicted, memory_manager._window_context())
                ok = bool(summary_piece and summary_piece.strip())
                memory_manager.commit_slide(evicted, summary_piece, ok)
                _log({"event": "compress_done", "evicted": len(evicted), "ok": ok})
        except Exception as e:
            if locals().get("evicted"):
                try:
                    memory_manager.commit_slide(evicted, "", False)
                except Exception:
                    pass
            agents.log_cloud_failure("compress_turns", str(e))
            _log({"event": "compress_error", "error": str(e)})

        # 2) 五格提取改为按批攒：每轮只入待批，满 FIVE_GRID_BATCH_TURNS 或队列空闲时统一抽取
        turn_item = {
            "user_msg": item.get("user_msg", ""),
            "assistant_msg": item.get("assistant_msg", ""),
            "turn_ts": item.get("turn_ts"),
            "source_ptr": item.get("source_ptr", ""),
            "user_seq": item.get("user_seq"),
            "assistant_seq": item.get("assistant_seq"),
        }
        if str(turn_item["user_msg"]).strip():
            self._pending_batch.append(turn_item)
        batch_turns = max(1, int(getattr(config, "FIVE_GRID_BATCH_TURNS", 4)))
        if len(self._pending_batch) >= batch_turns:
            await self._flush_five_grid_batch()

        # 正常巡检由每个 post_turn 的 turn_ts 驱动：必须用本轮 tick，不能用未来 tick，
        # 避免刚写入的 short 事件被误清理。
        try:
            stats = event_manager.inspect_events(now=item.get("turn_ts"))
            _log({"event": "inspect_tick_done", **(stats or {})})
        except Exception as e:
            _log({"event": "inspect_tick_error", "error": str(e)})

    async def _flush_five_grid_batch(self, batch=None, retry=0):
        """对当前待批轮次调用一次批量五格提取；失败按队列项重试。"""
        if batch is None:
            batch = list(self._pending_batch)
            self._pending_batch = []
        if not batch:
            return None
        await self._wait_generation_idle()
        counts = None
        try:
            async with self.llm_lock:
                counts = await five_grid.extract_and_dispatch_batch(batch)
        except Exception as e:
            counts = None
            _log({"event": "five_grid_exception", "error": str(e), "batch_size": len(batch)})
        ptrs = [str(t.get("source_ptr") or "") for t in batch]
        if counts is None:
            retry += 1
            if retry <= int(getattr(config, "FIVE_GRID_MAX_RETRIES", 2)):
                await self._put({"type": "batch_extract", "turns": batch, "retry": retry,
                                 "enqueued_at": time.time()})
                _log({"event": "five_grid_retry", "retry": retry, "batch_size": len(batch), "source_ptrs": ptrs})
            else:
                _log({"event": "five_grid_dropped_after_retry", "batch_size": len(batch), "source_ptrs": ptrs})
                agents.log_cloud_failure("five_grid_extract", f"batch retry exhausted: {ptrs}")
        else:
            _log({"event": "five_grid_done", "batch_size": len(batch),
                  "source_ptrs": ptrs, "counts": counts})
        return counts

    async def _process_batch_extract(self, item):
        batch = item.get("turns") or []
        if not batch:
            return
        await self._flush_five_grid_batch(batch=batch, retry=int(item.get("retry", 0)))

    async def _inspect_loop(self):
        """兜底巡检：启动后延迟 30s 一次，之后每真实 1800s(30分钟) 一次。
        正常 tick 巡检由每个 post_turn 的 turn_ts 驱动，这里只防长时间无对话时的积累。"""
        try:
            await asyncio.sleep(30)
            await self._wait_generation_idle()
            await self.enqueue_inspection()
        except asyncio.CancelledError:
            raise

        while True:
            try:
                await asyncio.sleep(1800)
                await self._wait_generation_idle()
                await self.enqueue_inspection()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                print(f"巡检出错: {e}")
                await asyncio.sleep(5)

    async def run_inspection_once(self):
        """测试/启动手动调用：立即巡检一次（不排主生成后面）。"""
        await self._wait_generation_idle()
        stats = event_manager.inspect_events()
        _log({"event": "inspect_manual", **stats})
        return stats

    def pending_size(self):
        return self.queue.qsize()

    async def drain(self, timeout=5.0):
        """测试用：等待队列消费完毕，并把未满批的轮次也落盘。"""
        try:
            await asyncio.wait_for(self.queue.join(), timeout=timeout)
        except asyncio.TimeoutError:
            return False
        if self._pending_batch:
            await self._wait_generation_idle()
            await self._flush_five_grid_batch()
        return True


# 全局单例（app 启动时 start，关闭时 stop；测试可导入使用）
worker = BackgroundWorker()
