"""小克的 B站充电记录 + 私信（2026-11-15 用户要求）。

- 充电：有新充电就 QQ 私信 主人，小克在 B站私信里道谢；充过电的人记在 supporters.json，回评论 / 私信时让小克知道（不主动提，对方提起要接得上）。
- 私信：和评论一样的规则（Jev 判恶意 / 是不是真人在说话，同一个人回复有上限），避免和对方一直来回。
登录态和 bili_reply 一样，从 B 上常驻浏览器（CDP 9228）实时读取。
"""
import json
import time

import aiohttp

try:
    from . import bili_reply
except ImportError:
    import importlib.util as _ilu
    from pathlib import Path as _P
    _spec = _ilu.spec_from_file_location("gpt_draw_bili_reply_s", _P(__file__).resolve().parent / "bili_reply.py")
    bili_reply = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(bili_reply)

NotLoggedIn = bili_reply.NotLoggedIn
BiliError = bili_reply.BiliError
VC = "https://api.vc.bilibili.com"


async def fetch_charges(days=60):
    """最近的充电记录（UP 主收益页那份）：[{key, mid, name, amount, brokerage, ctime, remark}]，新的在前。"""
    s, c = await bili_reply._session()
    end = time.strftime("%Y-%m-%d")
    begin = time.strftime("%Y-%m-%d", time.localtime(time.time() - days * 86400))
    out = []
    async with s:
        for page in range(1, 6):
            url = ("https://pay.bilibili.com/bk/brokerage/listForCustomerRechargeRecord"
                   f"?currentPage={page}&pageSize=20&customerId=10026&beginTime={begin}&endTime={end}")
            async with s.get(url) as r:
                j = await r.json(content_type=None)
            if j.get("code") not in (0, None) or j.get("errno") not in (0, None):
                raise BiliError(j.get("code"), j.get("msg") or "")
            d = j.get("data") or {}
            for x in d.get("result") or []:
                out.append({"key": f"{x.get('mid')}:{x.get('ctime')}", "mid": str(x.get("mid")), "name": x.get("name", ""),
                            "amount": x.get("originalThirdCoin"), "brokerage": x.get("brokerage"),
                            "ctime": x.get("ctime", ""), "remark": x.get("remark", "")})
            pg = d.get("page") or {}
            if page >= (pg.get("totalPage") or 1):
                break
    return out


async def list_sessions():
    """真人私信会话（去掉系统通知、客服号）：[{talker, last_seq, last_from, unread}]。"""
    s, c = await bili_reply._session()
    async with s:
        url = f"{VC}/session_svr/v1/session_svr/get_sessions?session_type=1&group_fold=1&unfollow_fold=0&sort_rule=2&build=0&mobi_app=web"
        async with s.get(url) as r:
            d = bili_reply._check(await r.json(content_type=None))
    me = str(c.get("DedeUserID", ""))
    out = []
    for x in d.get("session_list") or []:
        tid = x.get("talker_id")
        if not tid or x.get("system_msg_type") or x.get("session_type") != 1:
            continue
        lm = x.get("last_msg") or {}
        out.append({"talker": str(tid), "last_seq": int(lm.get("msg_seqno") or 0),
                    "last_from": str(lm.get("sender_uid") or ""), "unread": x.get("unread_count", 0), "me": me})
    return out


async def fetch_messages(talker, size=20):
    """和某人的最近私信，旧的在前：[{seq, from_me, text, t}]（只留文字消息）。"""
    s, c = await bili_reply._session()
    me = str(c.get("DedeUserID", ""))
    async with s:
        url = f"{VC}/svr_sync/v1/svr_sync/fetch_session_msgs?talker_id={talker}&session_type=1&size={size}&build=0&mobi_app=web"
        async with s.get(url) as r:
            d = bili_reply._check(await r.json(content_type=None))
    out = []
    for m in d.get("messages") or []:
        if m.get("msg_type") != 1:
            continue
        try:
            text = json.loads(m.get("content") or "{}").get("content", "")
        except ValueError:
            text = ""
        out.append({"seq": int(m.get("msg_seqno") or 0), "from_me": str(m.get("sender_uid")) == me,
                    "text": text, "t": m.get("timestamp", 0)})
    return sorted(out, key=lambda x: x["seq"])


