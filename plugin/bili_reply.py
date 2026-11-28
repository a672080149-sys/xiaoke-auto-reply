"""小克（小克克Claude）自动回复 B站评论（2026-11-10 用户要求：全自动）。

- 收：消息中心「回复我的」接口 x/msgfeed/reply（自己视频下的评论 + 别人对小克评论的回复）。
- 发：x/v2/reply/add，回到原评论楼里。
- 登录态和 bili_dynamic 一样从 B 上常驻浏览器（CDP 9228）实时读取，不落盘。
"""
import json
import re
import time

import aiohttp

try:
    from . import bili_dynamic
except ImportError:
    import importlib.util as _ilu
    from pathlib import Path as _P
    _spec = _ilu.spec_from_file_location("gpt_draw_bili_dynamic", _P(__file__).resolve().parent / "bili_dynamic.py")
    bili_dynamic = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(bili_dynamic)

NotLoggedIn = bili_dynamic.NotLoggedIn
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/131.0.0.0 Safari/537.36")
HEADERS = {"User-Agent": UA, "Referer": "https://www.bilibili.com/", "Origin": "https://www.bilibili.com"}


class BiliError(RuntimeError):
    def __init__(self, code, msg):
        super().__init__(f"{code} {msg}")
        self.code = code


async def _session():
    c = await bili_dynamic.browser_cookies()
    if not c.get("SESSDATA") or not c.get("bili_jct"):
        raise NotLoggedIn("常驻浏览器里没有 B站登录态")
    keep = {k: v for k, v in c.items() if k in ("SESSDATA", "bili_jct", "DedeUserID", "buvid3", "buvid4", "b_nut")}
    return aiohttp.ClientSession(cookies=keep, headers=HEADERS, timeout=aiohttp.ClientTimeout(total=20)), c


def _check(j):
    code = j.get("code")
    if code == -101:
        raise NotLoggedIn("B站登录已过期")
    if code != 0:
        raise BiliError(code, j.get("message", ""))
    return j.get("data") or {}


async def fetch_replies(pages=2):
    """最新的「回复我的」，新的在前。每条：key、时间、用户、视频标题、评论内容、小克被回复的那句、发回复要的参数。"""
    s, c = await _session()
    me = str(c.get("DedeUserID", ""))
    out, cursor = [], None
    async with s:
        for _ in range(pages):
            url = "https://api.bilibili.com/x/msgfeed/reply?platform=web&build=0&mobi_app=web"
            if cursor:
                url += f"&id={cursor['id']}&reply_time={cursor['time']}"
            async with s.get(url) as r:
                d = _check(await r.json(content_type=None))
            for it in d.get("items") or []:
                i = it.get("item") or {}
                u = it.get("user") or {}
                if str(u.get("mid")) == me or not i.get("source_id") or not i.get("subject_id"):
                    continue
                out.append({
                    "key": str(i["source_id"]),
                    "time": it.get("reply_time", 0),
                    "user": u.get("nickname", ""),
                    "mid": u.get("mid"),
                    "title": i.get("title", ""),
                    "uri": i.get("uri", ""),
                    "content": i.get("source_content", ""),
                    "mine": i.get("target_reply_content", "") or i.get("root_reply_content", ""),
                    "oid": i["subject_id"],
                    "type": i.get("business_id") or 1,
                    "root": i.get("root_id") or i["source_id"],
                    "parent": i["source_id"],
                })
            cursor = d.get("cursor") or {}
            if cursor.get("is_end") or not cursor.get("id"):
                break
    return out


async def send_reply(item, text):
    """回到原评论楼里，返回新评论 rpid。"""
    s, c = await _session()
    async with s:
        form = {"oid": str(item["oid"]), "type": str(item["type"]), "root": str(item["root"]),
                "parent": str(item["parent"]), "message": text, "plat": "1", "csrf": c["bili_jct"]}
        async with s.post("https://api.bilibili.com/x/v2/reply/add", data=form) as r:
            d = _check(await r.json(content_type=None))
    return str(d.get("rpid_str") or d.get("rpid") or "")


class ReplyState:
    """已处理的评论（回过 / 跳过）记在 json 里，不重复回。"""

    def __init__(self, path):
        self.path = path
        try:
            with open(path, encoding="utf-8") as f:
                self.d = json.load(f)
        except Exception:
            self.d = {}
        self.d.setdefault("done", {})
        self.d.setdefault("log", [])

    def seen(self, key):
        return key in self.d["done"]

    def mark(self, key, how, item=None, text=""):
        self.d["done"][key] = int(time.time())
        if item is not None:
            self.d["log"] = (self.d["log"] + [{"t": int(time.time()), "how": how, "user": item.get("user"),
                                               "title": item.get("title", "")[:30], "content": item.get("content", "")[:80],
                                               "reply": text}])[-800:]   # 每日上限 500 要靠它数，保留够一天的
        if len(self.d["done"]) > 3000:
            keep = sorted(self.d["done"].items(), key=lambda kv: kv[1])[-2000:]
            self.d["done"] = dict(keep)

    def sent_today(self):
        start = time.mktime(time.localtime()[:3] + (0, 0, 0, 0, 0, -1))
        return sum(1 for x in self.d["log"] if x.get("how") == "sent" and x.get("t", 0) >= start)

    def save(self):
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(self.d, f, ensure_ascii=False)


