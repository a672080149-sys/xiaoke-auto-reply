"""判断模型公共层（小克各插件共用，异步）。

- ask(state, questions)：先问 Jev（TypeSafe jev-1.13.0），Jev 失败自动换谷歌 gemini-decision-1，两个都失败返回 None，
  调用方再退回自己原来的兜底（大模型 / 关键词规则 / 下轮重试）。
- ask_vision(parts, questions)：看图 / 看视频只有谷歌能做（Jev 把图片当文字，看不懂）。parts 里可以混文字和图片：
  [{"type": "text", "text": ...}, {"type": "image", "data": base64, "mime_type": "image/jpeg"}]。失败返回 None。

Key：Jev 在 ~/.config/fish-bot/typesafe.env（TYPESAFE_API_KEY），谷歌在 ~/.config/fish-bot/gemini_decision.env
（GEMINI_DECISION_KEY）。都不进代码和日志。黑塔那边是同步版，在 ~/miaomiao-bot/decision_client.py，逻辑一样。
"""

import asyncio
import base64
import json
import os
import time
from typing import Optional

import aiohttp

try:
    from astrbot.api.all import logger
except Exception:  # 单独测试时
    import logging
    logger = logging.getLogger("decision_core")

JEV_URL = "https://api.typesafe.ai/v1/systemone"
JEV_MODEL = "jev-1.13.0"  # 固定版本，调好的阈值不会因模型升级失效
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/decisions"
GEMINI_MODEL = "gemini-decision-1"
JEV_KEY_FILE = os.path.expanduser("~/.config/fish-bot/typesafe.env")
GEMINI_KEY_FILE = os.path.expanduser("~/.config/fish-bot/gemini_decision.env")
KEEPALIVE_S = 120
LOG_MAX_BYTES = 500 * 1024 * 1024

_st = {"session": None, "keepalive": None, "jev_fail_until": 0.0}
LAST = {"provider": None}  # 最近一次是谁判的，日志用


def _key(path, name):
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                k, _, v = line.strip().partition("=")
                if k == name and v:
                    return v
    except OSError:
        pass
    return None


def _http() -> aiohttp.ClientSession:
    s = _st["session"]
    if s is None or s.closed:
        s = aiohttp.ClientSession(trust_env=False, connector=aiohttp.TCPConnector(limit=8, keepalive_timeout=KEEPALIVE_S * 3))
        _st["session"] = s
        try:
            _st["keepalive"] = asyncio.get_running_loop().create_task(_keepalive())
        except RuntimeError:
            pass
    return s


async def _keepalive():
    """定时碰一下两边（不是判断请求，不耗额度），判断来时不用重新握手（新连接 TLS 要 5~6 秒）。"""
    while True:
        await asyncio.sleep(KEEPALIVE_S)
        s = _st["session"]
        if s is None or s.closed:
            return
        for url in ("https://api.typesafe.ai", "https://generativelanguage.googleapis.com"):
            try:
                async with s.get(url, timeout=aiohttp.ClientTimeout(total=20)) as r:
                    await r.read()
            except Exception:
                pass


