"""小克回抖音私信（2026-11-17 用户：抖音也实装，规则同 B站私信）。

抖音私信走 imapi.douyin.com（protobuf）+ WebSocket，没有好调的 JSON 接口，所以直接操作创作者中心的私信页面：
B 上常驻浏览器（CDP 9228）里单独一个标签页 creator.douyin.com/creator-micro/data/following/chat。

2026-11-26 私信页改版（im-saas 新界面），按新结构重写：
- 会话：[data-e2e=conversation-item]，名字 .conversationConversationItemtitle，时间 *timeStr，预览 *HinttextBox。
- JS click() 打不开会话，要用 CDP Input.dispatchMouseEvent 真点。
- 消息：.messageMessageListlist 里每行 [data-index]（列表 column-reverse，按屏幕位置排序），
  正文在 [data-e2e=msg-item-content]，小克发的那行带 *isFromMe 类；居中的系统提示没有 msg-item-content，跳过。
- 输入框是 slate 编辑器 [data-slate-editor][contenteditable]，用 Input.insertText 输入，再点 *publishBtn（没有就回车），
  然后核对最后一条 isFromMe 是这句。
"""
import asyncio
import json

import aiohttp

CDP = "http://127.0.0.1:9228"
CHAT = "https://creator.douyin.com/creator-micro/data/following/chat"
UNREADABLE = "新类型消息"
OFFICIAL = {"陌生人消息", "抖音小安", "抖音小助手", "抖音创作者中心", "抖音官方", "系统通知"}
_lock = asyncio.Lock()


class NotLoggedIn(RuntimeError):
    pass


class DmError(RuntimeError):
    pass


async def _cdp(s, ws, method, params=None):
    async with s.ws_connect(ws, max_msg_size=0, timeout=60) as w:
        await w.send_json({"id": 1, "method": method, "params": params or {}})
        async for m in w:
            d = json.loads(m.data)
            if d.get("id") == 1:
                if "error" in d:
                    raise DmError(str(d["error"])[:200])
                return d.get("result") or {}


async def _tab(s):
    async with s.get(f"{CDP}/json/list") as r:
        tabs = [t for t in await r.json(content_type=None) if t.get("type") == "page" and "/following/chat" in t.get("url", "")]
    if tabs:
        t = tabs[0]
    else:
        async with s.put(f"{CDP}/json/new?{CHAT}") as r:
            t = await r.json(content_type=None)
        await asyncio.sleep(10)
    # 2026-11-27：B 重启后私信页成了后台标签（visibilityState=hidden），点会话打不开（「打不开…的会话」）。
    # 每次操作前切到前台。
    try:
        await _cdp(s, t["webSocketDebuggerUrl"], "Page.bringToFront")
        await asyncio.sleep(1)
    except Exception:
        pass
    return t


async def _js(s, ws, expr):
    r = await _cdp(s, ws, "Runtime.evaluate", {"expression": expr, "awaitPromise": True, "returnByValue": True})
    if r.get("exceptionDetails"):
        ex = r["exceptionDetails"]
        raise DmError(str((ex.get("exception") or {}).get("description") or ex.get("text", ""))[:200])
    return (r.get("result") or {}).get("value")


async def _click(s, ws, x, y):
    for typ in ("mouseMoved", "mousePressed", "mouseReleased"):
        await _cdp(s, ws, "Input.dispatchMouseEvent", {"type": typ, "x": x, "y": y, "button": "left", "clickCount": 1})


_STATE_JS = """(() => {
  if (!document.body) return {loading: true};
  if (document.body.innerText.includes('扫码登录') || location.href.includes('login')) return {login: false};
  return {login: true};
})()"""

# 左侧分组：「消息」和「陌生人消息」各有一个「全部」栏（陌生人消息默认折叠，11-26 漏了这一栏）。
# 返回第 idx 个「全部」栏的坐标；需要先展开分组时返回分组标题的坐标（expand: true）。
_TAB_POS_JS = """((idx) => {
  const vis = e => e.getBoundingClientRect().height > 0;
  const center = e => { const r = e.getBoundingClientRect(); return {x: r.x + r.width / 2, y: r.y + r.height / 2}; };
  const alls = [...document.querySelectorAll('[class~="conversationFilterTagBartagItem"]')]
    .filter(e => vis(e) && (e.textContent || '').trim().replace(/\\d+$/, '') === '全部');
  if (alls[idx]) return center(alls[idx]);
  const groups = [...document.querySelectorAll('[class*="FilterTagBargroupHeader"]')].filter(vis);
  if (groups[idx]) return {...center(groups[idx]), expand: true};
  return null;
})"""

