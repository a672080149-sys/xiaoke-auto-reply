"""小克饭点发图（2026-11-08 用户要求）：每天三餐固定发、时间随机；上午/下午随机发零食或下午茶；晚上有概率发宵夜。

纯逻辑，不联网、不依赖 AstrBot，方便单测：
- day_plan(date, rng)        → 当天要发的 [{slot, at(时间戳)}]，按时间排序
- pick_dish(slot, rng)       → (菜名, 国家/地区, 地点)
- due(plan, sent, now)       → 到点且没发过的那一餐（迟到超过 LATE_LIMIT 的直接跳过，避免重启后连发）
"""
import datetime as dt
import random

# 时间窗口（时, 分）：起 ~ 止
WINDOWS = {
    "breakfast": ((6, 0), (8, 0)),
    "lunch": ((11, 0), (13, 0)),
    "dinner": ((17, 0), (19, 0)),
    "snack": ((9, 30), (10, 50)),      # 上午零食
    "tea": ((14, 0), (16, 40)),        # 下午茶
    "night": ((21, 0), (23, 50)),      # 宵夜，12 点前
}
SLOT_LABEL = {"breakfast": "早餐", "lunch": "午餐", "dinner": "晚餐", "snack": "上午的零食", "tea": "下午茶", "night": "宵夜"}
SNACK_CHANCE = 0.6   # 当天发零食或下午茶（二选一）的概率
NIGHT_CHANCE = 0.4   # 当天发宵夜的概率
LATE_LIMIT = 30 * 60

# (菜名, 国家/地区)
DISHES = {
    "breakfast": [("英式全早餐：煎蛋、培根、香肠、焗豆和烤番茄", "英国"), ("可颂配欧蕾咖啡", "法国"),
                  ("烤鱼、味噌汤、玉子烧的日式早餐定食", "日本"), ("奶酪、橄榄、番茄黄瓜和芝麻圈的土耳其早餐拼盘", "土耳其"),
                  ("牧场煎蛋卷饼 Huevos Rancheros", "墨西哥"), ("一碗牛肉河粉，配青柠和九层塔", "越南"),
                  ("豆浆油条", "中国"), ("虾饺、烧卖、肠粉的广式早茶", "中国广东"), ("咖椰吐司配半熟蛋和拉茶", "新加坡"),
                  ("淋着枫糖浆的美式松饼叠", "美国"), ("番茄炖蛋沙克舒卡配皮塔饼", "以色列"), ("马萨拉薄饼 Dosa 配椰子酱", "印度"),
                  ("热干面", "中国武汉"), ("瑞士 Bircher 燕麦杯配莓果", "瑞士")],
    "lunch": [("番茄肉酱宽面", "意大利"), ("豚骨拉面", "日本"), ("石锅拌饭", "韩国"), ("冬阴功汤配茉莉香米", "泰国"),
              ("越南法棍三明治 Bánh mì", "越南"), ("三份墨西哥塔可", "墨西哥"), ("黄油鸡配蒜香馕", "印度"),
              ("西班牙海鲜饭", "西班牙"), ("希腊烤肉皮塔卷配酸奶黄瓜酱", "希腊"), ("麻婆豆腐盖饭", "中国四川"),
              ("夏威夷波奇饭", "美国夏威夷"), ("柠汁腌鱼 Ceviche", "秘鲁"), ("海南鸡饭", "新加坡"), ("沙威玛拼盘", "黎巴嫩")],
    "dinner": [("红酒炖牛肉", "法国"), ("那不勒斯玛格丽特披萨", "意大利"), ("寿喜烧", "日本"), ("韩式烤五花肉配生菜", "韩国"),
               ("双层芝士汉堡配薯条", "美国"), ("巴西烤肉拼盘", "巴西"), ("德式烤猪肘配酸菜", "德国"), ("北京烤鸭", "中国北京"),
               ("摩洛哥羊肉塔吉锅", "摩洛哥"), ("罗宋汤配黑面包", "俄罗斯"), ("重庆九宫格火锅", "中国重庆"),
               ("阿根廷炭烤牛排配青酱", "阿根廷"), ("西班牙小吃 Tapas 拼盘", "西班牙"), ("印尼巴东牛肉仁当配米饭", "印度尼西亚")],
    "snack": [("铜锣烧", "日本"), ("葡式蛋挞", "葡萄牙"), ("列日松饼", "比利时"), ("珍珠奶茶", "中国台湾"), ("马卡龙", "法国"),
              ("甜甜圈", "美国"), ("意式冰淇淋 Gelato", "意大利"), ("糖葫芦", "中国北京"), ("鲷鱼烧", "日本"), ("肉桂卷", "瑞典")],
    "tea": [("三层架英式下午茶：司康、小三明治和蛋糕", "英国"), ("抹茶配和果子", "日本"), ("丝袜奶茶配菠萝油", "中国香港"),
            ("歌剧院蛋糕配红茶", "法国"), ("萨赫蛋糕配维也纳咖啡", "奥地利"), ("吉事果蘸热巧克力", "西班牙"),
            ("芒果糯米饭", "泰国"), ("提拉米苏配浓缩咖啡", "意大利"), ("土耳其软糖配土耳其红茶", "土耳其")],
    "night": [("关东煮", "日本"), ("韩式炸鸡配可乐", "韩国"), ("烧烤串串", "中国东北"), ("砂锅粥", "中国广东"),
              ("卤肉饭", "中国台湾"), ("土耳其烤肉卷", "土耳其"), ("云吞面", "中国香港"), ("深夜拉面", "日本"),
              ("加拿大肉汁奶酪薯条 Poutine", "加拿大"), ("泡面加蛋", "中国")],
}
PLACES = ["一家{c}风味的小餐馆", "一家很地道的{c}餐厅", "街角新开的{c}料理店", "家里，照着{c}菜谱自己做的",
          "一家开了很多年的{c}老店", "一个热闹的美食广场里的{c}摊位"]