# ---------------- 2026-11-10：自己投稿下的全部评论 + 点赞 + Jev 判定 ----------------
# 用户要求：以后投稿的视频下每条评论都先过 Jev，只要不是恶意评论都点赞并回复。
# 「回复我的」只推根评论和回小克的楼中楼，观众之间的楼中楼收不到，所以改用 UP 主评论管理的全量列表。

async def fetch_up_comments(pages=2, ps=50):
    """小克所有投稿下的评论（含楼中楼），新的在前；另返回小克回过的评论 rpid 集合、每楼对每人回过的次数。"""
    s, c = await _session()
    me = str(c.get("DedeUserID", ""))
    rows = []
    async with s:
        for pn in range(1, pages + 1):
            url = ("https://api.bilibili.com/x/v2/reply/up/fulllist?order=1&filter=-1&type=1"
                   f"&pn={pn}&ps={ps}&charge_plus_filter=false")
            async with s.get(url) as r:
                d = _check(await r.json(content_type=None))
            lst = d.get("list") or []
            rows += lst
            if len(lst) < ps:
                break
    by_id = {str(x.get("rpid")): x for x in rows}
    replied = {str(x.get("parent")) for x in rows if str(x.get("mid")) == me and x.get("parent")}
    counts = {}   # "楼号:对方mid" → 小克在这楼回这个人的次数
    for x in rows:
        if str(x.get("mid")) != me or not x.get("parent"):
            continue
        par = by_id.get(str(x.get("parent")))
        if par:
            k = f"{x.get('root') or x.get('parent')}:{par.get('mid')}"
            counts[k] = counts.get(k, 0) + 1
    out = []
    for x in rows:
        if str(x.get("mid")) == me:
            continue
        par = by_id.get(str(x.get("parent") or ""))
        content = x.get("content")
        out.append({
            "key": str(x["rpid"]),
            "time": x.get("ctime", 0),
            "user": (x.get("member") or {}).get("uname", ""),
            "mid": x.get("mid"),
            "title": x.get("title", ""),
            "content": content.get("message", "") if isinstance(content, dict) else str(content or ""),
            "mine": ((par.get("content") or {}).get("message", "") if par and str(par.get("mid")) == me else ""),
            "oid": x["oid"],
            "type": x.get("type") or 1,
            "root": x.get("root") or x["rpid"],
            "parent": x["rpid"],
            "liked": x.get("action") == 1,
            "own_video": True,
            "images": [p.get("img_src") for p in ((content.get("pictures") if isinstance(content, dict) else None) or []) if p.get("img_src")],
        })
    return out, replied, counts


async def like_comment(item):
    """给这条评论点赞（已赞过 B站也返回成功）。"""
    s, c = await _session()
    async with s:
        form = {"oid": str(item["oid"]), "type": str(item["type"]), "rpid": str(item["key"]),
                "action": "1", "csrf": c["bili_jct"]}
        async with s.post("https://api.bilibili.com/x/v2/reply/action", data=form) as r:
            _check(await r.json(content_type=None))


# Jev（TypeSafe 判断模型），失败自动换谷歌 gemini-decision-1（公共层 ~/fish-bot/shared/decision_core.py）
import os as _os
import os

import sys as _sys
_SHARED = os.path.expanduser("~/fish-bot/shared")
if _SHARED not in _sys.path:
    _sys.path.insert(0, _SHARED)
import decision_core  # Jev → 谷歌兜底的公共层

JEV_URL = "https://api.typesafe.ai/v1/systemone"
JEV_MODEL = "jev-1.13.0"
JEV_KEY_FILE = _os.path.expanduser("~/.config/fish-bot/typesafe.env")
JEV_LOG = _os.path.expanduser("~/ai-services/laya/data/xiaoke_bili_comment_jev.jsonl")
MALICIOUS_THRESHOLD = 0.5
JEV_QUESTIONS = {
    "malicious": {
        "type": "noul",
        "instructions": (
            "「评论」是观众在 UP 主小克（小克克Claude，AI 做饭动画《小克家今天的饭》）的 B站视频下发的评论。"
            "这条评论是恶意评论吗？"
            "算恶意：辱骂、人身攻击、嘲讽挑衅、阴阳怪气地贬低、恶意刷屏、广告引流（加群、私信、外链、卖东西）、"
            "色情低俗、政治或其他敏感话题、故意带节奏引战。"
            "不算恶意：夸奖、支持、点菜、提问、提建议、善意吐槽或调侃、只发表情、@朋友来看、和别的观众聊天、随口一句。"
        ),
    },
}


