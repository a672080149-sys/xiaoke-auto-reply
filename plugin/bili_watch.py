"""小克被 @ 去看视频（2026-11-22 用户要求：被艾特看视频就去看一遍再回复，尽量看仔细）。

「看」= 视频信息 + 标签 + 简介 + 热评 + 弹幕 + 字幕（没有 AI 字幕就下载音频用本地 faster-whisper 听写）
      + 下载 360P 画面，按时间均匀截帧（8~32 帧），每 4 帧拼一张带时间戳的图交给看图模型逐段描述。
最后由插件用回复模型把这些整理成一份观看笔记，再写评论回复。
"""
import asyncio
import base64
import io
import json
import os
import re
import shutil
import tempfile
import time
import xml.etree.ElementTree as ET

import aiohttp

try:
    from . import bili_reply, comment_vision
except ImportError:
    import importlib.util as _ilu
    from pathlib import Path as _P

    def _load(name):
        spec = _ilu.spec_from_file_location(f"gpt_draw_{name}", _P(__file__).resolve().parent / f"{name}.py")
        mod = _ilu.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    bili_reply = _load("bili_reply")
    comment_vision = _load("comment_vision")

ASR_PY = os.path.expanduser("~/ai-services/asr/.venv/bin/python")
ASR_SCRIPT = os.path.expanduser("~/ai-services/asr/asr.py")
MAX_WATCH_SEC = 900          # 最长看前 15 分钟
MAX_DOWNLOAD = 250 * 1024 * 1024
LAST = {"vision": "", "asr": ""}


def find_target(text):
    """评论文字里的视频：BV 号 / av 号 / b23 短链（短链返回 ('b23', url)）。"""
    text = text or ""
    m = re.search(r"(BV[0-9A-Za-z]{10})", text)
    if m:
        return ("bvid", m.group(1))
    m = re.search(r"(?<![0-9A-Za-z])av(\d{5,})", text, re.I)
    if m:
        return ("aid", int(m.group(1)))
    m = re.search(r"(https?://)?(b23\.tv|bili2233\.cn)/[0-9A-Za-z]+", text)
    if m:
        u = m.group(0)
        return ("b23", u if u.startswith("http") else "https://" + u)
    return None


async def resolve(item):
    """被 @ 的评论要看的视频：先看评论里有没有链接，没有就是评论所在的那个视频。返回 aid 或 None。"""
    t = find_target(item.get("content", ""))
    s, _ = await bili_reply._session()
    async with s:
        if t and t[0] == "b23":
            try:
                async with s.get(t[1], allow_redirects=True) as r:
                    t = find_target(str(r.url))
            except Exception:
                t = None
        if t and t[0] == "aid":
            return t[1]
        if t and t[0] == "bvid":
            async with s.get(f"https://api.bilibili.com/x/web-interface/view?bvid={t[1]}") as r:
                v = bili_reply._check(await r.json(content_type=None))
            return v.get("aid")
    if int(item.get("type") or 1) == 1 and item.get("oid"):
        return int(item["oid"])
    return None


def _fmt(t):
    t = int(t)
    return f"{t // 60}:{t % 60:02d}"


async def _run(*cmd, timeout=60):
    p = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(p.communicate(), timeout)
    except asyncio.TimeoutError:
        p.kill()
        raise
    return p.returncode, out.decode("utf-8", "ignore"), err.decode("utf-8", "ignore")


async def _danmaku(s, cid):
    try:
        async with s.get(f"https://api.bilibili.com/x/v1/dm/list.so?oid={cid}") as r:
            raw = await r.read()
        try:
            import zlib
            raw = zlib.decompress(raw, -zlib.MAX_WBITS)
        except Exception:
            pass
        root = ET.fromstring(raw.decode("utf-8", "ignore"))
        out = []
        for d in root.iter("d"):
            try:
                out.append((float(d.get("p", "0").split(",")[0]), (d.text or "").strip()))
            except ValueError:
                continue
        out.sort()
        return [x for x in out if x[1]]
    except Exception:
        return []


async def _subtitle(s, aid, cid):
    try:
        async with s.get(f"https://api.bilibili.com/x/player/v2?aid={aid}&cid={cid}") as r:
            pv = (await r.json(content_type=None)).get("data") or {}
        subs = (pv.get("subtitle") or {}).get("subtitles") or []
        subs.sort(key=lambda x: 0 if "zh" in (x.get("lan") or "") else 1)
        if not subs:
            return []
        url = subs[0].get("subtitle_url", "")
        url = "https:" + url if url.startswith("//") else url
        async with s.get(url) as r:
            body = (await r.json(content_type=None)).get("body") or []
        return [(x.get("from", 0), x.get("content", "")) for x in body]
    except Exception:
        return []


