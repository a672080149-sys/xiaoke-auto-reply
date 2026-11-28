"""小克把 B站图文动态同步发成抖音图文（2026-11-16 用户要求：A 上内置浏览器试发成功后部署到 B）。

走 B 上常驻浏览器（fish-browser，CDP 9228），和抖音评论回复用同一个登录态：
新开一个标签页打开图文发布页 → DOM.setFileInputFiles 直接传本机图片 → 填标题、描述和话题（「#词」后打空格才会变成话题）
→ 自主声明选「内容由AI生成」→ 点「发布」→ 跳到作品管理就算成功，最后关掉这个标签页。
抖音有时点「发布」会要短信验证，验证码只能 主人 自己填，这时抛 NeedVerify，由调用方私聊提醒。
"""
import asyncio
import itertools
import json

import aiohttp

CDP = "http://127.0.0.1:9228"
UPLOAD = "https://creator.douyin.com/creator-micro/content/upload?default-tab=3"


class NotLoggedIn(RuntimeError):
    pass


class NeedVerify(RuntimeError):
    pass


class PostError(RuntimeError):
    pass


class _Tab:
    def __init__(self, s, ws):
        self.s, self.ws_url, self.ids = s, ws, itertools.count(1)

    async def __aenter__(self):
        self.w = await self.s.ws_connect(self.ws_url, max_msg_size=0, timeout=30)
        return self

    async def __aexit__(self, *a):
        await self.w.close()

    async def call(self, method, params=None):
        i = next(self.ids)
        await self.w.send_json({"id": i, "method": method, "params": params or {}})
        async for m in self.w:
            d = json.loads(m.data)
            if d.get("id") == i:
                if "error" in d:
                    raise PostError(f"{method}: {str(d['error'])[:200]}")
                return d.get("result") or {}
        raise PostError(f"{method}: 连接断了")

    async def js(self, expr):
        r = await self.call("Runtime.evaluate", {"expression": expr, "awaitPromise": True, "returnByValue": True})
        if r.get("exceptionDetails"):
            ex = r["exceptionDetails"]
            msg = (ex.get("exception") or {}).get("description") or ex.get("text", "")
            raise PostError("js: " + str(msg).split("\n")[0][:200])
        return (r.get("result") or {}).get("value")

    async def wait(self, expr, timeout=40, step=1.0):
        for _ in range(int(timeout / step)):
            try:
                v = await self.js(expr)
            except PostError as e:   # 页面刚打开/跳转时 document.body 还是 null，等一下再试
                if not str(e).startswith("js:"):
                    raise
                v = None
            if v:
                return v
            await asyncio.sleep(step)
        return None

    async def type(self, text):
        await self.call("Input.insertText", {"text": text})


# 按可见文字点元素：在叶子节点里找文字完全相同的，点它自己或最近的可点击祖先
CLICK_TEXT = """((t) => {
  const els = [...document.querySelectorAll('button, label, span, div, p')].filter(e =>
      e.offsetParent !== null && e.children.length <= 2 && (e.innerText || '').trim() === t);
  if (!els.length) return false;
  const e = els[els.length - 1];
  (e.closest('button, label, [role=button], [role=radio]') || e).click();
  return true;
})"""


async def post_image(image_path, title, desc, topics=(), dry_run=False, shot_path=None):
    """发一条抖音图文（image_path 可以是一张图的路径或多张图的列表）。成功返回 True；dry_run 时填完不点发布（可存截图）。"""
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=300)) as s:
        async with s.put(f"{CDP}/json/new?{UPLOAD}") as r:
            t = await r.json(content_type=None)
        try:
            async with _Tab(s, t["webSocketDebuggerUrl"]) as tab:
                await tab.call("Page.bringToFront")   # 后台标签页会被节流，图片传不动
                await tab.call("Emulation.setFocusEmulationEnabled", {"enabled": True})
                ok = await tab.wait("!!document.querySelector('input[type=file]') || "
                                    "(document.body?.innerText || '').includes('扫码登录') || location.href.includes('login')", 40)
                if not ok or await tab.js("(document.body?.innerText || '').includes('扫码登录') || location.href.includes('login')"):
                    raise NotLoggedIn("抖音创作者中心登录已过期")
                doc = await tab.call("DOM.getDocument", {"depth": 1})
                q = await tab.call("DOM.querySelector", {"nodeId": doc["root"]["nodeId"], "selector": "input[type=file]"})
                files = [image_path] if isinstance(image_path, str) else list(image_path)
                await tab.call("DOM.setFileInputFiles", {"nodeId": q["nodeId"], "files": files})
                if not await tab.wait("!!document.querySelector('input[placeholder*=\"标题\"]')", 60):
                    raise PostError("传图后没进到编辑页")
                if not await tab.wait("/已添加\\s*\\d+\\s*张图片/.test((document.body?.innerText || '')) && "
                                      "!(document.body?.innerText || '').includes('取消上传')", 120):
                    tail = await tab.js("(document.body?.innerText || '').replace(/\\s+/g, ' ').slice(0, 300)")
                    raise PostError(f"图片两分钟内没传完：{tail}")

                await tab.js("document.querySelector('input[placeholder*=\"标题\"]').focus()")
                await tab.type(title[:20])
                await tab.js("(() => { const e = document.querySelector('[contenteditable=true]'); e.focus();"
                             " const r = document.createRange(); r.selectNodeContents(e); r.collapse(false);"
                             " const s = getSelection(); s.removeAllRanges(); s.addRange(r); })()")
                await tab.type(desc.strip() + " ")
                for w in list(topics)[:5]:
                    await tab.type(f"#{w}")
                    await asyncio.sleep(1.5)
                    await tab.type(" ")
                    await asyncio.sleep(0.5)

                if not await tab.js(f"{CLICK_TEXT}('请选择自主声明')"):
                    raise PostError("找不到自主声明")
                if not await tab.wait(f"{CLICK_TEXT}('内容由AI生成')", 10):
                    raise PostError("找不到「内容由AI生成」")
                await asyncio.sleep(0.5)
                await tab.js(f"{CLICK_TEXT}('确定')")
                await asyncio.sleep(1)
                if not await tab.js("(document.body?.innerText || '').includes('内容由AI生成')"):
                    raise PostError("自主声明没选上")

                if dry_run or shot_path:
                    if shot_path:
                        import base64
                        await tab.call("Emulation.setDeviceMetricsOverride",
                                       {"width": 1280, "height": 1400, "deviceScaleFactor": 1, "mobile": False})
                        await tab.js("scrollTo(0, 0)")
                        img = await tab.call("Page.captureScreenshot", {"format": "png"})
                        with open(shot_path, "wb") as f:
                            f.write(base64.b64decode(img["data"]))
                    if dry_run:
                        return False

                await tab.js("[...document.querySelectorAll('button')].find(b => b.innerText.trim() === '发布').click()")
                for _ in range(60):
                    await asyncio.sleep(1)
                    st = await tab.js("({u: location.href, t: (document.body?.innerText || '').slice(0, 5000)})")
                    if "content/manage" in st["u"]:
                        return True
                    if any(k in st["t"] for k in ("短信验证", "验证码", "身份验证")):
                        raise NeedVerify("抖音发布要短信验证")
                raise PostError("点了发布但一分钟内没跳到作品管理")
        finally:
            try:
                async with s.get(f"{CDP}/json/close/{t['id']}") as r:
                    await r.read()
            except Exception:
                pass