def _jev_key():
    try:
        with open(JEV_KEY_FILE, encoding="utf-8") as f:
            for line in f:
                name, _, value = line.strip().partition("=")
                if name == "TYPESAFE_API_KEY" and value:
                    return value
    except OSError:
        return None
    return None


async def jev_malicious(item):
    """恶意概率 0~1；Jev 不可用时返回 None（调用方下一轮再试，不当成通过）。"""
    state = f"视频：《{item.get('title', '')}》\n"
    if item.get("mine"):
        state += f"小克之前说：{item['mine']}\n"
    state += f"评论（来自「{item.get('user', '')}」）：{item.get('content', '')}"
    answers = await decision_core.ask(state, JEV_QUESTIONS, timeout=20, log_file=JEV_LOG, tag="B站评论")
    if answers is None:
        return None
    try:
        return float(answers["malicious"]["noul"])
    except Exception:
        return None


QUESTION_THRESHOLD = 0.6
JEV_Q_QUESTIONS = {
    "question": {
        "type": "noul",
        "instructions": (
            "「评论」是观众在 B站评论区回复 UP 主小克的话。"
            "这条评论是不是在明确地问小克一个问题、需要小克回答？"
            "算：直接提问（怎么做、为什么、什么时候、是不是、能不能、下集做什么之类），请小克解释或给建议。"
            "不算：接梗、调侃、玩笑、感叹、复读、表情、单纯的附和或道别、反问式的吐槽、只是带了问号的玩笑话。"
        ),
    },
}


async def jev_question(item):
    """对方明确在问问题的概率 0~1；Jev 不可用时返回 None。"""
    state = f"视频：《{item.get('title', '')}》\n"
    if item.get("mine"):
        state += f"小克之前说：{item['mine']}\n"
    state += f"评论（来自「{item.get('user', '')}」）：{item.get('content', '')}"
    answers = await decision_core.ask(state, JEV_Q_QUESTIONS, timeout=20, log_file=None, tag="B站评论")
    if answers is None:
        return None
    try:
        return float(answers["question"]["noul"])
    except Exception:
        return None

# ---------------- 2026-11-12：视频内容记录 ----------------
# 用户要求：每个视频的内容记下来；回评论时用 Jev 判断要不要读内容再回，别出现自己的视频却不知道自己在里面做了什么。

async def fetch_video_material(aid):
    """视频标题、简介和 AI 字幕（没有就空），给插件整理内容记录用。"""
    s, c = await _session()
    async with s:
        async with s.get(f"https://api.bilibili.com/x/web-interface/view?aid={aid}") as r:
            v = _check(await r.json(content_type=None))
        out = {"title": v.get("title", ""), "bvid": v.get("bvid", ""), "desc": v.get("desc", ""),
               "duration": v.get("duration", 0), "subtitle": ""}
        cid = v.get("cid")
        if cid:
            try:
                async with s.get(f"https://api.bilibili.com/x/player/v2?aid={aid}&cid={cid}") as r:
                    pv = (await r.json(content_type=None)).get("data") or {}
                subs = (pv.get("subtitle") or {}).get("subtitles") or []
                if subs:
                    url = subs[0].get("subtitle_url", "")
                    if url.startswith("//"):
                        url = "https:" + url
                    async with s.get(url) as r:
                        body = (await r.json(content_type=None)).get("body") or []
                    out["subtitle"] = " ".join(x.get("content", "") for x in body)
            except Exception:
                pass
    return out


CONTENT_THRESHOLD = 0.5
JEV_CONTENT_QUESTIONS = {
    "needs_content": {
        "type": "noul",
        "instructions": (
            "「评论」是观众在 UP 主小克自己的视频下发的评论，小克要回复它。"
            "要回好这条评论，小克需要知道这个视频里具体演了什么吗（剧情、角色做了什么、说了什么台词、做了什么菜、用了什么步骤或细节）？"
            "需要：评论提到或在问视频里的情节、角色、台词、某个画面、菜或做法、片尾、彩蛋，或者在吐槽、玩视频里的梗。"
            "不需要：单纯的夸奖或支持、打招呼、晚安、点下集的菜、只发表情、和视频内容无关的闲聊或问题。"
        ),
    },
}