_CONVS_JS = """(async () => {
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  for (let i = 0; i < 10 && !document.querySelector('[data-e2e="conversation-item"]'); i++) await sleep(500);
  const txt = (e, sel) => ((e.querySelector(sel) || {}).innerText || '').trim();
  return [...document.querySelectorAll('[data-e2e="conversation-item"]')].map(e => ({
    name: txt(e, '[class~="conversationConversationItemtitle"]'),
    time: txt(e, '[class*="timeStr"]'),
    preview: txt(e, '[class*="HinttextBox"]'),
  }));
})()"""

TABS = 2   # 消息/全部、陌生人消息/全部


async def _goto_tab(s, ws, idx):
    for _ in range(2):
        p = await _js(s, ws, f"({_TAB_POS_JS})({idx})")
        if not p:
            return False
        await _click(s, ws, p["x"], p["y"])
        await asyncio.sleep(1.5)
        if not p.get("expand"):
            return True
    return False

_POS_JS = """((name) => {
  const it = [...document.querySelectorAll('[data-e2e="conversation-item"]')].find(e =>
    ((e.querySelector('[class~="conversationConversationItemtitle"]') || {}).innerText || '').trim() === name);
  if (!it) return null;
  it.scrollIntoView({block: 'center'});
  const r = it.getBoundingClientRect();
  return {x: r.x + r.width / 2, y: r.y + r.height / 2};
})"""

_READ_JS = """(async (name) => {
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  const title = () => ((document.querySelector('[class*="RightPanelHeadertitle"]') || {}).innerText || '').trim();
  for (let i = 0; i < 20; i++) {   // 等右侧换成这个会话、消息加载出来（最多 10 秒）
    if (title() === name && document.querySelector('[class*="messageMessageListlist"] [data-index]')) break;
    await sleep(500);
  }
  if (title() !== name) return {ok: false, why: 'not opened', title: title()};
  await sleep(800);
  const rows = [...document.querySelectorAll('[class*="messageMessageListlist"] [data-index]')]
    .map(r => ({r, top: r.getBoundingClientRect().top})).sort((a, b) => a.top - b.top).map(x => x.r);
  const msgs = [];
  for (const row of rows) {
    const c = row.querySelector('[data-e2e="msg-item-content"]');
    if (!c) continue;   // 居中的系统提示（时间、你们已互相关注对方）
    msgs.push({me: !!row.querySelector('[class*="isFromMe"]'), text: c.innerText.trim()});
  }
  return {ok: true, msgs};
})"""

_EDITOR_JS = """(() => {
  const box = document.querySelector('[data-slate-editor][contenteditable="true"]') ||
              document.querySelector('[class*="messageEditorinputArea"][contenteditable="true"]');
  if (!box) return null;
  const r = box.getBoundingClientRect();
  return {x: r.x + Math.min(30, r.width / 2), y: r.y + r.height / 2, text: box.innerText.replace(/\\u200b/g, '').trim()};
})()"""

_PUBLISH_JS = """(() => {
  const b = [...document.querySelectorAll('[class*="messageMsgInputpublishBtn"], [class*="messageMsgInputpublishRedBtn"]')]
    .find(e => e.getBoundingClientRect().width > 0);
  if (!b) return null;
  const r = b.getBoundingClientRect();
  return {x: r.x + r.width / 2, y: r.y + r.height / 2};
})()"""

_LAST_MINE_JS = """(() => {
  const rows = [...document.querySelectorAll('[class*="messageMessageListlist"] [data-index]')]
    .map(r => ({r, top: r.getBoundingClientRect().top})).sort((a, b) => a.top - b.top).map(x => x.r)
    .filter(r => r.querySelector('[class*="isFromMe"]') && r.querySelector('[data-e2e="msg-item-content"]'));
  const last = rows[rows.length - 1];
  return last ? last.querySelector('[data-e2e="msg-item-content"]').innerText.trim() : '';
})()"""


