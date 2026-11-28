"""小克饭点发图 + 每日记忆的纯逻辑测试。用法：python3 test_meal_plan.py（在插件目录下）。"""
import datetime as dt
import os
import random
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import meal_plan as mp


class MealPlanTest(unittest.TestCase):
    def test_windows_and_fixed_meals(self):
        day = dt.date(2026, 11, 9)
        seen = set()
        for seed in range(300):
            plan = mp.day_plan(day, random.Random(seed))
            slots = [p["slot"] for p in plan]
            for s in ("breakfast", "lunch", "dinner"):
                self.assertIn(s, slots)
            self.assertFalse({"snack", "tea"} <= set(slots))  # 零食和下午茶二选一
            for p in plan:
                t = dt.datetime.fromtimestamp(p["at"])
                (h1, m1), (h2, m2) = mp.WINDOWS[p["slot"]]
                self.assertTrue(dt.time(h1, m1) <= t.time() <= dt.time(h2, m2), (p["slot"], t))
                self.assertEqual(t.date(), day)
            seen.update(slots)
            self.assertEqual([p["at"] for p in plan], sorted(p["at"] for p in plan))
        self.assertEqual(seen, set(mp.WINDOWS))  # 零食、下午茶、宵夜都会随机出现

    def test_due_and_skip(self):
        now = 1_000_000
        plan = [{"slot": "breakfast", "at": now - 3 * 3600}, {"slot": "lunch", "at": now - 60},
                {"slot": "dinner", "at": now + 3600}]
        todo, skip = mp.due(plan, [], now)
        self.assertEqual(todo["slot"], "lunch")
        self.assertEqual([p["slot"] for p in skip], ["breakfast"])  # 迟到太久（重启）直接跳过
        todo, skip = mp.due(plan, ["breakfast", "lunch"], now)
        self.assertIsNone(todo)

    def test_dish_world_and_avoid(self):
        countries = {mp.pick_dish("lunch", random.Random(i))[1] for i in range(200)}
        self.assertGreater(len(countries), 8)
        first = mp.DISHES["dinner"][0][0]
        for i in range(50):
            self.assertNotEqual(mp.pick_dish("dinner", random.Random(i), avoid=[first])[0], first)

    def test_slot_now(self):
        at = lambda h, m=0: dt.datetime(2026, 11, 9, h, m).timestamp()
        self.assertEqual(mp.meal_slot_now(at(7)), "breakfast")
        self.assertEqual(mp.meal_slot_now(at(12)), "lunch")
        self.assertEqual(mp.meal_slot_now(at(15)), "lunch")
        self.assertEqual(mp.meal_slot_now(at(18)), "dinner")
        self.assertEqual(mp.meal_slot_now(at(23)), "night")

    def test_diary_memory(self):
        root = tempfile.mkdtemp()
        d = mp.Diary(root)
        img = os.path.join(root, "x.png")
        open(img, "wb").write(b"png")
        data = d.load()
        self.assertIsNone(d.latest_meal(data))
        now = dt.datetime.now().timestamp()
        data["meals"]["breakfast"] = {"dish": "豆浆油条", "country": "中国", "place": "早点摊", "comment": "",
                                      "image": d.keep_image(img, "b"), "at": now - 5 * 3600}
        data["meals"]["lunch"] = {"dish": "海南鸡饭", "country": "新加坡", "place": "小店", "comment": "不错",
                                  "image": d.keep_image(img, "l"), "at": now - 3600}
        data["doing"].append({"act": "看书", "image": d.keep_image(img, "d"), "at": now - 600})
        d.save(data)
        data = d.load()
        self.assertEqual(d.latest_meal(data)["dish"], "海南鸡饭")  # 下午问「吃了什么」→ 中午那张
        self.assertEqual(d.recent_doing(data, now)["act"], "看书")
        self.assertIsNone(d.recent_doing(data, now + 3 * 3600))  # 过了很久就重新拍
        s = d.summary(data)
        self.assertIn("海南鸡饭", s)
        self.assertIn("看书", s)
        self.assertLess(s.index("豆浆油条"), s.index("海南鸡饭"))


class VarietyTest(unittest.TestCase):
    def test_outings_keep_gap_from_meals(self):
        for seed in range(200):
            plan = mp.day_plan(dt.date(2026, 11, 10), random.Random(seed))
            outs = [p for p in plan if mp.is_outing(p["slot"])]
            for o in outs:
                for q in plan:
                    if q is not o:
                        self.assertGreaterEqual(abs(o["at"] - q["at"]), mp.MIN_GAP)
        self.assertTrue(any(mp.is_outing(p["slot"]) for s in range(20)
                            for p in mp.day_plan(dt.date(2026, 11, 10), random.Random(s))))

    def test_company_and_shots(self):
        rng = random.Random(1)
        seen_alone = seen_group = False
        for _ in range(300):
            c = mp.pick_company(rng)
            self.assertLessEqual(len(c), 2)
            self.assertEqual(len(set(c)), len(c))
            shot = mp.pick_meal_shot(c, rng)
            if c:
                seen_group = True
                self.assertIn(mp.draw_names(c), shot)
            else:
                seen_alone = True
                self.assertNotIn("{names}", shot)
        self.assertTrue(seen_alone and seen_group)
        self.assertEqual(mp.call_names(["DeepSeek", "Gemini"]), "大肥鱼和哈基米")

    def test_activity_fits_slot_and_avoids(self):
        for slot, when in (("outing_am", "am"), ("outing_pm", "pm"), ("outing_eve", "eve")):
            fit = {a[0] for a in mp.ACTIVITIES if when in a[2].split()}
            for s in range(50):
                act, scene, kind = mp.pick_activity(slot, random.Random(s), avoid=["逛街"])
                self.assertIn(act, fit)
                self.assertNotEqual(act, "逛街")
                shot = mp.pick_act_shot(act, kind, [], random.Random(s))
                self.assertTrue(shot)

    def test_recent_doing_includes_outing(self):
        import tempfile, os, time
        d = mp.Diary(tempfile.mkdtemp())
        img = os.path.join(d.root, "x.png"); open(img, "wb").close()
        data = d.load()
        now = time.time()
        data["outings"]["outing_pm"] = {"act": "拼豆", "scene": "桌上", "company": "大肥鱼", "image": img, "at": now - 60}
        self.assertEqual(d.recent_doing(data, now)["act"], "拼豆")
        self.assertIn("和大肥鱼一起拼豆", d.summary(data))


if __name__ == "__main__":
    unittest.main(verbosity=1)
