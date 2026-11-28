"""小克按群的回复模式（参考黑塔的回复模式切换）。

存在 ~/fish-bot/astrbot/data/plugin_data/astrbot_plugin_reply_mode/groups.json：
  {"default": {"mode": "watch", "threshold": null},
   "groups": {"群号": {"mode": "called", "threshold": 0.4}}}
- watch  ：被叫立即回 + 监听接话（没被叫时由 Jev 判断要不要接话，threshold 是这个群的接话阈值，null = 用插件的全局阈值）
- called ：仅被叫才回（@小克、提到小克、追问），不读空气
- mute   ：不说话（这个群里任何消息都不回；饭点发图等定时任务不受影响）
写：控制台 8899「回复模式」页、QQ 群里管理员说「小克切换到 …」。读：astrbot_plugin_reply_mode（静音拦截）、
group_chat_plus（读空气前看模式和阈值）。只用标准库；按文件修改时间缓存，改了立刻生效。
"""
import json
import os
import threading
import time

PATH = os.path.expanduser("~/fish-bot/astrbot/data/plugin_data/astrbot_plugin_reply_mode/groups.json")
MODES = {
    "watch": "被叫立即回 + 监听接话",
    "called": "仅被叫才回",
    "mute": "不说话",
}
DEFAULT = {"mode": "watch", "threshold": None}
_lock = threading.Lock()
_cache = {"mtime": None, "data": None}


def _empty():
    return {"default": dict(DEFAULT), "groups": {}}


def load():
    try:
        mtime = os.path.getmtime(PATH)
    except OSError:
        return _empty()
    if _cache["mtime"] == mtime and _cache["data"] is not None:
        return _cache["data"]
    try:
        with open(PATH, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            data = _empty()
    except Exception:
        data = _empty()
    data.setdefault("default", dict(DEFAULT))
    data.setdefault("groups", {})
    _cache.update(mtime=mtime, data=data)
    return data


def _clean_threshold(v):
    if v in (None, ""):
        return None
    v = float(v)
    if not 0.0 <= v <= 1.0:
        raise ValueError("接话阈值要在 0 到 1 之间")
    return round(v, 2)


def get(group_id):
    """这个群的 {"mode", "threshold", "custom"}；没单独设置就用 default。"""
    data = load()
    d = data.get("default") or DEFAULT
    g = (data.get("groups") or {}).get(str(group_id or "")) or {}
    mode = g.get("mode") if g.get("mode") in MODES else (d.get("mode") if d.get("mode") in MODES else "watch")
    th = g.get("threshold") if "threshold" in g else d.get("threshold")
    try:
        th = _clean_threshold(th)
    except (TypeError, ValueError):
        th = None
    return {"mode": mode, "threshold": th, "custom": bool(g)}


def save(data):
    os.makedirs(os.path.dirname(PATH), exist_ok=True)
    data["updated"] = time.time()
    tmp = PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, PATH)
    _cache.update(mtime=None, data=None)


def set_group(group_id, mode=None, threshold="keep", name=None):
    """改一个群。mode=None 不改模式；threshold="keep" 不改阈值；mode="inherit" 删掉这个群的单独设置。"""
    gid = str(group_id)
    if not gid.isdigit():
        raise ValueError("群号无效")
    with _lock:
        data = json.loads(json.dumps(load()))
        groups = data.setdefault("groups", {})
        if mode == "inherit":
            groups.pop(gid, None)
        else:
            g = groups.setdefault(gid, {})
            if mode is not None:
                if mode not in MODES:
                    raise ValueError(f"不认识的模式：{mode}")
                g["mode"] = mode
            if threshold != "keep":
                g["threshold"] = _clean_threshold(threshold)
            if name:
                g["name"] = str(name)[:60]
        save(data)
    return get(gid)


def set_default(mode=None, threshold="keep"):
    with _lock:
        data = json.loads(json.dumps(load()))
        d = data.setdefault("default", dict(DEFAULT))
        if mode is not None:
            if mode not in MODES:
                raise ValueError(f"不认识的模式：{mode}")
            d["mode"] = mode
        if threshold != "keep":
            d["threshold"] = _clean_threshold(threshold)
        save(data)
    return data["default"]


# QQ 里说的名字 → 模式（和黑塔的叫法尽量对上：仅关键词 = 仅被叫，监听 = 监听接话）
ALIASES = {
    "watch": ["监听接话", "监听", "接话", "读空气", "被叫立即回+监听接话", "关键词立即回+监听接话", "正常", "默认", "4"],
    "called": ["仅被叫才回", "仅被叫", "被叫才回", "仅关键词", "只回关键词", "仅包含关键词才回复", "只在被叫时回", "1"],
    "mute": ["不说话", "静音", "闭嘴", "安静", "别说话", "0"],
}


def parse_mode(text):
    s = "".join(str(text or "").split()).strip("。.!！~～「」\"'").replace("＋", "+")
    for mode, names in ALIASES.items():
        if s in names or s == mode:
            return mode
    return None
