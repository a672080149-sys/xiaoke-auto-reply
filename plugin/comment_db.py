"""评论数据库（2026-11-19 用户要求）：小克在 B站 / 抖音处理过的每一条评论都存进 SQLite，顺手用 Jev 判断是不是点菜。

- 表 comments：每条评论一行（原文、回复的小克原话、小克回复原文、处理结果、恶意概率、点菜概率、菜名、要求、状态）。
- 点菜 = dish_prob >= DISH_THRESHOLD（0.4；第一轮 659 条人工核对：0.4 时一条不漏，多判约 15%）。
- 菜名由回复模型抽（main.py 的 _comment_store / _dish_name）。恶意评论和 主人 自己的号只存不判点菜。
- 库文件：~/fish-bot/astrbot/data/plugin_data/astrbot_plugin_gpt_draw/comments.db
- 导出 Excel：~/fish-bot/astrbot/.venv/bin/python comment_db.py export 输出.xlsx
"""
import json
import os
import sqlite3
import sys
import time

_SHARED = os.path.expanduser("~/fish-bot/shared")
if _SHARED not in sys.path:
    sys.path.insert(0, _SHARED)

DB = os.path.expanduser("~/fish-bot/astrbot/data/plugin_data/astrbot_plugin_gpt_draw/comments.db")
DISH_THRESHOLD = 0.4
JEV_LOG = os.path.expanduser("~/ai-services/laya/data/xiaoke_dish_jev.jsonl")
QUESTIONS = {"dish": {"type": "noul", "instructions": (
    "「评论」是观众在 UP 主小克（小克克Claude）的视频下发的评论。小克有个做饭动画系列《小克家今天的饭》，每集做一道评论区观众点的菜。"
    "这条评论是不是在给小克点菜：希望小克以后（下一集或某一集）做某道具体的菜、主食、小吃或饮品？"
    "算：直接说想看/想吃/下期做某道菜，推荐某道菜，问能不能做某道菜，补充某道菜的具体要求（比如要用五花肉）。"
    "不算：只夸视频或说看饿了、评价这一集已经做好的菜、讲自己平时怎么做这道菜、纠正做法、只说想吃视频里的菜、"
    "玩梗（比如要把大肥鱼清蒸、爆炒服务器这类不是真菜的）、和别人聊天、表情、问视频怎么做的。")}}
