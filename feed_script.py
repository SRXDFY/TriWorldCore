# -*- coding: utf-8 -*-
"""
feed_script.py —— 三世界喂料脚本
逐条 POST /chat，解析流式纯文本 + 结尾 [[META]]，记录每轮日志，方便后台对照
memory_graph.jsonl / physics_state.json / event_history.json / background_worker.jsonl

用法：
  python feed_script.py
  python feed_script.py --base http://127.0.0.1:8000 --delay 1.5 --wait 3
  python feed_script.py --file my_feed.jsonl
  python feed_script.py --dry-run

注意：
- app.py 的 turn_ts 取 tick_clock 虚拟 tick（1 tick = 6 虚拟小时，4 tick = 1 虚拟天），不是 time.time()；
  半衰期/巡检/过期待询问都按 tick 推进，脚本无法伪造历史 tick；
- 短句（len <= 2）会被 app.py 当唤醒：不推进 tick、不写窗口，但确认晋升仍会执行；
  默认新材料不再放单字确认，如需测确认晋升可用 --file 自定义补一句。
- 默认材料为有序列表，每条只有“用户输入内容”；本批接续上一轮剧情并拉宽覆盖面（81 条）：
  试听课/辅导班与消费、保温杯/折叠伞/书桌整理/多物品状态链、路由器故障恢复、
  快递未到→取件、老张借书→还书、借真题卷→还卷、水杯忘拿→取回、充电宝丢失→找回、
  对象电影→吃饭→和好、导师组会→修改稿→实习投递、否定澄清（没养猫）、
  复习/晨跑/情绪起伏与长聊饱满度，用于观察物理与事件抽取的容差与跨轮更新。
"""
import argparse
import json
import sys
import time
from pathlib import Path

import httpx