# ---------------- 不固定拍法 / 和其他 AI 娘一起 / 随机活动（2026-11-09）----------------
# 活动时段：上午、下午、晚上各有一定概率出门做点什么，和饭点隔开至少 MIN_GAP
OUTING_WINDOWS = {"outing_am": ((8, 40), (10, 40)), "outing_pm": ((13, 30), (16, 40)), "outing_eve": ((19, 20), (21, 40))}
WINDOWS.update(OUTING_WINDOWS)
SLOT_LABEL.update({"outing_am": "上午活动", "outing_pm": "下午活动", "outing_eve": "晚上活动"})
OUTING_CHANCE = {"outing_am": 0.3, "outing_pm": 0.65, "outing_eve": 0.45}
MIN_GAP = 45 * 60


def is_outing(slot):
    return str(slot).startswith("outing")


# 一起出镜的 AI 娘：(画图用的名字，要能命中 ai_girls.json 的别名, 文案里的叫法, 权重)
COMPANIONS = {
    "DeepSeek": ("DeepSeek 娘", "大肥鱼", 3),
    "Gemini": ("Gemini 娘", "哈基米", 3),
    "ChatGPT": ("ChatGPT 娘", "ChatGPT", 2),
    "Grok": ("Grok 娘", "Grok", 1),
    "Qwen": ("Qwen 娘", "千问", 1),
    "Kimi": ("Kimi 娘", "Kimi", 1),
    "GLM": ("GLM 娘", "GLM", 1),
    "MiniMax": ("MiniMax 娘", "MiniMax", 1),
}
ALONE_CHANCE = 0.45   # 一个人
TRIO_CHANCE = 0.3     # 有伴的时候，叫上两个人的概率


def pick_company(rng=None, alone=ALONE_CHANCE):
    """这次跟谁一起：[] 就是一个人；最多两位同伴。"""
    rng = rng or random.Random()
    if rng.random() < alone:
        return []
    keys = list(COMPANIONS)
    first = rng.choices(keys, [COMPANIONS[k][2] for k in keys])[0]
    out = [first]
    if rng.random() < TRIO_CHANCE:
        rest = [k for k in keys if k != first]
        out.append(rng.choices(rest, [COMPANIONS[k][2] for k in rest])[0])
    return out