async def user_name(mid):
    s, c = await bili_reply._session()
    async with s:
        async with s.get(f"https://api.bilibili.com/x/web-interface/card?mid={mid}") as r:
            j = await r.json(content_type=None)
    return ((j.get("data") or {}).get("card") or {}).get("name", "")


async def send_dm(mid, text):
    """以小克身份发私信（bilibili_api 负责签名）。"""
    from bilibili_api import session
    from bilibili_api.session import EventType
    try:
        from . import bili_dynamic
    except ImportError:
        bili_dynamic = bili_reply.bili_dynamic
    cred = await bili_dynamic.credential()
    return await session.send_msg(cred, int(mid), EventType.TEXT, text)


# Jev：私信是不是恶意 / 是不是真人在说话（自动欢迎语、群发推送、广告都不回）
DM_QUESTIONS = {
    "malicious": {
        "type": "noul",
        "instructions": ("「私信」是别人在 B站私信里发给 UP 主小克的话。这是恶意私信吗？"
                         "算恶意：辱骂、骚扰、性暗示、性骚扰、色情低俗、诈骗、引流广告、政治敏感、恶意刷屏。"
                         "不算：打招呼、夸奖、催更、提问、聊视频、闲聊、道谢。"),
    },
    "intimate": {
        "type": "noul",
        "instructions": ("「私信」是发给 UP 主小克的。这条是在跟小克亲昵、撒娇调情或有身体接触的意思吗？"
                         "算：抱抱、摸摸、rua、撸、亲亲、贴贴、蹭蹭、想抱你、喜欢你/爱你这类表白、叫老婆、把小克当宠物撸。"
                         "不算：普通打招呼、夸视频、聊做饭、提问、道谢、催更。"),
    },
    "automated": {
        "type": "noul",
        "instructions": ("「私信」是发给 UP 主小克的。这是自动发送的消息，而不是真人在跟小克说话吗？"
                         "算自动：关注后的自动欢迎语（「欢迎关注…」「我们已互相关注，开始聊天吧」）、UP 主设置的自动回复、"
                         "群发推送、营销或店铺推广消息、粉丝群广告。"
                         "不算：真人打字发的话，哪怕很短（「你好」「催更」「谢谢」）。"),
    },
}


async def jev_dm(name, text, history=""):
    """{"malicious": p, "automated": p}；Jev 不可用返回 None。"""
    key = bili_reply._jev_key()
    if not key:
        return None
    state = (f"之前的私信：\n{history}\n" if history else "") + f"私信（来自「{name}」）：{text}"
    try:
        async with aiohttp.ClientSession(trust_env=False) as s:
            async with s.post(bili_reply.JEV_URL, json={"model": bili_reply.JEV_MODEL, "state": state, "questions": DM_QUESTIONS},
                              headers={"Authorization": f"Bearer {key}"}, timeout=aiohttp.ClientTimeout(total=25)) as r:
                if r.status != 200:
                    return None
                data = await r.json()
        a = data["answers"]
        return {"malicious": float(a["malicious"]["noul"]), "automated": float(a["automated"]["noul"]),
                "intimate": float((a.get("intimate") or {}).get("noul", 0))}
    except Exception:
        return None


# ---------------- 回关（2026-11-15 用户：以后要求回关的都回关，然后告诉我） ----------------
import re as _re

