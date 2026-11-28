"""小克自动回复抖音评论（2026-11-14 用户要求，规则同 B站：Jev 判恶意，非恶意点赞 + 回复）。

抖音接口都要 a_bogus 签名，脚本直接调不了；但在已登录的创作者中心页面里 fetch，页面的安全 SDK 会自动签名。
所以这里通过 B 上常驻浏览器（fish-browser，CDP 9228）里的创作者中心标签页，用 Runtime.evaluate 在页面里调接口。
登录过期：页面会出现「扫码登录」，抛 NotLoggedIn；私聊小克「抖音登录」可以拿二维码。
"""
import asyncio
import base64
import json
import urllib.parse

import aiohttp

CDP = "http://127.0.0.1:9228"
HOME = "https://creator.douyin.com/creator-micro/interactive/comment"
COMMON = "channel_id=618&app_id=2906&aid=2906&device_platform=webapp"
_lock = asyncio.Lock()


class NotLoggedIn(RuntimeError):
    pass


class DouyinError(RuntimeError):
    def __init__(self, code, msg):
        super().__init__(f"{code} {msg}")
        self.code = code


async def _tab(s, navigate=False):
    async with s.get(f"{CDP}/json/list") as r:
        tabs = [t for t in await r.json(content_type=None) if t.get("type") == "page"]
    for t in tabs:
        if "creator.douyin.com" in t.get("url", ""):
            if navigate:
                await _cdp(s, t["webSocketDebuggerUrl"], "Page.navigate", {"url": HOME})
                await asyncio.sleep(8)
            return t
    async with s.put(f"{CDP}/json/new?{HOME}") as r:
        t = await r.json(content_type=None)
    await asyncio.sleep(8)
    return t


async def _cdp(s, ws, method, params=None, timeout=60):
    async with s.ws_connect(ws, max_msg_size=0, timeout=timeout) as w:
        await w.send_json({"id": 1, "method": method, "params": params or {}})
        async for m in w:
            d = json.loads(m.data)
            if d.get("id") == 1:
                if "error" in d:
                    raise DouyinError("cdp", str(d["error"])[:200])
                return d.get("result") or {}


async def _eval(expr, navigate=False):
    async with _lock:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=90)) as s:
            t = await _tab(s, navigate)
            r = await _cdp(s, t["webSocketDebuggerUrl"], "Runtime.evaluate",
                           {"expression": expr, "awaitPromise": True, "returnByValue": True})
            res = r.get("result") or {}
            if r.get("exceptionDetails"):
                raise DouyinError("js", str(r["exceptionDetails"].get("text", ""))[:200])
            return res.get("value")


async def logged_in():
    v = await _eval("!document.body.innerText.includes('扫码登录') && !location.href.includes('login')")
    return bool(v)


async def _api(path, method="GET"):
    expr = ("(async () => {"
            f"  const r = await fetch({json.dumps(path)}, {{method: {json.dumps(method)}, credentials: 'include'}});"
            "  return {status: r.status, text: await r.text(),"
            "          login: document.body.innerText.includes('扫码登录') || location.href.includes('login')};"
            "})()")
    v = await _eval(expr)
    if not v or v.get("login"):
        raise NotLoggedIn("抖音创作者中心登录已过期")
    try:
        j = json.loads(v.get("text") or "")
    except ValueError:
        raise DouyinError(v.get("status"), (v.get("text") or "")[:120])
    code = j.get("status_code", 0)
    if code in (8, 2190008):
        raise NotLoggedIn("抖音创作者中心登录已过期")
    if code != 0:
        raise DouyinError(code, j.get("status_msg") or j.get("msg") or "")
    return j


async def list_works():
    """自己的作品：[{aweme_id, title, comments, author_uid}]。"""
    out, cursor = [], ""
    for _ in range(5):
        j = await _api(f"/aweme/v1/creator/item/list/?cursor={cursor}&aid=2906")
        for x in j.get("item_info_list") or []:
            out.append({"aweme_id": str(x.get("item_id_plain") or ""), "title": x.get("title", ""),
                        "comments": x.get("comment_count", 0), "author_uid": str(x.get("anchor_user_id") or "")})
        if not j.get("has_more"):
            break
        cursor = j.get("cursor") or ""
    return [w for w in out if w["aweme_id"]]


async def _comments(aweme_id, pages=3):
    rows, cursor = [], 0
    for _ in range(pages):
        j = await _api("/web/api/third_party/aweme/api/comment/read/aweme/v1/web/comment/list/select/"
                       f"?aweme_id={aweme_id}&cursor={cursor}&count=20&comment_select_options=0&sort_options=0&{COMMON}")
        rows += j.get("comments") or []
        if not j.get("has_more"):
            break
        cursor = j.get("cursor") or 0
    return rows


