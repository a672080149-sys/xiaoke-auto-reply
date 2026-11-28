"""以小克的 B站账号（小克克Claude）发图文动态（2026-11-09 用户要求：饭点吃饭动态也发到 B站）。

登录态从 B 上常驻浏览器（fish-browser，CDP 9228）实时读取，不落盘；浏览器里没登录就报错，由调用方私聊提醒。
"""
import json

import aiohttp

CDP = "http://127.0.0.1:9228"


class NotLoggedIn(RuntimeError):
    pass


async def browser_cookies(cdp=CDP):
    async with aiohttp.ClientSession() as s:
        async with s.get(f"{cdp}/json/version", timeout=aiohttp.ClientTimeout(total=5)) as r:
            ws = (await r.json(content_type=None))["webSocketDebuggerUrl"]
        async with s.ws_connect(ws, max_msg_size=0, timeout=10) as w:
            await w.send_json({"id": 1, "method": "Storage.getCookies"})
            async for m in w:
                d = json.loads(m.data)
                if d.get("id") == 1:
                    return {c["name"]: c["value"] for c in (d.get("result") or {}).get("cookies") or []
                            if c.get("domain", "").endswith("bilibili.com")}
    return {}


async def credential(cdp=CDP):
    from bilibili_api import Credential
    c = await browser_cookies(cdp)
    if not c.get("SESSDATA") or not c.get("bili_jct"):
        raise NotLoggedIn("常驻浏览器里没有 B站登录态")
    cred = Credential(sessdata=c["SESSDATA"], bili_jct=c["bili_jct"], buvid3=c.get("buvid3"),
                      dedeuserid=c.get("DedeUserID"))
    if not await cred.check_valid():
        raise NotLoggedIn("B站登录已过期")
    return cred


async def post(text, images=(), cdp=CDP):
    """发一条图文动态，返回动态 id。"""
    from bilibili_api import Picture, dynamic
    cred = await credential(cdp)
    build = dynamic.BuildDynamic.empty().add_plain_text(text)
    pics = [Picture.from_file(p) for p in images]
    if pics:
        build = build.add_image(pics)
    res = await dynamic.send_dynamic(build, cred)
    return str((res or {}).get("dyn_id_str") or (res or {}).get("dyn_id") or "")