FOLLOW_HINT = _re.compile(r"关|[Ff][Oo]|follow", _re.I)
FOLLOW_THRESHOLD = 0.6
FOLLOW_Q = {
    "follow": {
        "type": "noul",
        "instructions": ("「消息」是观众发给 UP 主小克的（B站评论或私信）。对方是在请小克关注他 / 回关 / 互关吗？"
                         "算：「能互关吗」「求回关」「关注我一下」「fo 我」「我关注你了你也关注我」。"
                         "不算：只是说自己关注了小克、叫别人关注小克、讨论关注数、视频里的「关注」、和关注无关的话。"),
    },
}


async def jev_follow_request(name, text):
    """对方在请小克回关的概率；没有相关字眼直接 0，Jev 不可用返回 None。"""
    if not FOLLOW_HINT.search(text or ""):
        return 0.0
    key = bili_reply._jev_key()
    if not key:
        return None
    try:
        async with aiohttp.ClientSession(trust_env=False) as s:
            async with s.post(bili_reply.JEV_URL, json={"model": bili_reply.JEV_MODEL, "state": f"消息（来自「{name}」）：{text}",
                                                        "questions": FOLLOW_Q},
                              headers={"Authorization": f"Bearer {key}"}, timeout=aiohttp.ClientTimeout(total=25)) as r:
                if r.status != 200:
                    return None
                data = await r.json()
        return float(data["answers"]["follow"]["noul"])
    except Exception:
        return None


async def follow_user(mid):
    """关注对方。返回 "followed"（刚关注）/ "already"（本来就关注了）；拉黑等情况抛 BiliError。"""
    s, c = await bili_reply._session()
    async with s:
        async with s.get(f"https://api.bilibili.com/x/relation?fid={mid}") as r:
            rel = bili_reply._check(await r.json(content_type=None))
        attr = rel.get("attribute", 0)
        if attr in (2, 6):
            return "already"
        if attr == 128:
            raise BiliError(128, "对方在小克的黑名单里")
        form = {"fid": str(mid), "act": "1", "re_src": "11", "csrf": c["bili_jct"]}
        async with s.post("https://api.bilibili.com/x/relation/modify", data=form) as r:
            bili_reply._check(await r.json(content_type=None))
    return "followed"


# ---------------- 不好回答的先不回，QQ 问 主人（2026-11-15） ----------------
OWNER_THRESHOLD = 0.6
OWNER_Q = {
    "needs_owner": {
        "type": "noul",
        "instructions": (
            "小克是 AI UP 主（做《小克家今天的饭》等 AI 动画）。她只知道：自己视频里的内容、自己的人设、这段对话里已经说过的话。"
            "「消息」是观众发给她的（评论或私信）。这条她没法自己好好回答、需要主人来回吗？"
            "算需要主人：要她评价或看对方的主页、作品、链接、图片、视频（她没看过）；问她背后的真人、主人、制作者的私事、身份或联系方式；"
            "要她承诺具体的事（更新时间、合作、商单、见面、钱、送东西、拉群）；涉及争议、敏感话题，或要主人拿主意的事。"
            "不算：普通聊天、打招呼、夸奖、催更、问视频里的情节或做法、问她自己的喜好、点菜、玩梗、道谢。"),
    },
}


async def jev_needs_owner(name, text, history="", title=""):
    """需要主人来回的概率；Jev 不可用返回 None（调用方当成能自己回）。"""
    key = bili_reply._jev_key()
    if not key:
        return None
    state = (f"视频：《{title}》\n" if title else "") + (f"之前的对话：\n{history}\n" if history else "") + f"消息（来自「{name}」）：{text}"
    try:
        async with aiohttp.ClientSession(trust_env=False) as s:
            async with s.post(bili_reply.JEV_URL, json={"model": bili_reply.JEV_MODEL, "state": state, "questions": OWNER_Q},
                              headers={"Authorization": f"Bearer {key}"}, timeout=aiohttp.ClientTimeout(total=25)) as r:
                if r.status != 200:
                    return None
                data = await r.json()
        return float(data["answers"]["needs_owner"]["noul"])
    except Exception:
        return None