async def _replies(aweme_id, cid, pages=3):
    rows, cursor = [], 0
    for _ in range(pages):
        j = await _api("/web/api/third_party/aweme/api/comment/read/aweme/v1/web/comment/list/reply/"
                       f"?item_id={aweme_id}&comment_id={cid}&cursor={cursor}&count=20&{COMMON}")
        rows += j.get("comments") or []
        if not j.get("has_more"):
            break
        cursor = j.get("cursor") or 0
    return rows


def _images(c):
    out = []
    st = c.get("sticker") or {}
    for k in ("animate_url", "static_url"):   # 有动图先用动图（多帧识图）
        lst = ((st.get(k) or {}).get("url_list") or [])
        if lst:
            out.append(lst[0])
            break
    for im in c.get("image_list") or []:
        live = ((im.get("live_video") or {}).get("url_list") or []) if isinstance(im.get("live_video"), dict) else []
        if live:   # 实况照片：用那段短视频，多截几帧
            out.append("video:" + live[0])
            continue
        lst = ((im.get("origin_url") or im.get("download_url") or {}).get("url_list") or [])
        if lst:
            out.append(lst[0])
    return out[:3]


def _text(c):
    t = c.get("text") or ""
    if not t.strip() and (c.get("sticker") or c.get("image_list")):
        t = "[图片表情]"
    return t


async def fetch_comments():
    """所有作品下的评论（含楼中楼），格式和 bili_reply 的条目一致；另返回小克回过的评论 id 集合、每楼对每人回过的次数、作品列表。"""
    works = await list_works()
    me = next((w["author_uid"] for w in works if w["author_uid"]), "")
    items, replied, counts = [], set(), {}
    for w in works:
        if not w["comments"]:
            continue
        for c in await _comments(w["aweme_id"]):
            thread = [c]
            if c.get("reply_comment_total"):
                thread += await _replies(w["aweme_id"], c["cid"])
            by_id = {x["cid"]: x for x in thread}
            for x in thread:
                uid = str((x.get("user") or {}).get("uid") or "")
                parent_id = x.get("reply_to_reply_id") if x.get("reply_to_reply_id") not in (None, "", "0") else (
                    x.get("reply_id") if x is not c else "")
                if uid == me:
                    if parent_id:
                        replied.add(str(parent_id))
                        par = by_id.get(str(parent_id))
                        if par:
                            k = f"{c['cid']}:{(par.get('user') or {}).get('uid')}"
                            counts[k] = counts.get(k, 0) + 1
                    continue
                par = by_id.get(str(parent_id)) if parent_id else None
                items.append({
                    "key": str(x["cid"]), "time": x.get("create_time", 0),
                    "user": (x.get("user") or {}).get("nickname", ""), "mid": uid,
                    "title": w["title"], "content": _text(x),
                    "mine": (par.get("text", "") if par and str((par.get("user") or {}).get("uid")) == me else ""),
                    "oid": w["aweme_id"], "root": str(c["cid"]), "parent": str(x["cid"]),
                    "liked": x.get("user_digged") == 1, "own_video": True, "platform": "douyin",
                    "images": _images(x),
                    "sec_uid": (x.get("user") or {}).get("sec_uid", ""),
                })
    return items, replied, counts, works


async def like_comment(item):
    await _api(f"/aweme/janus/creator/comment/aweme/v1/web/comment/digg/?cid={item['key']}"
               f"&aweme_id={item['oid']}&digg_type=1&channel_id=618&aid=2906&device_platform=webapp", "POST")


async def send_reply(item, text):
    """回到原评论楼里（楼中楼也回到同一楼，抖音页面就是这么回的）。"""
    q = urllib.parse.quote(text, safe="")
    path = (f"/aweme/janus/creator/comment/aweme/v1/web/comment/multi_publish/?aweme_id={item['oid']}"
            f"&text={q}&reply_to_comment_ids={item['root']}")
    tail = "&channel_id=618&aid=2906&device_platform=webapp"
    if item["parent"] != item["root"]:
        try:   # 楼中楼：带上回复的是哪一条（参数名是推测的，不认就退回只回到这一楼）
            j = await _api(path + f"&reply_to_reply_id={item['parent']}" + tail, "POST")
            return str(((j.get("comments") or [{}])[0] or {}).get("cid") or "")
        except DouyinError:
            pass
    j = await _api(path + tail, "POST")
    return str(((j.get("comments") or [{}])[0] or {}).get("cid") or j.get("comment", {}).get("cid") or "")