def draw_names(company):
    return "、".join(COMPANIONS[k][0] for k in company if k in COMPANIONS)


def call_names(company):
    return "和".join(COMPANIONS[k][1] for k in company if k in COMPANIONS)


MEAL_SHOTS_SOLO = [
    "手机前置摄像头自拍，小克一只手伸出画面外举着手机，另一只手拿着餐具，食物在画面下半部分",
    "从正上方俯拍的桌面，满桌的食物占了大半个画面，画面边缘露出小克拿着餐具的手、衣袖和凑过来看的半张脸",
    "店员帮忙拍的第三人称照片，小克坐在餐桌前低头吃得正香，没看镜头，能看到店里的环境",
    "侧面抓拍，小克咬下一口的瞬间，侧脸，像被人随手偷拍的生活照",
    "隔着桌子从对面拍，小克把食物举到镜头前展示，脸在后面、略微虚化",
    "稍远一点的环境照，店里的布置或窗外的景色占了大半个画面，小克坐在靠窗的位置吃饭，人物在画面三分之一处",
]
MEAL_SHOTS_GROUP = [
    "合照自拍，小克举着手机，和{names}凑在一起挤进镜头，桌上是吃的",
    "店员帮忙拍的合照，小克和{names}围坐一桌，桌上摆满了吃的，有人看镜头、有人在夹菜",
    "边吃边聊的抓拍，小克和{names}在桌边说笑，有人正伸手去夹小克盘子里的东西，没人看镜头",
    "小克拍的照片，对面坐着{names}正在吃，画面前景露出小克拿着餐具的手和她面前那份吃的",
    "从侧面拍的宽镜头，小克和{names}并排坐着吃，能看到店里的环境",
]


def pick_meal_shot(company, rng=None):
    rng = rng or random.Random()
    if company:
        return rng.choice(MEAL_SHOTS_GROUP).format(names=draw_names(company))
    return rng.choice(MEAL_SHOTS_SOLO)


# (做的事, 画面, 时段 am/pm/eve, 类型 view=看景 / craft=手上做东西 / place=在某个地方玩)
ACTIVITIES = [
    ("逛街", "商场里的服装店，手里拎着购物袋，正在挑衣服或者饰品", "am pm eve", "place"),
    ("看风景", "山顶的观景台，远处是连绵的山和云海", "am pm", "view"),
    ("看海", "海边的木栈道，海风吹起头发，远处是海平面", "am pm", "view"),
    ("看夕阳", "江边的堤岸，天边是橘粉色的晚霞", "pm", "view"),
    ("看夜景", "城市高处的观景台，背后是灯火通明的夜景", "eve", "view"),
    ("看电影", "电影院的走廊，手里抱着爆米花和饮料，背后是一排亮着的影片灯箱", "pm eve", "place"),
    ("拼豆", "桌上摊着拼豆板和一格格彩色拼豆，手里拿着镊子，旁边放着刚拼好熨好的小图案", "am pm eve", "craft"),
    ("捏黏土", "桌上是彩色的超轻黏土、工具和刚捏好的小玩偶", "am pm eve", "craft"),
    ("织围巾", "窝在沙发上，腿上是毛线团和织了一半的围巾", "pm eve", "craft"),
    ("做手账", "桌上摊着手账本、贴纸和彩色胶带", "am pm eve", "craft"),
    ("做陶艺", "陶艺工作室，手上沾着泥，转盘上是一个有点歪的小碗", "am pm", "craft"),
    ("逛书店", "安静的独立书店，书架之间，手里翻着一本书", "am pm eve", "place"),
    ("看展", "美术馆的展厅，墙上挂着画，浅色木地板", "am pm", "place"),
    ("逛水族馆", "水族馆的大水槽前，蓝色的光映在脸上，鱼群游过", "am pm", "view"),
    ("撸猫", "猫咖里，腿上趴着一只橘猫，旁边还有几只猫在睡觉", "am pm eve", "place"),
    ("玩桌游", "桌游店，桌上摊着卡牌、骰子和棋子", "pm eve", "place"),
    ("抓娃娃", "商场里的娃娃机前，盯着里面的爪子", "pm eve", "place"),
    ("逛花市", "花市里，四周是一桶桶鲜花，怀里抱着一小束花", "am pm", "place"),
    ("骑车", "湖边的骑行道，扶着自行车停在路边", "am pm", "view"),
    ("野餐", "公园的草坪上铺着格子野餐垫，上面有水果和三明治", "am pm", "place"),
    ("逛夜市", "热闹的夜市，两边是亮着灯的小摊", "eve", "place"),
    ("唱K", "KTV 包厢里，拿着麦克风，屏幕的彩光打在脸上", "eve", "place"),
    ("逛游乐园", "游乐园里，背后是旋转木马和摩天轮", "am pm eve", "place"),
    ("打羽毛球", "体育馆的羽毛球场，手里拿着球拍", "am pm eve", "place"),
]
ACT_SHOTS_SOLO = [
    "手机前置摄像头自拍，小克一只手伸出画面外举着手机，半身入镜，背后能看出在做什么",
    "别人帮忙拍的全身照，小克自然地摆了个姿势",
    "抓拍，小克正专心做事，没看镜头，侧脸或者低着头",
]
ACT_SHOTS_KIND = {
    "view": "背影照，小克背对镜头站着，眼前的景色占了画面大半，只看得到她的背影和一点侧脸轮廓",
    "craft": "近景，画面主体是手上正在做的东西，带到小克的手、半个身子和低头的脸",
    "place": "稍远一点的环境照，这个地方的样子占了大半个画面，小克在画面三分之一处",
}
ACT_SHOTS_GROUP = [
    "合照自拍，小克举着手机，和{names}挤在一起入镜，背后是这里的环境",
    "路人帮忙拍的合照，小克和{names}站在一起，有人比剪刀手",
    "抓拍，小克和{names}正在一起{act}，在说笑，没人看镜头",
    "小克拍的照片，{names}正在{act}，画面边缘露出小克的手",
]