# ---------------- 私信里请小克看视频（2026-11-15 用户：可以评价，但要告诉我、别一直看） ----------------
REVIEW_THRESHOLD = 0.6
REVIEW_Q = {
    "review": {
        "type": "noul",
        "instructions": ("「私信」是观众发给 UP 主小克的。对方是在请小克去看、评价他自己的视频、主页或作品吗？"
                         "算：「你觉得我主页的视频怎么样」「看看我的视频」「帮我看下我新发的」「求评价我的作品」。"
                         "不算：问小克自己的视频、只是说自己也做视频但没请她看、聊别的。"),
    },
}


async def jev_review_request(name, text, history=""):
    key = bili_reply._jev_key()
    if not key:
        return None
    state = (f"之前的私信：\n{history}\n" if history else "") + f"私信（来自「{name}」）：{text}"
    try:
        async with aiohttp.ClientSession(trust_env=False) as s:
            async with s.post(bili_reply.JEV_URL, json={"model": bili_reply.JEV_MODEL, "state": state, "questions": REVIEW_Q},
                              headers={"Authorization": f"Bearer {key}"}, timeout=aiohttp.ClientTimeout(total=25)) as r:
                if r.status != 200:
                    return None
                data = await r.json()
        return float(data["answers"]["review"]["noul"])
    except Exception:
        return None


async def _cred():
    try:
        from . import bili_dynamic
    except ImportError:
        bili_dynamic = bili_reply.bili_dynamic
    return await bili_dynamic.credential()


async def user_videos(mid, limit=30):
    """对方的投稿，新的在前：[{bvid, title, created}]。"""
    from bilibili_api import user
    page = await user.User(int(mid), credential=await _cred()).get_videos(pn=1, ps=limit)
    return [{"bvid": v["bvid"], "title": v.get("title", ""), "created": v.get("created", 0)}
            for v in ((page.get("list") or {}).get("vlist") or [])]


async def read_video_brief(bvid, img_dir):
    """和小克刷 B站一样「看」一个视频：信息、标签、热评、AI 字幕、封面（存到 img_dir）。"""
    import os
    from bilibili_api import comment, video
    cred = await _cred()
    v = video.Video(bvid=bvid, credential=cred)
    info = await v.get_info()
    mat = {"bvid": bvid, "title": info.get("title", ""), "desc": (info.get("desc") or "")[:300],
           "duration": info.get("duration"), "tags": [], "comments": [], "subtitle": "", "cover": ""}
    try:
        mat["tags"] = [t.get("tag_name") for t in await v.get_tags()][:8]
    except Exception:
        pass
    try:
        c = await comment.get_comments(info["aid"], comment.CommentResourceType.VIDEO, order=comment.OrderType.LIKE)
        mat["comments"] = [x["content"]["message"][:80] for x in (c.get("replies") or [])[:5]]
    except Exception:
        pass
    async with aiohttp.ClientSession() as s:
        try:
            subs = (await v.get_subtitle(info["cid"]) or {}).get("subtitles") or []
            if subs:
                url = subs[0].get("subtitle_url", "")
                url = "https:" + url if url.startswith("//") else url
                async with s.get(url) as r:
                    body = (await r.json(content_type=None)).get("body", [])
                mat["subtitle"] = "".join(x.get("content", "") for x in body)[:1200]
        except Exception:
            pass
        pic = info.get("pic", "")
        if pic:
            try:
                async with s.get("https:" + pic if pic.startswith("//") else pic, headers={"Referer": "https://www.bilibili.com"}) as r:
                    if r.status == 200:
                        path = os.path.join(str(img_dir), f"review-{bvid}.jpg")
                        with open(path, "wb") as f:
                            f.write(await r.read())
                        mat["cover"] = path
            except Exception:
                pass
    return mat