async def _open(s, ws, name):
    p = await _js(s, ws, f"({_POS_JS})({json.dumps(name)})")
    for idx in range(TABS):   # 当前栏里没有就挨个切「全部」栏找
        if p:
            break
        if await _goto_tab(s, ws, idx):
            p = await _js(s, ws, f"({_POS_JS})({json.dumps(name)})")
    if not p:
        raise DmError(f"会话列表里找不到「{name}」")
    await asyncio.sleep(0.5)
    p = await _js(s, ws, f"({_POS_JS})({json.dumps(name)})") or p   # scrollIntoView 之后坐标可能变了
    await _click(s, ws, p["x"], p["y"])
    v = await _js(s, ws, f"({_READ_JS})({json.dumps(name)})")
    if not v or not v.get("ok"):
        raise DmError(f"打不开「{name}」的会话：{v}")
    return v.get("msgs") or []


async def list_conversations():
    """[{name, time, preview}]（会话列表，新的在前）。"""
    async with _lock:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=90)) as s:
            t = await _tab(s)
            ws = t["webSocketDebuggerUrl"]
            if "/following/chat" not in t.get("url", ""):
                await _cdp(s, ws, "Page.navigate", {"url": CHAT})
            else:   # 刷新一下，拿最新的列表（也丢掉输入框里任何残留）
                await _js(s, ws, "location.reload(); true")
            await asyncio.sleep(8)
            v = await _js(s, ws, _STATE_JS)
            if v and v.get("loading"):
                await asyncio.sleep(5)
                v = await _js(s, ws, _STATE_JS)
            if not v or not v.get("login"):
                raise NotLoggedIn("抖音创作者中心登录已过期")
            convs = []
            for idx in range(TABS):
                if await _goto_tab(s, ws, idx):
                    convs += await _js(s, ws, _CONVS_JS) or []
    out, seen = [], set()
    for c in convs:   # 官方号（抖音小安之类）不回
        if not c.get("name") or c["name"] in seen or c["name"] in OFFICIAL:
            continue
        seen.add(c["name"])
        out.append(c)
    return out


async def read_conversation(name):
    """打开某个会话，返回消息（旧的在前）：[{me, text}]。图片/表情之类没有文字，text 为空。"""
    async with _lock:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=90)) as s:
            t = await _tab(s)
            return await _open(s, t["webSocketDebuggerUrl"], name)


async def send(name, text):
    """给某人发私信：打开会话 → 输入 → 发送 → 核对。失败就刷新页面（不留残字）并抛错。"""
    text = text.strip()
    async with _lock:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=90)) as s:
            t = await _tab(s)
            ws = t["webSocketDebuggerUrl"]
            await _open(s, ws, name)
            try:
                e = await _js(s, ws, _EDITOR_JS)
                if not e:
                    raise DmError("找不到私信输入框")
                await _click(s, ws, e["x"], e["y"])
                await asyncio.sleep(0.3)
                await _cdp(s, ws, "Input.insertText", {"text": text})
                await asyncio.sleep(0.8)
                e = await _js(s, ws, _EDITOR_JS)
                if not e or e["text"] != text:
                    raise DmError(f"输入框内容不对：{(e or {}).get('text', '')[:60]}")
                b = await _js(s, ws, _PUBLISH_JS)
                if b:
                    await _click(s, ws, b["x"], b["y"])
                else:   # 没有发送按钮就回车
                    for typ in ("keyDown", "keyUp"):
                        await _cdp(s, ws, "Input.dispatchKeyEvent", {"type": typ, "key": "Enter", "code": "Enter",
                                                                     "windowsVirtualKeyCode": 13, "text": "\r" if typ == "keyDown" else ""})
                for _ in range(10):
                    await asyncio.sleep(0.8)
                    if await _js(s, ws, _LAST_MINE_JS) == text:
                        return True
                raise DmError("发送后聊天里没看到这条")
            except Exception:
                try:
                    await _js(s, ws, "location.reload(); true")
                except Exception:
                    pass
                raise