def pick_activity(slot, rng=None, avoid=()):
    """返回 (做的事, 画面, 类型)。"""
    rng = rng or random.Random()
    when = {"outing_am": "am", "outing_pm": "pm", "outing_eve": "eve"}.get(slot, "pm")
    fit = [a for a in ACTIVITIES if when in a[2].split()]
    options = [a for a in fit if a[0] not in avoid] or fit
    act, scene, _when, kind = rng.choice(options)
    return act, scene, kind


def pick_act_shot(act, kind, company, rng=None):
    rng = rng or random.Random()
    if company:
        return rng.choice(ACT_SHOTS_GROUP).format(names=draw_names(company), act=act)
    return rng.choice(ACT_SHOTS_SOLO + [ACT_SHOTS_KIND.get(kind, ACT_SHOTS_KIND["place"])] * 2)


def _rand_time(day, slot, rng):
    (h1, m1), (h2, m2) = WINDOWS[slot]
    start = dt.datetime.combine(day, dt.time(h1, m1))
    end = dt.datetime.combine(day, dt.time(h2, m2))
    return start + dt.timedelta(seconds=rng.randint(0, int((end - start).total_seconds())))


def day_plan(day, rng=None):
    rng = rng or random.Random()
    slots = ["breakfast", "lunch", "dinner"]
    if rng.random() < SNACK_CHANCE:
        slots.append(rng.choice(["snack", "tea"]))
    if rng.random() < NIGHT_CHANCE:
        slots.append("night")
    plan = [{"slot": s, "at": _rand_time(day, s, rng).timestamp()} for s in slots]
    for s, chance in OUTING_CHANCE.items():  # 随机出门做点什么，和饭点隔开
        if rng.random() >= chance:
            continue
        for _ in range(30):
            at = _rand_time(day, s, rng).timestamp()
            if all(abs(at - q["at"]) >= MIN_GAP for q in plan):
                plan.append({"slot": s, "at": at})
                break
    return sorted(plan, key=lambda p: p["at"])


def pick_dish(slot, rng=None, avoid=()):
    rng = rng or random.Random()
    options = [d for d in DISHES[slot] if d[0] not in avoid] or DISHES[slot]
    dish, country = rng.choice(options)
    country_short = country.replace("中国", "") or "中国"
    place = rng.choice(PLACES).format(c=country_short)
    return dish, country, place


