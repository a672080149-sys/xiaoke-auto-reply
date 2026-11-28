"""评论里的图片 / 表情包识图（2026-11-17 用户要求）。

先用 Magpie 的 DeepSeek 看图（便宜），失败了再按评论回复的模型顺序用 Claude 兜底；
得到的描述拼进评论内容，后面的 Jev 判断、回复生成、QQ 汇总都能看到。
"""
import base64
import io
import json
import os

import aiohttp

CMD_CONFIG = os.path.expanduser("~/fish-bot/astrbot/data/cmd_config.json")
DS_MODELS = ["workbuddy/deepseek-v4.1-flash", "workbuddy-ai/deepseek-v4.1-flash-sg"]
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
REFERER = {"douyin": "https://www.douyin.com/", "bili": "https://www.bilibili.com/"}
LAST = {"model": ""}


def _magpie():
    """Magpie 的地址和 key（和 AstrBot 里 magpie/ 开头的模型同一个源）。"""
    c = json.load(open(CMD_CONFIG, encoding="utf-8-sig"))
    src = {x.get("id"): x for x in c.get("provider_sources", [])}
    p = next(x for x in c["provider"] if str(x.get("id", "")).startswith("magpie/"))
    s = src.get(p.get("provider_source_id"), {}) or p
    return (s.get("api_base") or p.get("api_base")).rstrip("/"), (s.get("key") or p.get("key") or [""])[0]


async def _video_frames(raw, count=4):
    """短视频（抖音实况照片的 live_video）用 ffmpeg 均匀截几帧，返回 PIL 图片列表。"""
    import asyncio, os, tempfile
    from PIL import Image
    d = tempfile.mkdtemp(prefix="cv_")
    src = os.path.join(d, "v.mp4")
    with open(src, "wb") as f:
        f.write(raw)
    try:
        p = await asyncio.create_subprocess_exec("ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", src,
                                                 stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        out, _ = await asyncio.wait_for(p.communicate(), 20)
        dur = float(out.decode().strip() or 0) or 1.0
        frames = []
        for i in range(count):
            t = dur * (i + 0.5) / count
            dst = os.path.join(d, f"{i}.jpg")
            p = await asyncio.create_subprocess_exec("ffmpeg", "-v", "error", "-y", "-ss", f"{t:.2f}", "-i", src, "-frames:v", "1", dst,
                                                     stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            await asyncio.wait_for(p.wait(), 20)
            if os.path.exists(dst):
                frames.append(Image.open(dst).convert("RGB"))
        return frames
    finally:
        for fn in os.listdir(d):
            os.remove(os.path.join(d, fn))
        os.rmdir(d)


async def _fetch(s, url, platform):
    is_video = url.startswith("video:")
    url = url[6:] if is_video else url
    url = "https:" + url if url.startswith("//") else url
    async with s.get(url, headers={"User-Agent": UA, "Referer": REFERER.get(platform, REFERER["bili"])}) as r:
        if r.status != 200:
            return None
        raw = await r.read()
    try:
        from PIL import Image
        if is_video:
            frames = [f for f in await _video_frames(raw)]
            for f in frames:
                f.thumbnail((512, 512))
            if not frames:
                return None
            n = len(frames)
            im = None
        else:
            im = Image.open(io.BytesIO(raw))
            n = getattr(im, "n_frames", 1) or 1
            frames = []
        if n > 1:   # 动图 / 实况照片：均匀取最多 4 帧，按顺序拼成 2×2（2026-11-17 用户：动图多截几帧）
            if im is not None:
                for i in sorted({round(i * (n - 1) / 3) for i in range(4)}):
                    im.seek(i)
                    f = im.convert("RGB")
                    f.thumbnail((512, 512))
                    frames.append(f)
            w = max(f.width for f in frames)
            h = max(f.height for f in frames)
            cols = 2 if len(frames) > 1 else 1
            rows = (len(frames) + cols - 1) // cols
            grid = Image.new("RGB", (w * cols, h * rows), "white")
            for k, f in enumerate(frames):
                grid.paste(f, ((k % cols) * w, (k // cols) * h))
            out, kind = grid, len(frames)
        elif im is None:
            out, kind = frames[0], 1
        else:
            im.seek(0)
            out, kind = im.convert("RGB"), 1
        out.thumbnail((1024, 1024))
        buf = io.BytesIO()
        out.save(buf, "JPEG", quality=85)
        return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode(), kind
    except Exception:
        return None


async def describe(urls, platform="bili", text="", claude_models=()):
    """返回图片描述（一两句中文）；全部失败返回 ""。claude_models：DeepSeek 失败后按顺序兜底的模型（Magpie 里的 id）。"""
    urls = [u for u in (urls or []) if u][:3]
    if not urls:
        return ""
    base, key = _magpie()
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as s:
        got = [d for d in [await _fetch(s, u, platform) for u in urls] if d]
        if not got:
            return ""
        imgs = [d for d, _ in got]
        anim = [k for _, k in got if k > 1]
        prompt = ("这是观众在视频评论里附的图片" + (f"（评论文字：{text[:100]}）" if text else "") + "。"
                  + (f"其中有动图，已按播放顺序取了 {anim[0]} 帧拼成一张图（从左到右、从上到下），请结合这几帧说明它在做什么动作、怎么变化。" if anim else "")
                  + "用一两句中文客观描述图片内容：如果是表情包，说清是什么角色或形象、什么表情、想表达什么情绪；"
                  "有文字就把文字写出来。不要猜测图里真人的身份，不要评价。只输出描述。")
        content = [{"type": "text", "text": prompt}] + [{"type": "image_url", "image_url": {"url": d}} for d in imgs]
        for model in list(DS_MODELS) + [m for m in claude_models if m not in DS_MODELS]:
            body = {"model": model, "max_tokens": 300, "messages": [{"role": "user", "content": content}]}
            try:
                async with s.post(base + "/chat/completions", json=body,
                                  headers={"Authorization": "Bearer " + key}) as r:
                    if r.status != 200:
                        continue
                    j = await r.json(content_type=None)
                out = ((j.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
                out = out.strip().replace("\n", " ")
                if len(out) >= 4:
                    LAST["model"] = model
                    return out[:200]
            except Exception:
                continue
    return ""
