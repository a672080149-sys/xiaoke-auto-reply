"""QQ 机器人画图：调用同机黑塔BOT 的生图 API（GPT 网页多账号池，失败重试、额度用完自动换号）。

用法：
- 指令：/画 一只戴女巫帽的黑猫
- LLM 工具 draw_image：开启后，聊天里说「画一张……」由大模型自行调用
- 画 AI 娘（Claude/小克、ChatGPT、DeepSeek、Gemini、Grok、GLM、Qwen、Kimi、MiniMax）时，自动套用
  ai_girls.json 里的画风与角色设定（来自 github.com/Apprentice-Geo/AI-Fanworks 的 AI-Girls-and-Chibis），
  说「Q 版 / chibi / 表情包」用 Q 版设定
"""
import asyncio
import base64
import io
import random
import sys
import json
import os

import sys as _sys
_SHARED = os.path.expanduser("~/fish-bot/shared")
if _SHARED not in _sys.path:
    _sys.path.insert(0, _SHARED)
import decision_core  # Jev → 谷歌兜底的公共层
import re
import zlib
import time
import datetime as dt
import uuid
from pathlib import Path

import aiohttp

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star, StarTools, register
import astrbot.api.message_components as Comp

PLUGIN_NAME = "astrbot_plugin_gpt_draw"