def meal_slot_now(now=None):
    """临时被问「吃了什么」、当天还没吃过东西时，按现在的时间算这是哪一餐。"""
    t = dt.datetime.fromtimestamp(now) if now else dt.datetime.now()
    h = t.hour + t.minute / 60
    if 5 <= h < 10.5:
        return "breakfast"
    if 10.5 <= h < 16:
        return "lunch"
    if 16 <= h < 21:
        return "dinner"
    return "night"


DOING_REUSE_SECONDS = 90 * 60  # 90 分钟内再问「在干嘛」，还是同一件事、同一张图


class Diary:
    """小克每天的记忆：吃过什么、做过什么（带图），一天一个 JSON 文件。
    {"meals": {slot: {dish, country, place, image, comment, at, group_posted}}, "doing": [{act, image, at}],
     "plan": [...], "sent": [...]}"""

    def __init__(self, root):
        import os
        self.root = root
        os.makedirs(root, exist_ok=True)

    def _path(self, day):
        import os
        return os.path.join(self.root, f"{day.isoformat()}.json")

    def load(self, day=None):
        import json
        day = day or dt.date.today()
        try:
            with open(self._path(day), encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            data = {}
        data.setdefault("meals", {})
        data.setdefault("doing", [])
        data.setdefault("outings", {})
        data.setdefault("sent", [])
        return data

    def save(self, data, day=None):
        import json, os
        day = day or dt.date.today()
        tmp = self._path(day) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        os.replace(tmp, self._path(day))

    def latest_meal(self, data):
        """今天最近吃的那一餐（图片文件还在的）。"""
        import os
        meals = [dict(m, slot=s) for s, m in data["meals"].items() if m.get("image") and os.path.isfile(m["image"])]
        return max(meals, key=lambda m: m["at"]) if meals else None

    def recent_doing(self, data, now):
        import os
        items = list(data["doing"]) + list((data.get("outings") or {}).values())
        for d in sorted(items, key=lambda d: d.get("at", 0), reverse=True):
            if now - d["at"] <= DOING_REUSE_SECONDS and os.path.isfile(d.get("image", "")):
                return d
        return None

    def keep_image(self, src, name):
        """把图复制进日记目录（画图插件的输出目录会定期清理）。"""
        import os, shutil
        img_dir = os.path.join(self.root, "images")
        os.makedirs(img_dir, exist_ok=True)
        dst = os.path.join(img_dir, name + os.path.splitext(src)[1])
        shutil.copy2(src, dst)
        return dst

    def summary(self, data):
        """给大模型看的今日记忆，让文字聊天也和发过的照片一致。"""
        lines = []
        for slot, m in sorted(data["meals"].items(), key=lambda kv: kv[1]["at"]):
            t = dt.datetime.fromtimestamp(m["at"]).strftime("%H:%M")
            who = f"和{m['company']}一起" if m.get("company") else ""
            lines.append(f"- {t} {SLOT_LABEL.get(slot, slot)}：{who}在{m['place']}吃了{m['dish']}（{m['country']}）")
        for o in sorted((data.get("outings") or {}).values(), key=lambda o: o.get("at", 0)):
            t = dt.datetime.fromtimestamp(o["at"]).strftime("%H:%M")
            who = f"和{o['company']}一起" if o.get("company") else "一个人"
            lines.append(f"- {t} {who}{o['act']}（{o.get('scene', '')}）")
        for d in data["doing"]:
            t = dt.datetime.fromtimestamp(d["at"]).strftime("%H:%M")
            lines.append(f"- {t} 在做：{d['act']}")
        return "\n".join(lines)


def due(plan, sent, now):
    """返回 (要发的那一餐, 要跳过的那些)。"""
    to_skip, to_send = [], None
    for p in plan:
        if p["slot"] in sent or p["at"] > now:
            continue
        if now - p["at"] > LATE_LIMIT:
            to_skip.append(p)
        elif to_send is None:
            to_send = p
    return to_send, to_skip