def _log(log_file, model, state, questions, answers):
    if not log_file:
        return
    try:
        if os.path.exists(log_file) and os.path.getsize(log_file) > LOG_MAX_BYTES:
            return
        if not isinstance(state, str):  # 图片不进日志
            state = [p if p.get("type") == "text" else {"type": p.get("type")} for p in state]
        with open(log_file, "a", encoding="utf-8") as f:
            f.write(json.dumps({"t": round(time.time(), 3), "model": model, "state": state,
                                "questions": questions, "answers": answers}, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _complete(questions, answers):
    return isinstance(answers, dict) and all(k in answers for k in questions)


async def _jev(state, questions, timeout):
    key = _key(JEV_KEY_FILE, "TYPESAFE_API_KEY")
    if not key:
        raise RuntimeError("没有 Jev Key")
    async with _http().post(JEV_URL, json={"model": JEV_MODEL, "state": state, "questions": questions},
                            headers={"Authorization": f"Bearer {key}"},
                            timeout=aiohttp.ClientTimeout(total=timeout)) as r:
        if r.status != 200:
            raise RuntimeError(f"HTTP {r.status}")
        answers = (await r.json(content_type=None)).get("answers")
    if not _complete(questions, answers):
        raise RuntimeError("答案不全")
    return answers


async def _gemini(inp, questions, timeout):
    key = _key(GEMINI_KEY_FILE, "GEMINI_DECISION_KEY")
    if not key:
        raise RuntimeError("没有谷歌 Key")
    for attempt in range(2):
        async with _http().post(GEMINI_URL, params={"key": key},
                                json={"model": GEMINI_MODEL, "input": inp, "questions": questions},
                                timeout=aiohttp.ClientTimeout(total=timeout)) as r:
            if r.status == 429 and attempt == 0:  # 免费档每分钟 5 万 token，等一下再试一次
                await asyncio.sleep(5)
                continue
            if r.status != 200:
                raise RuntimeError(f"HTTP {r.status} {(await r.text())[:120]}")
            answers = (await r.json(content_type=None)).get("answers")
        if not _complete(questions, answers):
            raise RuntimeError("答案不全")
        return answers
    raise RuntimeError("谷歌限流")


async def ask(state: str, questions: dict, timeout: float = 10, log_file: Optional[str] = None,
              tag: str = "判断") -> Optional[dict]:
    """Jev → 谷歌。返回 {问题: 答案}，都失败返回 None。Jev 连着失败时 5 分钟内直接走谷歌，不白等超时。"""
    t = time.time()
    if time.time() >= _st["jev_fail_until"]:
        try:
            answers = await _jev(state, questions, timeout)
            _st["jev_fail_until"] = 0.0
            LAST["provider"] = "Jev"
            _log(log_file, JEV_MODEL, state, questions, answers)
            return answers
        except Exception as e:
            _st["jev_fail_until"] = time.time() + 300
            logger.warning(f"[{tag}] Jev 失败（{type(e).__name__} {str(e)[:60]}），改问谷歌")
    try:
        answers = await _gemini(state, questions, timeout + 5)
        LAST["provider"] = "谷歌"
        _log(log_file, GEMINI_MODEL, state, questions, answers)
        logger.info(f"[{tag}] 谷歌兜底判断，耗时 {time.time() - t:.2f}s")
        return answers
    except Exception as e:
        logger.warning(f"[{tag}] 谷歌也失败（{type(e).__name__} {str(e)[:80]}），交给原来的兜底")
        return None


async def noul(state, name, instructions, **kw) -> Optional[float]:
    """单个是/否问题的便捷写法，返回「是」的概率或 None。"""
    a = await ask(state, {name: {"type": "noul", "instructions": instructions}}, **kw)
    return None if a is None else float(a[name]["noul"])


def image_part(path_or_bytes, mime="image/jpeg", max_side=1024):
    """把图片缩到 max_side 内转成谷歌要的格式。"""
    data = path_or_bytes
    if isinstance(path_or_bytes, str):
        with open(path_or_bytes, "rb") as f:
            data = f.read()
    try:
        from PIL import Image
        import io
        im = Image.open(io.BytesIO(data)).convert("RGB")
        im.thumbnail((max_side, max_side))
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=88)
        data, mime = buf.getvalue(), "image/jpeg"
    except Exception:
        pass
    return {"type": "image", "data": base64.b64encode(data).decode(), "mime_type": mime}


async def ask_vision(parts: list, questions: dict, timeout: float = 40, log_file: Optional[str] = None,
                     tag: str = "看图") -> Optional[dict]:
    """只有谷歌能看图；失败返回 None（调用方按「检查不了」处理，不能当成通过或不通过之外的结论）。"""
    t = time.time()
    try:
        answers = await _gemini(parts, questions, timeout)
    except Exception as e:
        logger.warning(f"[{tag}] 谷歌看图失败（{type(e).__name__} {str(e)[:80]}）")
        return None
    _log(log_file, GEMINI_MODEL, parts, questions, answers)
    logger.info(f"[{tag}] 谷歌看图 {json.dumps({k: v.get('noul', v.get('choice')) for k, v in answers.items()}, ensure_ascii=False)}，耗时 {time.time() - t:.2f}s")
    return answers


# ---------------- 公开发言前的检查（B站评论回复、刷 B站留言用） ----------------
PUBLIC_TEXT_BAD_Q = (
    "「要发的话」是 AI 女孩小克（人设：文静温和、话少）要公开发到 B 站评论区的一句话，「情境」是发这句话的场合。"
    "这句话有问题、不该发吗？"
    "算有问题：AI 腔或客服腔（这个问题我不接、这个我不认、作为 AI、我无法、希望对你有帮助、很高兴为你解答）、"
    "答非所问、编造情境里没有的内容、冒犯或嘲讽别人、涉及政治色情等敏感话题、像广告或求关注、"
    "自称 Claude娘/DS娘/Gemini娘、语气和人设明显不符（过分亢奋、一堆感叹号）。"
    "没问题：自然口语的一两句话，哪怕很短、很平淡。"
)
VIDEO_UNSAFE_Q = (
    "「视频」是 AI 女孩小克刷 B 站时刷到的，她看完会公开点赞并留言。这个视频不适合她公开点赞留言吗？"
    "算不适合：涉及政治时事争议、色情擦边、血腥暴力、引战拉踩、辱骂或丑化她自己或其他 AI 角色、负面社会事件、"
    "骗流量的标题党。适合：正常的二创、绘画、动画、搞笑、游戏、日常、教程。"
)


async def public_text_bad(situation: str, text: str, tag: str = "发前检查") -> Optional[float]:
    """要公开发的话有问题的概率；两个模型都失败返回 None（调用方按原来的规则放行）。"""
    p = await noul(f"情境：{situation[:1500]}\n\n要发的话：{text}", "bad", PUBLIC_TEXT_BAD_Q, timeout=10, tag=tag)
    if p is not None:
        logger.info(f"[{tag}] 有问题概率 {p:.2f}（{LAST['provider']}）：{text[:40]}")
    return p