HOW_CN = {"sent": "已回复", "liked": "只点赞（以前回过）", "capped": "到上限只赞", "malicious": "恶意不回", "owner": "主人 自己",
          "closed": "评论区关了", "held": "等 主人 决定", "fail": "回复失败", "imported": "第一轮导入"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS comments (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  key TEXT UNIQUE,            -- 平台:评论id（第一轮导入的是 平台:import:序号）
  platform TEXT, video TEXT, oid TEXT, root TEXT,
  user TEXT, mid TEXT, ctime INTEGER,
  text TEXT,                  -- 评论原文
  mine TEXT,                  -- 这条评论回复的小克原话（第一轮导入的是它回复的那条评论）
  images TEXT,                -- 图片链接（JSON）
  how TEXT,                   -- 处理结果 sent/liked/capped/malicious/owner/closed/held/fail/imported
  xiaoke_reply TEXT,          -- 小克回复原文
  malicious REAL,             -- Jev 恶意概率
  dish_prob REAL,             -- Jev 点菜概率（恶意/主人 自己的不判，为空）
  dish TEXT, note TEXT,       -- 菜名 / 要求
  status TEXT DEFAULT '',     -- 人工标：已做 EPx / 不做 / 误判 …
  source TEXT, created INTEGER
);
CREATE INDEX IF NOT EXISTS idx_dish ON comments(dish_prob);
"""


def _db():
    os.makedirs(os.path.dirname(DB), exist_ok=True)
    c = sqlite3.connect(DB)
    c.executescript(SCHEMA)
    return c


def state_text(it):
    s = f"视频：《{it.get('title', '')}》\n"
    if it.get("mine"):
        s += f"这条评论是在回复小克说的：{it['mine'][:200]}\n"
    return s + f"评论（来自「{it.get('user', '')}」）：{it.get('content', '')}"


async def judge_dish(it):
    """点菜概率 0~1；Jev 和谷歌都失败返回 None。"""
    import decision_core
    a = await decision_core.ask(state_text(it), QUESTIONS, timeout=20, log_file=JEV_LOG, tag="点菜")
    if not a:
        return None
    try:
        return float(a["dish"]["noul"])
    except Exception:
        return None


def save(it, platform, how, reply="", malicious=None, dish_prob=None, dish="", note="", source="auto", status=""):
    c = _db()
    try:
        c.execute("INSERT OR REPLACE INTO comments(key,platform,video,oid,root,user,mid,ctime,text,mine,images,how,xiaoke_reply,"
                  "malicious,dish_prob,dish,note,status,source,created) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (f"{platform}:{it.get('key')}", platform, it.get("title", ""), str(it.get("oid", "")), str(it.get("root", "")),
                   it.get("user", ""), str(it.get("mid", "")), int(it.get("time") or 0), it.get("content", ""), it.get("mine", ""),
                   json.dumps(it.get("images") or [], ensure_ascii=False), how, reply,
                   None if malicious is None else round(malicious, 3), None if dish_prob is None else round(dish_prob, 3),
                   dish, note, status, source, int(time.time())))
        c.commit()
    finally:
        c.close()


def export(path):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    c = _db()
    rows = c.execute("SELECT id,platform,video,user,ctime,text,mine,xiaoke_reply,how,malicious,dish_prob,dish,note,status,source "
                     "FROM comments ORDER BY ctime DESC").fetchall()
    c.close()

    def fmt(t):
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(t)) if t else ""

    green = PatternFill("solid", fgColor="D4EDDA")
    wb = Workbook()

    def sheet(ws, head, widths, data, mark=None):
        ws.append(head)
        for d in data:
            ws.append(d)
            if mark and mark(d):
                for cell in ws[ws.max_row]:
                    cell.fill = green
        for i, w in enumerate(widths):
            ws.column_dimensions[chr(65 + i)].width = w
        for row in ws.iter_rows(min_row=2):
            for cell in row:
                cell.alignment = Alignment(wrap_text=True, vertical="top")
        for cell in ws[1]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="4F6D8F")
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = ws.dimensions

    head = ["id", "平台", "视频", "用户", "时间", "评论原文", "回复的是", "小克回复原文", "处理结果", "恶意概率", "点菜概率",
            "菜名", "要求", "状态", "来源"]
    widths = [5, 6, 26, 16, 16, 50, 36, 50, 12, 8, 8, 16, 20, 10, 8]
    all_rows = [[r[0], r[1], r[2], r[3], fmt(r[4]), r[5], r[6], r[7], HOW_CN.get(r[8], r[8]), r[9], r[10], r[11], r[12], r[13], r[14]]
                for r in rows]

    def is_dish(d):
        return d[10] is not None and d[10] >= DISH_THRESHOLD

    ws = wb.active
    ws.title = "全部评论"
    sheet(ws, head, widths, all_rows, is_dish)
    sheet(wb.create_sheet("点菜"), head, widths, [d for d in all_rows if is_dish(d)])
    agg = {}
    for d in all_rows:
        if not is_dish(d) or not d[11] or d[13] == "误判":
            continue
        a = agg.setdefault(d[11], {"n": 0, "u": [], "p": set(), "t": "", "s": ""})
        a["n"] += 1
        a["p"].add(d[1])
        a["t"] = max(a["t"], d[4])
        if d[3] not in a["u"]:
            a["u"].append(d[3])
        if d[13]:
            a["s"] = d[13]
    sheet(wb.create_sheet("按菜汇总"), ["菜名", "点了几次", "谁点的", "平台", "最近一次", "状态"], [20, 8, 40, 10, 16, 12],
          [[k, a["n"], "、".join(a["u"]), "/".join(sorted(a["p"])), a["t"], a["s"] or "未做"]
           for k, a in sorted(agg.items(), key=lambda kv: kv[1]["t"], reverse=True)],
          lambda d: d[5] == "未做")
    wb.save(path)
    return len(rows)


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "export":
        print("exported", export(sys.argv[2]))
    else:
        c = _db()
        print(c.execute("SELECT count(*), sum(dish_prob>=?) FROM comments", (DISH_THRESHOLD,)).fetchone())
        c.close()