DEFAULT_FEED = [
    # ===== 第一组：衔接前文（辅导班/试听/消费），新增保温杯、折叠伞等动产 =====
    "先说个事，昨天那个网工辅导班我想好了，准备先报个试听。",
    "试听课在周三晚上七点，地点在图书馆三楼的报告厅。",
    "我打算周三下午先去图书馆占个座，顺便把《高数十八讲》再翻一遍。",
    "对了，报名费是八百块，我线上转过去了，收款截图存手机里了。",
    "这几天花销有点大，月底可能得省着点吃饭了。",
    "你觉得试听课要重点听什么？",
    "我今天买了个新的保温杯，蓝色的，放书桌右上角了。",
    "还有一把折叠伞，我挂宿舍门后面了，夏天总忘带。",
    "上次那个矿泉水喝完了不是？我把瓶子洗了，留着装笔用了。",
    "书桌左边的抽屉里现在塞满了零食，充电器还压在《高数十八讲》下面。",

    # ===== 第二组：事件线（老张借书→还书）+ 机械键盘/自习室 =====
    "室友老张昨天借走我的《网络工程》教材，说今天下午还，我先记一下。",
    "老张今天下午把书还回来了，封面有点折，他自己拿胶带粘了一下。",
    "我把机械键盘也带来自习室了，敲起来声音有点大，怕吵到别人。",
    "自习室里挺安静的，这会儿就两个人，对面那个女生一直在写题。",
    "听试听课的时候老师提到一个叫“网络协议栈”的概念，我感觉没太听懂。",
    "回去路上我买了个煎饼当晚饭，加了两个蛋。",

    # ===== 第三组：路由器故障→恢复（事件闭环、物理状态更新） =====
    "晚上回到宿舍发现路由器灯是红的，Wi-Fi 连不上了。",
    "我重启了两次路由器还是不行，只好拿手机热点顶着。",
    "后来查了一下，是网线松了，我把网线重新插好，网终于恢复了。",
    "对了，我手机流量也快用完了，明天得去营业厅问问套餐。",
    "今天有点烦，试听课的内容比我想的难，回来又折腾路由器，脑子都大了。",
    "不过今晚还是想把第三章的课后题做完再睡，大概十二点前。",

    # ===== 第四组：妈妈寄包裹→取件、硬盘计划、对象电影/火锅 =====
    "我妈今天给我寄了个包裹，说是厚的秋衣和几包暖宝宝，还没到。",
    "快递显示后天到，到时候我得记得去菜鸟驿站取。",
    "对了，我电脑的固态硬盘快满了，想趁活动加一块 1T 的硬盘。",
    "我看了下价格，大概四百多，等两天看看会不会降。",
    "周末我准备和对象去看电影，她挑了一部悬疑片。",
    "她说看完想去吃那家新开的火锅，我有点担心排队太久。",
    "上次对象生气那事已经过去了，现在我们相处挺好的。",
    "不过她最近老说我回消息太慢，我准备把手机消息提醒调响一点。",

    # ===== 第五组：老张吃饭→也考虑跨考；书桌整理，物品位置链更新 =====
    "老张说晚上请我吃食堂的鸡腿饭，算是还上次借书的人情。",
    "食堂今天人挺多的，我们排了十几分钟才打上饭。",
    "吃饭的时候老张说他也在考虑跨考，问我辅导班怎么样。",
    "我把试听课的感受跟他说了说，他觉得价格有点贵，想再等等。",
    "回到宿舍我整理了一下书桌，把《高数十八讲》挪到书架第二层了。",
    "充电器也跟着挪到书架上了，正好放在《高数十八讲》旁边。",
    "书架第一层现在放着保温杯、台灯和一摞打印的复习资料。",
    "那个台灯是我大一买的，用了三年，亮度还行，就是有点闪。",
    "我发现书桌抽屉里之前那个瓶盖还在角落里，顺手拿出来扔了。",
    "说实话，这几天感觉效率比之前高一点，可能是把桌面收拾干净了。",
    "你之前说的那个“先列清单再做”的办法，我试了试，确实能少刷手机。",

    # ===== 第六组：复习进度、晨跑、导师组会、水杯忘拿→取回 =====
    "昨晚我照着清单把网络层复习完了，还剩传输层和应用层两块。",
    "今天早上我六点半就起来了，去操场跑了两圈，感觉精神好多了。",
    "跑完步在食堂买了个豆浆和两个包子，边走边吃回宿舍。",
    "上午开导师组会的时候，导师说我开题报告的逻辑还得再顺一遍。",
    "导师让我下周三之前把修改稿发到他邮箱，我记在便签上了。",
    "我从会议室出来的时候把水杯忘在桌上了，走到楼下才想起来。",
    "我又回去拿了一趟，水杯还在会议室桌上，没人动。",
    "中午妈妈给我打电话，问我试听课怎么样，我跟她说了说。",
    "她说钱不够就跟家里说，别为了报班天天吃泡面。",

    # ===== 第七组：取快递、驿站小猫澄清、对象电影票、借真题卷 =====
    "下午我去菜鸟驿站把快递取了，秋衣和暖宝宝都到了，我放衣柜里了。",
    "对了，我在驿站门口看到一只黑色的小猫，特别亲人，跟着我走了两步。",
    "我没有养它啊，就是看了一下，宿舍也不让养猫。",
    "晚上对象发消息说电影票买好了，周六下午三点的场次。",
    "我把周六下午的复习安排往后挪了挪，改成周日上午补回来。",
    "老张晚上问我借我的网工真题卷，我借他了，让他周一还。",
    "我顺便提醒他别再拿我的《高数十八讲》当零食垫。",
    "这几天天气有点转凉，我把宿舍的厚外套拿出来挂椅子上了。",

    # ===== 第八组：拓扑作业、充电宝丢失→找回、充电 =====
    "昨天试听课的老师布置了个小作业，让画一个简单的网络拓扑图。",
    "我画了一个小时，最后把路由器、交换机和主机都标上去了。",
    "虽然画得有点丑，但原理算是弄明白了。",
    "对了，我那个充电宝好像找不到了，明明上周还放在书包侧兜里。",
    "我把书包翻了两遍也没有，可能是落在自习室了。",
    "下午我特意去自习室找了一圈，充电宝真在座位下面的抽屉里。",
    "我把它拿回来充上电了，顺便把书包也整理了一下。",
    "这周过得还挺快，感觉事情一件接一件，有点累但挺充实。",
    "你觉得我下周的复习节奏该怎么排？要不要把辅导班作业也加进去？",
    "好，我就按你说的周一到周五分开安排，周末留一天复盘。",

    # ===== 第九组：请对象吃饭、短视频习惯、导师发实习招聘、投简历 =====
    "对了，周日我打算请对象吃顿饭，算是谢谢她帮我抢电影票。",
    "我还没想好去哪家，学校南门那家小馆子好像评价不错。",
    "我最近刷短视频有点上瘾，晚上一躺下就停不下来。",
    "我决定从今晚开始把手机放在书桌那头充电，睡前不带上床。",
    "昨天导师在群里发了个实习招聘链接，要求会 Linux 和网络基础。",
    "我有点心动，但又怕准备面试耽误复习，先没投。",
    "你觉得我该不该投这个实习？",
    "算了，我先投一份简历试试，反正截止到周五。",
    "简历我今晚改完了，明天上午发到招聘邮箱里。",

    # ===== 第十组：补齐老张还卷/水瓶，收尾长聊 =====
    "对了，我忘了说，老张已经把真题卷还给我了，还顺手带了瓶水。",
    "那瓶水我放桌上没喝，结果下午出门忘拿了，回来还在。",
    "今天不聊太多了，我得去把简历最后看一遍，然后早点睡。",
    "最后一个问题，你觉得我这段时间最大的变化是什么？",
]