async def _download(s, aid, cid, dst):
    for q in ({"qn": 16, "fnval": 1, "platform": "html5", "high_quality": 1}, {"qn": 32, "fnval": 0}):
        try:
            qs = "&".join(f"{k}={v}" for k, v in q.items())
            async with s.get(f"https://api.bilibili.com/x/player/playurl?avid={aid}&cid={cid}&{qs}") as r:
                d = (await r.json(content_type=None)).get("data") or {}
            durl = d.get("durl") or []
            if not durl:
                continue
            got = 0
            async with s.get(durl[0]["url"], timeout=aiohttp.ClientTimeout(total=600)) as r:
                if r.status not in (200, 206):
                    continue
                with open(dst, "wb") as f:
                    async for chunk in r.content.iter_chunked(1 << 16):
                        f.write(chunk)
                        got += len(chunk)
                        if got > MAX_DOWNLOAD:
                            break
            if got > 10000:
                return True
        except Exception:
            continue
    return False


async def _frames(src, dur, workdir):
    """均匀截帧，带时间戳，每 4 帧拼一张 2×2。返回 [(起止文字, data_url)]。"""
    from PIL import Image, ImageDraw, ImageFont
    span = min(dur, MAX_WATCH_SEC)
    n = max(8, min(32, round(span / 8)))
    n -= n % 4
    shots = []
    for i in range(n):
        t = span * (i + 0.5) / n
        dst = os.path.join(workdir, f"f{i:02d}.jpg")
        await _run("ffmpeg", "-v", "error", "-y", "-ss", f"{t:.2f}", "-i", src, "-frames:v", "1", "-vf", "scale=480:-2", dst, timeout=30)
        if os.path.exists(dst):
            shots.append((t, Image.open(dst).convert("RGB")))
    try:
        font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 22)
    except Exception:
        font = ImageFont.load_default()
    grids = []
    for g in range(0, len(shots), 4):
        part = shots[g:g + 4]
        w = max(im.width for _, im in part)
        h = max(im.height for _, im in part)
        grid = Image.new("RGB", (w * 2, h * ((len(part) + 1) // 2)), "white")
        dr = ImageDraw.Draw(grid)
        for k, (t, im) in enumerate(part):
            x, y = (k % 2) * w, (k // 2) * h
            grid.paste(im, (x, y))
            label = _fmt(t)
            dr.rectangle([x, y, x + 70, y + 28], fill="black")
            dr.text((x + 5, y + 2), label, fill="yellow", font=font)
        buf = io.BytesIO()
        grid.save(buf, "JPEG", quality=85)
        grids.append((f"{_fmt(part[0][0])}–{_fmt(part[-1][0])}", "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()))
    return grids


async def _describe_grids(grids, title, claude_models, lines_near):
    """逐张描述拼图。先 DeepSeek，失败按 Claude 兜底。lines_near(a, b) 给出这段时间的台词，帮看图模型对上画面。"""
    base, key = comment_vision._magpie()
    out = []
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=90)) as s:
        for idx, (rng, url) in enumerate(grids, 1):
            ctx = lines_near(idx - 1)
            prompt = (f"这是 B站视频《{title}》按时间顺序截的 4 帧（第 {idx}/{len(grids)} 组，{rng}，每格左上角是时间点，从左到右、从上到下）。"
                      + (f"这段时间的台词/字幕：{ctx}\n" if ctx else "")
                      + "请逐帧详细描述：画面里有谁/什么东西、在做什么、场景、画面上的文字（原样写出）、和前一帧的变化。"
                      "如果是做菜，写清食材、步骤和成品样子。客观描述，不要猜测真人身份，不要评价。每帧一两句，用「时间：描述」格式。")
            content = [{"type": "text", "text": prompt}, {"type": "image_url", "image_url": {"url": url}}]
            desc = ""
            for model in list(comment_vision.DS_MODELS) + [m for m in claude_models if m not in comment_vision.DS_MODELS]:
                body = {"model": model, "max_tokens": 700, "messages": [{"role": "user", "content": content}]}
                try:
                    async with s.post(base + "/chat/completions", json=body, headers={"Authorization": "Bearer " + key}) as r:
                        if r.status != 200:
                            continue
                        j = await r.json(content_type=None)
                    desc = (((j.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
                    if len(desc) >= 20:
                        LAST["vision"] = model
                        break
                except Exception:
                    continue
            if desc:
                out.append(f"【{rng}】{desc}")
    return out


async def _asr(src, workdir, dur):
    if not os.path.exists(ASR_PY):
        return []
    audio = os.path.join(workdir, "a.m4a")
    await _run("ffmpeg", "-v", "error", "-y", "-i", src, "-vn", "-ac", "1", "-ar", "16000", "-t", str(MAX_WATCH_SEC), audio, timeout=120)
    if not os.path.exists(audio):
        return []
    try:
        code, out, err = await _run(ASR_PY, ASR_SCRIPT, audio, str(MAX_WATCH_SEC), timeout=max(240, min(dur, MAX_WATCH_SEC) * 1.5))
        j = json.loads(out.strip().splitlines()[-1])
        LAST["asr"] = j.get("device", "")
        return [(x["t"], x["text"]) for x in j.get("segments") or [] if x.get("text")]
    except Exception:
        return []


async def watch(aid, claude_models=(), log=None):
    """认真看一个视频，返回素材 dict（给插件整理成观看笔记）。"""
    log = log or (lambda m: None)
    s, _ = await bili_reply._session()
    workdir = tempfile.mkdtemp(prefix="xkwatch_")
    try:
        async with s:
            async with s.get(f"https://api.bilibili.com/x/web-interface/view?aid={aid}") as r:
                v = bili_reply._check(await r.json(content_type=None))
            cid, dur = v.get("cid"), int(v.get("duration") or 0)
            mat = {"aid": aid, "bvid": v.get("bvid", ""), "title": v.get("title", ""), "desc": (v.get("desc") or "")[:800],
                   "up": (v.get("owner") or {}).get("name", ""), "up_mid": (v.get("owner") or {}).get("mid"),
                   "duration": dur, "tname": v.get("tname", ""), "pages": len(v.get("pages") or []),
                   "pubdate": time.strftime("%Y-%m-%d", time.localtime(v.get("pubdate") or 0)),
                   "stat": {k: (v.get("stat") or {}).get(k) for k in ("view", "like", "danmaku", "reply")},
                   "tags": [], "comments": [], "danmaku": [], "lines": [], "lines_src": "", "frames": [], "cover": v.get("pic", "")}
            try:
                async with s.get(f"https://api.bilibili.com/x/tag/archive/tags?aid={aid}") as r:
                    mat["tags"] = [t.get("tag_name") for t in ((await r.json(content_type=None)).get("data") or [])][:10]
            except Exception:
                pass
            try:
                async with s.get(f"https://api.bilibili.com/x/v2/reply?type=1&oid={aid}&sort=1&ps=10") as r:
                    reps = ((await r.json(content_type=None)).get("data") or {}).get("replies") or []
                mat["comments"] = [f"{x['member']['uname']}：{x['content']['message'][:100]}（{x.get('like', 0)}赞）" for x in reps[:8]]
            except Exception:
                pass
            dms = await _danmaku(s, cid)
            mat["danmaku"] = dms
            lines = await _subtitle(s, aid, cid)
            if lines and dur and max(t for t, _ in lines) > dur + 5:
                log(f"AI 字幕对不上（字幕到 {_fmt(max(t for t, _ in lines))}，视频只有 {_fmt(dur)}），改用听写")
                lines = []   # B站偶尔返回别的视频的字幕
            if lines:
                mat["lines_src"] = "字幕"
            src = os.path.join(workdir, "v.mp4")
            ok = await _download(s, aid, cid, src)
        log(f"视频下载{'完成' if ok else '失败'}：{mat['title'][:30]}（{dur} 秒）")
        if ok:
            if not lines:
                lines = await _asr(src, workdir, dur)
                if lines:
                    mat["lines_src"] = f"听写（{LAST['asr']}）"
                log(f"语音听写 {len(lines)} 句")
            grids = await _frames(src, dur, workdir)
            span = min(dur, MAX_WATCH_SEC) or 1
            per = span / max(1, len(grids))

            def near(i):
                a, b = per * i, per * (i + 1)
                return " / ".join(t for ts, t in lines if a <= ts < b)[:400]
            mat["frames"] = await _describe_grids(grids, mat["title"], claude_models, near)
            log(f"画面看了 {len(grids)} 组，描述 {len(mat['frames'])} 组（{LAST['vision']}）")
        mat["lines"] = lines
        return mat
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def material_text(mat):
    """把素材排成给模型看的文字。"""
    dm = mat.get("danmaku") or []
    if len(dm) > 60:
        step = len(dm) / 60
        dm = [dm[int(i * step)] for i in range(60)]
    lines = mat.get("lines") or []
    lt = "\n".join(f"{_fmt(t)} {x}" for t, x in lines)
    if len(lt) > 4000:
        lt = lt[:4000] + "…（后面略）"
    st = mat.get("stat") or {}
    parts = [
        f"标题：《{mat['title']}》  UP 主：{mat['up']}  分区：{mat['tname']}  时长：{_fmt(mat['duration'])}  发布：{mat['pubdate']}"
        + (f"  共 {mat['pages']} P（只看了第 1 P）" if mat.get("pages", 1) > 1 else "")
        + (f"（只看了前 {MAX_WATCH_SEC // 60} 分钟）" if mat["duration"] > MAX_WATCH_SEC else ""),
        f"播放 {st.get('view')}，点赞 {st.get('like')}，弹幕 {st.get('danmaku')}，评论 {st.get('reply')}",
        f"标签：{'、'.join(t for t in mat.get('tags') or [] if t) or '（无）'}",
        f"简介：{mat.get('desc') or '（无）'}",
        f"台词/旁白（{mat.get('lines_src') or '没有'}）：\n{lt or '（没有拿到台词）'}",
        "画面（按时间截帧后描述）：\n" + ("\n".join(mat.get("frames") or []) or "（没看到画面）"),
        "弹幕（按时间）：" + (" / ".join(f"{_fmt(t)} {x}" for t, x in dm) or "（无）"),
        "热评：\n" + ("\n".join(mat.get("comments") or []) or "（无）"),
    ]
    return "\n\n".join(parts)