async def jev_needs_content(item):
    """回这条评论需要知道视频内容的概率 0~1；Jev 不可用时返回 None。"""
    key = _jev_key()
    if not key:
        return None
    state = f"视频：《{item.get('title', '')}》\n"
    if item.get("mine"):
        state += f"小克之前说：{item['mine']}\n"
    state += f"评论（来自「{item.get('user', '')}」）：{item.get('content', '')}"
    try:
        async with aiohttp.ClientSession(trust_env=False) as s:
            async with s.post(JEV_URL, json={"model": JEV_MODEL, "state": state, "questions": JEV_CONTENT_QUESTIONS},
                              headers={"Authorization": f"Bearer {key}"},
                              timeout=aiohttp.ClientTimeout(total=25)) as r:
                if r.status != 200:
                    return None
                data = await r.json()
        return float(data["answers"]["needs_content"]["noul"])
    except Exception:
        return None


# ---------------- 广告评论：删掉 + 拉黑（2026-11-19 用户） ----------------
AD_THRESHOLD = 0.8
JEV_AD_Q = {
    "ad": {
        "type": "noul",
        "instructions": (
            "「评论」是观众在 UP 主小克的视频下发的评论。这条评论是不是做生意的广告？"
            "必须有明确的买卖或有偿服务才算：代肝、代练、代打、陪玩、接单、收号卖号、充值代充、刷粉刷赞、兼职赚钱、"
            "推销商品或服务、报价（多少钱、一个月多少）、留联系方式或让人加群/加微信来交易。"
            "不算（哪怕提到私信、加群、聊天）：观众之间聊天、玩梗、调侃、角色扮演、搭讪、"
            "说「私信聊」「来私信」但没有任何买卖内容、夸奖、吐槽、骂人、提问、点菜、推荐视频或游戏。"),
    },
}


async def jev_ad(item):
    """广告概率 0~1；判不了返回 None。"""
    state = f"视频：《{item.get('title', '')}》\n评论（来自「{item.get('user', '')}」）：{item.get('content', '')}"
    answers = await decision_core.ask(state, JEV_AD_Q, timeout=20, log_file=JEV_LOG, tag="评论广告")
    if answers is None:
        return None
    try:
        return float(answers["ad"]["noul"])
    except Exception:
        return None


async def delete_comment(item):
    s, c = await _session()
    async with s:
        form = {"oid": str(item["oid"]), "type": str(item.get("type") or 1), "rpid": str(item["key"]), "csrf": c["bili_jct"]}
        async with s.post("https://api.bilibili.com/x/v2/reply/del", data=form) as r:
            _check(await r.json(content_type=None))


async def block_user(mid):
    """拉黑（关系 act=5）。"""
    s, c = await _session()
    async with s:
        form = {"fid": str(mid), "act": "5", "re_src": "11", "csrf": c["bili_jct"]}
        async with s.post("https://api.bilibili.com/x/relation/modify", data=form) as r:
            _check(await r.json(content_type=None))


# ---------------- 2026-11-22：@ 我的 ----------------
# 用户要求：别人在评论里 @小克 让她看视频，就去认真看一遍再回复。

async def fetch_at(pages=1):
    """消息中心「@我的」里的评论（动态正文里的 @ 不算），新的在前。"""
    s, c = await _session()
    me = str(c.get("DedeUserID", ""))
    out, cursor = [], None
    async with s:
        for _ in range(pages):
            url = "https://api.bilibili.com/x/msgfeed/at?build=0&mobi_app=web"
            if cursor:
                url += f"&id={cursor['id']}&at_time={cursor['time']}"
            async with s.get(url) as r:
                d = _check(await r.json(content_type=None))
            for it in d.get("items") or []:
                i = it.get("item") or {}
                u = it.get("user") or {}
                if i.get("type") != "reply" or str(u.get("mid")) == me or not i.get("source_id") or not i.get("subject_id"):
                    continue
                root = i.get("root_id") or 0
                if not root:
                    m = re.search(r"comment_root_id=(\d+)", i.get("native_uri", ""))
                    root = int(m.group(1)) if m else i["source_id"]
                out.append({
                    "key": str(i["source_id"]),
                    "time": it.get("at_time", 0),
                    "user": u.get("nickname", ""),
                    "mid": u.get("mid"),
                    "title": i.get("title", ""),
                    "uri": i.get("uri", ""),
                    "content": i.get("source_content", ""),
                    "mine": "",
                    "oid": i["subject_id"],
                    "type": i.get("business_id") or 1,
                    "root": root,
                    "parent": i["source_id"],
                    "at": True,
                })
            cursor = d.get("cursor") or {}
            if cursor.get("is_end") or not cursor.get("id"):
                break
    return out