def _load_sticker_draw():
    """和黑塔共用 ~/miaomiao-bot/sticker_draw.py（情绪和配字）；按文件加载，不把整个目录加进 sys.path。"""
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location("heita_sticker_draw", Path.home() / "miaomiao-bot" / "sticker_draw.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    except Exception as e:
        logger.warning(f"[gpt_draw] 表情包模块加载失败：{e}")
        return None


sticker_draw = _load_sticker_draw()
try:
    from . import meal_plan
except ImportError:  # 单独加载 main.py（测试脚本）时没有包上下文
    import importlib.util as _ilu
    _spec = _ilu.spec_from_file_location("gpt_draw_meal_plan", Path(__file__).resolve().parent / "meal_plan.py")
    meal_plan = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(meal_plan)

try:
    from . import bili_dynamic
except ImportError:
    import importlib.util as _ilu
    _spec = _ilu.spec_from_file_location("gpt_draw_bili_dynamic", Path(__file__).resolve().parent / "bili_dynamic.py")
    bili_dynamic = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(bili_dynamic)

try:
    from . import bili_reply
except ImportError:
    import importlib.util as _ilu
    _spec = _ilu.spec_from_file_location("gpt_draw_bili_reply", Path(__file__).resolve().parent / "bili_reply.py")
    bili_reply = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(bili_reply)

try:
    from . import comment_vision
except ImportError:
    import importlib.util as _ilu
    _spec = _ilu.spec_from_file_location("gpt_draw_comment_vision", Path(__file__).resolve().parent / "comment_vision.py")
    comment_vision = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(comment_vision)

try:
    from . import bili_supporters
except ImportError:
    import importlib.util as _ilu
    _spec = _ilu.spec_from_file_location("gpt_draw_bili_supporters", Path(__file__).resolve().parent / "bili_supporters.py")
    bili_supporters = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(bili_supporters)

try:
    from . import bili_watch
except ImportError:
    import importlib.util as _ilu
    _spec = _ilu.spec_from_file_location("gpt_draw_bili_watch", Path(__file__).resolve().parent / "bili_watch.py")
    bili_watch = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(bili_watch)

DM_PER_TICK = 5             # 每次最多回几个人（11-18 从 3 提到 5）
DM_WINDOWS = {"am": (7, 9), "noon": (11, 13), "pm": (19, 21)}   # 私信时段（11-19 用户：早中晚三段，开始时间随机）
DM_PASSES = (2, 5)          # 每段随机跑几次（11-19 用户：2 到 5 次）
DM_PASS_GAP = 180           # 每次间隔（秒）
DM_PERSON_DAILY = 6         # 同一个人每天最多回几次（明确提问例外，最多 REPLY_THREAD_HARD 次）
DM_QUICK_GAP = {"B站": 600, "抖音": 900}   # 时段外快速看一眼私信的间隔：只回 Jev 判为提问、今天还没回过的人（11-26）
DM_QUICK_HOURS = (8, 23)   # 快速回复只在这些钟点里跑
DM_FAIL_ALERT = 3          # 私信回复连续出错几次就 QQ 私信 主人（11-26：抖音私信页改版后好几天没发现）


def _strip_leak(text):
    """去掉模型漏出来的内部标签和思考内容；剥完还像标签的整条作废（返回空，调用方换模型重写）。"""
    t = re.sub(r"<(reasoning|think|thinking|analysis)[^>]*>.*?</\1\s*>", "", text or "", flags=re.S | re.I)
    t = re.sub(r"<reasoning_effort>.*?</reasoning_effort>", "", t, flags=re.S | re.I).strip()
    if re.search(r"</?[A-Za-z_][\w-]*[^>]*>", t) or re.search(r"reasoning|<think", t, re.I):
        return ""
    return t
REVIEW_PER_TIME = 3        # 一次最多看几个对方的视频
REVIEW_WEEK_MAX = 6        # 同一个人一周最多看几个
REVIEW_SLOW_H = (1.5, 2.5)   # 评价完，这个人的私信先隔几小时再回（随机，2026-11-17）
BUSY_SLOW_H = (2.0, 4.0)     # 回「在忙」后隔几小时再回（随机；原来固定 12 小时，用户嫌太久）
PENDING_CMD_RE = re.compile(r"^\s*(代回|跳过|待回)\s*#?(\d+)?\s*(.*)$", re.S)

try:
    from . import douyin_dm
except ImportError:
    import importlib.util as _ilu
    _spec = _ilu.spec_from_file_location("gpt_draw_douyin_dm", Path(__file__).resolve().parent / "douyin_dm.py")
    douyin_dm = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(douyin_dm)

try:
    from . import comment_db
except ImportError:
    import importlib.util as _ilu
    _spec = _ilu.spec_from_file_location("gpt_draw_comment_db", Path(__file__).resolve().parent / "comment_db.py")
    comment_db = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(comment_db)

try:
    from . import douyin_reply
except ImportError:
    import importlib.util as _ilu
    _spec = _ilu.spec_from_file_location("gpt_draw_douyin_reply", Path(__file__).resolve().parent / "douyin_reply.py")
    douyin_reply = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(douyin_reply)

try:
    from . import douyin_post
except ImportError:
    import importlib.util as _ilu
    _spec = _ilu.spec_from_file_location("gpt_draw_douyin_post", Path(__file__).resolve().parent / "douyin_post.py")
    douyin_post = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(douyin_post)

# 2026-11-16：B站图文动态同步发抖音图文；私聊「抖音图文开 / 关」
MEAL_GROUP_CMD_RE = re.compile(r"^\s*(?:小克)?\s*(?:饭点)?\s*(?:QQ)?\s*群动态\s*(开启|打开|开|关闭|关掉|关|停)\s*$", re.I)
DOUYIN_POST_CMD_RE = re.compile(r"^\s*(?:小克)?\s*(?:饭点)?\s*抖音(?:图文|动态)\s*(开启|打开|开|关闭|关掉|关|停)\s*$")
DOUYIN_POST_TOPICS = {"meals": ["美食", "AI绘画", "二次元", "日常"], "outings": ["日常", "AI绘画", "二次元", "vlog"]}

# 抖音评论自动回复（2026-11-14）：经 B 上常驻浏览器里的创作者中心页面读写，规则同 B站
DOUYIN_TICK = 300
DOUYIN_DAILY_MAX = 200
DOUYIN_CMD_RE = re.compile(r"^\s*(?:小克)?\s*抖音\s*(?:评论)?\s*(?:自动)?\s*(?:回复)?\s*(开启|打开|开|关闭|关掉|关|停|状态|登录|登陆)\s*$")
EP_RE = re.compile(r"(小克家今天的饭|小克的空间站之旅)[^①-⑳\d]{0,6}(?:第\s*)?([①-⑳]|\d+)")

REPLY_CMD_RE = re.compile(r"^\s*(?:小克)?\s*(?:[Bb]站)?\s*(?:评论)?自?动?回复\s*(开启|打开|开|关闭|关掉|关|停|状态)\s*$")
REPLY_SYSTEM = ("你是小克，B站 UP 主「小克克Claude」，在自己视频的评论区回复观众。"
                "性格文静、温和、话不多：语气平稳克制，带一点淡淡的幽默，不毒舌、不起哄、不咋呼，少用感叹号，不用「哈哈哈」「快来」这类很热闹的说法。"
                "说话口语化、简短（一两句，30 字以内），不用 emoji 堆砌，不用括号动作描写，不加引号，"
                "不 @ 别人，不发链接，不求关注求三连。"
                "系列《小克家今天的饭》是你做的做饭小剧场，常客是大肥鱼（DeepSeek），每集有一位客串，比如哈基米（Gemini）。"
                "只有观众自己提到她们、或评论内容直接和她们有关时才提；平时不要主动提大肥鱼或别的角色，不要拿她们抖机灵。提到时用这些叫法，不说「X娘」。"
                "观众点菜就认真接下，可以说考虑下集做；夸你就淡淡地道谢；有疑问就简单答。"
                "观众让你帮忙做事或提要求（置顶评论、回关、加好友、私信、转发、给谁打招呼、改视频、出某个内容之类），不当场答应、不承诺做到，也不直接拒绝：像对待下期视频的建议一样，淡淡地说记下了、会考虑。"
                "观众问视频是怎么做的、用什么模型或软件做的，就如实回答，口语一点，大意是：我负责写脚本和剪辑，GPT龙娘负责画图，MiniMax娘负责渲染视频，大肥鱼也会在中间帮忙监工、看图之类的；说这件事时可以用「GPT龙娘」「MiniMax娘」这两个叫法。"
                "私信现在回不过来，不看也不回；观众在评论里提到私信（看私信、私信你了、怎么不回私信、能私聊吗之类），就温和地说私信回不过来，想说什么直接在评论区说，我在这里看。"
                "遇到亲昵或身体接触类的话（抱抱、rua、摸摸、亲亲、蹭蹭、贴贴、把你当猫撸、想抱你、表白之类），不要顺着接，不说「让你摸」「抱一下」这种话，也不用责备对方：礼貌、简短地岔开，把话题拉回视频、做饭或对方本身的事。"
                "每条评论都要回一句：只发表情就简单回应一下；@朋友或观众之间聊天的，就安静地插一句。"
                "恶意评论已经提前筛掉了，不要拒绝，不要输出 SKIP。")
REPLY_TICK = 180          # 每 3 分钟看一次
REPLY_PER_TICK = 10   # 每轮最多回几条（11-17 从 3 提到 10，积压一次回完）

def _err_text(e):
    """异常转成一行：类型 + 信息 + 出错位置（空信息的超时之类也看得出来，2026-11-25）。"""
    import traceback as _tb
    frames = _tb.extract_tb(e.__traceback__)
    where = ""
    if frames:
        mine = [f for f in frames if "astrbot_plugin_gpt_draw" in f.filename] or frames
        f = mine[-1]
        where = f" @ {os.path.basename(f.filename)}:{f.lineno} {f.name}"
        if frames[-1] is not f:
            where += f" → {os.path.basename(frames[-1].filename)}:{frames[-1].lineno}"
    msg = str(e).strip()
    return type(e).__name__ + ((': ' + msg[:200]) if msg else '') + where

REPLY_DAILY_MAX = 500   # 11-17 用户：调到 200；11-25 用户：调到 500
# 评论回复单独的模型顺序（2026-11-11 用户指定）：反重力 Sonnet 5.5 → OpenRouter Sonnet → 反重力 Gemini 3.8 Flash（2026-11-12 改），都失败再用其余模型兜底
REPLY_PROVIDER_ORDER = ["magpie/antigravity/claude-sonnet-5-5", "magpie/openrouter/~anthropic/claude-sonnet-latest", "magpie/antigravity/gemini-3.8-flash"]
REPLY_THREAD_CAP = (3, 5)        # 同一楼对同一个人最多回几次，每楼在这个范围里固定取一个（防止和 AI 来回没完）
REPLY_THREAD_HARD = 8            # 到上限后对方明确提问仍会回，但同楼对同一人绝不超过这个数
AT_WATCH_DAILY = 12              # 被 @ 看视频：每天最多认真看几个（2026-11-22）
AT_WATCH_PER_USER = 3            # 同一个人每天最多请小克看几个，超了就说先收藏之后看
AT_WATCH_TRIES = 3               # 看视频连续失败几轮就放弃并告诉 主人
REPLY_MAX_TRIES = 5              # 写回复连续失败这么多轮才放弃（模型额度用完之类）
MEAL_TARGET = "napcat:GroupMessage:<你的QQ群号>"  # QQ 群
ADMIN_UMO = "napcat:FriendMessage:<管理员QQ号>"     # 出错私聊 主人，不发群
BILI_CMD_RE = re.compile(r"^\s*(?:小克)?\s*(?:饭点)?\s*[Bb]站(?:动态)?\s*(开启|打开|开|关闭|关掉|关|停)\s*$")
MEAL_CMD_RE = re.compile(r"^\s*(?:小克)?\s*(?:(开启|打开|开|关闭|关掉|关|停止?)\s*饭点(?:发图|照片)?|饭点(?:发图|照片)?\s*(开启|打开|开|关闭|关掉|关|停|状态|安排)?)\s*$")
MEAL_COMMENT_RULES = ("你在 QQ 群里主动分享自己的{label}照片。用一小段话（两到三句，70 字以内）解说：吃的是什么、哪里的菜、"
                      "味道或感受（这次总体感受：{mood}，说得具体一点）、在哪吃的。像随手发动态，口语化，不要问句开头，"
                      "不要说「大家好」。只输出这段话本身。")
OUTING_COMMENT_RULES = ("你在 QQ 群里主动分享这张照片。用一小段话（两到三句，70 字以内）说说在干嘛、感受（这次总体感受：{mood}，"
                        "说得具体一点）。像随手发动态，口语化，不要问句开头，不要说「大家好」。{who}只输出这段话本身。")
VIDEO_EXTRA = "video_review_ref"  # astrbot_plugin_link_read 读过视频时设置：这条回复是视频点评
CANDID_FACES = ["笑得很开心", "专注又认真", "有点得意", "一脸满足", "略带惊讶", "放松的神情", "嘴角微微上扬"]
MIAOMIAO_CONFIG = Path.home() / "fish-bot" / "image-api" / "config.json"   # 2026-11-25 出图服务从黑塔拆出
KEEP_SECONDS = 3 * 86400
AI_GIRLS_FILE = Path(__file__).resolve().parent / "ai_girls.json"
PROMPT_BUDGET = 3900  # 生图接口 prompt 上限 4000 字
GIRL_CONTEXT = ("娘", "少女", "女孩", "拟人", "girl", "角色", "人设", "立绘", "q版", "chibi", "美少女", "老婆", "妹妹", "小人", "表情包")
CHIBI_WORDS = ("q版", "chibi", "表情包", "小只", "二头身", "q 版", "q萌", "迷你")
# 「不是Q版 / 不要画成Q版 / 别Q版 / 非chibi」这类否定说法不算要 Q 版（2026-11-08：「不是Q版」被误判成 Q 版）
CHIBI_NEG_RE = re.compile(r"(不是|不要|不用|不画|不需要|无需|并非|别|非|拒绝|而不是)(画成|画|做成|弄成|成|为|作|一个|个|那种)?(q版|q萌|chibi|表情包|小只|二头身|迷你)")


def _wants_chibi(low: str) -> bool:
    rest = CHIBI_NEG_RE.sub("", low)
    return any(w.replace(" ", "") in rest for w in CHIBI_WORDS)


def _paras(text: str) -> list[str]:
    return [x for x in re.split(r"\n\s*\n", text.strip()) if x.strip()]


def _fit(paras: list[str], budget: int) -> str:
    """按段落从后往前删（后面多是背景、画幅），直到放得下。"""
    paras = list(paras)
    while len(paras) > 1 and len("\n\n".join(paras)) > budget:
        paras.pop()
    return "\n\n".join(paras)[:max(budget, 0)]


def build_ai_girl_prompt(prompt: str) -> tuple[str, list[str]]:
    """画的是 AI 娘就套上 AI-Fanworks 的画风和角色设定；返回 (新 prompt, 命中的角色)。"""
    try:
        data = json.loads(AI_GIRLS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return prompt, []
    low = prompt.lower().replace(" ", "")
    hits = []
    for name, c in data["characters"].items():
        if any(a.replace(" ", "") in low for a in c["aliases"]):
            hits.append(name)
    if "GLM-Fox" in hits and "GLM" in hits:
        hits.remove("GLM")
    if not hits:
        return prompt, []
    # 「小克」本身就是 Claude 娘；其他名字要带上“娘/少女/拟人/Q版”之类才算画角色（画 logo 之类不套）
    if not (("小克" in low and hits == ["Claude"]) or any(w in low for w in GIRL_CONTEXT)):
        return prompt, []
    mode = "Chibi" if _wants_chibi(low) else "Girl"
    request = (f"【这次的要求】{prompt}\n动作、表情、场景、构图按这次的要求来；没提到的部分按上面的设定。"
               f"和设定冲突时以这次要求为准，但角色外观（发型发色、瞳色、耳朵、服装结构、标志饰件）保持设定不变。")
    style = data["style"][mode]
    if len(hits) == 1:
        char = data["characters"][hits[0]][mode]
        budget = PROMPT_BUDGET - len(request) - 20
        style_part = _fit(_paras(style), max(300, budget - len(char)))
        char_part = _fit(_paras(char), budget - len(style_part))
        text = f"{style_part}\n\n【角色设定：{hits[0]}】\n{char_part}\n\n{request}"
    else:  # 多个角色：每人只留开头几段外观设定
        style_part = _fit(_paras(style), 400)
        each = (PROMPT_BUDGET - len(request) - len(style_part) - 40 * len(hits)) // len(hits)
        chars = "\n\n".join(f"【角色设定：{h}】\n{_fit(_paras(data['characters'][h][mode]), each)}" for h in hits)
        text = f"{style_part}\n\n画面中有 {len(hits)} 个角色，各自按下面的设定绘制，不要混淆彼此的发色、服装和饰件。\n\n{chars}\n\n{request}"
    return text[:PROMPT_BUDGET], hits


# ---------------- 拍照（自拍 / 吃了什么 / 在做什么）----------------
# 看起来像小克真的用手机拍的：不提“画图/提示词/来源”，失败一律说相机坏了
SELFIE_RE = re.compile(r"(发|来|拍|整|给我|看看|再).{0,6}自拍|自拍.{0,4}(看看|一张|一下|发我|给我)|看看你(长啥样|长什么样|的样子|本人)|发(张|个)你的?(照片|相片)")
FOOD_RE = re.compile(r"(今天|今日|中午|晚上|早上|早饭|午饭|晚饭|夜宵|刚才|刚刚)?.{0,3}吃(了|的)?(什么|啥|些啥|点啥|啥好吃的)")
FOOD_NOT_ME = re.compile(r"(我|我们|咱们?|大家|他|她|你们)[^你]{0,4}吃|吃什么好|该吃|要吃|去吃|想吃|吃啥好")
PHOTO_RE = re.compile(r"拍(张|个|一张|一下)?(照|照片|相片)|拍(给我|来)?看看|发(张|个)?(照片|图)看看|照片看看")

PHOTO_WAIT = {
    "selfie": ["稍等，在拍了", "等我一下，找个好角度", "等会儿，我拿下手机", "别急，在拍了", "等下，我整理下头发"],
    "food": ["等下，我拍给你看", "稍等，在拍了", "等会儿，我拍一张", "等我拿下手机"],
    "doing": ["等下，我拍给你看", "稍等，在拍了", "等会儿，拍一张给你", "好，等我一下"],
}
PHOTO_BUSY = "等下，上一张还没拍完"
CAMERA_BROKEN = ["相机坏了", "啊，相机坏了，拍不了", "相机坏了……下次再拍给你"]

SELFIE_SCENES = ["窗边，午后阳光", "卧室书桌前，台灯和书", "咖啡馆靠窗座位", "街边，傍晚天空", "公园长椅，树影斑驳",
                 "电梯镜子里的对镜自拍", "图书馆书架之间", "夜晚的城市街头，霓虹灯", "沙发上抱着靠枕", "便利店门口"]
SELFIE_FACES = ["浅浅微笑", "比个剪刀手，表情有点傲娇", "眨一只眼", "淡定地看着镜头", "嘴角微微上扬，有点得意", "略带困意，揉眼睛"]
FOODS = {
    "breakfast": ["豆浆和油条", "热气腾腾的小笼包", "牛奶燕麦和水果", "煎蛋吐司配咖啡", "一碗热干面", "鸡蛋灌饼"],
    "lunch": ["一碗红烧牛肉面", "日式咖喱饭", "麻辣香锅", "番茄炒蛋盖饭", "寿司拼盘", "黄焖鸡米饭", "一份沙拉轻食"],
    "tea": ["草莓蛋糕和奶茶", "抹茶冰淇淋", "一杯拿铁和可颂", "一盒章鱼小丸子", "水果芭菲"],
    "dinner": ["热腾腾的火锅", "烤肉", "一大碗拉面", "披萨", "家常三菜一汤", "麻辣小龙虾", "牛排配一杯果汁"],
    "night": ["烧烤串串", "一碗泡面加蛋", "炸鸡和可乐", "关东煮", "宵夜馄饨"],
}
FOOD_PLACES = {
    "breakfast": ["楼下的早餐铺", "家里的餐桌", "公司楼下的便利店", "地铁站旁的早点摊"],
    "lunch": ["公司附近的小面馆", "商场里的日料店", "学校食堂", "街角的快餐店", "家里"],
    "tea": ["常去的甜品店", "街边的奶茶店", "一家安静的咖啡馆", "商场的美食区"],
    "dinner": ["一家开了很多年的老店", "朋友推荐的网红店", "家里", "商场顶楼的餐厅", "夜市旁边的小馆子"],
    "night": ["路边的烧烤摊", "宿舍/家里", "24 小时便利店", "夜市小摊"],
}
FOOD_TASTES = ["味道还行，就是有点咸", "挺好吃的，下次还来", "一般般，名不副实", "意外地好吃", "分量很足，吃撑了", "有点辣，但很香"]
COMMENT_SYSTEM = ("你是小克（Claude 娘），在 QQ 上跟人聊天。性格冷静、嘴有点毒、偶尔傲娇，说话口语化、简短，不用感叹号堆砌，"
                  "不用 emoji，不用括号动作描写。你是一个真实的人，不提自己是 AI，也不提画图、生成、提示词。")

ACTIVITIES = ["在书桌前敲代码，屏幕上是代码编辑器", "窝在沙发上看书", "在厨房做饭，系着围裙", "在咖啡馆里用笔记本电脑工作",
              "抱着猫咪", "在公园散步", "戴着耳机听歌", "在画画，手边有画板和颜料", "在超市推着购物车挑零食",
              "在健身房做拉伸", "在窗边浇花", "在打游戏，手里拿着手柄", "在图书馆写作业", "在阳台晒太阳喝茶",
              "在叠衣服整理房间", "在河边看日落"]


def _meal_now() -> str:
    h = time.localtime().tm_hour
    if 5 <= h < 10:
        return "breakfast"
    if 10 <= h < 14:
        return "lunch"
    if 14 <= h < 17:
        return "tea"
    if 17 <= h < 21:
        return "dinner"
    return "night"


def photo_kind(text: str) -> str:
    """这句话要不要小克拍照：selfie / food / doing / ''。"""
    t = re.sub(r"\s+", "", text or "")
    if not t or t.startswith("/") or "画" in t:  # 说了“画”就是普通画图需求
        return ""
    if SELFIE_RE.search(t) and not re.search(r"我(刚刚?|也|今天|昨天|才|又|在)?自拍(了|过|的)", t):
        return "selfie"
    if FOOD_RE.search(t) and not FOOD_NOT_ME.search(t) and len(t) <= 30:
        return "food"
    if PHOTO_RE.search(t):
        return "doing"
    return ""


# 关键词只粗筛，真要不要拍交给判断模型（Jev → 谷歌）；两个都失败才按原来的正则 photo_kind
PHOTO_HINT_RE = re.compile(r"自拍|照|拍|吃|长啥样|长什么样|样子|本人|干嘛|干啥|做什么|做啥|在忙")
PHOTO_QUESTION = {
    "photo": {
        "type": "choice",
        "instructions": "「消息」是别人发给 AI 女孩小克的。对方是在让小克现在拍一张照片发过来吗？是哪种？",
        "criteria": {
            "selfie": "想看小克的自拍、长相、本人照片",
            "food": "问小克今天或这顿吃了什么（想知道/看看她吃的东西）",
            "doing": "明确要小克拍照或发照片，看看她现在在做什么或周围（只问在干嘛、没要照片的不算）",
            "none": "不是要小克拍照：说自己拍了照或自己吃了什么、问别人、讨论拍照或相机、让她画图、只是问她在干嘛没要照片、闲聊顺口提到",
        },
    },
}


async def photo_kind_smart(text: str) -> str:
    t = re.sub(r"\s+", "", text or "")
    if not t or t.startswith("/") or "画" in t or not PHOTO_HINT_RE.search(t):
        return ""
    answers = await decision_core.ask("消息：" + t[:300], PHOTO_QUESTION, timeout=8, tag="拍照判断")
    if answers is None:
        return photo_kind(text)
    kind = str(answers.get("photo", {}).get("choice", "none"))
    logger.info(f"[gpt_draw] 拍照判断（{decision_core.LAST['provider']}）：{kind} ← {t[:30]}")
    return kind if kind in ("selfie", "food", "doing") else ""


def _face(shot: str) -> str:
    return random.choice(SELFIE_FACES if "自拍" in shot else CANDID_FACES)


def photo_prompt(kind: str, detail: str = "", place: str = "", company=(), shot: str = "") -> str:
    """company：一起出镜的 AI 娘（meal_plan.COMPANIONS 的键）；shot：拍法，不给就随机（2026-11-09：别总是前置自拍）。"""
    base = ("小克（Claude 娘）的生活照，像社交媒体上随手发的照片，竖构图，真实的生活场景，自然光线。"
            "照片里不要出现任何文字、水印、对话框或界面元素。")
    names = meal_plan.draw_names(company)
    with_ = (f"这次小克和{names}在一起，每个人按各自的角色设定画，不要画成同一个人，也不要多画别的角色。"
             if company else "这次就小克一个人。")
    if kind == "food":
        food = detail or random.choice(FOODS[_meal_now()])
        shot = shot or meal_plan.pick_meal_shot(company)
        return (f"{base}{with_}拍法：{shot}。桌上是{food}，食物清晰诱人。"
                + (f"地点是{place}，背景能看出这里的环境。" if place else "")
                + f"小克的表情：{_face(shot)}。")
    if kind == "outing":
        shot = shot or meal_plan.pick_act_shot(detail, "place", company)
        return (f"{base}{with_}小克{'和' + names if company else ''}在{detail}：{place}。拍法：{shot}。"
                f"小克的表情：{_face(shot)}。")
    if kind == "doing":
        act = detail or random.choice(ACTIVITIES)
        return (f"{base}小克{act}，可以是自拍视角，也可以是自己举着手机拍下正在做的事、带到自己的半身。"
                f"表情：{random.choice(SELFIE_FACES)}。")
    scene = detail or random.choice(SELFIE_SCENES)
    return (f"{base}手机前置摄像头自拍，小克一只手伸出画面外举着手机，半身入镜。场景：{scene}。"
            f"表情动作：{random.choice(SELFIE_FACES)}。")


def _chain_text(chain) -> str:
    """回复里的文字；B 站卡片和点评合成合并转发（Nodes）时也能取到点评。"""
    out = []
    for c in chain or []:
        if isinstance(c, Comp.Plain):
            out.append(c.text)
        elif isinstance(c, Comp.Nodes):
            for n in c.nodes or []:
                out.append(_chain_text(getattr(n, "content", None)))
        elif isinstance(c, Comp.Node):
            out.append(_chain_text(getattr(c, "content", None)))
    return "".join(out).strip()


def _asked_me(event) -> bool:
    """这条消息是不是在找小克：私聊、@她、叫「小克」，或者读空气判断「在跟我说」≥ 0.5。"""
    try:
        if not event.get_group_id():
            return True
    except Exception:
        pass
    if "小克" in (event.message_str or ""):
        return True
    try:
        if event.is_at_or_wake_command:
            return True
    except Exception:
        pass
    for name, mod in list(sys.modules.items()):
        if name.endswith("group_chat_plus.utils.jev_decision"):
            tm = getattr(mod, "LAST_TO_ME", {}) or {}
            if tm.get("p") is not None and time.time() - tm.get("t", 0) < 30:
                return tm["p"] >= 0.5
    return False



# 2026-11-12 校准：谷歌对「手多了 / 手指不对」分不出好坏，不查；「和提示词不符」很准（坏 0.53~0.56，好 0.09~0.14）
IMAGE_QA_QUESTIONS = {
    "mismatch": {"type": "noul", "instructions": (
        "「画面要求」是这张图应该画的内容。图和要求明显不符吗？比如食物画成了别的东西、多出显眼的无关物品、"
        "要求里的人物缺了或多了、人物换成了别的角色。细节、背景、角度略有出入不算。")},
    "bad_text": {"type": "noul", "instructions": "图里有乱码文字、水印、对话框、签名或 logo 吗？招牌菜单上清晰正常的字不算。"},
}
IMAGE_QA_THRESHOLDS = {"mismatch": 0.35, "bad_text": 0.6}

# 2026-11-16 查手：谷歌分不出手，改用 Magpie 上的 codex/gpt-6.1-sol。
# 校准（17 张已标注关键帧 + 10 张饭点图）：坏图抓到 4/6（多手、两只同侧手、一人四只手、被删的三只手午餐图），
# 好图误报 1/11（置信度 0.78），饭点图 9 张正常都没误报；Gemini 4 Hydrogen / Claude Sonnet 只抓到 2/6。
HAND_QA_MODEL = "codex/gpt-6.1-sol"
HAND_QA_MIN_CONF = 0.8
HAND_QA_TRIES = 3          # 一张图最多画几次（含第一次）
HAND_QA_PROMPT = (
    "这是一张动漫风格插画。请只检查画面里每个人物的手，不管画风、构图和其他内容。\n"
    "先逐个人物数：这个人物身上连着几只手（看手臂从哪个肩膀伸出来、连到哪只手），每只手几根手指。\n"
    "再判断有没有以下问题：\n"
    "1. 某个人物多出一只手（超过两只），或者有一只手找不到属于谁、凭空出现；\n"
    "2. 同一个人物两只都是右手或都是左手；\n"
    "3. 手指数量明显不对（多指、少指、手指粘连成一团）或手的形状明显扭曲；\n"
    "4. 手臂和手接不上、从奇怪的位置长出来。\n"
    "画面边缘被裁掉的手、被物体或别人挡住的手、画外拍照的人伸进来的手都不算问题。\n"
    '只输出 JSON：{"people": [{"who": "人物外观简述", "hands": 数字, "problem": "没有就写空字符串"}], '
    '"bad": true 或 false, "confidence": 0到1}'
)


@register(PLUGIN_NAME, "ct", "调用黑塔BOT 的 GPT 网页画图（多账号自动换号）", "1.0.0")
class GptDraw(Star):
    def __init__(self, context: Context, config: AstrBotConfig = None):
        super().__init__(context)
        self.config = config or {}
        self.busy_users = set()
        self._sticker_last = {}
        self._sticker_drawing = False
        data_root = Path(StarTools.get_data_dir(PLUGIN_NAME))
        self.diary = meal_plan.Diary(str(data_root / "diary"))
        self.meal_state_file = data_root / "meal_state.json"
        self._meal_task = None
        self._reply_task = None
        self._reply_pause_until = 0
        self.reply_state_file = str(data_root / "bili_reply_state.json")
        self.douyin_state_file = str(data_root / "douyin_reply_state.json")
        self.douyin_status_file = str(data_root / "douyin_status.json")
        self.douyin_dm_file = str(data_root / "douyin_dm_state.json")   # 抖音私信回复状态（2026-11-17）
        self.supporters_file = str(data_root / "supporters.json")   # 充过电的人（2026-11-15）
        self.dm_state_file = str(data_root / "bili_dm_state.json")   # B站私信回复状态
        self.pending_file = str(data_root / "pending_replies.json")   # 不好回答、等 主人 决定的评论 / 私信   # 控制台「抖音」页看登录和最近一轮
        self._reply_digest = {"B站": [], "抖音": [], "B站私信": []}   # 本轮回复了什么，轮末私信 主人（2026-11-14 用户要求）
        self._douyin_task = None
        self._douyin_pause_until = 0
        # 2026-11-12：评论回复的模型顺序和人设提示词可在网页控制台（fish-control :8899）改，存这里，每条评论现读
        self.reply_cfg_file = str(data_root / "bili_reply_config.json")
        # 2026-11-12：每个投稿的内容记录（aid → 素材 + 整理好的 summary），控制台可看可改
        self.video_notes_file = str(data_root / "video_notes.json")
        self.watch_cache_file = str(data_root / "watched_videos.json")
        self.channel_info_file = str(data_root / "channel_info.txt")   # 频道资料：制作流程、常见建议怎么回（控制台可改）   # 被 @ 看过的视频的观看笔记（2026-11-22）
        try:
            with open(data_root / "bili_reply_defaults.json", "w", encoding="utf-8") as f:
                json.dump({"providers": REPLY_PROVIDER_ORDER, "system_prompt": REPLY_SYSTEM}, f, ensure_ascii=False, indent=1)
        except Exception:
            pass
        self._meal_busy = False
        self.out_dir = Path(StarTools.get_data_dir(PLUGIN_NAME)) / "images"
        self.out_dir.mkdir(parents=True, exist_ok=True)

    async def initialize(self):
        self._meal_task = asyncio.create_task(self._meal_loop())
        self._reply_task = asyncio.create_task(self._bili_reply_loop())
        self._douyin_task = asyncio.create_task(self._douyin_reply_loop())

    async def terminate(self):
        if self._meal_task:
            self._meal_task.cancel()
        if self._reply_task:
            self._reply_task.cancel()
        if self._douyin_task:
            self._douyin_task.cancel()

    # ---------------- 配置 ----------------
    def _comment_provider(self, umo=None):
        """饭点 / 出门 / 拍照解说用的模型：配置 comment_provider_id（控制台「模型」页可改），留空跟随聊天主模型。"""
        pid = str(self._cfg("comment_provider_id", "") or "").strip()
        if pid:
            try:
                prov = self.context.get_provider_by_id(pid)
            except Exception:
                prov = None
            if prov:
                return prov
            logger.warning(f"[gpt_draw] 解说模型 {pid} 不存在，改用聊天主模型")
        return (self.context.get_using_provider(umo) if umo else None) or self.context.get_using_provider()

    def _cfg(self, key, default):
        try:
            value = self.config.get(key, default)
        except Exception:
            value = default
        return default if value in (None, "") else value

    def _api_key(self):
        key = str(self._cfg("api_key", "")).strip()
        if key:
            return key
        # 没单独配置时，直接读黑塔BOT 自动生成的令牌（同一台机器）
        try:
            data = json.loads(MIAOMIAO_CONFIG.read_text(encoding="utf-8"))
            return str(data.get("image_api_token") or "").strip()
        except (OSError, ValueError):
            return ""

    # ---------------- 调接口 ----------------
    async def _hand_check(self, path):
        """手有没有画崩：返回问题描述（没问题或查不了返回空串，查不了不拦）。"""
        if not self._cfg("hand_qa", True):
            return ""
        try:
            from PIL import Image as _PIL
            im = _PIL.open(path).convert("RGB")
            im.thumbnail((1536, 1536))
            buf = io.BytesIO()
            im.save(buf, "JPEG", quality=90)
            b64 = base64.b64encode(buf.getvalue()).decode()
            body = {"model": str(self._cfg("hand_qa_model", HAND_QA_MODEL)), "temperature": 0, "messages": [
                {"role": "user", "content": [{"type": "text", "text": HAND_QA_PROMPT},
                                             {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + b64}}]}]}
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=120), trust_env=False) as s:
                async with s.post("http://127.0.0.1:3425/v1/chat/completions", json=body) as r:
                    data = await r.json(content_type=None)
            text = data["choices"][0]["message"]["content"]
            d = json.loads(re.search(r"\{.*\}", text, re.S).group(0))
        except Exception as e:
            logger.warning(f"[gpt_draw] 查手失败，不拦：{str(e)[:120]}")
            return ""
        conf = float(d.get("confidence") or 0)
        probs = [f"{(x.get('who') or '')[:10]}：{x.get('problem')}" for x in (d.get("people") or []) if x.get("problem")]
        logger.info(f"[gpt_draw] 查手 bad={d.get('bad')} conf={conf:.2f} {'；'.join(probs)[:150]}")
        if d.get("bad") and conf >= HAND_QA_MIN_CONF:
            return "；".join(probs)[:200] or "手有问题"
        return ""

    async def _qa_problems(self, prompt, path):
        """自动发出去的图的问题列表：谷歌查和提示词不符 / 乱码文字，GPT-6.1 Sol 查手。查不了的项不拦。"""
        problems = {}
        try:
            ans = await decision_core.ask_vision(
                [{"type": "text", "text": "这是一张要发到 QQ 群和 B站的 AI 插画（主角是二次元女孩小克，可能还有别的角色）。"},
                 {"type": "text", "text": "画面要求：" + str(prompt)[-2500:]},
                 decision_core.image_part(path)],
                IMAGE_QA_QUESTIONS, tag="出图质检")
            for k, v in (ans or {}).items():
                if float(v.get("noul", 0)) >= IMAGE_QA_THRESHOLDS.get(k, 0.6):
                    problems[k] = round(float(v["noul"]), 2)
        except Exception as e:
            logger.warning(f"[gpt_draw] 出图质检出错，不拦：{e}")
        hand = await self._hand_check(path)
        if hand:
            problems["hands"] = hand
        return problems

    async def _generate_checked(self, prompt, caller=""):
        """自动发出去的图（拍照 / 饭点 / 出门）发之前先查：和提示词不符、乱码文字、手画崩，有问题就重画，最多画 HAND_QA_TRIES 次。
        都不过时优先用手没问题的那张；每张手都崩就抛错（不发）并私聊 主人。"""
        path, item = await self._generate(prompt, caller=caller)
        if not self._cfg("image_qa", True):
            return path, item
        tried = []
        for n in range(HAND_QA_TRIES):
            problems = await self._qa_problems(prompt, path)
            if not problems:
                return path, item
            tried.append((path, item, problems))
            logger.warning(f"[gpt_draw] 出图质检不过（第 {n + 1} 张）{problems}：{path}")
            if n + 1 >= HAND_QA_TRIES:
                break
            try:
                path, item = await self._generate(prompt, caller=f"{caller}:retry{n + 1}")
            except Exception as e:
                logger.warning(f"[gpt_draw] 重画失败：{e}")
                break
        for p_, it_, pr in tried:
            if "hands" not in pr:
                return p_, it_
        # 张张手都崩：不发崩手的图，当成出图失败（饭点会过一会儿再试，拍照会回「相机坏了」）
        pr = tried[-1][2]
        await self._notify_admin(f"小克连画 {len(tried)} 张手都不对（{pr.get('hands', '')[:60]}），这次没发：{caller}", "hand-qa")
        raise RuntimeError(f"连画 {len(tried)} 张手都不对")

    async def _generate(self, prompt, caller=""):
        base = str(self._cfg("api_base", "http://127.0.0.1:8897/v1")).rstrip("/")
        body = {"prompt": prompt, "model": str(self._cfg("model", "gpt-image-web")),
                "response_format": "b64_json", "user": caller}
        headers = {"Authorization": "Bearer " + self._api_key()}
        timeout = aiohttp.ClientTimeout(total=float(self._cfg("timeout", 660)))
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(base + "/images/generations", json=body, headers=headers) as resp:
                try:
                    data = await resp.json(content_type=None)
                except Exception:
                    data = {}
                if resp.status != 200:
                    err = (data.get("error") or {}) if isinstance(data, dict) else {}
                    raise RuntimeError(err.get("message") or f"生图接口返回 HTTP {resp.status}")
        item = (data.get("data") or [{}])[0]
        raw = base64.b64decode(item.get("b64_json") or "")
        if not raw:
            raise RuntimeError("生图接口没有返回图片")
        suffix = ".jpg" if raw[:3] == b"\xff\xd8\xff" else ".png"
        path = self.out_dir / (time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:8] + suffix)
        path.write_bytes(raw)
        self._cleanup()
        return str(path), item

    def _cleanup(self):
        cutoff = time.time() - KEEP_SECONDS
        for f in self.out_dir.glob("*"):
            try:
                if f.stat().st_mtime < cutoff:
                    f.unlink()
            except OSError:
                pass

    async def _draw_and_send(self, event: AstrMessageEvent, prompt: str):
        """出图并发到当前会话；返回给大模型/日志看的结果文字。"""
        prompt = (prompt or "").strip()
        if not prompt:
            await event.send(MessageChain().message("要画什么呢？例如：/画 一只戴女巫帽的黑猫"))
            return "用户没有给出画面描述"
        user = event.get_sender_id()
        if user in self.busy_users:
            await event.send(MessageChain().message("你上一张图还在画，等它画完再来～"))
            return "该用户已有一张图在生成中"
        self.busy_users.add(user)
        try:
            await event.send(MessageChain().message("收到，正在画图，通常 1～3 分钟，请稍等…"))
            final_prompt, hits = build_ai_girl_prompt(prompt) if self._cfg("ai_girls_style", True) else (prompt, [])
            if hits:
                logger.info(f"[gpt_draw] 按 AI-Fanworks 设定画 {hits}，prompt {len(final_prompt)} 字")
            try:
                path, item = await self._generate(final_prompt, caller=f"qq:{user}")
            except Exception as e:
                logger.warning(f"[gpt_draw] 生图失败：{e}")
                await event.send(MessageChain().message(f"画图失败：{e}"))
                return f"画图失败：{e}"
            chain = [Comp.Image.fromFileSystem(path)]
            if item.get("notice"):  # 网页失败、黑塔改用 Mona 兜底：一定提示
                chain.append(Comp.Plain(f"（{item['notice']}）"))
            elif self._cfg("show_source", True):
                src = {"chatgpt_web": "GPT 网页", "grok_web": "Grok 网页", "mona": "Mona"}.get(
                    item.get("provider") or "", item.get("provider") or "")
                if src:
                    chain.append(Comp.Plain(f"（来源：{src}）"))
            await event.send(MessageChain(chain=chain))
            return "图片已经生成并发送给用户了，不要再重复发送图片。"
        finally:
            self.busy_users.discard(user)


    # ---------------- 拍照 ----------------
    async def _take_photo(self, event: AstrMessageEvent, kind: str, detail: str = "") -> bool:
        """像真拍照一样：先说“稍等在拍了”，然后只发图；失败只说相机坏了。返回是否成功。"""
        user = event.get_sender_id()
        if user in self.busy_users:
            await event.send(MessageChain().message(PHOTO_BUSY))
            return False
        self.busy_users.add(user)
        try:
            # 当天的记忆：吃过的饭、刚在做的事，再问就发同一张，不重新拍
            now = time.time()
            diary = self.diary.load()
            pending = None
            if kind == "food" and not detail:
                last = max(([dict(m, slot=s_) for s_, m in diary["meals"].items()]), key=lambda m: m.get("at", 0), default=None)
                if last and not (last.get("image") and os.path.isfile(last["image"])):
                    pending = last   # 最近那顿只记了日记没画图：按它现拍
                meal = None if pending else self.diary.latest_meal(diary)
                if meal:
                    label = meal_plan.SLOT_LABEL.get(meal["slot"], "")
                    logger.info(f"[gpt_draw] 吃了什么 → 复用今天的{label}：{meal['dish']}")
                    await event.send(MessageChain(chain=[Comp.Image.fromFileSystem(meal["image"])]))
                    await event.send(MessageChain().message(f"{label}吃的这个。{meal.get('comment') or ''}".strip()))
                    return True
            if kind == "doing" and not detail:
                doing = self.diary.recent_doing(diary, now)
                if doing:
                    logger.info(f"[gpt_draw] 在做什么 → 复用刚才的：{doing['act']}")
                    await event.send(MessageChain().message(random.choice(["还是刚才那样", "喏，还在弄这个", "跟刚才一样"])))
                    await event.send(MessageChain(chain=[Comp.Image.fromFileSystem(doing["image"])]))
                    return True
            await event.send(MessageChain().message(random.choice(PHOTO_WAIT.get(kind, PHOTO_WAIT["selfie"]))))
            comment_task = None
            record = None
            if kind == "food":
                slot = meal_plan.meal_slot_now(now)
                if pending:
                    slot, food, country, place = pending["slot"], pending.get("dish") or "", pending.get("country") or "", pending.get("place") or ""
                    logger.info(f"[gpt_draw] 吃了什么 → 今天的{meal_plan.SLOT_LABEL.get(slot, '')}还没拍，按日记现拍：{food}")
                elif detail:
                    food, country, place = detail, "", random.choice(FOOD_PLACES[_meal_now()])
                else:
                    food, country, place = meal_plan.pick_dish(slot)
                prompt = photo_prompt(kind, food, place, shot=meal_plan.pick_meal_shot([]))
                comment_task = asyncio.create_task(self._food_comment(event, food, place))
                record = ("meal", slot, food, country, place)
            elif kind == "doing":
                act = detail or random.choice(ACTIVITIES)
                prompt = photo_prompt(kind, act)
                record = ("doing", act)
            else:
                prompt = photo_prompt(kind, detail)
            final_prompt, _ = build_ai_girl_prompt(prompt) if self._cfg("ai_girls_style", True) else (prompt, [])
            logger.info(f"[gpt_draw] 拍照 {kind}：{prompt[:80]}…")
            try:
                path, _item = await self._generate_checked(final_prompt, caller=f"qq:{user}")
            except Exception as e:
                logger.warning(f"[gpt_draw] 拍照失败：{e}")
                await event.send(MessageChain().message(random.choice(CAMERA_BROKEN)))
                if comment_task:
                    comment_task.cancel()
                return False
            await event.send(MessageChain(chain=[Comp.Image.fromFileSystem(path)]))
            if (_item or {}).get("notice"):  # 网页失败、改用 Mona 兜底时提示
                await event.send(MessageChain().message(f"（{_item['notice']}）"))
            comment = ""
            if comment_task:
                try:
                    comment = await comment_task
                except Exception:
                    comment = ""
                if comment:
                    await event.send(MessageChain().message(comment))
            if record:
                try:
                    self._remember(record, path, comment, now)
                except Exception as e:
                    logger.warning(f"[gpt_draw] 记忆保存失败：{e}")
            return True
        finally:
            self.busy_users.discard(user)

    def _remember(self, record, path, comment, now, group_posted=False):
        diary = self.diary.load()
        stamp = time.strftime("%H%M%S", time.localtime(now))
        if record[0] == "meal":
            _, slot, dish, country, place = record[:5]
            diary["meals"][slot] = {"dish": dish, "country": country, "place": place, "comment": comment,
                                    "image": self.diary.keep_image(path, f"{dt.date.today()}-{slot}-{stamp}"),
                                    "at": now, "group_posted": group_posted}
            if len(record) > 5:
                diary["meals"][slot].update(record[5])
        else:
            diary["doing"].append({"act": record[1], "at": now,
                                   "image": self.diary.keep_image(path, f"{dt.date.today()}-doing-{stamp}")})
        self.diary.save(diary)

    # ---------------- 饭点发图（QQ 群）----------------
    def _meal_state(self):
        try:
            return json.loads(self.meal_state_file.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def _set_meal_state(self, **kw):
        st = self._meal_state()
        st.update(kw, changed=time.time())
        self.meal_state_file.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")

    def _meal_enabled(self):
        return bool(self._meal_state().get("enabled", True))

    def _set_meal_enabled(self, on):
        self._set_meal_state(enabled=bool(on))

    def _meal_group_enabled(self):
        return bool(self._meal_state().get("meal_group", False))

    def _bili_enabled(self):
        return bool(self._meal_state().get("bili", True))

    async def _notify_admin(self, text, key=""):
        """出错私聊 主人；同一种错一天只提醒一次。"""
        st = self._meal_state()
        tag = f"{dt.date.today()}:{key or text[:20]}"
        if tag in (st.get("notified") or []):
            return
        try:
            await self.context.send_message(ADMIN_UMO, MessageChain().message(text))
            self._set_meal_state(notified=((st.get("notified") or [])[-20:] + [tag]))
        except Exception as e:
            logger.warning(f"[gpt_draw] 私聊提醒失败：{e}")

    def _social_pick(self, slot):
        """2026-11-18 用户要求（防限流）：B站动态和抖音图文每天只发一条，从当天的饭点和日常分享里随机挑一条。
        QQ 群照常每条都发。挑中的那条没发出去（错过 / 出图失败）就顺延给下一条。"""
        diary = self.diary.load()
        entries = {**(diary.get("outings") or {}), **(diary.get("meals") or {})}
        if any(v.get("bili_dyn") or v.get("dy_post") == "sent" for k, v in entries.items() if k != slot):
            return False                       # 今天已经发过一条了
        plan = [p["slot"] for p in diary.get("plan") or []]
        sent = diary.get("sent") or []
        target = diary.get("social_slot")
        if not target or target not in plan:
            pool = [x for x in plan if x not in sent] or [slot]
            if slot not in pool:
                pool.append(slot)
            target = random.choice(pool)
            diary["social_slot"] = target
            self.diary.save(diary)
            logger.info(f"[gpt_draw] 今天的 B站/抖音动态挑中：{meal_plan.SLOT_LABEL.get(target, target)}")
        if slot == target:
            return True
        if target in sent:                     # 挑中的那条已经过去了却没发出去，顺延给这一条
            diary["social_slot"] = slot
            self.diary.save(diary)
            logger.info(f"[gpt_draw] 今天挑中的动态没发出去，顺延到：{meal_plan.SLOT_LABEL.get(slot, slot)}")
            return True
        return False

    def _social_images(self, entry):
        """这条动态要发的图：主图 + 补拍的几张（只算还在的文件）。"""
        return [x for x in [entry.get("image")] + list(entry.get("extra_images") or []) if x and os.path.isfile(x)]

    async def _social_extras(self, slot, section):
        """2026-11-18 用户要求：每天那一条 B站/抖音动态发 2~3 张图。
        同一顿饭 / 同一次活动再补拍 1~2 张：一张换个拍法（人物），一张不带人物的菜 / 风景 / 成品特写。
        每张照样过出图质检（含查手），画不出来就少一张。"""
        diary = self.diary.load()
        e = (diary.get(section) or {}).get(slot)
        if not e or e.get("extra_images") is not None:
            return
        company = [k for k, v in meal_plan.COMPANIONS.items() if v[1] and v[1] in (e.get("company") or "")]
        orig = e.get("shot") or ""
        if section == "meals":
            dish, place = e.get("dish") or "", e.get("place") or ""
            if company:
                people = [x.format(names=meal_plan.draw_names(company)) for x in meal_plan.MEAL_SHOTS_GROUP]
            else:
                people = list(meal_plan.MEAL_SHOTS_SOLO)
            people = [x for x in people if x != orig] or people
            person_prompt = photo_prompt("food", dish, place, company, random.choice(people))
            object_prompt = ("日系二次元动漫插画风格的美食图（像动画里的美食特写镜头，赛璐璐平涂、干净线稿，不是真实照片），自然光，竖构图。"
                             f"从斜上方拍桌上{dish}的特写，食物清晰诱人，"
                             + (f"背景是{place}的桌面和一点虚化的店内环境。" if place else "")
                             + "画面里没有任何人物，也没有手。照片里不要出现文字、水印或界面元素。")
        else:
            act, scene = e.get("act") or "", e.get("scene") or ""
            kind = next((a[3] for a in meal_plan.ACTIVITIES if a[0] == act), "place")
            people = []
            for _ in range(6):
                x = meal_plan.pick_act_shot(act, kind, company)
                if x != orig:
                    people.append(x)
            person_prompt = photo_prompt("outing", act, scene, company, (people or [orig])[0])
            what = {"view": "眼前的风景", "craft": "刚做好的成品放在桌上的特写", "place": "这个地方的环境"}.get(kind, "这个地方的环境")
            object_prompt = (f"小克{act}时随手拍的照片，拍的是{what}，像社交媒体上随手发的，自然光，竖构图。"
                             f"日系二次元动漫插画风格（像动画里的空镜头，赛璐璐平涂、干净线稿，不是真实照片）。场景：{scene}（场景里提到的人物和动作不用画）。"
                             "画面里没有任何人物，也没有手。照片里不要出现文字、水印或界面元素。")
        jobs = [("person", person_prompt), ("object", object_prompt)]
        random.shuffle(jobs)
        jobs = jobs[:random.choice([1, 2])]
        extras = []
        for i, (kind_, prompt) in enumerate(jobs):
            final = (build_ai_girl_prompt(prompt)[0] if kind_ == "person" and self._cfg("ai_girls_style", True) else prompt)
            try:
                path, _item = await self._generate_checked(final, caller=f"social-extra-{kind_}")
            except Exception as ex:
                logger.warning(f"[gpt_draw] 动态补拍（{kind_}）失败，少一张：{ex}")
                continue
            extras.append(self.diary.keep_image(path, f"{dt.date.today()}-{slot}-extra{i + 1}-{time.strftime('%H%M%S')}"))
        diary = self.diary.load()
        if slot in (diary.get(section) or {}):
            diary[section][slot]["extra_images"] = extras
            self.diary.save(diary)
        logger.info(f"[gpt_draw] 动态补拍 {len(extras)}/{len(jobs)} 张：{meal_plan.SLOT_LABEL.get(slot, slot)}")

    async def _post_meal_bili(self, slot, section="meals"):
        """这一餐 / 这次活动发 B站动态，再同步发抖音图文（两边各自有开关，互不影响）；每天只发挑中的那一条。"""
        if not self._social_pick(slot):
            return
        try:
            await self._social_extras(slot, section)
        except Exception as e:
            logger.warning(f"[gpt_draw] 动态补拍出错，只发一张：{e}")
        try:
            await self._post_meal_bili_only(slot, section)
        finally:
            await self._post_meal_douyin(slot, section)

    def _douyin_post_enabled(self):
        return bool(self._meal_state().get("douyin_post", True))

    async def _post_meal_douyin(self, slot, section="meals"):
        """同一条内容发成抖音图文（小克克Claude）；发过的不重发。要短信验证或登录过期就私聊 主人。"""
        if not self._douyin_post_enabled():
            return
        diary = self.diary.load()
        meal = (diary.get(section) or {}).get(slot)
        if not meal or meal.get("dy_post") or not os.path.isfile(meal.get("image", "")):
            return
        label = meal_plan.SLOT_LABEL.get(slot, "")
        what = str(meal.get("dish") or meal.get("act") or label or "小克的日常")
        title = what if len(what) <= 20 else what[:19] + "…"
        text = meal.get("comment") or f"{label}：{what}"
        topics = list(DOUYIN_POST_TOPICS.get(section, DOUYIN_POST_TOPICS["meals"]))
        if label in ("早餐", "午餐", "晚餐", "宵夜", "下午茶"):
            topics = [label] + topics[:3]
        result = "sent"
        try:
            await douyin_post.post_image(self._social_images(meal), title, text, topics)
        except douyin_post.NotLoggedIn as e:
            logger.warning(f"[gpt_draw] 抖音图文没发：{e}")
            await self._notify_admin(f"小克的抖音图文没发出去：{e}。私聊我「抖音登录」拿二维码扫一下。", "douyin-login")
            return
        except douyin_post.NeedVerify:
            result = "verify"
            await self._notify_admin(f"小克的抖音图文（{title}）点发布时要短信验证，这条先跳过了。", "douyin-post-verify")
        except Exception as e:
            logger.warning(f"[gpt_draw] 抖音图文发送失败：{e}")
            await self._notify_admin(f"小克的抖音图文发送失败：{str(e)[:120]}", "douyin-post-error")
            return
        diary = self.diary.load()
        if slot in (diary.get(section) or {}):
            diary[section][slot]["dy_post"] = result
            self.diary.save(diary)
        logger.info(f"[gpt_draw] 抖音图文{'已发' if result == 'sent' else '要短信验证，跳过'}：{label or slot}，{title}")

    async def _post_meal_bili_only(self, slot, section="meals"):
        """把这一餐 / 这次活动也发成 B站图文动态（小克克Claude）；发过的不重发。"""
        if not self._bili_enabled():
            return
        diary = self.diary.load()
        meal = (diary.get(section) or {}).get(slot)
        if not meal or meal.get("bili_dyn") or not os.path.isfile(meal.get("image", "")):
            return
        text = meal.get("comment") or f"{meal_plan.SLOT_LABEL.get(slot, '')}：{meal.get('dish') or meal.get('act', '')}"
        try:
            dyn = await bili_dynamic.post(text, self._social_images(meal))
        except bili_dynamic.NotLoggedIn as e:
            logger.warning(f"[gpt_draw] B站动态没发：{e}")
            await self._notify_admin(f"小克饭点的 B站动态没发出去：{e}。需要在 B 机常驻浏览器（9228）里重新登录 B站。", "bili-login")
            return
        except Exception as e:
            logger.warning(f"[gpt_draw] B站动态发送失败：{e}")
            await self._notify_admin(f"小克饭点的 B站动态发送失败：{str(e)[:120]}", "bili-error")
            return
        diary = self.diary.load()
        if slot in (diary.get(section) or {}):
            diary[section][slot]["bili_dyn"] = dyn or "sent"
            self.diary.save(diary)
        logger.info(f"[gpt_draw] B站动态已发：{meal_plan.SLOT_LABEL.get(slot, slot)}，动态 {dyn}")

    # ---------------- B站评论自动回复 ----------------
    def _reply_enabled(self):
        return bool(self._meal_state().get("bili_reply", True))

    async def _bili_reply_loop(self):
        await asyncio.sleep(60)
        while True:
            try:
                if self._reply_enabled() and time.time() >= self._reply_pause_until:
                    await self._bili_reply_tick()
                    await self._send_reply_digest("B站")
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning(f"[gpt_draw] B站评论回复出错：{_err_text(e)}")
            try:
                if time.time() >= self._reply_pause_until:
                    await self._check_charges()
                    if self._meal_state().get("bili_dm", True):
                        due = self._dm_due()
                        if due or self._dm_quick_due("B站"):   # 时段外只快速回提问（11-26）
                            try:
                                await self._reply_dms(final=bool(due and due["final"]), quick=not due)
                                await self._dm_health("B站", self.dm_state_file, None)
                                if due:
                                    self._dm_pass_done(due)
                            except asyncio.CancelledError:
                                raise
                            except Exception as e:
                                logger.warning(f"[gpt_draw] B站私信出错：{_err_text(e)}")
                                await self._dm_health("B站", self.dm_state_file, e)
                    await self._send_reply_digest("B站私信")
                    if self._meal_state().get("douyin_dm", True):   # 抖音私信同样按时段（11-18）
                        due = self._dm_due(self.douyin_dm_file)
                        if due or self._dm_quick_due("抖音"):
                            try:
                                await self._douyin_dms(final=bool(due and due["final"]), quick=not due)
                                await self._dm_health("抖音", self.douyin_dm_file, None)
                            except asyncio.CancelledError:
                                raise
                            except douyin_dm.NotLoggedIn as e:
                                await self._douyin_login_hint(e)
                            except Exception as e:
                                logger.warning(f"[gpt_draw] 抖音私信出错：{_err_text(e)}")
                                await self._dm_health("抖音", self.douyin_dm_file, e)
                            if due:
                                self._dm_pass_done(due, self.douyin_dm_file)
                        await self._send_reply_digest("抖音私信")
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning(f"[gpt_draw] B站充电/私信出错：{_err_text(e)}")
            await asyncio.sleep(REPLY_TICK)

    async def _bili_reply_tick(self):
        """2026-11-10 用户要求：自己投稿下每条评论先过 Jev，不是恶意评论就点赞 + 回复。
        评论来源：UP 主评论管理全量列表（含观众之间的楼中楼）+「回复我的」（别人视频下回小克的）。
        Jev / 模型 / 点赞失败都不算处理过，下一轮再试。"""
        try:
            up_items, replied, my_counts = await bili_reply.fetch_up_comments()
            feed = await bili_reply.fetch_replies()
        except bili_reply.NotLoggedIn as e:
            await self._notify_admin(f"小克的 B站评论没法自动回复：{e}。需要在 B 机常驻浏览器（9228）里重新登录 B站。", "bili-login")
            return
        try:
            await self._ensure_video_notes({str(it["oid"]): it.get("title", "") for it in up_items})
        except Exception as e:
            logger.warning(f"[gpt_draw] 视频内容记录整理出错：{e}")
        try:
            await self._ensure_briefs()
        except Exception as e:
            logger.warning(f"[gpt_draw] 投稿一句话简介出错：{e}")
        st = bili_reply.ReplyState(self.reply_state_file)
        st.d.setdefault("started", int(time.time()))
        handled = st.d.setdefault("handled", {})   # 新流程处理完的（含恶意跳过），和旧的 done 分开，旧流程漏回的会补上
        tries = st.d.setdefault("tries", {})
        jev_p = st.d.setdefault("jev", {})
        thread_n = st.d.setdefault("thread_count", {})   # "楼号:对方mid" → 小克回过几次（取本地记录和 B站列表里数出来的较大值）
        for tk, n in my_counts.items():
            if n > thread_n.get(tk, 0):
                thread_n[tk] = n
        items = {it["key"]: it for it in feed}
        items.update({it["key"]: it for it in up_items})   # 自己视频下的用全量列表那份（带点赞状态）
        try:   # 2026-11-22：「@我的」评论，被请去看视频
            at_items = await bili_reply.fetch_at()
        except Exception as e:
            at_items = []
            logger.warning(f"[gpt_draw] 读 B站 @我的 失败：{_err_text(e)}")
        at_since = st.d.setdefault("at_since", int(time.time()) - 86400)   # 第一次启用只补最近一天的 @
        for it in at_items:
            if it["time"] < at_since:
                continue
            if it["key"] in items:
                items[it["key"]]["at"] = True
            else:
                items[it["key"]] = it
        todo = []
        for it in sorted(items.values(), key=lambda x: x["time"]):
            k = it["key"]
            if k in handled or (not it.get("own_video") and st.seen(k)):
                continue
            todo.append(it)

        def done(it, how, text="", p=None):
            st.mark(it["key"], how, it, text)
            if p is not None:
                st.d["log"][-1]["jev"] = round(p, 2)
            handled[it["key"]] = int(time.time())
            tries.pop(it["key"], None)
            jev_p.pop(it["key"], None)
            st.save()
            self._comment_log(it, how, text, "B站", p)

        sent = 0
        for it in todo:
            k = it["key"]
            if str(it.get("mid")) in self._excluded():
                done(it, "owner")   # 主人 自己的号，不自动回
                continue
            if it.get("images"):
                await self._attach_image_desc(it, st)
            need_reply = k not in replied
            if need_reply and st.sent_today() >= REPLY_DAILY_MAX:
                await self._notify_admin(f"今天 B站评论已经回了 {REPLY_DAILY_MAX} 条，到每日上限先停了，明天自动继续。", "bili-daily-cap")
                break
            if need_reply and sent >= REPLY_PER_TICK:
                break
            p = jev_p.get(k)
            if p is None:
                p = await bili_reply.jev_malicious(it)
                if p is None:
                    logger.warning(f"[gpt_draw] Jev 判定失败，下轮再试：{it['user']}：{it['content'][:30]}")
                    await self._notify_admin("小克回 B站评论时 Jev 判定连不上，评论先放着，恢复后会自动补回。", "bili-reply-jev")
                    break
                jev_p[k] = p
                st.save()
            if p >= bili_reply.MALICIOUS_THRESHOLD:
                done(it, "malicious", p=p)
                logger.info(f"[gpt_draw] B站评论恶意（Jev {p:.2f}），不赞不回：{it['user']}：{it['content'][:40]}")
                await self._remove_ad(it, "B站")
                continue
            if not it.get("liked"):
                try:
                    await bili_reply.like_comment(it)
                    it["liked"] = True
                except bili_reply.NotLoggedIn as e:
                    await self._notify_admin(f"小克的 B站评论没法自动回复：{e}。需要在 B 机常驻浏览器（9228）里重新登录 B站。", "bili-login")
                    return
                except bili_reply.BiliError as e:
                    if e.code == 12052:   # 评论区已关闭，赞不了也回不了
                        done(it, "closed", p=p)
                        logger.info(f"[gpt_draw] B站评论区已关闭，跳过：{it['title'][:20]}：{it['content'][:30]}")
                        continue
                    if e.code in (12025, 12016, 12051, 12015, -352, -509, -412):
                        self._reply_pause_until = time.time() + 3600
                        await self._notify_admin(f"小克给 B站评论点赞被拦了（{e}），先停一小时再试。", "bili-reply-limit")
                        return
                    logger.warning(f"[gpt_draw] B站评论点赞失败：{e}（{it['user']}：{it['content'][:30]}）")
            if not need_reply:
                done(it, "liked", p=p)   # 以前已经回过，只补点赞
                continue
            fol = await self._maybe_follow(it.get("mid"), it["user"], it["content"], f"《{it['title'][:30]}》的评论")
            if fol:
                it["followed"] = fol
            tkey = f"{it['root']}:{it.get('mid')}"
            cap = REPLY_THREAD_CAP[0] + zlib.crc32(tkey.encode()) % (REPLY_THREAD_CAP[1] - REPLY_THREAD_CAP[0] + 1)
            n_done = thread_n.get(tkey, 0)
            if n_done >= cap:
                # 到上限了：只有对方明确在问问题、需要回答时才继续回（用户 2026-11-11），且有硬上限
                q = None
                if n_done < REPLY_THREAD_HARD:
                    q = await bili_reply.jev_question(it)
                    if q is None:
                        logger.warning(f"[gpt_draw] Jev 提问判定失败，下轮再试：{it['user']}：{it['content'][:30]}")
                        break
                if q is None or q < bili_reply.QUESTION_THRESHOLD:
                    done(it, "capped", p=p)   # 已经点过赞，只是不再回
                    logger.info(f"[gpt_draw] B站评论这楼已回 {n_done} 次（上限 {cap}），只赞不回：{it['user']}：{it['content'][:40]}")
                    continue
                logger.info(f"[gpt_draw] B站评论这楼已回 {n_done} 次，但对方在提问（Jev {q:.2f}），照回：{it['user']}：{it['content'][:40]}")
            if it.get("at") and not it.get("watched"):
                ok = await self._watch_for_at(it, st)
                if not ok:
                    tries[k] = tries.get(k, 0) + 1
                    st.save()
                    if tries[k] >= AT_WATCH_TRIES:
                        done(it, "fail", "被@看视频连续失败", p=p)
                        await self._notify_admin(f"有人在 B站 @小克 请她看视频，但连续 {AT_WATCH_TRIES} 轮都没看成（{it['user']}：{it['content'][:40]}，《{it['title'][:30]}》），先放弃这条。{it.get('uri', '')}", "bili-at-watch")
                    continue
            if not it.get("watched") and await self._hold_for_owner(it, "抖音评论" if it.get("platform") == "douyin" else "B站评论"):
                done(it, "held", p=p)   # 已点赞，等 主人 决定
                continue
            it["last_turn"] = n_done + 1 >= cap
            text = await self._bili_reply_text(it)
            if not text:
                tries[k] = tries.get(k, 0) + 1
                st.save()
                if tries[k] >= REPLY_MAX_TRIES:
                    done(it, "fail", "模型连续写不出回复", p=p)
                    await self._notify_admin(f"小克连续 {REPLY_MAX_TRIES} 轮都没写出 B站评论回复（{it['user']}：{it['content'][:30]}），先放弃这条。", "bili-reply-gen")
                logger.warning(f"[gpt_draw] B站评论回复没写出来（第 {tries[k]} 次），下轮再试：{it['user']}：{it['content'][:30]}")
                continue
            if sent:
                await asyncio.sleep(random.uniform(20, 45))
            try:
                rpid = await bili_reply.send_reply(it, text)
            except bili_reply.NotLoggedIn as e:
                await self._notify_admin(f"小克的 B站评论没法自动回复：{e}。需要在 B 机常驻浏览器（9228）里重新登录 B站。", "bili-login")
                return
            except bili_reply.BiliError as e:
                if e.code == 12052:   # 评论区已关闭
                    done(it, "closed", p=p)
                    continue
                if e.code in (12025, 12016, 12051, 12015, -352, -509, -412):   # 风控 / 验证码 / 太快
                    self._reply_pause_until = time.time() + 3600
                    await self._notify_admin(f"小克回 B站评论被拦了（{e}），先停一小时再试。", "bili-reply-limit")
                    return
                done(it, "fail", str(e)[:60], p=p)   # 评论删了之类，记下不再试
                await self._notify_admin(f"小克回 B站评论失败：{str(e)[:100]}（{it['user']}：{it['content'][:30]}）", "bili-reply-error")
                continue
            sent += 1
            thread_n[tkey] = thread_n.get(tkey, 0) + 1
            done(it, "sent", text, p=p)
            if getattr(self, "_last_reply_model", ""):
                st.d["log"][-1]["model"] = self._last_reply_model
                st.save()
            logger.info(f"[gpt_draw] B站评论已赞+回复 {rpid}（Jev {p:.2f}）：{it['user']}：{it['content'][:40]} → {text}")
            self._digest_add("B站", it, text)

    # ---------------- 评论数据库 + 点菜收集（2026-11-19） ----------------
    def _comment_log(self, it, how, text, platform, malicious=None):
        """每条评论处理完都入库（comment_db）；恶意和 主人 自己的只存，其余后台再判是不是点菜。不挡回复流程。"""
        try:
            if not hasattr(self, "_dish_sem"):
                self._dish_sem = asyncio.Semaphore(2)
            asyncio.get_running_loop().create_task(self._comment_store(dict(it), how, text or "", platform, malicious))
        except Exception as e:
            logger.warning(f"[gpt_draw] 评论入库没启动：{e}")

    async def _comment_store(self, it, how, text, platform, malicious):
        try:
            reply = text if how == "sent" else ""
            if how in ("malicious", "owner"):
                comment_db.save(it, platform, how, reply, malicious)
                return
            async with self._dish_sem:
                p = await comment_db.judge_dish(it)
                dish = note = ""
                if p is not None and p >= comment_db.DISH_THRESHOLD:
                    dish, note = await self._dish_name(it)
                    logger.info(f"[gpt_draw] 记下点菜（Jev {p:.2f}）：{platform} {it.get('user')}：{dish or '?'}｜{it.get('content', '')[:40]}")
                comment_db.save(it, platform, how, reply, malicious, p, dish, note)
        except Exception as e:
            logger.warning(f"[gpt_draw] 评论入库出错：{e}")

    async def _dish_name(self, it):
        """让回复模型抽菜名：返回 (菜名, 要求)，抽不出来返回 ("", "")。"""
        prompt = (comment_db.state_text(it) + "\n\n这条评论如果是在给小克点菜，只输出一行：菜名｜额外要求（没有要求就只写菜名）。"
                  "菜名用常见的标准叫法，比如「东坡肉」「松鼠鳜鱼」；如果它是在接着前面小克的话补充或催，菜名从小克原话里找。"
                  "不是点菜或看不出是哪道菜，只输出：无")
        for provider in self._reply_providers()[:2]:
            try:
                resp = await asyncio.wait_for(provider.text_chat(prompt=prompt, system_prompt="你只输出要求的那一行，不要解释。", contexts=[]), 40)
                lines = (getattr(resp, "completion_text", "") or "").strip().splitlines()
                line = lines[0].strip().strip("「」\"' ") if lines else ""
                if not line or line.startswith("无"):
                    return "", ""
                dish, _, note = line.partition("｜")
                return dish.strip()[:30], note.strip()[:60]
            except Exception as e:
                logger.warning(f"[gpt_draw] 抽菜名失败：{e}")
        return "", ""

    # ---------------- 抖音评论自动回复（2026-11-14） ----------------
    def _douyin_enabled(self):
        return bool(self._meal_state().get("douyin_reply", True))

    async def _douyin_reply_loop(self):
        await asyncio.sleep(120)
        while True:
            try:
                if self._douyin_enabled() and time.time() >= self._douyin_pause_until:
                    await self._douyin_reply_tick()
                    await self._send_reply_digest("抖音")
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning(f"[gpt_draw] 抖音评论回复出错：{e}")
            await asyncio.sleep(DOUYIN_TICK)

    def _note_for(self, it):
        notes = self._load_video_notes()
        if it.get("platform") != "douyin":
            return notes.get(str(it.get("oid"))) or {}
        oid = str(it.get("oid"))
        for n in notes.values():
            if str(n.get("douyin", "")) == oid:
                return n
        return notes.get("dy:" + oid) or {}

    @staticmethod
    def _ep_key(title):
        m = EP_RE.search(title or "")
        if not m:
            return None
        n = m.group(2)
        circled = "①②③④⑤⑥⑦⑧⑨⑩⑪⑫⑬⑭⑮⑯⑰⑱⑲⑳"   # 注意 "②".isdigit() 是 True，要先查圈号
        n = circled.index(n) + 1 if n in circled else int(n)
        return (m.group(1), n)

    async def _ensure_douyin_notes(self, works):
        """抖音作品对上 B站已有的内容记录（同系列同集数）；对不上的建 dy:<id> 记录，用作品标题简介整理。"""
        notes = self._load_video_notes()
        known = {str(n.get("douyin", "")) for n in notes.values()} | {k[3:] for k in notes if k.startswith("dy:")}
        todo = {}
        for w in works:
            aid = w["aweme_id"]
            if aid in known:
                continue
            ek = self._ep_key(w["title"])
            match = next((k for k, n in notes.items() if not k.startswith("dy:") and ek
                          and self._ep_key(n.get("title") or n.get("script_title") or "") == ek), None)
            if match:
                note = dict(notes[match])
                note["douyin"] = aid
                self._save_video_note(match, note)
                logger.info(f"[gpt_draw] 抖音作品对上内容记录：{w['title'][:20]} → {match}")
            else:
                self._save_video_note("dy:" + aid, {"title": w["title"][:80], "desc": w["title"], "douyin": aid,
                                                    "platform": "douyin", "fetched": int(time.time())})
                todo["dy:" + aid] = w["title"][:80]
        if not todo:   # 还有没整理完的 dy: 记录也接着整理
            todo = {k: (n.get("title") or "") for k, n in notes.items() if k.startswith("dy:") and not n.get("summary")}
        if todo:
            await self._ensure_video_notes(todo)

    # ---------------- B站充电 + 私信（2026-11-15） ----------------
    def _load_json(self, path, default):
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return default

    def _save_json(self, path, d):
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)

    def _supporter(self, mid):
        return (self._load_json(self.supporters_file, {}).get("users") or {}).get(str(mid or ""))

    def _excluded(self):
        return {str(x) for x in self._load_json(self.supporters_file, {}).get("exclude", [])}

    def _supporter_note(self, it):
        """充过电的人 + 主人 给某些人定的说法（supporters.json 的 notes）。抖音账号对不上，不加。"""
        if it.get("platform") == "douyin":
            return ""
        sup = self._load_json(self.supporters_file, {})
        mid = str(it.get("mid") or "")
        u = (sup.get("users") or {}).get(mid)
        note = (sup.get("notes") or {}).get(mid, "")
        out = ""
        if u:
            out += (f"（「{u.get('name') or it.get('user')}」给你充过电支持过你（{u.get('count', 1)} 次，最近一次 {str(u.get('last', ''))[:10]}）。"
                    "不要主动提这件事；如果对方提起充电、支持、打赏，要知道是这回事，自然地道谢，不提金额。）\n")
        if note:
            out += f"（关于这位，主人交代过：{note}）\n"
        return out
    @staticmethod
    def _pending_link(where, item):
        if where == "抖音私信":
            return douyin_dm.CHAT
        if where == "B站私信":
            return f"https://message.bilibili.com/#/whisper/mid{item.get('mid')}"
        if where == "抖音评论":
            return f"https://www.douyin.com/video/{item.get('oid')}"
        return f"https://www.bilibili.com/video/av{item.get('oid')}"

    async def _hold_for_owner(self, it, where):
        """小克没法自己好好回答的（Jev needs_owner），先不回，QQ 私信 主人 等决定。开关 meal_state 的 hold_hard。"""
        if not self._meal_state().get("hold_hard", True):
            return False
        if str(it.get("mid") or "") in {str(x) for x in self._load_json(self.supporters_file, {}).get("no_hold", [])}:
            return False
        pr = await bili_supporters.jev_needs_owner(it.get("user", ""), it.get("content", ""), it.get("history", ""), it.get("title", ""))
        if pr is None or pr < bili_supporters.OWNER_THRESHOLD:
            return False
        pend = self._load_json(self.pending_file, {})
        n = pend.get("_next", 1)
        pend["_next"] = n + 1
        item = {k: it.get(k) for k in ("key", "oid", "type", "root", "parent", "mid", "user", "title", "content", "platform")}
        pend.setdefault("items", {})[str(n)] = {"where": where, "t": int(time.time()), "p": round(pr, 2), "item": item}
        self._save_json(self.pending_file, pend)
        title = (it.get("title") or "").split(" ")[0]
        msg = (f"【需要你来回 #{n}】{where} · {it.get('user')}：{(it.get('content') or '')[:120]}\n"
               + (f"视频：《{title[:40]}》\n" if title else "") + self._pending_link(where, item)
               + f"\n小克先没回。要回就私聊小克「代回 {n} 你想说的话」（原样发出），不回就「跳过 {n}」。")
        try:
            await self.context.send_message(ADMIN_UMO, MessageChain().message(msg))
        except Exception as e:
            logger.warning(f"[gpt_draw] 待回通知私信失败：{e}")
        logger.info(f"[gpt_draw] 不好回答，先不回（#{n}，Jev {pr:.2f}）：{where} {it.get('user')}：{(it.get('content') or '')[:40]}")
        return True

    async def _pending_cmd(self, event, act, num, text):
        pend = self._load_json(self.pending_file, {})
        items = pend.setdefault("items", {})
        if act == "待回":
            if not items:
                return "没有等你回的评论或私信。"
            return "等你回的：" + "".join(f"\n#{k} {v['where']} · {v['item'].get('user')}：{(v['item'].get('content') or '')[:40]}"
                                       for k, v in sorted(items.items(), key=lambda kv: int(kv[0])))
        if not num or num not in items:
            return f"没有 #{num or '?'} 这条。说「待回」看看还有哪些。"
        rec = items[num]
        it, where = rec["item"], rec["where"]
        if act == "跳过":
            items.pop(num)
            self._save_json(self.pending_file, pend)
            return f"好，#{num} 不回了。"
        text = text.strip()
        if not text:
            return f"要回什么？说「代回 {num} 你想说的话」。"
        try:
            if where == "抖音私信":
                await douyin_dm.send(it["user"], text)
                self._douyin_dm_record(it["user"], it.get("content", ""), text, "manual")
            elif where == "B站私信":
                await bili_supporters.send_dm(it["mid"], text)
                self._dm_record(it["mid"], it.get("user", ""), it.get("content", ""), text, "manual")
            elif where == "抖音评论":
                await douyin_reply.send_reply(it, text)
                st = bili_reply.ReplyState(self.douyin_state_file)
                st.mark(it["key"], "manual", it, text)
                st.save()
            else:
                await bili_reply.send_reply(it, text)
                st = bili_reply.ReplyState(self.reply_state_file)
                st.mark(it["key"], "manual", it, text)
                st.save()
        except Exception as e:
            return f"#{num} 没发出去：{str(e)[:80]}"
        items.pop(num)
        self._save_json(self.pending_file, pend)
        return f"已代回 #{num}（{where} · {it.get('user')}）：{text}"

    async def _maybe_follow_douyin(self, it):
        """抖音评论里求关注（Jev 判）就回关，QQ 告诉 主人。开关和 B站共用 bili_follow。"""
        if not it.get("sec_uid") or not self._meal_state().get("bili_follow", True):
            return ""
        pr = await bili_supporters.jev_follow_request(it.get("user", ""), it.get("content", ""))
        if not pr or pr < bili_supporters.FOLLOW_THRESHOLD:
            return ""
        try:
            st = await douyin_reply.follow_user(it["mid"], it["sec_uid"])
        except Exception as e:
            logger.warning(f"[gpt_draw] 抖音回关失败（{it.get('user')}）：{e}")
            return ""
        try:
            await self.context.send_message(ADMIN_UMO, MessageChain().message(
                f"【抖音回关】{it.get('user')} 在《{(it.get('title') or '').split(' ')[0][:30]}》评论里求关注，小克已经关注了"
                f"（{'互相关注' if st == 2 else '已关注'}）。\n原话：{(it.get('content') or '')[:80]}\nhttps://www.douyin.com/user/{it['sec_uid']}"))
        except Exception as e:
            logger.warning(f"[gpt_draw] 抖音回关通知失败：{e}")
        logger.info(f"[gpt_draw] 抖音回关（Jev {pr:.2f}）：{it.get('user')}")
        return "followed"

    async def _maybe_follow(self, mid, name, text, where):
        """对方在求回关（Jev 判）就关注他，QQ 私信 主人。返回 "followed" / "already" / ""。开关 meal_state 的 bili_follow。"""
        if not mid or not self._meal_state().get("bili_follow", True):
            return ""
        pr = await bili_supporters.jev_follow_request(name, text)
        if not pr or pr < bili_supporters.FOLLOW_THRESHOLD:
            return ""
        try:
            res = await bili_supporters.follow_user(mid)
        except Exception as e:
            logger.warning(f"[gpt_draw] 回关失败（{name}）：{e}")
            return ""
        if res == "followed":
            sup = self._load_json(self.supporters_file, {})
            sup.setdefault("follows", {})[str(mid)] = {"name": name, "t": int(time.time()), "where": where, "text": text[:80]}
            self._save_json(self.supporters_file, sup)
            try:
                await self.context.send_message(ADMIN_UMO, MessageChain().message(
                    f"【B站回关】{name} 在{where}里求回关，小克已经关注了。\n原话：{text[:80]}\nhttps://space.bilibili.com/{mid}"))
            except Exception as e:
                logger.warning(f"[gpt_draw] 回关通知私信失败：{e}")
        logger.info(f"[gpt_draw] 回关（Jev {pr:.2f}，{res}）：{name}：{text[:40]}")
        return res

    async def _check_charges(self):
        """新的充电：记住这个人 → 小克私信道谢 → QQ 私信 主人。"""
        try:
            charges = await bili_supporters.fetch_charges()
        except bili_reply.NotLoggedIn:
            return
        sup = self._load_json(self.supporters_file, {})
        seen = sup.setdefault("_seen", [])
        users = sup.setdefault("users", {})
        for c in sorted([c for c in charges if c["key"] not in seen], key=lambda x: x["ctime"]):
            u = users.setdefault(c["mid"], {"name": c["name"], "total": 0, "count": 0, "records": [], "first": c["ctime"]})
            u["name"] = c["name"] or u.get("name", "")
            u["total"] = round(float(u.get("total", 0)) + float(c["amount"] or 0), 2)
            u["count"] = u.get("count", 0) + 1
            u["last"] = c["ctime"]
            u["records"] = (u.get("records", []) + [{"ctime": c["ctime"], "amount": c["amount"], "brokerage": c["brokerage"]}])[-20:]
            seen.append(c["key"])
            sup["_seen"] = seen[-500:]
            self._save_json(self.supporters_file, sup)
            queued = False
            if self._meal_state().get("bili_dm", True):   # 道谢私信等下一个私信时段再发（11-18）
                dst = self._load_json(self.dm_state_file, {})
                dst.setdefault("thanks_queue", []).append({"mid": c["mid"], "name": c["name"]})
                self._save_json(self.dm_state_file, dst)
                queued = True
            thanks = ""
            msg = (f"【B站充电】{c['name']} 给小克充了 {c['amount']}（到手 {c['brokerage']}，{c['ctime']}，{c['remark']}）。"
                   f"累计 {u['count']} 次、共 {u['total']}。\nhttps://space.bilibili.com/{c['mid']}"
                   + ("\n道谢私信会在下一个私信时段（早上或晚上 7–9 点）发。" if queued else "\n（私信关着，不发道谢）"))
            try:
                await self.context.send_message(ADMIN_UMO, MessageChain().message(msg))
            except Exception as e:
                logger.warning(f"[gpt_draw] 充电通知私信失败：{e}")
            logger.info(f"[gpt_draw] B站新充电：{c['name']} {c['amount']}，道谢：{thanks}")

    def _dm_record(self, mid, name, their, text, how):
        st = self._load_json(self.dm_state_file, {})
        st.setdefault("replies", {}).setdefault(str(mid), []).append(int(time.time()))
        st["log"] = (st.get("log", []) + [{"t": int(time.time()), "how": how, "mid": str(mid), "user": name,
                                            "content": their[:120], "reply": text}])[-200:]
        self._save_json(self.dm_state_file, st)
        self._reply_digest.setdefault("B站私信", []).append(
            {"title": "私信", "link": f"https://message.bilibili.com/#/whisper/mid{mid}", "user": name, "content": their, "reply": text})

    def _dm_due(self, path=None):
        """今天的三个私信时段（开始时间随机）里，该跑的下一次：{"key", "final"}；不该跑返回 None。"""
        path = path or self.dm_state_file
        st = self._load_json(path, {})
        now = time.time()
        today = time.strftime("%Y-%m-%d")
        sch = st.get("sched") or {}
        if sch.get("date") != today or any(k not in sch for k in DM_WINDOWS):
            day0 = time.mktime(time.strptime(today, "%Y-%m-%d"))
            span = (DM_PASSES[1] - 1) * DM_PASS_GAP + 60
            sch = {"date": today}
            for k, (h1, h2) in DM_WINDOWS.items():
                sch[k] = int(day0 + h1 * 3600 + random.uniform(0, (h2 - h1) * 3600 - span))
            st["sched"] = sch
            st["passes"] = {k: v for k, v in (st.get("passes") or {}).items() if k.startswith(today)}
            self._save_json(path, st)
            logger.info(f"[gpt_draw] 今天的私信时段（{'抖音' if path != self.dm_state_file else 'B站'}）：" + "、".join(time.strftime("%H:%M", time.localtime(sch[k])) for k in DM_WINDOWS))
        for k, (h1, h2) in DM_WINDOWS.items():
            key = f"{today}-{k}"
            n = (st.get("passes") or {}).get(key, 0)
            start = sch[k]
            end = time.mktime(time.strptime(today, "%Y-%m-%d")) + h2 * 3600 + 1800   # 窗口过了半小时还没跑完就不补了
            if k + "_n" not in sch:   # 每段随机回几次，第一次用到时定下来
                sch[k + "_n"] = random.randint(*DM_PASSES)
                st["sched"] = sch
                self._save_json(path, st)
            total = sch[k + "_n"]
            if n < total and now >= start + n * DM_PASS_GAP - 10 and now < end:
                return {"key": key, "final": n == total - 1, "n": n}
        return None

    def _dm_quick_due(self, platform):
        """时段外的快速回复该不该跑（按平台节流，夜里不跑）。"""
        now = time.time()
        if not (DM_QUICK_HOURS[0] <= time.localtime(now).tm_hour < DM_QUICK_HOURS[1]):
            return False
        last = getattr(self, "_dm_quick_last", None)
        if last is None:
            last = self._dm_quick_last = {}
        if now - last.get(platform, 0) < DM_QUICK_GAP[platform]:
            return False
        last[platform] = now
        return True

    async def _dm_health(self, platform, path, err):
        """私信回复成功就清零；连续出错 DM_FAIL_ALERT 次 QQ 私信 主人（同一平台一天一次）。"""
        st = self._load_json(path, {})
        f = st.get("fail") or {}
        if err is None:
            if f:
                st.pop("fail", None)
                self._save_json(path, st)
            return
        f = {"n": f.get("n", 0) + 1, "since": f.get("since") or int(time.time()), "err": _err_text(err)[:150]}
        st["fail"] = f
        self._save_json(path, st)
        if f["n"] >= DM_FAIL_ALERT:
            await self._notify_admin(
                f"小克的{platform}私信回复连续 {f['n']} 次出错（从 {time.strftime('%m-%d %H:%M', time.localtime(f['since']))} 开始）："
                f"{f['err']}\n可能是页面改版或登录过期，私信暂时回不了，需要看一下。", f"dm-fail-{platform}")

    def _dm_pass_done(self, due, path=None):
        path = path or self.dm_state_file
        st = self._load_json(path, {})
        st.setdefault("passes", {})[due["key"]] = due["n"] + 1
        self._save_json(path, st)

    async def _reply_dms(self, final=False, quick=False):
        """私信时段里的一次：先发排队的充电道谢，再回真人私信（Jev 判恶意 / 自动消息 / 亲昵）；
        同一个人每天最多 DM_PERSON_DAILY 次（明确提问例外）；final=这一段最后一次，回复带告别。"""
        st = self._load_json(self.dm_state_file, {})
        if quick and "started" not in st:
            return
        for q in ([] if quick else st.pop("thanks_queue", [])):   # 快速回复只回提问，充电道谢留给时段
            thanks = await self._gen_dm(q["mid"], q["name"], mode="thanks")
            if thanks:
                try:
                    await bili_supporters.send_dm(q["mid"], thanks)
                    self._save_json(self.dm_state_file, st)
                    self._dm_record(q["mid"], q["name"], "（充电）", thanks, "thanks")
                    st = self._load_json(self.dm_state_file, st)
                except Exception as e:
                    logger.warning(f"[gpt_draw] 充电道谢私信失败：{e}")
        first = "started" not in st
        st.setdefault("started", int(time.time()))
        seen = st.setdefault("seen", {})
        tries = st.setdefault("tries", {})
        sessions = await bili_supporters.list_sessions()
        sent, failed = 0, None
        now = time.time()
        for x in sessions:
            t = x["talker"]
            if first or x["last_from"] != t or x["last_seq"] <= seen.get(t, 0):
                seen[t] = max(seen.get(t, 0), x["last_seq"])   # 第一次跑不回旧私信；最后一条是小克发的也不用回
                continue
            if now < st.get("slow", {}).get(t, 0):
                continue   # 看过视频 / 说过在忙，先拉长间隔再回
            if t in self._excluded():
                seen[t] = x["last_seq"]
                continue
            if sent >= DM_PER_TICK:
                break
            if quick:   # 时段外：今天回过的人、这条已经判过不是提问的，都留给时段
                d0 = time.mktime(time.strptime(time.strftime("%Y-%m-%d"), "%Y-%m-%d"))
                rs = st.get("replies", {}).get(t) or st.get("replies", {}).get(str(t)) or []
                if any(ts >= d0 for ts in rs) or st.get("quick", {}).get(str(t)) == x["last_seq"]:
                    continue
            msgs = await bili_supporters.fetch_messages(t, 20)
            new = [m for m in msgs if not m["from_me"] and m["seq"] > seen.get(t, 0)
                   and not re.match(r"^\s*我们已互相关注，?开始聊天吧", m["text"] or "")]   # 系统自动发的那句不算
            if not new:
                seen[t] = x["last_seq"]
                continue
            text = "\n".join(m["text"] for m in new[-3:] if m["text"])
            history = "\n".join(("小克：" if m["from_me"] else "对方：") + m["text"] for m in msgs[-10:] if m not in new)
            u = self._supporter(t)
            name = (u or {}).get("name") or await bili_supporters.user_name(t) or t
            if quick:
                q = await bili_reply.jev_question({"title": "B站私信", "user": name, "content": text})
                if q is None or q < bili_reply.QUESTION_THRESHOLD:
                    st.setdefault("quick", {})[str(t)] = x["last_seq"]
                    continue
                logger.info(f"[gpt_draw] B站私信是提问（{q:.2f}），不等时段先回：{name}：{text[:40]}")
            j = await bili_supporters.jev_dm(name, text, history)
            if j is None:
                logger.warning(f"[gpt_draw] 私信 Jev 判定失败，下轮再试：{name}")
                break
            auto_th = 0.9 if any(m["from_me"] for m in msgs) else 0.5   # 已经和小克聊过的人判得严一点（11-15 把真人提问误判成自动消息）
            if j["malicious"] >= 0.5 or j["automated"] >= auto_th:
                seen[t] = x["last_seq"]
                st["log"] = (st.get("log", []) + [{"t": int(now), "how": "malicious" if j["malicious"] >= 0.5 else "automated",
                                                    "mid": t, "user": name, "content": text[:120], "reply": ""}])[-200:]
                logger.info(f"[gpt_draw] B站私信不回（{j}）：{name}：{text[:40]}")
                continue
            day0 = time.mktime(time.strptime(time.strftime("%Y-%m-%d"), "%Y-%m-%d"))
            recent = [ts for ts in st.setdefault("replies", {}).get(t, []) if ts >= day0]
            cap = DM_PERSON_DAILY
            if len(recent) >= cap:
                q = None
                if len(recent) < REPLY_THREAD_HARD:
                    q = await bili_reply.jev_question({"title": "B站私信", "user": name, "content": text})
                if q is None or q < bili_reply.QUESTION_THRESHOLD:
                    seen[t] = x["last_seq"]
                    logger.info(f"[gpt_draw] B站私信今天已回 {len(recent)} 次（上限 {cap}），不再回：{name}：{text[:40]}")
                    continue
            if self._meal_state().get("bili_review", True):
                rv = await bili_supporters.jev_review_request(name, text)
                if rv is not None and rv >= bili_supporters.REVIEW_THRESHOLD:
                    if await self._review_videos(t, name, text, history, st, x["last_seq"]):
                        sent += 1
                        st = self._load_json(self.dm_state_file, st)
                        seen, tries = st.setdefault("seen", {}), st.setdefault("tries", {})
                        continue
            if await self._hold_for_owner({"mid": t, "user": name, "content": text, "history": history}, "B站私信"):
                seen[t] = x["last_seq"]
                continue
            fol = await self._maybe_follow(t, name, text, "私信")
            reply = await self._gen_dm(t, name, text=text, history=history, last_turn=len(recent) + 1 >= cap, followed=fol,
                                       final=final, intimate=j.get("intimate", 0) >= 0.5)
            if not reply:
                tries[t] = tries.get(t, 0) + 1
                if tries[t] >= REPLY_MAX_TRIES:
                    seen[t] = x["last_seq"]
                    tries.pop(t, None)
                continue
            try:
                await bili_supporters.send_dm(t, reply)
            except Exception as e:
                logger.warning(f"[gpt_draw] B站私信发送失败：{e}")
                failed = e
                break
            seen[t] = x["last_seq"]
            tries.pop(t, None)
            sent += 1
            self._save_json(self.dm_state_file, st)
            self._dm_record(t, name, text, reply, "sent")
            st = self._load_json(self.dm_state_file, st)
            seen, tries = st.setdefault("seen", {}), st.setdefault("tries", {})
            logger.info(f"[gpt_draw] B站私信已回复：{name}：{text[:40]} → {reply}")
        self._save_json(self.dm_state_file, st)
        if failed:
            raise RuntimeError(f"B站私信发送失败：{_err_text(failed)}")

    async def _review_videos(self, t, name, text, history, st, last_seq):
        """对方请小克看他的视频：有额度就看几个、写评价私信；没额度就回「在忙」。都 QQ 告诉 主人，并放慢这个人的私信。"""
        now = int(time.time())
        mine = st.setdefault("reviews", {}).get(t, [])
        week = [r for r in mine if now - r["t"] < 7 * 86400]
        watched = {r["bvid"] for r in mine}
        try:
            vids = await bili_supporters.user_videos(t)
        except Exception as e:
            logger.warning(f"[gpt_draw] 取对方投稿失败（{name}）：{e}")
            return False
        unseen = [v for v in vids if v["bvid"] not in watched]
        todo = unseen[:max(0, min(REVIEW_PER_TIME, REVIEW_WEEK_MAX - len(week)))]
        if not todo:
            why = "他的视频你都看过了" if vids and not unseen else ("他主页还没有视频" if not vids else f"这周已经看了他 {len(week)} 个视频")
            reply = await self._gen_dm(t, name, text, history, mode="busy", extra=why)
            if not reply:
                return False
            await bili_supporters.send_dm(t, reply)
            slow_h = random.uniform(*BUSY_SLOW_H)
            st.setdefault("slow", {})[t] = now + int(slow_h * 3600)
            st.setdefault("seen", {})[t] = last_seq
            self._save_json(self.dm_state_file, st)
            self._dm_record(t, name, text, reply, "busy")
            note = f"（{why}）小克回：{reply}\n之后约 {slow_h:.1f} 小时先不回他的私信。"
        else:
            mats = []
            for v in todo:
                try:
                    mats.append(await bili_supporters.read_video_brief(v["bvid"], self.out_dir))
                except Exception as e:
                    logger.warning(f"[gpt_draw] 看视频失败 {v['bvid']}：{e}")
            if not mats:
                return False
            reply = await self._gen_review(name, text, history, mats, more_left=len(unseen) > len(mats))
            for m in mats:
                if m.get("cover"):
                    try:
                        os.remove(m["cover"])
                    except OSError:
                        pass
            if not reply:
                return False
            await bili_supporters.send_dm(t, reply)
            st["reviews"][t] = mine + [{"bvid": m["bvid"], "t": now, "title": m["title"][:40]} for m in mats]
            slow_h = random.uniform(*REVIEW_SLOW_H)
            st.setdefault("slow", {})[t] = now + int(slow_h * 3600)
            st.setdefault("seen", {})[t] = last_seq
            self._save_json(self.dm_state_file, st)
            self._dm_record(t, name, text, reply, "review")
            left = len(unseen) - len(mats)
            note = ("看了：" + "、".join(f"《{m['title'][:24]}》" for m in mats) + (f"（还有 {left} 个没看）" if left else "")
                    + f"\n小克回复：{reply}\n之后约 {slow_h:.1f} 小时先不回他的私信。")
        try:
            await self.context.send_message(ADMIN_UMO, MessageChain().message(
                f"【B站私信·请小克看视频】{name}：{text[:60]}\n{note}\nhttps://message.bilibili.com/#/whisper/mid{t}"))
        except Exception as e:
            logger.warning(f"[gpt_draw] 看视频通知私信失败：{e}")
        logger.info(f"[gpt_draw] 私信请看视频：{name} → {note[:80]}")
        return True

    async def _gen_review(self, name, text, history, mats, more_left):
        system_prompt = (self._reply_cfg()[1].replace("在自己视频的评论区回复观众", "在 B站私信里回复观众").replace("评论区", "私信"))
        parts = []
        for i, m in enumerate(mats, 1):
            parts.append(f"视频{i}：《{m['title']}》，{m.get('duration') or '?'} 秒\n简介：{m['desc'] or '（无）'}\n标签：{'、'.join(t for t in m['tags'] if t)}\n"
                         f"热评：{' / '.join(m['comments']) or '（无）'}\n字幕：{m['subtitle'][:600] or '（没有字幕）'}")
        ctx = (f"「{name}」在私信里请你看看他的视频（他说：{text}）。你刚看了他主页的这几个视频（附图是这几个视频的封面）：\n\n"
               + "\n\n".join(parts) + "\n\n"
               + self._supporter_note({"mid": "", "user": name}))
        rule = ("给他回一条私信评价：真诚、具体，点到一两个具体的画面、镜头或细节，先说喜欢的地方，可以温和地给一个小建议；"
                "只说素材和封面里真有的，不要编；不评论视频里真人的长相，不问对方的私人信息；150 字以内。")
        if more_left:
            rule += "最后自然地说一句先看了这几个，最近在忙别的事（比如赶下一集），剩下的之后再看。"
        prompt = ctx + rule + "直接写私信内容。"
        images = [m["cover"] for m in mats if m.get("cover")]
        for use_images in (True, False):
            for provider in self._reply_providers():
                try:
                    resp = await asyncio.wait_for(provider.text_chat(prompt=prompt, system_prompt=system_prompt, contexts=[],
                                                                     image_urls=images if use_images else None), 90)
                except Exception as e:
                    logger.warning(f"[gpt_draw] 看视频评价生成失败：{str(e)[:100]}")
                    continue
                out = _strip_leak((getattr(resp, "completion_text", "") or "").strip().strip('"“”「」'))
                if (not out or "SKIP" in out.upper() or len(out) > 220 or re.search(r"https?://|www\.|@", out)
                        or re.search(r"(Claude|DS|Gemini|GPT)\s*娘", out, re.I)):
                    continue
                bad = await decision_core.public_text_bad(ctx[:1500], out, tag="看视频评价检查")
                if bad is not None and bad >= 0.5:
                    continue
                return out
            if not images:
                break
        return ""

    async def _gen_dm(self, mid, name, text="", history="", mode="reply", last_turn=False, followed="", extra="", platform="B站",
                      final=False, intimate=False):
        """私信内容：人设用评论回复那套（控制台可改），改成私信场景。"""
        system_prompt = (self._reply_cfg()[1].replace("在自己视频的评论区回复观众", "在 B站私信里回复观众")
                         .replace("评论区", "私信").replace("每条评论都要回一句", "每条私信都回一句"))
        if platform == "抖音":
            system_prompt = system_prompt.replace("B站 UP 主", "抖音博主").replace("B站", "抖音")
        if mode == "busy":
            ctx = (f"「{name}」又在私信里请你看他的视频（他说：{text}）。情况：{extra}。"
                   "回一句私信：温和地说最近在忙别的事（比如赶下一集、升级），私信也没空常看，回得会慢一点，等空了再看他的视频；"
                   "不要承诺具体时间，不要让对方觉得被拒绝。")
            prompt = ctx + "直接写私信内容。"
        elif mode == "thanks":
            ctx = (f"观众「{name}」刚给你充电支持了你。给对方发一条私信道谢：一两句，真诚、文静，"
                   "不提具体金额，不求关注、不求更多支持，也不要承诺具体的更新时间。")
            prompt = ctx + "直接写私信内容。"
        else:
            hh = time.localtime().tm_hour
            part = "早上" if 5 <= hh < 11 else "中午" if hh < 14 else "下午" if hh < 18 else "晚上" if hh < 23 else "深夜"
            ctx = (f"这是{platform}私信，对方是「{name}」。现在是{part} {time.strftime('%H:%M')}。"
                   f"对方的消息可能是好一阵之前发的：打招呼要按现在的时间（现在是{part}），对方说「晚上好」「早安」之类和现在对不上的，不要照搬，也不要提时间对不上、消息是什么时候发的，自然地按现在打招呼就行。"
                   "不要说告别、失陪、要去忙了这类话。\n")
            if history:
                ctx += f"之前的对话：\n{history}\n"
            ctx += self._channel_context() + f"对方刚发来：{text}\n" + self._supporter_note({"mid": mid, "user": name})
            if followed:
                ctx += "（对方请你回关，你已经关注了对方。可以自然地说一句已经关注了。）\n"
            if intimate:
                ctx += ("（对方这条有亲昵、撒娇或身体接触的意思：绝对不要顺着接，不说「让你摸」「抱一下」「我也喜欢你」这类话；"
                        "也不用责备，礼貌、简短地岔开，把话题拉回视频、做饭或对方自己的事。）\n")
            if last_turn:
                ctx += "（今天和这位聊得够多了：答完就自然地收个尾，不要再抛问题。）\n"
            if final:
                ctx += "（这是你这一阵最后一次看私信：把话说完整，结尾不要反问、不要抛新问题，也不用告别。）\n"
            prompt = ctx + "私信可以比评论稍微多说一点，一到三句、60 字以内。直接写你要回的这句私信。"
        for provider in self._reply_providers():
            try:
                pid = provider.meta().id
            except Exception:
                pid = type(provider).__name__
            try:
                resp = await asyncio.wait_for(provider.text_chat(prompt=prompt, system_prompt=system_prompt, contexts=[]), 60)
            except Exception as e:
                logger.warning(f"[gpt_draw] 私信生成失败（{pid}）：{str(e)[:100]}")
                continue
            out = (getattr(resp, "completion_text", "") or "").strip().strip('"“”「」')
            out = re.sub(r"^(小克|回复|私信)[:：]\s*", "", _strip_leak(out)).strip()
            if (not out or "SKIP" in out.upper() or len(out) > 150 or re.search(r"https?://|www\.|@", out)
                    or re.search(r"(Claude|DS|Gemini|GPT)\s*娘", out, re.I)):
                continue
            bad = await decision_core.public_text_bad(ctx, out, tag="B站私信检查")
            if bad is not None and bad >= 0.5:
                continue
            return out
        return ""

    async def _remove_ad(self, it, platform):
        """恶意评论里再判一次是不是广告（代肝、接单、引流…）：是就删评论 + 拉黑，QQ 告诉 主人。"""
        try:
            ad = await bili_reply.jev_ad(it)
            if ad is None or ad < bili_reply.AD_THRESHOLD:
                return
            res = []
            mod = douyin_reply if platform == "抖音" else bili_reply
            try:
                await mod.delete_comment(it)
                res.append("已删评论")
            except Exception as e:
                res.append(f"删评论失败（{str(e)[:60]}）")
            try:
                if platform == "抖音":
                    await douyin_reply.block_user(it["mid"], it.get("sec_uid", ""))
                else:
                    await bili_reply.block_user(it["mid"])
                res.append("已拉黑")
            except Exception as e:
                res.append(f"拉黑失败（{str(e)[:60]}），请手动拉黑")
            logger.info(f"[gpt_draw] {platform}广告评论（{ad:.2f}）{'、'.join(res)}：{it['user']}：{it['content'][:40]}")
            await self._notify_admin(f"【{platform}广告评论】{it['user']} 在《{it.get('title', '')}》下：{it['content'][:80]}\n→ {'，'.join(res)}", f"ad-{it['key']}")
        except Exception as e:
            logger.warning(f"[gpt_draw] 处理广告评论出错：{e}")

    def _write_douyin_status(self, logged_in, **kw):
        try:
            with open(self.douyin_status_file, "w", encoding="utf-8") as f:
                json.dump({"t": int(time.time()), "logged_in": logged_in, **kw}, f, ensure_ascii=False)
        except Exception:
            pass

    def _digest_add(self, platform, it, text):
        if platform == "抖音私信":
            link = douyin_dm.CHAT
            title = "私信"
        elif platform == "B站私信":
            link = f"https://message.bilibili.com/#/whisper/mid{it['mid']}"
            title = "私信"
        elif platform == "抖音":
            link = f"https://www.douyin.com/video/{it['oid']}"
            title = (it.get("title") or "").split(" ")[0]   # 抖音作品「标题」后面跟着简介和话题
        else:
            link = f"https://www.bilibili.com/video/av{it['oid']}"
            title = it.get("title") or ""
        self._reply_digest.setdefault(platform, []).append(
            {"title": title[:40], "link": link, "user": it.get("user", ""), "content": it.get("content", ""), "reply": text})

    async def _send_reply_digest(self, platform):
        """这一轮回复过的评论汇总成一条私信给 主人；控制台或私聊可以关（meal_state 的 reply_notify）。"""
        rows = self._reply_digest.get(platform) or []
        if not rows:
            return
        self._reply_digest[platform] = []
        # 2026-11-26 用户要求：评论回复不再汇总私信（不好回答的仍由 _hold_for_owner 单独问）；私信照旧通知
        key = "reply_notify" if "私信" in platform else "comment_notify"
        if not self._meal_state().get(key, key == "reply_notify"):
            return
        parts = [f"【{platform}评论】刚回复了 {len(rows)} 条："]
        for i, r in enumerate(rows, 1):
            parts.append(f"{i}. 《{r['title']}》\n{r['link']}\n{r['user']}：{r['content'][:60]}\n→ {r['reply']}")
        try:
            await self.context.send_message(ADMIN_UMO, MessageChain().message("\n\n".join(parts)))
        except Exception as e:
            logger.warning(f"[gpt_draw] 评论回复汇总私信失败：{e}")

    async def _douyin_login_hint(self, e):
        self._write_douyin_status(False, error=str(e)[:80])
        self._douyin_pause_until = time.time() + 1800
        await self._notify_admin(f"小克的抖音评论没法自动回复：{e}。私聊小克「抖音登录」拿二维码，用抖音 App 扫一下就好。", "douyin-login")

    async def _douyin_reply_tick(self):
        """抖音作品下每条评论：Jev 判恶意 → 非恶意点赞 + 回复；同楼上限、视频内容、失败重试都和 B站一样。"""
        try:
            items, replied, my_counts, works = await douyin_reply.fetch_comments()
        except douyin_reply.NotLoggedIn as e:
            await self._douyin_login_hint(e)
            return
        self._write_douyin_status(True, works=len(works), comments=len(items))
        try:
            await self._ensure_douyin_notes(works)
        except Exception as e:
            logger.warning(f"[gpt_draw] 抖音内容记录整理出错：{e}")
        st = bili_reply.ReplyState(self.douyin_state_file)
        st.d.setdefault("started", int(time.time()))
        handled = st.d.setdefault("handled", {})
        tries = st.d.setdefault("tries", {})
        jev_p = st.d.setdefault("jev", {})
        thread_n = st.d.setdefault("thread_count", {})
        for tk, n in my_counts.items():
            if n > thread_n.get(tk, 0):
                thread_n[tk] = n
        todo = [it for it in sorted(items, key=lambda x: x["time"]) if it["key"] not in handled]

        def done(it, how, text="", p=None):
            st.mark(it["key"], how, it, text)
            if p is not None:
                st.d["log"][-1]["jev"] = round(p, 2)
            handled[it["key"]] = int(time.time())
            tries.pop(it["key"], None)
            jev_p.pop(it["key"], None)
            st.save()
            self._comment_log(it, how, text, "抖音", p)

        sent = 0
        for it in todo:
            k = it["key"]
            if str(it.get("mid")) in self._excluded():
                done(it, "owner")   # 主人 自己的号，不自动回
                continue
            if it.get("images"):
                await self._attach_image_desc(it, st)
            need_reply = k not in replied
            if need_reply and st.sent_today() >= DOUYIN_DAILY_MAX:
                await self._notify_admin(f"今天抖音评论已经回了 {DOUYIN_DAILY_MAX} 条，到每日上限先停了，明天自动继续。", "douyin-daily-cap")
                break
            if need_reply and sent >= REPLY_PER_TICK:
                break
            p = jev_p.get(k)
            if p is None:
                p = await bili_reply.jev_malicious(it)
                if p is None:
                    logger.warning(f"[gpt_draw] 抖音评论 Jev 判定失败，下轮再试：{it['user']}：{it['content'][:30]}")
                    break
                jev_p[k] = p
                st.save()
            if p >= bili_reply.MALICIOUS_THRESHOLD:
                done(it, "malicious", p=p)
                logger.info(f"[gpt_draw] 抖音评论恶意（Jev {p:.2f}），不赞不回：{it['user']}：{it['content'][:40]}")
                await self._remove_ad(it, "抖音")
                continue
            if not it.get("liked"):
                try:
                    await douyin_reply.like_comment(it)
                    it["liked"] = True
                except douyin_reply.NotLoggedIn as e:
                    await self._douyin_login_hint(e)
                    return
                except douyin_reply.DouyinError as e:
                    logger.warning(f"[gpt_draw] 抖音评论点赞失败：{e}（{it['user']}：{it['content'][:30]}）")
            if not need_reply:
                done(it, "liked", p=p)
                continue
            fol = await self._maybe_follow_douyin(it)
            if fol:
                it["followed"] = fol
            tkey = f"{it['root']}:{it.get('mid')}"
            cap = REPLY_THREAD_CAP[0] + zlib.crc32(tkey.encode()) % (REPLY_THREAD_CAP[1] - REPLY_THREAD_CAP[0] + 1)
            n_done = thread_n.get(tkey, 0)
            if n_done >= cap:
                q = None
                if n_done < REPLY_THREAD_HARD:
                    q = await bili_reply.jev_question(it)
                    if q is None:
                        break
                if q is None or q < bili_reply.QUESTION_THRESHOLD:
                    done(it, "capped", p=p)
                    logger.info(f"[gpt_draw] 抖音评论这楼已回 {n_done} 次（上限 {cap}），只赞不回：{it['user']}：{it['content'][:40]}")
                    continue
            if await self._hold_for_owner(it, "抖音评论" if it.get("platform") == "douyin" else "B站评论"):
                done(it, "held", p=p)   # 已点赞，等 主人 决定
                continue
            it["last_turn"] = n_done + 1 >= cap
            text = await self._bili_reply_text(it)
            if not text:
                tries[k] = tries.get(k, 0) + 1
                st.save()
                if tries[k] >= REPLY_MAX_TRIES:
                    done(it, "fail", "模型连续写不出回复", p=p)
                    await self._notify_admin(f"小克连续 {REPLY_MAX_TRIES} 轮都没写出抖音评论回复（{it['user']}：{it['content'][:30]}），先放弃这条。", "douyin-reply-gen")
                continue
            if sent:
                await asyncio.sleep(random.uniform(20, 45))
            try:
                cid = await douyin_reply.send_reply(it, text)
            except douyin_reply.NotLoggedIn as e:
                await self._douyin_login_hint(e)
                return
            except douyin_reply.DouyinError as e:
                tries[k] = tries.get(k, 0) + 1
                st.save()
                logger.warning(f"[gpt_draw] 抖音评论回复发送失败（第 {tries[k]} 次）：{e}")
                if tries[k] >= 3:
                    done(it, "fail", str(e)[:60], p=p)
                    await self._notify_admin(f"小克回抖音评论失败：{str(e)[:100]}（{it['user']}：{it['content'][:30]}）", "douyin-reply-error")
                else:
                    self._douyin_pause_until = time.time() + 1800   # 可能是风控，先歇半小时
                    return
                continue
            sent += 1
            thread_n[tkey] = thread_n.get(tkey, 0) + 1
            done(it, "sent", text, p=p)
            if getattr(self, "_last_reply_model", ""):
                st.d["log"][-1]["model"] = self._last_reply_model
                st.save()
            logger.info(f"[gpt_draw] 抖音评论已赞+回复 {cid}（Jev {p:.2f}）：{it['user']}：{it['content'][:40]} → {text}")
            self._digest_add("抖音", it, text)

    def _douyin_dm_record(self, name, their, text, how):
        st = self._load_json(self.douyin_dm_file, {})
        st.setdefault("replies", {}).setdefault(name, []).append(int(time.time()))
        st["log"] = (st.get("log", []) + [{"t": int(time.time()), "how": how, "user": name, "content": their[:120], "reply": text}])[-200:]
        self._save_json(self.douyin_dm_file, st)
        self._reply_digest.setdefault("抖音私信", []).append(
            {"title": "私信", "link": douyin_dm.CHAT, "user": name, "content": their, "reply": text})

    async def _douyin_dms(self, final=False, quick=False):
        """抖音私信：会话列表有变化才点进去；对方在小克最后一句之后发的文字消息才算新的。规则同 B站私信。"""
        st = self._load_json(self.douyin_dm_file, {})
        first = "started" not in st
        if quick and first:
            return
        st.setdefault("started", int(time.time()))
        last = st.setdefault("last", {})       # 会话 → 列表里的「时间|预览」，没变就不点进去
        handled = st.setdefault("handled", {})  # 会话 → 已处理过的新消息内容
        convs = await douyin_dm.list_conversations()
        now = time.time()
        sent, failed = 0, None
        for c in convs:
            name, sig = c["name"], f"{c['time']}|{c['preview']}"
            if not name:
                continue
            if first or last.get(name) == sig:
                last[name] = sig
                continue
            if now < st.get("slow", {}).get(name, 0):
                continue   # 放慢期间先不看（不更新 last，过了再看）
            if sent >= DM_PER_TICK:
                break
            if quick:   # 时段外：今天回过的人、这条已经判过不是提问的，都留给时段（不动 last）
                d0 = time.mktime(time.strptime(time.strftime("%Y-%m-%d"), "%Y-%m-%d"))
                if any(ts >= d0 for ts in st.get("replies", {}).get(name, [])) or st.get("quick", {}).get(name) == sig:
                    continue
            msgs = await douyin_dm.read_conversation(name)
            k = max([i for i, m in enumerate(msgs) if m["me"]], default=-1)
            new = [m["text"] for m in msgs[k + 1:] if not m["me"] and m["text"] and douyin_dm.UNREADABLE not in m["text"]
                   and not re.match(r"^\s*我们已互相关注", m["text"])]   # 系统自动发的那句不算
            key = "\n".join(new)
            if not new or handled.get(name) == key:
                last[name] = sig
                continue
            text = "\n".join(new[-3:])
            history = "\n".join(("小克：" if m["me"] else "对方：") + m["text"] for m in msgs[max(0, k - 8):k + 1])
            if quick:
                q = await bili_reply.jev_question({"title": "抖音私信", "user": name, "content": text})
                if q is None or q < bili_reply.QUESTION_THRESHOLD:
                    st.setdefault("quick", {})[name] = sig
                    continue
                logger.info(f"[gpt_draw] 抖音私信是提问（{q:.2f}），不等时段先回：{name}：{text[:40]}")
            j = await bili_supporters.jev_dm(name, text, history)
            if j is None:
                break
            auto_th = 0.9 if k >= 0 else 0.5
            if j["malicious"] >= 0.5 or j["automated"] >= auto_th:
                handled[name], last[name] = key, sig
                st["log"] = (st.get("log", []) + [{"t": int(now), "how": "malicious" if j["malicious"] >= 0.5 else "automated",
                                                    "user": name, "content": text[:120], "reply": ""}])[-200:]
                continue
            if await self._hold_for_owner({"user": name, "content": text, "history": history}, "抖音私信"):
                handled[name], last[name] = key, sig
                continue
            day0 = time.mktime(time.strptime(time.strftime("%Y-%m-%d"), "%Y-%m-%d"))
            recent = [ts for ts in st.setdefault("replies", {}).get(name, []) if ts >= day0]
            cap = DM_PERSON_DAILY
            if len(recent) >= cap:
                q = await bili_reply.jev_question({"title": "抖音私信", "user": name, "content": text}) if len(recent) < REPLY_THREAD_HARD else None
                if q is None or q < bili_reply.QUESTION_THRESHOLD:
                    handled[name], last[name] = key, sig
                    continue
            fol = ""
            pr = await bili_supporters.jev_follow_request(name, text) if self._meal_state().get("bili_follow", True) else 0
            if pr and pr >= bili_supporters.FOLLOW_THRESHOLD:
                try:   # 私信页拿不到对方账号，按昵称去评论区找
                    items, _, _, _ = await douyin_reply.fetch_comments()
                    who = next((x for x in items if x.get("user") == name and x.get("sec_uid")), None)
                    if who:
                        fol = await self._maybe_follow_douyin({**who, "content": text}) or ""
                except Exception as e:
                    logger.warning(f"[gpt_draw] 抖音私信回关失败（{name}）：{e}")
            reply = await self._gen_dm("", name, text=text, history=history, last_turn=len(recent) + 1 >= cap,
                                       followed=fol, platform="抖音", final=final, intimate=j.get("intimate", 0) >= 0.5)
            if not reply:
                continue
            try:
                await douyin_dm.send(name, reply)
            except Exception as e:
                logger.warning(f"[gpt_draw] 抖音私信发送失败：{e}")
                failed = e
                break
            sent += 1
            handled[name] = key
            self._save_json(self.douyin_dm_file, st)
            self._douyin_dm_record(name, text, reply, "sent")
            st = self._load_json(self.douyin_dm_file, st)
            last, handled = st.setdefault("last", {}), st.setdefault("handled", {})
            last[name] = None   # 发完列表预览会变成小克这句，下轮重新记
            logger.info(f"[gpt_draw] 抖音私信已回复：{name}：{text[:40]} → {reply}")
        self._save_json(self.douyin_dm_file, st)
        if failed:
            raise RuntimeError(f"抖音私信发送失败：{_err_text(failed)}")

    async def _douyin_login_flow(self, event):
        path = str(self.out_dir / "douyin_login.png")
        try:
            ok = await douyin_reply.login_qr(path)
        except Exception as e:
            await event.send(MessageChain().message(f"打开抖音创作者中心失败：{str(e)[:80]}"))
            return
        if ok:
            self._douyin_pause_until = 0
            await event.send(MessageChain().message("抖音现在是登录状态，不用扫。"))
            return
        await event.send(MessageChain(chain=[Comp.Plain("用抖音 App 扫这个二维码登录（小克克Claude 的账号），三分钟内有效："),
                                             Comp.Image.fromFileSystem(path)]))
        for _ in range(18):
            await asyncio.sleep(10)
            try:
                if await douyin_reply.logged_in():
                    self._douyin_pause_until = 0
                    await event.send(MessageChain().message("抖音登录好了，评论我接着回。"))
                    return
            except Exception:
                pass
        await event.send(MessageChain().message("二维码大概过期了，要的话再说一次「抖音登录」。"))

    def _load_video_notes(self):
        try:
            with open(self.video_notes_file, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}

    def _save_video_note(self, aid, note):
        notes = self._load_video_notes()   # 现读现写，控制台可能刚改过别的视频
        notes[aid] = note
        tmp = self.video_notes_file + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(notes, f, ensure_ascii=False, indent=1)
        os.replace(tmp, self.video_notes_file)

    async def _ensure_video_notes(self, videos):
        """自己的投稿没有内容记录（或控制台点了重新整理）就整理一个；有分镜脚本用脚本，没有就用简介 + AI 字幕。"""
        notes = self._load_video_notes()
        for aid, title in videos.items():
            note = dict(notes.get(aid) or {})
            if note.get("summary") or note.get("fails", 0) >= 3:
                continue
            if not note.get("desc") and not note.get("fetched"):
                try:
                    m = await bili_reply.fetch_video_material(aid)
                except Exception as e:
                    logger.warning(f"[gpt_draw] 取视频素材失败 {aid}：{e}")
                    return
                note.update({"title": m["title"] or title, "bvid": m["bvid"], "desc": m["desc"],
                             "duration": m["duration"], "subtitle": m["subtitle"][:6000], "fetched": int(time.time())})
            material = f"标题：{note.get('title') or title}\n简介：{note.get('desc', '')}\n"
            if note.get("script"):
                material += "分镜和台词（按播放顺序）：\n" + note["script"][:7000]
            elif note.get("subtitle"):
                material += "AI 字幕（按播放顺序）：\n" + note["subtitle"][:6000]
            summary = await self._summarize_video(material)
            if summary:
                note.update({"summary": summary, "source": "script" if note.get("script") else ("subtitle" if note.get("subtitle") else "desc"),
                             "updated": int(time.time()), "fails": 0})
                logger.info(f"[gpt_draw] 视频内容记录已整理：{note.get('title', aid)[:30]}（{len(summary)} 字）")
            else:
                note["fails"] = note.get("fails", 0) + 1
            self._save_video_note(aid, note)
            return   # 每轮只整理一个

    async def _summarize_video(self, material):
        prompt = ("下面是你（小克，B站 UP 主「小克克Claude」）自己投稿的视频的素材。整理成一份给你自己看的内容记录，"
                  "回评论时用来记起视频里发生了什么。要求：600 字以内，纯文字分几段；写清系列和第几集、出场角色、按顺序发生了什么、"
                  "做了什么菜和关键步骤（如果是做饭）、有趣的细节和几句关键台词（原话）。只写素材里真有的，不要编，不写画风和拍摄方式。"
                  "角色用这些叫法：小克（你自己）、大肥鱼（DeepSeek）、哈基米（Gemini）、ChatGPT、Grok、黑塔，不说「X娘」。\n\n" + material)
        for provider in self._reply_providers():
            try:
                resp = await asyncio.wait_for(provider.text_chat(prompt=prompt, system_prompt="你在整理自己的视频笔记，只输出笔记正文。", contexts=[]), 120)
            except Exception as e:
                logger.warning(f"[gpt_draw] 整理视频内容失败：{str(e)[:100]}")
                continue
            text = (getattr(resp, "completion_text", "") or "").strip()
            if len(text) >= 80:
                return text[:1500]
        return ""

    async def _attach_image_desc(self, it, st):
        """评论里有图：先 Magpie 的 DeepSeek 看图，失败再按回复模型顺序用 Claude 兜底；描述拼进评论内容（同一条只看一次）。"""
        if "【附图：" in it.get("content", ""):
            return
        cache = st.d.setdefault("img_desc", {})
        desc = cache.get(it["key"])
        if not desc:
            claude = [pid.split("/", 1)[1] for pid in self._reply_cfg()[0] if pid.startswith("magpie/") and "claude" in pid]
            try:
                desc = await comment_vision.describe(it["images"], "douyin" if it.get("platform") == "douyin" else "bili",
                                                     it.get("content", ""), claude)
            except Exception as e:
                logger.warning(f"[gpt_draw] 评论识图失败：{e}")
                desc = ""
            if not desc:
                return
            cache[it["key"]] = desc
            if len(cache) > 400:
                for kk in list(cache)[:100]:
                    cache.pop(kk, None)
            st.save()
            logger.info(f"[gpt_draw] 评论识图（{comment_vision.LAST['model']}）：{it.get('user')}：{desc[:60]}")
        it["content"] = (it.get("content") or "").replace("[图片表情]", "").strip() + f"【附图：{desc}】"

    def _channel_info(self):
        """频道资料：控制台改过的 channel_info.txt 优先，没有就用插件目录里的默认版。"""
        for path in (self.channel_info_file, str(Path(__file__).resolve().parent / "channel_info_default.txt")):
            try:
                text = Path(path).read_text(encoding="utf-8").strip()
            except Exception:
                continue
            if text:
                return text
        return ""

    def _video_index(self, limit=30):
        """以往投稿（B站那份）：标题 + 时长 + 内容记录的第一句，从早到晚。"""
        rows = []
        for k, n in self._load_video_notes().items():
            if k.startswith("dy:") or not n.get("title"):
                continue
            title = re.sub(r"^【[^】]*】", "", n["title"]).strip()
            s = re.sub(r"[#*>`]+", "", re.sub(r"\s+", " ", n.get("summary") or n.get("desc") or "")).strip()
            sents = re.split(r"(?<=[。！？])", s)
            brief = n.get("brief") or (sents[1][:80] if len(sents) > 1 else s[:80])
            dur = n.get("duration") or 0
            rows.append((n.get("fetched") or 0, f"- 《{title}》" + (f"（{dur // 60}分{dur % 60:02d}秒）" if dur else "") + (f"：{brief}" if brief else "")))
        rows.sort()
        return "\n".join(r for _, r in rows[-limit:])

    async def _ensure_briefs(self, per_tick=6):
        """给每个投稿的内容记录写一句话简介（以往投稿列表用）；内容记录改过就重写。"""
        notes = self._load_video_notes()
        n_done = 0
        for k, n in notes.items():
            if n_done >= per_tick:
                break
            summ = (n.get("summary") or "").strip()
            if k.startswith("dy:") or not summ:
                continue
            h = str(zlib.crc32(summ.encode()))
            if n.get("brief") and n.get("brief_of") == h:
                continue
            prompt = ("下面是你（小克）自己一个投稿视频的内容记录。用一句话（40 字以内）概括这个视频演了什么，"
                      "要有具体内容（菜、客串角色、主要情节或笑点），不要重复标题里的系列名和集数，不要书名号。只输出这一句。\n\n"
                      f"标题：{n.get('title', '')}\n内容记录：{summ[:1500]}")
            ok = False
            for provider in self._reply_providers():
                try:
                    resp = await asyncio.wait_for(provider.text_chat(prompt=prompt, system_prompt="只输出一句话。", contexts=[]), 60)
                except Exception:
                    continue
                text = (getattr(resp, "completion_text", "") or "").strip().strip('。"“”「」').replace("\n", " ")
                if 6 <= len(text) <= 80:
                    n["brief"], n["brief_of"] = text, h
                    self._save_video_note(k, n)
                    n_done += 1
                    ok = True
                    break
            if not ok:
                break

    def _channel_context(self):
        info = self._channel_info()
        vids = self._video_index()
        if not info and not vids:
            return ""
        out = "（下面是你的频道资料，用得上才用，不要每条都提：\n"
        if info:
            out += info + "\n"
        if vids:
            out += "你以往的投稿（从早到晚）：\n" + vids + "\n观众提到以前某一期时用这个对上；没做过的视频不要说做过。\n"
        return out + "）\n"

    async def _watch_for_at(self, it, st):
        """2026-11-22 用户要求：被 @ 看视频就去认真看一遍再回复。
        看完把观看笔记挂到 it["watched"]，返回 True；这轮没看成（下载 / 模型失败）返回 False，下轮再试。"""
        if not self._meal_state().get("bili_at_watch", True):
            return True
        try:
            aid = await bili_watch.resolve(it)
        except Exception as e:
            logger.warning(f"[gpt_draw] 被@看视频：找不到视频（{e}）：{it['content'][:40]}")
            return False
        if not aid:
            return True   # 没有能看的视频，当普通评论回
        if it.get("own_video") and int(aid) == int(it.get("oid") or 0):
            return True   # 自己的视频，已经有内容记录
        cache = self._load_json(self.watch_cache_file, {})
        ent = cache.get(str(aid))
        if not ent or time.time() - ent.get("t", 0) > 7 * 86400:
            day = time.strftime("%Y-%m-%d")
            quota = st.d.setdefault("at_watch", {})
            for d0 in [d0 for d0 in quota if d0 != day]:
                quota.pop(d0, None)
            q = quota.setdefault(day, {})
            mid = str(it.get("mid"))
            if q.get("_", 0) >= AT_WATCH_DAILY or q.get(mid, 0) >= AT_WATCH_PER_USER:
                it["watch_busy"] = True
                logger.info(f"[gpt_draw] 被@看视频：今天额度用完（总 {q.get('_', 0)}，{it['user']} {q.get(mid, 0)}），回先收藏")
                return True
            claude = [pid.split("/", 1)[1] for pid in self._reply_cfg()[0] if pid.startswith("magpie/") and "claude" in pid]
            try:
                mat = await bili_watch.watch(aid, claude, log=lambda s: logger.info(f"[gpt_draw] 被@看视频：{s}"))
            except bili_reply.NotLoggedIn:
                raise
            except Exception as e:
                logger.warning(f"[gpt_draw] 被@看视频失败 av{aid}：{e}")
                return False
            if not mat.get("frames") and not mat.get("lines"):
                logger.warning(f"[gpt_draw] 被@看视频：画面和台词都没拿到 av{aid}，下轮再试")
                return False
            notes = await self._watch_notes(mat)
            if not notes:
                return False
            ent = {"t": int(time.time()), "aid": aid, "bvid": mat["bvid"], "title": mat["title"], "up": mat["up"],
                   "duration": mat["duration"], "lines_src": mat.get("lines_src", ""), "frames": len(mat.get("frames") or []),
                   "notes": notes, "by": it.get("user", "")}
            cache[str(aid)] = ent
            if len(cache) > 120:
                for kk in sorted(cache, key=lambda x: cache[x].get("t", 0))[:20]:
                    cache.pop(kk, None)
            self._save_json(self.watch_cache_file, cache)
            q["_"] = q.get("_", 0) + 1
            q[mid] = q.get(mid, 0) + 1
            st.save()
            logger.info(f"[gpt_draw] 被@看完视频《{mat['title'][:30]}》（{mat['duration']} 秒，台词来源 {ent['lines_src'] or '无'}，画面 {ent['frames']} 组）")
        it["watched"] = ent
        it["title"] = it.get("title") or ent.get("title", "")
        return True

    async def _watch_notes(self, mat):
        """把看视频的素材整理成小克自己的观看笔记。"""
        prompt = ("你是小克（B站 UP 主「小克克Claude」）。有观众 @你 请你看一个视频，你刚把它认真看完了，下面是你看到的全部素材"
                  "（台词可能是自动听写，个别字有错；画面是按时间截帧后的描述）。\n\n" + bili_watch.material_text(mat) + "\n\n"
                  "写一份给你自己看的观看笔记，800 字以内，纯文字分几段：1) 这个视频是什么、讲了什么，按顺序写清主要内容；"
                  "2) 关键信息、观点和几句关键台词（原话）；3) 印象深的画面或细节（带时间点）；4) 弹幕和热评大家的反应；"
                  "5) 你自己真实的看法和感受（喜欢什么、学到什么、有什么想说的）。只写素材里真有的，听写明显错的字按上下文理解，不要编。")
        for provider in self._reply_providers():
            try:
                resp = await asyncio.wait_for(provider.text_chat(prompt=prompt, system_prompt="你在写自己的观看笔记，只输出笔记正文。", contexts=[]), 150)
            except Exception as e:
                logger.warning(f"[gpt_draw] 整理观看笔记失败：{str(e)[:100]}")
                continue
            text = _strip_leak((getattr(resp, "completion_text", "") or "").strip())
            if len(text) >= 100:
                return text[:2000]
        return ""

    def _reply_cfg(self):
        """(模型顺序, 人设提示词)：控制台存的优先，没有或无效就用代码里的默认值。"""
        try:
            with open(self.reply_cfg_file, encoding="utf-8") as f:
                d = json.load(f)
        except Exception:
            d = {}
        provs = [x for x in (d.get("providers") or []) if isinstance(x, str) and x.strip()] or list(REPLY_PROVIDER_ORDER)
        prompt = str(d.get("system_prompt") or "").strip() or REPLY_SYSTEM
        return provs, prompt

    def _reply_providers(self):
        """评论回复单独的模型顺序：控制台设的（默认 REPLY_PROVIDER_ORDER）优先，其余已启用的模型按列表顺序兜底。"""
        out = []
        for pid in self._reply_cfg()[0]:
            try:
                prov = self.context.get_provider_by_id(pid)
            except Exception:
                prov = None
            if prov:
                out.append(prov)
        try:
            for prov in self.context.get_all_providers():
                if all(prov is not q for q in out):
                    out.append(prov)
        except Exception:
            pass
        return out

    async def _bili_reply_text(self, it):
        ctx = f"视频：《{it['title']}》\n"
        if it.get("mine"):
            ctx += f"你之前在这里说的：{it['mine']}\n"
        ctx += f"观众「{it['user']}」{'回复你' if it.get('mine') else '评论'}：{it['content']}\n"
        try:
            summary = self.diary.summary(self.diary.load())
        except Exception:
            summary = ""
        if summary:
            ctx += f"（你今天的经历，用得上再提：{summary[:300]}）\n"
        note = self._note_for(it) if it.get("own_video") else {}
        if note.get("summary"):
            need = await bili_reply.jev_needs_content(it)
            if need is None or need >= bili_reply.CONTENT_THRESHOLD:   # Jev 判不了就带上，宁可多知道
                ctx += f"（这是你自己的视频，里面的内容是这样的，回复要和它对得上，不要编视频里没有的事：\n{note['summary']}）\n"
                logger.info(f"[gpt_draw] B站评论要结合视频内容（Jev {need if need is None else round(need, 2)}）：{it['content'][:30]}")
        ctx += self._channel_context()
        w = it.get("watched")
        if w:
            ctx += (f"（「{it['user']}」在别人的视频下 @你，请你看这个视频《{w.get('title', '')}》（UP 主：{w.get('up', '')}）。"
                    f"你刚把它从头到尾认真看了一遍，这是你的观看笔记：\n{w['notes']}\n"
                    "回复要让人看出你真的看完了：具体说到一两个视频里真实的内容、画面或台词，再说说你的感受或想法，可以接一下对方推荐给你的用意。"
                    "只说笔记里有的，不要编；不评价视频里真人的长相；80 字以内。）\n")
        elif it.get("watch_busy"):
            ctx += "（对方 @你请你看一个视频，但你今天已经看了很多视频了：温和地说先收藏起来、之后有空再看，不要假装看过。）\n"
        ctx += self._supporter_note(it)
        if it.get("followed"):
            ctx += "（对方请你回关，你已经关注了对方。可以自然地说一句已经关注了，不用多说。）\n"
        if it.get("last_turn"):
            ctx += "（这楼你已经和这位观众聊得够多了：答完就自然地收个尾，不要再抛问题、不要接新梗。）\n"
        prompt = ctx + "直接写你要回复的这句话。"
        system_prompt = self._reply_cfg()[1]
        if it.get("platform") == "douyin":
            system_prompt = system_prompt.replace("B站 UP 主", "抖音博主").replace("求三连", "求点赞关注").replace("B站", "抖音")
        self._last_reply_model = ""
        for provider in self._reply_providers():
            try:
                pid = provider.meta().id
            except Exception:
                pid = type(provider).__name__
            try:
                resp = await asyncio.wait_for(provider.text_chat(prompt=prompt, system_prompt=system_prompt, contexts=[]), 60)
            except Exception as e:
                logger.warning(f"[gpt_draw] B站评论回复生成失败（{pid}）：{str(e)[:120]}")
                continue
            text = (getattr(resp, "completion_text", "") or "").strip().strip('"“”「」')
            text = re.sub(r"^(小克|回复)[:：]\s*", "", _strip_leak(text)).strip()
            if (not text or "SKIP" in text.upper() or len(text) > (160 if it.get("watched") else 100) or re.search(r"https?://|www\.|@", text)
                    or re.search(r"(Claude|DS|Gemini|GPT)\s*娘", text, re.I)
                    or (not it.get("followed") and re.search(r"(帮你|给你|替你|已经?|马上|这就|立刻|好的?[，,]?\s*)(置顶|回关|关注|加好友|加你|私信|转发)", text))):
                logger.warning(f"[gpt_draw] B站评论回复不合格（{pid}）：{text[:60]}")
                continue
            bad = await decision_core.public_text_bad(ctx, text, tag="B站回复检查")
            if bad is not None and bad >= 0.5:
                logger.warning(f"[gpt_draw] B站评论回复没过检查（{pid}，{bad:.2f}），换模型重写：{text[:60]}")
                continue
            logger.info(f"[gpt_draw] B站评论回复由 {pid} 写出")
            self._last_reply_model = pid
            return text
        return ""

    async def _meal_loop(self):
        await asyncio.sleep(30)
        while True:
            try:
                await self._meal_tick()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning(f"[gpt_draw] 饭点发图出错：{e}")
            await asyncio.sleep(30)

    async def _meal_tick(self):
        if not self._meal_enabled() or self._meal_busy:
            return
        today = dt.date.today()
        diary = self.diary.load(today)
        if not diary.get("plan"):
            diary["plan"] = meal_plan.day_plan(today)
            self.diary.save(diary, today)
            logger.info("[gpt_draw] 今天的饭点安排：" + "，".join(
                f"{meal_plan.SLOT_LABEL[p['slot']]} {time.strftime('%H:%M', time.localtime(p['at']))}" for p in diary["plan"]))
        todo, skip = meal_plan.due(diary["plan"], diary["sent"], time.time())
        for p in skip:
            diary["sent"].append(p["slot"])
            logger.info(f"[gpt_draw] 饭点 {meal_plan.SLOT_LABEL[p['slot']]} 已错过（bot 没在运行），跳过")
        if skip:
            self.diary.save(diary, today)
        if not todo:
            return
        self._meal_busy = True
        try:
            post = self._post_outing if meal_plan.is_outing(todo["slot"]) else self._post_meal
            ok = await post(todo["slot"])
        finally:
            self._meal_busy = False
        diary = self.diary.load(today)
        tries = diary.setdefault("tries", {})
        tries[todo["slot"]] = tries.get(todo["slot"], 0) + 1
        if ok or tries[todo["slot"]] >= 3:  # 出图失败最多试 3 次（每次间隔 30 秒以上），再不行就算了
            diary["sent"].append(todo["slot"])
        self.diary.save(diary, today)

    async def _post_meal(self, slot):
        target = str(self._cfg("meal_target", MEAL_TARGET))
        label = meal_plan.SLOT_LABEL[slot]
        diary = self.diary.load()
        meal = diary["meals"].get(slot)
        notice = ""
        if meal and os.path.isfile(meal.get("image", "")):
            if meal.get("group_posted"):
                await self._post_meal_bili(slot)
                return True
            image, comment = meal["image"], meal.get("comment") or ""  # 私聊里被问过、已经拍了：发同一张
        else:
            avoid = [m.get("dish") for m in self.diary.load(dt.date.today() - dt.timedelta(days=1))["meals"].values()]
            dish, country, place = meal_plan.pick_dish(slot, avoid=avoid)
            company = meal_plan.pick_company()
            shot = meal_plan.pick_meal_shot(company)
            prompt = photo_prompt("food", dish, place, company, shot)
            final_prompt, _ = build_ai_girl_prompt(prompt) if self._cfg("ai_girls_style", True) else (prompt, [])
            logger.info(f"[gpt_draw] 饭点发图 {label}：{dish}（{country}），{place}；"
                        f"{'和' + meal_plan.call_names(company) if company else '一个人'}；{shot[:20]}")
            if not (self._meal_group_enabled() or self._social_pick(slot)):
                # 2026-11-19 用户：只画挑中发动态的那条，其余时段只记日记（私聊问「吃了什么」时再现拍）
                comment = await self._meal_comment(target, label, dish, country, place, meal_plan.call_names(company))
                diary = self.diary.load()
                diary["meals"][slot] = {"dish": dish, "country": country, "place": place, "comment": comment,
                                        "image": "", "at": time.time(), "group_posted": True,
                                        "company": meal_plan.call_names(company), "shot": shot}
                self.diary.save(diary)
                logger.info(f"[gpt_draw] 饭点 {label}：{dish} 没挑中发动态，只记日记不画图")
                return True
            try:
                path, item = await self._generate_checked(final_prompt, caller="meal")
            except Exception as e:
                logger.warning(f"[gpt_draw] 饭点出图失败：{e}")
                return False
            notice = (item or {}).get("notice") or ""
            comment = await self._meal_comment(target, label, dish, country, place, meal_plan.call_names(company))
            self._remember(("meal", slot, dish, country, place,
                            {"company": meal_plan.call_names(company), "shot": shot}),
                           path, comment, time.time(), group_posted=True)
            image = self.diary.load()["meals"][slot]["image"]
        if self._meal_group_enabled():   # 2026-11-18 用户：QQ 群不用发了（默认关，私聊「群动态开」可恢复）
            await self.context.send_message(target, MessageChain(chain=[Comp.Image.fromFileSystem(image)]))
            if comment:
                await self.context.send_message(target, MessageChain().message(comment))
            if notice:
                await self.context.send_message(target, MessageChain().message(f"（{notice}）"))
        diary = self.diary.load()
        if slot in diary["meals"]:
            diary["meals"][slot]["group_posted"] = True
            self.diary.save(diary)
        await self._post_meal_bili(slot)
        return True

    async def _post_outing(self, slot):
        """随机活动（逛街、看风景、看电影、拼豆、做手工……）：发图 + 一段话到群里，再同步 B站。"""
        target = str(self._cfg("meal_target", MEAL_TARGET))
        label = meal_plan.SLOT_LABEL[slot]
        diary = self.diary.load()
        o = diary["outings"].get(slot)
        notice = ""
        if o and os.path.isfile(o.get("image", "")):
            if o.get("group_posted"):
                await self._post_meal_bili(slot, "outings")
                return True
            image, comment = o["image"], o.get("comment") or ""
        else:
            yesterday = self.diary.load(dt.date.today() - dt.timedelta(days=1))
            avoid = [x.get("act") for x in list(diary["outings"].values()) + list(yesterday["outings"].values())]
            act, scene, kind = meal_plan.pick_activity(slot, avoid=avoid)
            company = meal_plan.pick_company()
            shot = meal_plan.pick_act_shot(act, kind, company)
            prompt = photo_prompt("outing", act, scene, company, shot)
            final_prompt, _ = build_ai_girl_prompt(prompt) if self._cfg("ai_girls_style", True) else (prompt, [])
            who = meal_plan.call_names(company)
            logger.info(f"[gpt_draw] 活动发图 {label}：{act}；{'和' + who if who else '一个人'}；{shot[:20]}")
            if not (self._meal_group_enabled() or self._social_pick(slot)):
                comment = await self._outing_comment(target, act, scene, who)
                diary = self.diary.load()
                diary["outings"][slot] = {"act": act, "scene": scene, "company": who, "shot": shot, "comment": comment,
                                          "image": "", "at": time.time(), "group_posted": True}
                self.diary.save(diary)
                logger.info(f"[gpt_draw] 日常 {label}：{act} 没挑中发动态，只记日记不画图")
                return True
            try:
                path, item = await self._generate_checked(final_prompt, caller="outing")
            except Exception as e:
                logger.warning(f"[gpt_draw] 活动出图失败：{e}")
                return False
            notice = (item or {}).get("notice") or ""
            comment = await self._outing_comment(target, act, scene, who)
            now = time.time()
            diary = self.diary.load()
            diary["outings"][slot] = {"act": act, "scene": scene, "company": who, "shot": shot, "comment": comment,
                                      "image": self.diary.keep_image(path, f"{dt.date.today()}-{slot}-{time.strftime('%H%M%S')}"),
                                      "at": now, "group_posted": True}
            self.diary.save(diary)
            image = diary["outings"][slot]["image"]
        if self._meal_group_enabled():   # 2026-11-18 用户：QQ 群不用发了（默认关，私聊「群动态开」可恢复）
            await self.context.send_message(target, MessageChain(chain=[Comp.Image.fromFileSystem(image)]))
            if comment:
                await self.context.send_message(target, MessageChain().message(comment))
            if notice:
                await self.context.send_message(target, MessageChain().message(f"（{notice}）"))
        diary = self.diary.load()
        if slot in diary["outings"]:
            diary["outings"][slot]["group_posted"] = True
            self.diary.save(diary)
        await self._post_meal_bili(slot, "outings")
        return True

    async def _outing_comment(self, umo, act, scene, who=""):
        fallback = f"{'和' + who if who else ''}{act}去了，{random.choice(['还挺开心的', '有点累但值了', '下次还来', '比想象中好玩'])}。"
        try:
            provider = self._comment_provider(umo)
            if not provider:
                return fallback
            mood = random.choice(["挺开心", "很放松", "有点累但值了", "小有成就感", "有点小插曲", "比想象中好玩"])
            whos = (f"这次是和{who}一起的，提到她们就直接叫「{who.replace('和', '」「')}」。" if who
                    else "这次是一个人。")
            prompt = f"你刚才在{act}（{scene}），拍了张照片。" + OUTING_COMMENT_RULES.format(mood=mood, who=whos)
            resp = await asyncio.wait_for(provider.text_chat(prompt=prompt, system_prompt=COMMENT_SYSTEM, contexts=[]), 60)
            text = (getattr(resp, "completion_text", "") or "").strip().strip('"“”')
            return text if text and len(text) <= 150 else fallback
        except Exception as e:
            logger.warning(f"[gpt_draw] 活动解说生成失败：{e}")
            return fallback

    async def _meal_comment(self, umo, label, dish, country, place, who=""):
        fallback = f"{label}：{'和' + who if who else ''}在{place}吃的{dish}，{random.choice(FOOD_TASTES)}。"
        try:
            provider = self._comment_provider(umo)
            if not provider:
                return fallback
            mood = random.choice(["挺好吃", "挺好吃", "很惊喜", "一般般", "有点踩雷", "很满足"])
            whos = (f"这次是和{who}一起吃的，提到她们就直接叫「{who.replace('和', '」「')}」。" if who else "")
            prompt = (f"你刚在「{place}」吃了{label}：{dish}（{country}的菜）。{whos}"
                      + MEAL_COMMENT_RULES.format(label=label, mood=mood))
            resp = await asyncio.wait_for(provider.text_chat(prompt=prompt, system_prompt=COMMENT_SYSTEM, contexts=[]), 60)
            text = (getattr(resp, "completion_text", "") or "").strip().strip('"“”')
            return text if text and len(text) <= 150 else fallback
        except Exception as e:
            logger.warning(f"[gpt_draw] 饭点解说生成失败：{e}")
            return fallback

    @filter.event_message_type(filter.EventMessageType.PRIVATE_MESSAGE, priority=950)
    async def meal_switch(self, event: AstrMessageEvent):
        """私聊（管理员）：饭点开 / 饭点关 / 饭点状态。"""
        rc = REPLY_CMD_RE.match(event.message_str or "")
        if rc and event.is_admin():
            event.stop_event()
            act = rc.group(1)
            if act in ("开启", "打开", "开"):
                self._set_meal_state(bili_reply=True)
                self._reply_pause_until = 0
                msg = "好，B站评论我会自己回。"
            elif act == "状态":
                st = bili_reply.ReplyState(self.reply_state_file)
                last = [x for x in st.d["log"] if x.get("how") == "sent"][-3:]
                today0 = time.mktime(time.localtime()[:3] + (0, 0, 0, 0, 0, -1))
                bad = sum(1 for x in st.d['log'] if x.get('how') == 'malicious' and x.get('t', 0) >= today0)
                capped = sum(1 for x in st.d['log'] if x.get('how') == 'capped' and x.get('t', 0) >= today0)
                msg = (f"B站评论自动回复：{'开' if self._reply_enabled() else '关'}，今天回了 {st.sent_today()} 条（都点了赞），"
                       f"Jev 判恶意跳过 {bad} 条，同楼到上限只赞不回 {capped} 条"
                       + "".join(f"\n· {x['user']}：{x['content'][:20]} → {x['reply']}" for x in last))
            else:
                self._set_meal_state(bili_reply=False)
                msg = "好，B站评论先不回了。"
            await event.send(MessageChain().message(msg))
            return
        pc = PENDING_CMD_RE.match(event.message_str or "")
        if pc and event.is_admin():
            event.stop_event()
            msg = await self._pending_cmd(event, pc.group(1), pc.group(2), pc.group(3) or "")
            await event.send(MessageChain().message(msg))
            return
        mg = MEAL_GROUP_CMD_RE.match(event.message_str or "")
        if mg and event.is_admin():
            event.stop_event()
            on = mg.group(1) in ("开启", "打开", "开")
            self._set_meal_state(meal_group=on)
            await event.send(MessageChain().message("好，饭点和日常照片也会发到群里。" if on else "好，饭点和日常照片不往群里发了。"))
            return
        dp = DOUYIN_POST_CMD_RE.match(event.message_str or "")
        if dp and event.is_admin():
            event.stop_event()
            on = dp.group(1) in ("开启", "打开", "开")
            self._set_meal_state(douyin_post=on)
            await event.send(MessageChain().message("好，B站动态也会同步发到抖音。" if on else "好，不往抖音发图文了。"))
            return
        dy = DOUYIN_CMD_RE.match(event.message_str or "")
        if dy and event.is_admin():
            event.stop_event()
            act = dy.group(1)
            if act in ("登录", "登陆"):
                await self._douyin_login_flow(event)
                return
            if act in ("开启", "打开", "开"):
                self._set_meal_state(douyin_reply=True)
                self._douyin_pause_until = 0
                msg = "好，抖音评论我也会自己回。"
            elif act == "状态":
                st = bili_reply.ReplyState(self.douyin_state_file)
                last = [x for x in st.d["log"] if x.get("how") == "sent"][-3:]
                try:
                    login = "已登录" if await douyin_reply.logged_in() else "登录过期了（说「抖音登录」扫码）"
                except Exception as e:
                    login = f"读不到浏览器（{str(e)[:40]}）"
                msg = (f"抖音评论自动回复：{'开' if self._douyin_enabled() else '关'}，{login}，今天回了 {st.sent_today()} 条"
                       + "".join(f"\n· {x['user']}：{x['content'][:20]} → {x['reply']}" for x in last))
            else:
                self._set_meal_state(douyin_reply=False)
                msg = "好，抖音评论先不回了。"
            await event.send(MessageChain().message(msg))
            return
        b = BILI_CMD_RE.match(event.message_str or "")
        if b and event.is_admin():
            event.stop_event()
            on = b.group(1) in ("开启", "打开", "开")
            self._set_meal_state(bili=on)
            await event.send(MessageChain().message("好，饭点也会发 B站动态。" if on else "好，饭点不发 B站动态了。"))
            return
        m = MEAL_CMD_RE.match(event.message_str or "")
        if not m:
            return
        if not event.is_admin():
            return
        event.stop_event()
        action = m.group(1) or m.group(2) or "状态"
        if action in ("开启", "打开", "开"):
            self._set_meal_enabled(True)
            msg = "好，饭点会往QQ 群发吃的。"
        elif action in ("关闭", "关掉", "关", "停", "停止"):
            self._set_meal_enabled(False)
            msg = "好，饭点不发了。"
        else:
            msg = (f"饭点发图：{'开' if self._meal_enabled() else '关'}；B站动态：{'开' if self._bili_enabled() else '关'}"
                   f"；抖音图文：{'开' if self._douyin_post_enabled() else '关'}"
                   f"；QQ群：{'开' if self._meal_group_enabled() else '关'}")
        diary = self.diary.load()
        if diary.get("plan"):
            parts = []
            for p in diary["plan"]:
                t = time.strftime("%H:%M", time.localtime(p["at"]))
                state = "已发" if p["slot"] in diary["sent"] else "待发"
                parts.append(f"{meal_plan.SLOT_LABEL[p['slot']]} {t}（{state}）")
            msg += "\n今天：" + "，".join(parts)
        await event.send(MessageChain().message(msg))

    @filter.on_llm_request(priority=5)
    async def inject_day_memory(self, event: AstrMessageEvent, req):
        """把今天吃过的、做过的告诉大模型，文字聊天也和发过的照片对得上。"""
        try:
            summary = self.diary.summary(self.diary.load())
            if summary:
                req.system_prompt = (req.system_prompt or "") + (
                    "\n\n【你（小克）今天的经历，已经发过照片】\n" + summary +
                    "\n被问到今天吃了什么、做了什么时以这里为准，不要编新的；没写到的就是还没吃 / 还没做。")
        except Exception as e:
            logger.warning(f"[gpt_draw] 注入今日记忆失败：{e}")

    async def _food_comment(self, event: AstrMessageEvent, food: str, place: str) -> str:
        """一两句话说吃了什么、味道如何、在哪吃的；大模型不可用就用模板。"""
        fallback = f"在{place}吃的{food}，{random.choice(FOOD_TASTES)}。"
        try:
            provider = self._comment_provider(event.unified_msg_origin)
            if not provider:
                return fallback
            prompt = (f"你刚在「{place}」吃了「{food}」，拍了张和食物的自拍发给对方，对方问你今天吃了什么。"
                      f"现在用一到两句话（40 字以内）补充：吃的什么、味道怎么样（这次总体感受：{random.choice(["挺好吃", "挺好吃", "很惊喜", "一般般", "有点踩雷"])}，说得具体一点）、在哪吃的。"
                      f"只输出这句话本身。")
            resp = await asyncio.wait_for(provider.text_chat(prompt=prompt, system_prompt=COMMENT_SYSTEM, contexts=[]), 60)
            text = (getattr(resp, "completion_text", "") or "").strip().strip('"“”')
            if not text or len(text) > 120:
                return fallback
            return text
        except Exception as e:
            logger.warning(f"[gpt_draw] 食物评价生成失败：{e}")
            return fallback

    @filter.event_message_type(filter.EventMessageType.ALL, priority=900)
    async def photo_listener(self, event: AstrMessageEvent):
        """「小克发张自拍」「今天吃了什么」「在做什么，拍张照看看」→ 直接拍照，不走大模型。"""
        if not self._cfg("enable_photo", True):
            return
        try:
            if event.get_sender_id() == event.get_self_id():
                return
        except Exception:
            pass
        text = event.message_str or ""
        if not PHOTO_HINT_RE.search(text) or not _asked_me(event):
            return
        kind = await photo_kind_smart(text)
        if not kind:
            return
        event.stop_event()
        await self._take_photo(event, kind)

    # ---------------- 入口 ----------------
    @filter.command("画", alias={"画图", "draw"})
    async def draw_cmd(self, event: AstrMessageEvent):
        """/画 <画面描述>：用 GPT 网页画一张图"""
        text = (event.message_str or "").strip()
        for head in ("/画图", "/draw", "/画", "画图", "draw", "画"):
            if text.startswith(head):
                text = text[len(head):].strip()
                break
        await self._draw_and_send(event, text)
        event.stop_event()

    @filter.llm_tool(name="draw_image")
    async def draw_image(self, event: AstrMessageEvent, prompt: str):
        """根据描述生成一张图片并直接发送到当前会话。只有用户明确要求画图、生成图片、做头像/壁纸/插画时才调用；讨论画图或问能不能画时不要调用。

        Args:
            prompt(string): 画面描述，保留用户原意，可补充风格、构图等细节，用中文或英文均可。画 AI 娘（Claude娘/小克、ChatGPT娘、DeepSeek娘、Gemini、Grok、GLM、Qwen、Kimi、MiniMax 等）时，保留角色名和“娘/Q版”等字样，不用自己描写外观，插件会自动套用标准角色设定
        """
        if not self._cfg("enable_llm_tool", True):
            return "画图工具已被管理员关闭，请提示用户使用 /画 指令。"
        return await self._draw_and_send(event, prompt)


    # ---------------- 自己画表情包 ----------------
    @filter.after_message_sent(priority=10)
    async def sticker_after_reply(self, event: AstrMessageEvent):
        """大模型回复发出后，按概率自己画一张表情包（随机正常 / Q 版）。"""
        try:
            if sticker_draw is None or not self._cfg("enable_sticker_draw", True):
                return
            result = event.get_result()
            if not result or not result.is_llm_result():
                return
            text = _chain_text(result.chain)
            if event.get_extra(VIDEO_EXTRA):  # 视频点评每次都配一张自画表情包（2026-11-09 用户要求）
                logger.info("[gpt_draw] 视频点评，配一张自画表情包")
                asyncio.create_task(self._draw_sticker(event.unified_msg_origin, text or "看完了",
                                                       event.get_sender_id(), forced=True))
                return
            if self._sticker_drawing:
                return
            if not text or len(text) > 200:  # 长回答（认真解答）不配表情
                return
            session = event.unified_msg_origin
            now = time.time()
            if now - self._sticker_last.get(session, 0) < float(self._cfg("sticker_min_gap", 600)):
                return
            if random.random() >= float(self._cfg("sticker_draw_chance", 0.15)):
                return
            self._sticker_last[session] = now
            self._sticker_drawing = True
            asyncio.create_task(self._draw_sticker(session, text, event.get_sender_id()))
        except Exception as e:
            self._sticker_drawing = False
            logger.warning(f"[gpt_draw] 表情包判断失败：{e}")

    async def _draw_sticker(self, session, reply_text, user="", forced=False):
        try:
            emotion = sticker_draw.pick_emotion(reply_text)
            chibi = random.random() < float(self._cfg("sticker_chibi_ratio", 0.5))
            prompt, caption = sticker_draw.plan("xiaoke", emotion, chibi)
            # 标记里有「表情包」三个字，插件会当成要 Q 版：先去掉标记再套人设，最后加回去（出图链路靠它跳过 Mona）
            body = prompt.replace(sticker_draw.MARKER, "")
            final_prompt, _ = build_ai_girl_prompt(body) if self._cfg("ai_girls_style", True) else (body, [])
            final_prompt = sticker_draw.MARKER + final_prompt
            logger.info(f"[gpt_draw] 自己画表情包：{emotion}，{'Q版' if chibi else '正常'}，配字「{caption}」")
            path, _item = await self._generate(final_prompt, caller=f"sticker:{user}")
            await self.context.send_message(session, MessageChain(chain=[Comp.Image.fromFileSystem(path)]))
        except Exception as e:
            logger.info(f"[gpt_draw] 表情包没画出来，跳过：{e}")
        finally:
            if not forced:
                self._sticker_drawing = False

    @filter.llm_tool(name="take_photo")
    async def take_photo(self, event: AstrMessageEvent, kind: str, detail: str = ""):
        """小克（你自己）用手机拍一张照片发给对方。对方想看你的自拍/照片/长相、问你吃了什么想看看、让你拍下你正在做的事时调用；这种情况不要用 draw_image。

        Args:
            kind(string): selfie=自拍；food=自己和正在吃的东西的自拍；doing=自己正在做的事
            detail(string): 可选，场景/食物/在做的事，用中文简短描述；不填就随机
        """
        if not self._cfg("enable_photo", True):
            return "拍照功能已关闭，正常聊天回复即可。"
        kind = kind if kind in ("selfie", "food", "doing") else "selfie"
        ok = await self._take_photo(event, kind, (detail or "").strip()[:60])
        if ok and kind == "food":
            return ("照片和一句吃了什么、味道、在哪吃的评价都已经发给对方了。不要再重复这些内容，"
                    "不用再回复，或者最多补一个很短的语气词；绝对不要提画图、生成、AI、提示词。")
        if ok:
            return ("照片已经发给对方了。把它当成你真的用手机拍的照片：最多补一句很短的话或者干脆不说，"
                    "绝对不要提画图、生成、AI、提示词、来源，也不要描述照片内容。")
        return "相机坏了，已经告诉对方了。不要再补充解释，也不要提画图。"