def parse_stream(raw: str):
    """拆出纯文本和结尾 [[META]] JSON。"""
    meta = None
    text = raw
    idx = raw.rfind("[[META]]")
    if idx != -1:
        text = raw[:idx].rstrip()
        tail = raw[idx + len("[[META]]"):].strip()
        try:
            meta = json.loads(tail)
        except Exception:
            meta = {"raw_meta": tail}
    return text, meta


def load_feed(path=None):
    if path:
        items = []
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                obj = json.loads(line)
                msg = obj.get("user") if isinstance(obj, dict) else str(obj)
                msg = str(msg or "").strip()
                if msg:
                    items.append(msg)
        return items
    return [str(m).strip() for m in DEFAULT_FEED if str(m or "").strip()]


def send_one(client, base, msg, timeout=300.0, stream_print=False):
    t0 = time.time()
    with client.stream(
        "POST",
        f"{base}/chat",
        json={"message": msg},
        timeout=httpx.Timeout(timeout, connect=10.0),
    ) as resp:
        resp.raise_for_status()
        chunks = []
        for chunk in resp.iter_text():
            if chunk:
                chunks.append(chunk)
                if stream_print:
                    print(chunk, end="", flush=True)
    if stream_print:
        print()
    raw = "".join(chunks)
    text, meta = parse_stream(raw)
    return {
        "user": msg,
        "assistant": text,
        "meta": meta,
        "elapsed": round(time.time() - t0, 2),
        "ts": time.time(),
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8000")
    ap.add_argument("--file", default=None, help="jsonl，每行 {'user': '...'} 或纯字符串")
    ap.add_argument("--delay", type=float, default=1.0, help="每条之间的间隔秒数")
    ap.add_argument("--wait", type=float, default=0.0, help="每条后额外等待后台消费秒数")
    ap.add_argument("--timeout", type=float, default=300.0)
    ap.add_argument("--out", default="feed_log.jsonl")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--stream", action="store_true", help="终端实时逐字显示回复")
    args = ap.parse_args()

    feed = load_feed(args.file)
    print(f"[喂料] 共 {len(feed)} 条，目标 {args.base}")

    if args.dry_run:
        for i, m in enumerate(feed, 1):
            print(f"{i:02d}. {m}")
        return

    out_path = Path(args.out)
    with httpx.Client() as client, open(out_path, "a", encoding="utf-8") as f:
        for i, msg in enumerate(feed, 1):
            print(f"\n[{i:02d}/{len(feed)}] 主人：{msg}")
            try:
              rec = send_one(client, args.base, msg, timeout=args.timeout,
                       stream_print=args.stream)
            except Exception as e:
                print(f"  !! 请求失败：{e}")
                rec = {"user": msg, "error": str(e), "ts": time.time()}
            else:
                print(f"  器灵：{rec['assistant'][:120]}")
                print(f"  META：{rec['meta']}  ({rec['elapsed']}s)")
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            f.flush()
            if i < len(feed):
                time.sleep(max(0.0, args.delay))
            if args.wait > 0:
                time.sleep(args.wait)

    print(f"\n[喂料] 完成，日志：{out_path.resolve()}")
    print("[喂料] 后台对照文件：")
    print("  memory_world/memory_graph.jsonl")
    print("  memory_world/short_term.json")
    print("  physics_world/physics_state.json")
    print("  event_world/event_history.json")
    print("  background_worker.jsonl")


if __name__ == "__main__":
    main()