async def login_qr(path):
    """把创作者中心标签页刷新到登录页并截图（给 主人 扫码），返回是否已经是登录状态。"""
    async with _lock:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=90)) as s:
            t = await _tab(s, navigate=True)
            ws = t["webSocketDebuggerUrl"]
            # 登录页是慢慢画出来的：等二维码图片（data:image/png 的方形 img）出现再取，直接取图片本身，不截整页
            find_qr = ("(() => { if (!document.body.innerText.includes('扫码登录') && !location.href.includes('login')) return 'ok';"
                       " const q = [...document.querySelectorAll('img')].find(e => { const r = e.getBoundingClientRect();"
                       "   return (e.src || '').startsWith('data:image') && r.width > 120 && Math.abs(r.width - r.height) < 6; });"
                       " return q ? q.src : ''; })()")
            src = ""
            for _ in range(25):
                r = await _cdp(s, ws, "Runtime.evaluate", {"expression": find_qr, "returnByValue": True})
                src = (r.get("result") or {}).get("value") or ""
                if src == "ok":
                    return True
                if src:
                    break
                await asyncio.sleep(1)
            if not src:
                raise DouyinError("qr", "登录页 25 秒内没出二维码")
            raw = base64.b64decode(src.split(",", 1)[1])
            try:   # 垫白底、留边，QQ 里深色模式也扫得出
                import io
                from PIL import Image
                im = Image.open(io.BytesIO(raw)).convert("RGBA")
                bg = Image.new("RGB", (im.width + 80, im.height + 80), "white")
                bg.paste(im, (40, 40), im)
                bg.save(path)
            except Exception:
                with open(path, "wb") as f:
                    f.write(raw)
            return False


# ---------------- 回关（2026-11-17） ----------------
WEB = "https://www.douyin.com/"


async def follow_user(uid, sec_uid):
    """在常驻浏览器的 www.douyin.com 标签页里关注对方（页面 SDK 自动签名）。返回 follow_status（1 已关注，2 互关）。"""
    async with _lock:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=90)) as s:
            async with s.get(f"{CDP}/json/list") as r:
                tabs = [t for t in await r.json(content_type=None)
                        if t.get("type") == "page" and t.get("url", "").startswith(WEB)]
            if tabs:
                t = tabs[0]
            else:
                async with s.put(f"{CDP}/json/new?{WEB}") as r:
                    t = await r.json(content_type=None)
                await asyncio.sleep(8)
            js = ("(async () => { const r = await fetch('/aweme/v1/web/commit/follow/user/?device_platform=webapp&aid=6383&channel=channel_pc_web"
                  f"&type=1&user_id={uid}&sec_user_id={sec_uid}', {{method: 'POST', credentials: 'include'}});"
                  " return await r.text(); })()")
            r = await _cdp(s, t["webSocketDebuggerUrl"], "Runtime.evaluate", {"expression": js, "awaitPromise": True, "returnByValue": True})
    try:
        j = json.loads((r.get("result") or {}).get("value") or "")
    except ValueError:
        raise DouyinError("follow", "关注接口没返回 JSON（可能抖音网页版没登录）")
    if j.get("status_code") != 0:
        raise DouyinError(j.get("status_code"), j.get("status_msg") or "关注失败")
    return j.get("follow_status")



async def _web_api(path):
    """在常驻浏览器的 www.douyin.com 标签页里 POST（页面 SDK 自动签名）。"""
    async with _lock:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=90)) as s:
            async with s.get(f"{CDP}/json/list") as r:
                tabs = [t for t in await r.json(content_type=None)
                        if t.get("type") == "page" and t.get("url", "").startswith(WEB)]
            if tabs:
                t = tabs[0]
            else:
                async with s.put(f"{CDP}/json/new?{WEB}") as r:
                    t = await r.json(content_type=None)
                await asyncio.sleep(8)
            js = ("(async () => { const r = await fetch(" + json.dumps(path) + ", {method: 'POST', credentials: 'include'});"
                  " return await r.text(); })()")
            r = await _cdp(s, t["webSocketDebuggerUrl"], "Runtime.evaluate", {"expression": js, "awaitPromise": True, "returnByValue": True})
    try:
        j = json.loads((r.get("result") or {}).get("value") or "")
    except ValueError:
        raise DouyinError("web", "抖音网页版接口没返回 JSON（可能没登录）")
    if j.get("status_code") != 0:
        raise DouyinError(j.get("status_code"), j.get("status_msg") or "失败")
    return j


async def delete_comment(item):
    await _web_api(f"/aweme/v1/web/comment/delete/?device_platform=webapp&aid=6383&channel=channel_pc_web&cid={item['key']}")


async def block_user(uid, sec_uid):
    await _web_api("/aweme/v1/web/user/block/?device_platform=webapp&aid=6383&channel=channel_pc_web"
                   f"&block_type=1&user_id={uid}&sec_user_id={sec_uid}")
