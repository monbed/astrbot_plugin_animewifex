"""插件的离线测试：用 _stubs.py 里的替身代替 AstrBot，不联网、不需要安装 AstrBot

在插件目录下运行：python -m unittest discover -s tests -v
"""

import ast
import asyncio
import glob
import importlib.util
import json
import os
import random
import re
import shutil
import struct
import sys
import tempfile
import threading
import time
import types
import unittest
import zlib
from datetime import datetime
from unittest import mock
from urllib.parse import unquote
from zoneinfo import ZoneInfo

import _stubs

main = _stubs.load_plugin()
storage = __import__(f"{_stubs.PACKAGE}.storage", fromlist=["storage"])
texts = __import__(f"{_stubs.PACKAGE}.texts", fromlist=["texts"])
views = __import__(f"{_stubs.PACKAGE}.views", fromlist=["views"])
render = __import__(f"{_stubs.PACKAGE}.render", fromlist=["render"])
panel = __import__(f"{_stubs.PACKAGE}.panel", fromlist=["panel"])
sync = __import__(f"{_stubs.PACKAGE}.sync", fromlist=["sync"])

TODAY = datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()
GID = "555"
POOL = [
    "img1/原神!胡桃.jpg",
    "img1/原神!胡桃.png",
    "img1/原神!甘雨.jpg",
    "img1/原神!刻晴.jpg",
    "img1/Fate!远坂凛.jpg",
    "img1/Fate!间桐樱.jpg",
    "img1/崩坏系列!爱莉希雅.jpg",
    "img1/此花亭奇谭!樱.jpg",
    "img2/火影忍者!樱.png",
    "img2/独立角色.png",
]


def read_source(name: str) -> str:
    with open(os.path.join(_stubs.ROOT, name), "r", encoding="utf-8") as f:
        return f.read()


def make_profiles(counts: dict, stats: dict | None = None) -> dict:
    """{用户: 收集数} -> 图鉴档案，角色取自 POOL 之外的编号角色，解锁时间各不相同"""
    profiles = {}
    for uid, count in counts.items():
        profiles[uid] = {
            "nick": f"群友{uid}",
            "wives": {
                f"作品{i % 4}!角色{i}": f"{TODAY[:4]}-01-{i % 27 + 1:02d}T08:00:00"
                for i in range(count)
            },
            "stats": dict((stats or {}).get(uid, {})),
        }
    return profiles


def pool_keys(count: int = 300, skip=()) -> set:
    """和 make_profiles 配套的图片池角色键：编号 0..count-1 的角色，skip 里的编号除外"""
    return {f"作品{i % 4}!角色{i}" for i in range(count) if i not in skip}


# ==================== 文案 ====================


class TextsTest(unittest.TestCase):
    def setUp(self):
        self.schema = json.loads(read_source("_conf_schema.json"))

    def test_schema_defaults_match_code(self):
        """配置面板里的默认文案与代码里的一致，键也一一对应"""
        for option, defaults in texts.TEXT_GROUPS:
            items = self.schema[option]["items"]
            self.assertEqual(list(items), list(defaults), option)
            for key, default in defaults.items():
                self.assertEqual(items[key]["default"], default, f"{option}.{key}")
                self.assertEqual(items[key]["type"], "string")

    def test_keys_are_unique_across_groups(self):
        self.assertFalse(set(texts.REPLY_DEFAULTS) & set(texts.HINT_DEFAULTS))

    def test_placeholders_are_documented(self):
        """默认文案里用到的占位符，都写在了这一条的说明里"""
        for option, defaults in texts.TEXT_GROUPS:
            for key, default in defaults.items():
                hint = self.schema[option]["items"][key]["hint"]
                for name in texts.PLACEHOLDER.findall(default):
                    self.assertIn("{" + name + "}", hint, f"{option}.{key}")

    def test_every_key_is_used_and_known(self):
        """代码里取的文案键都存在；文案表里也没有用不到的键"""
        source = read_source("main.py")
        known = set(texts.REPLY_DEFAULTS) | set(texts.HINT_DEFAULTS)
        for key in re.findall(r'_say(?:_at)?\(\s*"(\w+)"', source):
            self.assertIn(key, known)
        for key in known:
            self.assertIn(f'"{key}"', source, f"{key} 没有被用到")

    def test_documented_placeholders_are_filled(self):
        """说明里写了能用的占位符，代码里每一处取这条文案时都传了这个值"""
        passed: dict[str, list[set]] = {}
        for node in ast.walk(ast.parse(read_source("main.py"))):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in ("_say", "_say_at")
                and node.args
            ):
                continue
            first = node.args[0]
            if isinstance(first, ast.Constant):
                keys = [first.value]
            elif isinstance(first, ast.IfExp):
                keys = [first.body.value, first.orelse.value]
            else:
                # 键放在变量里的几处（重置失败的三种结果等），这里核对不了
                continue
            names = {kw.arg for kw in node.keywords if kw.arg}
            if any(kw.arg is None for kw in node.keywords):
                # **self._wife_values(img)
                names |= {"角色", "作品", "老婆"}
            for key in keys:
                passed.setdefault(key, []).append(names)

        checked = 0
        for option, _ in texts.TEXT_GROUPS:
            for key, item in self.schema[option]["items"].items():
                documented = set(texts.PLACEHOLDER.findall(item["hint"]))
                documented.discard(texts.AT_MARK.strip("{}"))
                for names in passed.get(key, ()):
                    self.assertLessEqual(documented, names, f"{option}.{key}")
                    checked += 1
        self.assertGreater(checked, 40)

    def test_fill_text(self):
        self.assertEqual(texts.fill_text("{昵称}好，{没有的}", {"昵称": "小明"}), "小明好，{没有的}")
        # 只替换一遍：昵称里的花括号不会被再次替换
        self.assertEqual(
            texts.fill_text("{昵称}{上限}", {"昵称": "{上限}", "上限": 3}), "{上限}3"
        )

    def test_load_texts_falls_back(self):
        loaded = texts.load_texts(
            {"hint_texts": {"ntr_limit": "  ", "ntr_self": 5, "ntr_off": "关了"}}
        )
        self.assertEqual(loaded["ntr_limit"], texts.HINT_DEFAULTS["ntr_limit"])
        self.assertEqual(loaded["ntr_self"], texts.HINT_DEFAULTS["ntr_self"])
        self.assertEqual(loaded["ntr_off"], "关了")
        self.assertEqual(loaded["wife"], texts.REPLY_DEFAULTS["wife"])
        self.assertEqual(texts.load_texts({"reply_texts": "坏的"})["wife"], texts.REPLY_DEFAULTS["wife"])

    def test_split_at(self):
        self.assertEqual(texts.split_at("已重置{目标}的{功能}次数", {"功能": "牛"}), ("已重置", "的牛次数"))
        self.assertEqual(texts.split_at("{目标}你好{目标}", {}), ("", "你好"))
        self.assertEqual(texts.split_at("已重置{功能}", {"功能": "牛"}), ("已重置牛", None))


# ==================== 列表内容：文字版与图片版 ====================


class ViewsTest(unittest.TestCase):
    """图片卡片上出现的每一项内容，文字版里也要有"""

    def assert_card_in_text(self, view):
        text, card = view.text, view.card
        progress = card.get("progress")
        if progress:
            self.assertIn(progress["label"], text)
            self.assertIn(f" {progress['count']} ", text)
            if progress["total"]:
                self.assertIn(f"/ {progress['total']} 位", text)
                self.assertIn(f"{progress['percent']}%", text)
        for stat in card.get("stats", ()):
            # 文字版的说法不完全一样（「参与 5 人」写成「5 人参与」），只核对数值和单位
            self.assertRegex(text, rf"(?<!\d){stat['value']} ?{stat['unit']}")
        for tag in card.get("tags", ()):
            self.assertIn(f"{tag['text']}×{tag['count']}", text)
        if card.get("tags"):
            self.assertIn(card["tags_title"], text)
        for line in card.get("footer", ()):
            # 页码在文字版里写成「第 1/2 页」，卡片上是「第 1 / 2 页」
            self.assertIn(line.replace(" ", ""), text.replace(" ", ""))
        for section in card["sections"]:
            if section.get("title"):
                self.assertIn(section["title"], text)
            if section.get("note"):
                self.assertIn(section["note"], text)
            if not section["items"] and section.get("empty"):
                self.assertIn(section["empty"], text)
            for item in section["items"]:
                kind = section["kind"]
                if kind == "grid":
                    self.assertIn(item["name"], text)
                    for field in ("source", "foot"):
                        if item.get(field):
                            self.assertIn(item[field], text)
                    if item.get("badge") and item["badge"] != "我的":
                        self.assertIn(item["badge"], text)
                elif kind == "rank":
                    if item.get("note"):
                        self.assertIn(f"你：{item['note']}", text)
                    elif item.get("out"):
                        self.assertIn(f"你：第 {item['no']} 名 — {item['value']} {item['unit']}", text)
                    else:
                        mark = "（你）" if item["me"] else ""
                        self.assertIn(
                            f"{item['no']}. {item['name']} — {item['value']} {item['unit']}{mark}\n",
                            text + "\n",
                        )
                elif kind == "medals":
                    value = item["value"]
                    if item["me"] and item is section["items"][-1] and len(section["items"]) > views.GALLERY_TOP_N:
                        self.assertIn(f"你：第 {item['rank']} 名 — {value}", text)
                    else:
                        mark = "（你）" if item["me"] else ""
                        self.assertIn(f"{item['rank']}. {item['name']} — {value}{mark}\n", text + "\n")
                elif kind == "help":
                    usage = f"{item['cmd']} {item['args']}" if item["args"] else item["cmd"]
                    self.assertIn(f"• {usage} - {item['desc']}", text)

    def test_help(self):
        view = views.help_view()
        self.assert_card_in_text(view)
        # 指令表里的每条指令都能触发；能触发的指令也都写进了帮助
        plugin_commands = set(re.findall(r'^\s+"(\S+)": \(self\.\w+, ARG_', read_source("main.py"), re.M))
        listed = {cmd for _, _, _, commands in texts.HELP_SECTIONS for cmd, _, _ in commands}
        self.assertEqual(plugin_commands - {"老婆帮助", "切换NTR开关状态"}, listed)

    def group_cfg(self):
        cfg = {
            str(1000 + i): {"img": POOL[i], "date": TODAY, "owner": f"群友{i}"}
            for i in range(2, 8)
        }
        cfg["1009"] = {"img": POOL[2], "date": TODAY, "owner": "撞车的人"}
        cfg["1010"] = {"img": POOL[9], "date": "2020-01-01", "owner": "昨天的人"}
        return cfg

    def test_group_wives(self):
        for uid in ("1003", "1009", "2000"):
            for size in (4, 30):
                for page in (0, 1, 2, 9):
                    view = views.group_wives_view(self.group_cfg(), uid, page, TODAY, size)
                    self.assert_card_in_text(view)
                    self.assertNotIn("昨天的人", view.text)
        view = views.group_wives_view(self.group_cfg(), "1005", 1, TODAY, 4)
        # 自己的老婆排第一并做了标记，两边都一样
        self.assertTrue(view.card["sections"][0]["items"][0]["mine"])
        self.assertTrue(view.text.split("\n")[2].startswith("👉 "))
        self.assertIn("共 7 人 · 6 位老婆 · 撞老婆 1 组", view.text)
        self.assertIsNone(views.group_wives_view({}, "1003", 1, TODAY, 30))
        # 一页放得下时和加翻页之前一样，不显示页码
        view = views.group_wives_view(self.group_cfg(), "1005", 1, TODAY, 30)
        self.assertNotIn("页", view.text)
        self.assertEqual(view.card["footer"], [])
        self.assertTrue(view.text.split("\n")[1].startswith("👉 "))

    @staticmethod
    def many_wives(people, wives):
        """people 个人抽了 wives 位不同的老婆（people 大于 wives 时有人撞老婆）"""
        return {
            str(1000 + i): {
                "img": f"img1/作品!角色{i % wives:02d}.jpg",
                "date": TODAY,
                "owner": f"群友{i:02d}",
            }
            for i in range(people)
        }

    def test_group_wives_pages_cover_everyone_once(self):
        """翻完所有页，今天的每位老婆正好出现一次；自己的在第一页第一位，撞老婆的紧随其后"""
        for people, wives, size, expected_pages in (
            (30, 30, 30, 1),
            (31, 31, 30, 2),
            (50, 45, 30, 2),
            (50, 45, 4, 12),
            (9, 9, 4, 3),
        ):
            cfg = self.many_wives(people, wives)
            uid = str(1000 + people - 1)
            pages = [
                views.group_wives_view(cfg, uid, n, TODAY, size)
                for n in range(1, expected_pages + 1)
            ]
            names = [i["name"] for v in pages for i in v.card["sections"][0]["items"]]
            self.assertEqual(len(names), wives, (people, wives, size))
            self.assertEqual(len(set(names)), wives)
            first = pages[0].card["sections"][0]["items"]
            self.assertTrue(first[0]["mine"])
            self.assertEqual(sum(1 for v in pages for i in v.card["sections"][0]["items"] if i["mine"]), 1)
            # 撞老婆的都排在不撞的前面
            marks = [bool(i["mark"]) for v in pages for i in v.card["sections"][0]["items"]][1:]
            self.assertEqual(marks, sorted(marks, reverse=True))
            for number, view in enumerate(pages, 1):
                self.assert_card_in_text(view)
                self.assertLessEqual(len(view.card["sections"][0]["items"]), size)
                # 人数、老婆数每一页都有
                self.assertEqual(view.text.split("\n")[0], pages[0].text.split("\n")[0])
                self.assertEqual(view.card["stats"], pages[0].card["stats"])
                hint = f"发送「群老婆 {number + 1}」查看下一页"
                self.assertEqual(hint in view.text.split("\n"), number < expected_pages)
                self.assertEqual(hint in view.card["footer"], number < expected_pages)
                if expected_pages > 1:
                    self.assertEqual(view.text.split("\n")[1], f"—— 第 {number}/{expected_pages} 页 ——")
                    self.assertEqual(view.card["footer"][0], f"第 {number} / {expected_pages} 页")
                else:
                    self.assertNotIn("页", view.text)
                self.assertNotIn("没有列出", view.text)

    def test_group_wives_page_out_of_range(self):
        """页码不存在时的说明和图鉴用的是同一句"""
        cfg = self.many_wives(50, 45)
        small = self.many_wives(3, 3)

        def view(data, page):
            return views.group_wives_view(data, "1049", page, TODAY, 30)

        cases = [
            (small, 2, 1, "没有第 2 页，已显示最后一页（共 1 页）"),
            (cfg, 3, 2, "没有第 3 页，已显示最后一页（共 2 页）"),
            (cfg, 0, 1, "页码从 1 开始，已显示第 1 页（共 2 页）"),
        ]
        for data, asked, actual, note in cases:
            got, expected = view(data, asked), view(data, actual)
            self.assertIn(note, got.text.split("\n"))
            self.assertIn(note, got.card["footer"])
            self.assertEqual(got.text.replace(note + "\n", ""), expected.text)
            self.assertEqual([x for x in got.card["footer"] if x != note], expected.card["footer"])
            self.assertEqual(got.card["sections"], expected.card["sections"])
        # 和老婆图鉴、群老婆图鉴的说明一字不差
        profiles = make_profiles({"1": 3})
        note = cases[0][3]
        self.assertIn(note, views.gallery_view(profiles, "1", "1", "甲", 2, TODAY, 20, set()).text)
        self.assertIn(note, views.group_gallery_view(profiles, "1", 2, TODAY, 20, set()).text)
        self.assertIn(note, view(small, 2).text)

    def test_gallery(self):
        profiles = make_profiles(
            {"1": 26, "2": 9, "3": 9, "4": 1},
            {"1": {"ntr_ok": 4, "ntr_lost": 1, "revenge_ok": 2}, "2": {"ntr_lost": 3}},
        )
        for tid, uid in (("1", "1"), ("2", "1"), ("4", "4")):
            for page in (0, 1, 2, 99):
                for pool in (set(), pool_keys(), pool_keys(skip=(0, 1, 2)), pool_keys(2)):
                    view = views.gallery_view(profiles, tid, uid, "发送者", page, TODAY, 20, pool)
                    self.assert_card_in_text(view)
        first = views.gallery_view(profiles, "1", "1", "发送者", 1, TODAY, 20, pool_keys())
        second = views.gallery_view(profiles, "1", "1", "发送者", 2, TODAY, 20, pool_keys())
        self.assertIn("常遇作品", first.text)
        self.assertTrue(first.card["tags"])
        # 常遇作品只在第一页，两边都一样
        self.assertNotIn("常遇作品", second.text)
        self.assertFalse(second.card["tags"])
        self.assertEqual(len(second.card["sections"][0]["items"]), 6)
        self.assertIsNone(views.gallery_view(profiles, "9", "1", "", 1, TODAY, 20, set()))

    def test_progress_counts_only_characters_still_in_pool(self):
        """进度只算图片池里还有的角色，对不上的另外说明；名次和榜单照旧按全部记录算"""
        profiles = make_profiles({"1": 6, "2": 3})

        def personal(pool):
            return views.gallery_view(profiles, "1", "1", "甲", 1, TODAY, 20, pool)

        def group(pool):
            return views.group_gallery_view(profiles, "1", 1, TODAY, 20, pool)

        def chips(view):
            return [(s["label"], s["value"]) for s in view.card["stats"]]

        # 都对得上：和以前一样，没有多余的话
        view = personal(pool_keys(40))
        self.assertEqual(view.text.split("\n")[1], "已收集 6 / 40 位（15.0%），本群第 1 名")
        self.assertNotIn("已不在图库", view.text)
        self.assertNotIn("已不在图库", dict(chips(view)))
        self.assertEqual(
            group(pool_keys(40)).text.split("\n")[1], "全群已收集 6 / 40 位（15.0%），2 人参与"
        )

        # 图床删掉 / 改名了 2 位
        pool = pool_keys(40, skip=(0, 1))
        view = personal(pool)
        self.assertEqual(
            view.text.split("\n")[1],
            "已收集 4 / 38 位（10.5%），本群第 1 名，另有 2 位已不在图库",
        )
        self.assertEqual(
            (view.card["progress"]["count"], view.card["progress"]["total"]), (4, 38)
        )
        self.assertEqual(view.card["progress"]["percent"], "10.5")
        self.assertIn(("已不在图库", "2"), chips(view))
        # 图鉴里这 2 位还在，只是不计入进度
        self.assertEqual(len(view.card["sections"][0]["items"]), 6)
        view = group(pool)
        self.assertEqual(
            view.text.split("\n")[1],
            "全群已收集 4 / 38 位（10.5%），2 人参与，另有 2 位已不在图库",
        )
        self.assertEqual(chips(view), [("参与", "2"), ("已不在图库", "2")])
        # 榜单上的收集数不变
        self.assertIn("1. 群友1 — 6 位（你）", view.text)
        self.assertEqual(view.card["sections"][0]["items"][0]["value"], "6 位")

        # 换成一套很小的图库：以前会显示「已收集 6 / 2 位（100.0%）」
        view = personal({"作品1!角色5", "别的作品!别的角色"})
        self.assertEqual(
            view.text.split("\n")[1],
            "已收集 1 / 2 位（50.0%），本群第 1 名，另有 5 位已不在图库",
        )
        # 图库和图鉴完全对不上
        view = personal({"别的作品!别的角色"})
        self.assertIn("已收集 0 / 1 位（0.0%）", view.text)
        self.assertIn("另有 6 位已不在图库", view.text)
        self.assertEqual(view.card["progress"]["width"], 0.0)

        # 拿不到图片列表：无从区分，只显示图鉴里的数量
        view = personal(set())
        self.assertEqual(view.text.split("\n")[1], "已收集 6 位，本群第 1 名")
        self.assertEqual(view.card["progress"]["total"], 0)
        self.assertNotIn("已不在图库", view.text)

    def test_progress_never_exceeds_total(self):
        profiles = make_profiles({"1": 26, "2": 9})
        for size in (1, 2, 5, 9, 26, 27, 300):
            for skip in ((), (0,), tuple(range(0, 26, 2))):
                pool = pool_keys(size, skip) or {"别的作品!别的角色"}
                for view in (
                    views.gallery_view(profiles, "1", "1", "甲", 1, TODAY, 20, pool),
                    views.group_gallery_view(profiles, "1", 1, TODAY, 20, pool),
                ):
                    progress = view.card["progress"]
                    self.assertLessEqual(progress["count"], progress["total"])
                    self.assertLessEqual(progress["width"], 100.0)
                    self.assertEqual(progress["total"], len(pool))
                    gone = dict((s["label"], int(s["value"])) for s in view.card["stats"]).get(
                        "已不在图库", 0
                    )
                    # 进度里的 + 已不在图库的 = 图鉴里的全部角色
                    self.assertEqual(progress["count"] + gone, 26)
                    self.assert_card_in_text(view)

    def test_gallery_page_out_of_range(self):
        """要的页码不存在时显示最近的一页，并且说明，文字版和卡片都有"""
        profiles = make_profiles({"1": 26, "4": 3})

        def view(tid, page):
            return views.gallery_view(profiles, tid, tid, "发送者", page, TODAY, 20, set())

        def shown(v):
            return [item["name"] for item in v.card["sections"][0]["items"]]

        cases = [
            # (图鉴主人, 要的页码, 实际显示的页码, 说明)
            ("4", 2, 1, "没有第 2 页，已显示最后一页（共 1 页）"),
            ("4", 99, 1, "没有第 99 页，已显示最后一页（共 1 页）"),
            ("1", 3, 2, "没有第 3 页，已显示最后一页（共 2 页）"),
            ("1", 0, 1, "页码从 1 开始，已显示第 1 页（共 2 页）"),
        ]
        for tid, asked, actual, note in cases:
            got, expected = view(tid, asked), view(tid, actual)
            self.assertEqual(shown(got), shown(expected), (tid, asked))
            self.assertIn(note, got.text.split("\n"))
            self.assertIn(note, got.card["footer"])
            # 除了这句说明，内容和直接看那一页完全一样
            self.assertEqual(got.text.replace(note + "\n", ""), expected.text)
            self.assertEqual([x for x in got.card["footer"] if x != note], expected.card["footer"])
        # 页码存在时没有这句说明
        for tid, page in (("4", 1), ("1", 1), ("1", 2)):
            v = view(tid, page)
            self.assertNotIn("没有第", v.text)
            self.assertNotIn("页码从", v.text)
            self.assertFalse([x for x in v.card["footer"] if "没有第" in x or "页码从" in x])

    def test_group_gallery(self):
        profiles = make_profiles({"1": 26, "2": 9, "3": 9, "4": 5, "5": 1})
        for uid in ("1", "3", "5", "404"):
            for page in (0, 1, 2, 3, 99):
                for pool in (pool_keys(), pool_keys(skip=(0, 1, 2)), set()):
                    view = views.group_gallery_view(profiles, uid, page, TODAY, 8, pool)
                    self.assert_card_in_text(view)
        # 并列第二的两个人名次相同，文字版和卡片一致
        view = views.group_gallery_view(profiles, "5", 1, TODAY, 20, set())
        self.assertIn("2. 群友2 — 9 位\n2. 群友3 — 9 位", view.text)
        self.assertEqual([m["rank"] for m in view.card["sections"][0]["items"]], [1, 2, 2, 5])
        self.assertIsNone(
            views.group_gallery_view(make_profiles({"1": 0}), "1", 1, TODAY, 20, set())
        )

    def group_pages(self, count, page_size, uid="1"):
        """全群共 count 位角色时，从第 1 页一路翻到最后一页"""
        profiles = make_profiles({"1": count, "2": min(count, 3)})
        first = views.group_gallery_view(profiles, uid, 1, TODAY, page_size, set())
        pages = [first]
        while "查看更早解锁的老婆" in pages[-1].text:
            pages.append(
                views.group_gallery_view(profiles, uid, len(pages) + 1, TODAY, page_size, set())
            )
            self.assertLess(len(pages), 50)
        return profiles, pages

    @staticmethod
    def grid_of(view):
        return view.card["sections"][-1]

    def test_group_gallery_pages_cover_everything_once(self):
        """翻完所有页，本群解锁过的每个角色正好出现一次，顺序是从新到旧"""
        for count, page_size, expected_pages in (
            (3, 20, 1),
            (10, 20, 1),
            (11, 20, 2),
            (30, 20, 2),
            (31, 20, 3),
            (26, 4, 5),
        ):
            profiles, pages = self.group_pages(count, page_size)
            self.assertEqual(len(pages), expected_pages, (count, page_size))
            names = [item["name"] for view in pages for item in self.grid_of(view)["items"]]
            self.assertEqual(len(names), count)
            self.assertEqual(len(set(names)), count)
            dates = [
                profiles["1"]["wives"][f"作品{int(name[2:]) % 4}!{name}"] for name in names
            ]
            self.assertEqual(dates, sorted(dates, reverse=True))
            for number, view in enumerate(pages, 1):
                self.assert_card_in_text(view)
                size = len(self.grid_of(view)["items"])
                if number == 1:
                    self.assertEqual(size, min(count, views.GALLERY_RECENT_N))
                else:
                    self.assertLessEqual(size, page_size)
                if expected_pages > 1:
                    self.assertIn(f"—— 第 {number}/{expected_pages} 页 ——", view.text)
                    self.assertIn(f"第 {number} / {expected_pages} 页", view.card["footer"])
                else:
                    # 只有一页时和加翻页之前一样，不显示页码
                    self.assertNotIn("页", view.text)
                    self.assertEqual(view.card["footer"], [])
                hint = f"发送「群老婆图鉴 {number + 1}」查看更早解锁的老婆"
                self.assertEqual(hint in view.text, number < expected_pages)
                self.assertEqual(hint in view.card["footer"], number < expected_pages)

    def test_group_gallery_summary_only_on_first_page(self):
        _, (first, second, third) = self.group_pages(31, 20, uid="2")
        self.assertEqual([s["title"] for s in first.card["sections"]], ["收集最多", "最近解锁"])
        self.assertTrue(first.card["tags"])
        for view in (second, third):
            self.assertEqual([s["title"] for s in view.card["sections"]], ["更早解锁"])
            self.assertFalse(view.card["tags"])
            self.assertNotIn("收集最多", view.text)
            self.assertNotIn("常遇作品", view.text)
            self.assertNotIn("最近解锁", view.text)
            # 进度和参与人数每一页都有
            self.assertEqual(view.text.split("\n")[1], first.text.split("\n")[1])
            self.assertEqual(view.card["progress"], first.card["progress"])
            self.assertEqual(view.card["stats"], first.card["stats"])

    def test_group_gallery_page_out_of_range(self):
        profiles = make_profiles({"1": 31, "2": 3})

        def view(count_profiles, page):
            return views.group_gallery_view(count_profiles, "2", page, TODAY, 20, set())

        small = make_profiles({"1": 3})
        cases = [
            (small, 2, 1, "没有第 2 页，已显示最后一页（共 1 页）"),
            (profiles, 4, 3, "没有第 4 页，已显示最后一页（共 3 页）"),
            (profiles, 0, 1, "页码从 1 开始，已显示第 1 页（共 3 页）"),
        ]
        for data, asked, actual, note in cases:
            got, expected = view(data, asked), view(data, actual)
            self.assertIn(note, got.text.split("\n"))
            self.assertIn(note, got.card["footer"])
            # 除了这句说明，内容和直接看那一页完全一样
            self.assertEqual(got.text.replace(note + "\n", ""), expected.text)
            self.assertEqual([x for x in got.card["footer"] if x != note], expected.card["footer"])
            self.assertEqual(got.card["sections"], expected.card["sections"])
            self.assert_card_in_text(got)
        self.assertNotIn("没有第", view(profiles, 3).text)

    def test_rank(self):
        profiles = make_profiles(
            {str(i): 30 - i for i in range(1, 13)},
            {"1": {"ntr_ok": 3}, "2": {"ntr_ok": 3, "ntr_lost": 2}, "12": {"ntr_ok": 1}},
        )
        for uid in ("1", "7", "12", "404"):
            for selected in ([], ["gallery"], ["ntr_ok"], ["ntr_lost"], ["gallery", "ntr_ok"]):
                view = views.rank_view(profiles, uid, "发送者", selected, 5, 10)
                self.assert_card_in_text(view)
        view = views.rank_view(profiles, "12", "发送者", [], 5, 10)
        self.assertIn("📖 图鉴榜（前 5 名）", view.text)
        self.assertIn("查看单个榜单的前 10 名", view.text)
        # 三个榜都没数据时不出榜；点名的榜没数据时照常出榜
        empty = make_profiles({"1": 0})
        self.assertIsNone(views.rank_view(empty, "1", "", [], 5, 10))
        single = views.rank_view(empty, "1", "", ["ntr_ok"], 5, 10)
        self.assertIn("暂无数据", single.text)
        self.assert_card_in_text(single)

    def test_rank_ties(self):
        entries = views.rank(make_profiles({"a": 3, "b": 5, "c": 3, "d": 0}), "gallery")
        self.assertEqual([(e["uid"], e["rank"]) for e in entries], [("b", 1), ("a", 2), ("c", 2)])


# ==================== 图鉴旧记录清理 ====================


class CleanupTest(unittest.TestCase):
    POOL_KEYS = {storage.wife_key(img) for img in POOL}

    def profiles(self):
        return {
            "1": {
                "nick": "甲",
                "wives": {
                    "原神!胡桃": "2026-01-01",  # 还在
                    "fate!远坂凛": "2026-01-02",  # 只是大小写变了
                    "崩坏3!爱莉希雅": "2026-01-03",  # 整部作品改了名
                    "崩坏系列!爱莉希雅": "2026-01-09",  # 改名后又抽到过一次
                    "旧作!樱": "2026-01-04",  # 作品没了，但叫「樱」的有两位，认不出来
                    "已删除!路人": "2026-01-05",  # 图床删掉了
                    "原神!远坂凛": "2026-01-06",  # 作品还在，不去别的作品里找同名角色
                },
                "stats": {"ntr_ok": 2},
            },
            "2": {"nick": "乙", "wives": {"原神!甘雨": "2026-02-01"}, "stats": {}},
            "3": {"nick": "丙", "wives": {"Ｆａｔｅ!间桐 樱": "2026-03-01"}, "stats": {}},
        }

    def test_plan(self):
        profiles = self.profiles()
        before = json.dumps(profiles, ensure_ascii=False)
        plan = storage.plan_gallery_cleanup(profiles, self.POOL_KEYS)
        self.assertEqual(json.dumps(profiles, ensure_ascii=False), before, "预览不能改动数据")
        self.assertEqual(
            plan["rename"],
            {
                "fate!远坂凛": "Fate!远坂凛",
                "崩坏3!爱莉希雅": "崩坏系列!爱莉希雅",
                "Ｆａｔｅ!间桐 樱": "Fate!间桐樱",
            },
        )
        # 只有「整部作品改名」这一条是按角色名猜的
        self.assertEqual(plan["guessed"], ["崩坏3!爱莉希雅"])
        self.assertEqual(sorted(plan["remove"]), ["原神!远坂凛", "已删除!路人", "旧作!樱"])
        self.assertEqual(
            (plan["total"], plan["stale"], plan["renamed"], plan["removed"], plan["users"]),
            (9, 6, 3, 3, 2),
        )
        self.assertEqual(plan["renamed_guess"], 1)

    def test_apply(self):
        profiles = self.profiles()
        storage.apply_gallery_cleanup(
            profiles, storage.plan_gallery_cleanup(profiles, self.POOL_KEYS)
        )
        self.assertEqual(
            profiles["1"]["wives"],
            {
                "原神!胡桃": "2026-01-01",
                "Fate!远坂凛": "2026-01-02",
                # 两条并成一条，留较早的解锁时间
                "崩坏系列!爱莉希雅": "2026-01-03",
            },
        )
        self.assertEqual(profiles["1"]["stats"], {"ntr_ok": 2})
        self.assertEqual(profiles["2"]["wives"], {"原神!甘雨": "2026-02-01"})
        self.assertEqual(profiles["3"]["wives"], {"Fate!间桐樱": "2026-03-01"})
        # 清理过一遍之后没有可清理的了
        self.assertEqual(storage.plan_gallery_cleanup(profiles, self.POOL_KEYS)["stale"], 0)


class ImageListTest(unittest.TestCase):
    def test_real_names_are_kept(self):
        names = [
            "img1/86 -不存在的战区-!芙拉蒂蕾娜·米利杰.jpg",
            "img1/艾尔登法环!米凯拉&托莉娜.jpg",
            "img1/Fate!阿尔托莉雅·潘德拉贡(lancer).png",
            "img1/东方Project!芙兰朵露·斯卡蕾特.JPG",
            "img2/突然＊恋人!北大路可怜.webp",
            "独立角色.jpeg",
        ]
        self.assertEqual(storage.parse_image_list("\n".join(names) + "\n\n"), (names, 0))

    def test_web_page_is_rejected(self):
        page = """<!DOCTYPE html>
<html><head><title>Domain parked</title></head>
<body><img src="logo.png">
<p>This domain is for sale.</p></body></html>"""
        self.assertEqual(storage.parse_image_list(page), ([], 4))
        for name in ("", "说明.txt", "a\tb.jpg", "<b>.jpg", "x" * 300 + ".jpg", None, 5):
            self.assertFalse(storage.is_image_name(name), repr(name))


# ==================== 指令 ====================


class PluginCase(unittest.IsolatedAsyncioTestCase):
    """每个用例一个全新的数据目录和插件实例"""

    config: dict = {}

    async def asyncSetUp(self):
        # 不用 mkdtemp：它建出来的目录在部分沙箱环境里不能再往下建子目录
        self.data_dir = os.path.join(
            tempfile.gettempdir(), f"wife_test_{os.getpid()}_{random.getrandbits(32):08x}"
        )
        os.makedirs(os.path.join(self.data_dir, "config"))
        os.makedirs(os.path.join(self.data_dir, "profile"))
        self.addCleanup(shutil.rmtree, self.data_dir, ignore_errors=True)
        self.write_pool(POOL)
        self.seed()
        _stubs.StarTools.data_dir = self.data_dir
        config = {
            "admins": ["9999"],
            "render_mode": "text",
            # 环境里装了真的 aiohttp 时也不去连图床：指向本机一个没人监听的端口
            "image_list_url": "http://127.0.0.1:9/list.txt",
            "image_base_url": "http://127.0.0.1:9/",
            **self.config,
        }
        self.plugin = main.WifePlugin(_stubs.Context(), _stubs.Config(config))
        self.addAsyncCleanup(self.plugin.terminate)
        # 数据在 initialize() 里读入；这里只读入数据，不启动后台任务
        await self.plugin._ensure_ready()

    def seed(self):
        """用例需要的初始数据，子类按需改写"""

    def write_pool(self, images):
        path = os.path.join(self.data_dir, "config", "wife_list_cache.txt")
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(images))

    def write_wives(self, wives: dict):
        """{用户: 图片标识} -> 今天的老婆记录"""
        data = {
            uid: {"img": img, "date": TODAY, "owner": f"群友{uid}"}
            for uid, img in wives.items()
        }
        with open(os.path.join(self.data_dir, "config", f"{GID}.json"), "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)

    def read_wives(self, gid=GID) -> dict:
        """一个群的老婆记录文件里的内容"""
        with open(os.path.join(self.data_dir, "config", f"{gid}.json"), "r", encoding="utf-8") as f:
            return json.load(f)

    def profile_path(self):
        return os.path.join(self.data_dir, "profile", f"{GID}.json")

    def write_profiles(self, profiles: dict):
        with open(self.profile_path(), "w", encoding="utf-8") as f:
            json.dump(profiles, f, ensure_ascii=False)

    def read_profiles(self) -> dict:
        with open(self.profile_path(), "r", encoding="utf-8") as f:
            return json.load(f)

    async def say(self, text, uid="1001", at=(), roll=None, **kwargs):
        """让 uid 在群里说一句话，返回 (各条回复的文字, 事件)；roll 固定 random.random 的结果"""
        kwargs.setdefault("gid", GID)
        kwargs.setdefault("nick", f"群友{uid}")
        event = _stubs.Event(text, uid=uid, at=at, **kwargs)
        patcher = mock.patch("random.random", return_value=roll) if roll is not None else None
        if patcher:
            patcher.start()
        try:
            replies = [r async for r in self.plugin.on_all_messages(event)]
        finally:
            if patcher:
                patcher.stop()
        event.replies = replies
        return [r.text for r in replies], event


class LifecycleTest(PluginCase):
    async def test_cleanup_task_starts_in_initialize(self):
        self.assertIsNone(self.plugin._daily_cleanup_task)
        await self.plugin.initialize()
        task = self.plugin._daily_cleanup_task
        self.assertFalse(task.done())
        # 重复调用不会多开一个
        await self.plugin.initialize()
        self.assertIs(self.plugin._daily_cleanup_task, task)
        await self.plugin.terminate()
        self.assertTrue(task.cancelled())

    async def test_init_does_not_touch_the_disk(self):
        """__init__ 只做赋值；数据目录在 initialize() 里才建、数据才读入"""
        data_dir = os.path.join(self.data_dir, "fresh")
        _stubs.StarTools.data_dir = data_dir
        plugin = main.WifePlugin(_stubs.Context(), _stubs.Config({}))
        self.addAsyncCleanup(plugin.terminate)
        self.assertFalse(os.path.exists(data_dir))
        self.assertFalse(plugin._ready)
        await plugin.initialize()
        self.assertTrue(plugin._ready)
        self.assertEqual(sorted(os.listdir(data_dir)), ["config", "img", "profile"])
        self.assertEqual(plugin.records["ntr"], {})

    async def test_messages_and_panel_work_before_initialize(self):
        """实例化之后、initialize() 完成之前到达的消息和面板请求，会先把数据读入"""
        self.write_wives({"1001": POOL[0]})
        context = _stubs.Context()
        plugin = main.WifePlugin(context, _stubs.Config({"render_mode": "text"}))
        self.addAsyncCleanup(plugin.terminate)
        event = _stubs.Event("查老婆", uid="1001", nick="群友1001", gid=GID)
        replies = [r.text async for r in plugin.on_all_messages(event)]
        self.assertIn("胡桃", replies[0])

        plugin = main.WifePlugin(context, _stubs.Config({}))
        self.addAsyncCleanup(plugin.terminate)
        handler, _ = context.web_apis[f"/{_stubs.PACKAGE}/overview"]
        response = await handler()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["groups"][0]["gid"], GID)
        # 同时到达的几个请求只读入一次
        plugin = main.WifePlugin(context, _stubs.Config({}))
        self.addAsyncCleanup(plugin.terminate)
        with mock.patch.object(plugin, "_init_storage", wraps=plugin._init_storage) as load:
            await asyncio.gather(*(plugin._ensure_ready() for _ in range(5)))
        self.assertEqual(load.call_count, 1)

    async def test_panel_is_closed_after_terminate(self):
        """AstrBot 停用、卸载插件时不会收回面板接口；终止后的实例不再处理请求"""
        self.write_wives({"1001": POOL[0]})
        apis = self.plugin.context.web_apis
        handler, _ = apis[f"/{_stubs.PACKAGE}/overview"]
        self.assertEqual((await handler()).status_code, 200)
        await self.plugin.terminate()
        before = dict(self.plugin.ntr_statuses)
        for route, (handler, _) in apis.items():
            main.request.query = _stubs.WebQuery({"gid": GID})
            main.request.body = {"gid": GID, "enabled": False, "theme": "dark"}
            main.request.upload = None
            response = await handler()
            self.assertEqual(response.status_code, 503, route)
            self.assertEqual(response.data["status"], "error")
        self.assertEqual(self.plugin.ntr_statuses, before)
        self.assertEqual(self.plugin.panel_theme, "auto")
        self.assertIsNone(self.plugin.sync.task)

    async def test_handled_command_does_not_stop_the_event(self):
        """指令处理完后不终止事件传播：排在后面的其他插件（如记录群消息的）照常收到这条消息"""
        for text in ("老婆帮助", "抽老婆", "今天天气不错"):
            _, event = await self.say(text)
            self.assertFalse(event.stopped, text)

    async def test_unsafe_group_id_is_ignored(self):
        """群标识要用作数据文件名：带路径分隔符的、和插件自己的文件重名的不处理"""
        for gid in ("../x", "a/b", "a\\b", "records", "swap_requests", "ntr_status", ".hidden", "", "g" * 200):
            replies, event = await self.say("抽老婆", gid=gid)
            self.assertEqual((replies, event.stopped), ([], False), gid)
        listing = sorted(os.listdir(os.path.join(self.data_dir, "config")))
        self.assertEqual(listing, ["wife_list_cache.txt"])
        self.assertEqual(os.listdir(os.path.join(self.data_dir, "profile")), [])
        # 别的平台常见的群标识照常可用
        for gid in ("123456", "-1001234567890", "abc_DEF-123@chatroom", "群 一"):
            replies, _ = await self.say("抽老婆", gid=gid)
            self.assertIn("你今天的老婆是", replies[0], gid)


class QQOfficialTest(PluginCase):
    """QQ 官方机器人：用户和群的 ID 是一长串字母数字，昵称可能为空，群和频道的禁言是两套接口"""

    GROUP = "9F8E7D6C5B4A39281706F5E4D3C2B1A0"
    U1 = "A1B2C3D4E5F60718293A4B5C6D7E8F90"
    U2 = "0F1E2D3C4B5A69788796A5B4C3D2E1F0"

    def qq(self, text, uid, nick="", platform="qq_official", **kwargs):
        kwargs.setdefault("gid", self.GROUP)
        return self.say(text, uid=uid, nick=nick, platform=platform, **kwargs)

    async def test_missing_nickname(self):
        replies, _ = await self.qq("抽老婆", self.U1)
        self.assertIn("群友8F90，你今天的老婆是", replies[0])
        replies, _ = await self.qq("抽老婆", self.U2)
        self.assertIn("群友E1F0，你今天的老婆是", replies[0])
        # 没法 @ 时按这个名字指定对象
        replies, _ = await self.qq("查老婆 群友8F90", self.U2)
        self.assertIn("群友8F90的老婆是", replies[0])
        # 平台给了昵称就用平台的
        replies, _ = await self.qq("抽老婆", "C" * 32, nick="小樱")
        self.assertIn("小樱，你今天的老婆是", replies[0])
        self.assertEqual(sorted(self.read_wives(self.GROUP)), sorted([self.U1, self.U2, "C" * 32]))

    async def test_at_other_members(self):
        """新版适配器把 @ 别人解析成 At 组件；旧版只在文字里留下标记。两种都认"""
        await self.qq("抽老婆", self.U1)
        await self.qq("抽老婆", self.U2)
        for kwargs in (
            {},
            {"markup": True},
            {"at_first": True},
            {"markup": True, "at_first": True},
            {"platform": "qq_official_webhook"},
        ):
            replies, _ = await self.qq("查老婆", self.U2, at=(self.U1,), **kwargs)
            self.assertIn("群友8F90的老婆是", replies[0], kwargs)
        # 另一种写法的标记
        event = _stubs.Event("牛老婆", uid=self.U2, gid=self.GROUP, platform="qq_official", markup=True)
        event.message_str = f'牛老婆 <qqbot-at-user id="{self.U1}" />'
        self.assertEqual(self.plugin._clean_text(event), "牛老婆")
        self.assertEqual(self.plugin.parse_at_target(event), self.U1)
        # 只 @ 了机器人：没有目标，查的是自己
        replies, _ = await self.qq("查老婆", self.U2)
        self.assertIn("群友E1F0的老婆是", replies[0])

    async def test_send_format_is_left_to_astrbot(self):
        """插件不声明回复按纯文本还是 Markdown 发，交给 AstrBot 的适配器按默认处理

        QQ 官方机器人的适配器默认按 Markdown 发文字，群里的 @ 只在 Markdown 消息里生效：
        v2.5.0 曾把回复强制成纯文本，@ 显示成了一串标记（实测）。
        """
        await self.qq("抽老婆", self.U1)
        await self.qq("抽老婆", self.U2)
        replies, event = await self.qq("交换老婆", self.U1, at=(self.U2,))
        # QQ 官方的适配器会把 At 组件发成 <qqbot-at-user id="…" />
        self.assertEqual([type(c).__name__ for c in event.replies[0].chain], ["Plain", "At", "Plain"])
        self.assertEqual(event.replies[0].chain[1].qq, self.U2)
        seen = list(event.replies)
        _, event = await self.qq("拒绝交换", self.U2, at=(self.U1,))
        seen += event.replies
        _, event = await self.qq("牛老婆", self.U2, at=(self.U1,), roll=0.0)
        with_at = [r for r in event.replies if any(isinstance(c, _stubs.At) for c in r.chain)]
        self.assertEqual(len(with_at), 1)
        for reply in event.replies:
            has_at = any(isinstance(c, _stubs.At) for c in reply.chain)
            # @ 和图片不在同一条消息里：图片消息里的文字不解析 @ 标记
            self.assertFalse(has_at and any(getattr(c, "kind", None) for c in reply.chain))
        seen += event.replies
        for text, platform in (("老婆帮助", "qq_official_webhook"), ("查老婆", "qq_official")):
            _, event = await self.qq(text, self.U2, platform=platform)
            self.assertTrue(event.replies)
            seen += event.replies
        self.assertTrue(all(reply.markdown is None for reply in seen))

    async def fail_reset(self, bot, **kwargs):
        await self.qq("抽老婆", self.U1, **{k: v for k, v in kwargs.items() if k != "platform"})
        await self.qq("抽老婆", self.U2, **{k: v for k, v in kwargs.items() if k != "platform"})
        await self.qq("牛老婆", self.U2, at=(self.U1,), roll=0.99, **kwargs)
        return await self.qq("重置牛", self.U2, roll=0.99, bot=bot, **kwargs)

    def fake_botpy(self):
        """qq-botpy 的替身：Route 只记下方法、路径和路径参数"""
        route = lambda method, path, **params: (method, path, params)  # noqa: E731
        return mock.patch.dict(
            sys.modules,
            {"botpy": types.SimpleNamespace(), "botpy.http": types.SimpleNamespace(Route=route)},
        )

    async def test_group_mute_uses_the_group_restrict_api(self):
        """群里的禁言：POST /v2/groups/{群ID}/restrict_chat_setting，到期时间是带时区的时刻"""
        for platform in ("qq_official", "qq_official_webhook"):
            bot = _stubs.QQOfficialClient()
            self.plugin.records = {key: {} for key in self.plugin.records}
            with self.fake_botpy():
                before = datetime.now(ZoneInfo("Asia/Shanghai")).replace(microsecond=0)
                replies, _ = await self.fail_reset(bot, platform=platform)
            self.assertIn("被禁言300秒", replies[0], platform)
            ((route, body),) = bot.requests
            self.assertEqual(
                route,
                (
                    "POST",
                    "/v2/groups/{group_openid}/restrict_chat_setting",
                    {"group_openid": self.GROUP},
                ),
            )
            (member,) = body["members"]
            self.assertEqual((member["op"], member["member_openid"]), ("add", self.U2))
            # RFC3339：2026-08-05T11:23:05+08:00
            self.assertRegex(member["mute_expire_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+08:00$")
            until = datetime.fromisoformat(member["mute_expire_at"])
            self.assertTrue(0 <= (until - before).total_seconds() - 300 <= 5)
            self.assertEqual(bot.muted, [])

    async def test_group_mute_is_capped_at_thirty_days(self):
        self.plugin.reset_mute_duration = 90 * 86400
        bot = _stubs.QQOfficialClient()
        with self.fake_botpy():
            before = datetime.now(ZoneInfo("Asia/Shanghai"))
            replies, _ = await self.fail_reset(bot)
        self.assertIn(f"被禁言{30 * 86400}秒", replies[0])
        until = datetime.fromisoformat(bot.requests[0][1]["members"][0]["mute_expire_at"])
        self.assertTrue(abs((until - before).total_seconds() - 30 * 86400) <= 5)

    async def test_guild_mute_uses_mute_member(self):
        """频道里的禁言是另一套接口：按频道 ID 和成员 ID 禁言若干秒"""
        bot = _stubs.QQOfficialClient()
        channel, guild = "634012345", "1122334455667788"
        with self.fake_botpy():
            replies, _ = await self.fail_reset(bot, gid=channel, guild=guild)
        self.assertIn("被禁言300秒", replies[0])
        self.assertEqual(bot.muted, [(guild, self.U2, "300")])
        self.assertEqual(bot.requests, [])

    async def test_mute_failures_are_reported_as_not_muted(self):
        """机器人不是管理员、对方是群主或管理员时接口报错：如实说没禁成"""
        with self.fake_botpy():
            replies, _ = await self.fail_reset(_stubs.QQOfficialClient(can_mute=False))
        self.assertIn("本来要禁言300秒，这次没禁成", replies[0])
        # 没有装 qq-botpy（不会发生在真的 QQ 官方机器人上）同样只是没禁成
        self.plugin.records = {key: {} for key in self.plugin.records}
        bot = _stubs.QQOfficialClient()
        with mock.patch.dict(sys.modules, {"botpy": None, "botpy.http": None}):
            replies, _ = await self.fail_reset(bot)
        self.assertIn("这次没禁成", replies[0])
        self.assertEqual(bot.requests, [])

    async def test_group_mute_timeout_is_not_reported_as_muted(self):
        """qq-botpy 请求超时时不抛异常、只返回 None：群里的禁言接口成功时返回 {}，None 不算成功"""
        with self.fake_botpy():
            replies, _ = await self.fail_reset(_stubs.QQOfficialClient(timeout=True))
        self.assertIn("本来要禁言300秒，这次没禁成", replies[0])

    async def test_guild_mute_success_returns_nothing(self):
        """频道的禁言成功时 qq-botpy 给出的就是 None：没有报错即算成功，不能当成超时"""
        bot = _stubs.QQOfficialClient()
        with self.fake_botpy():
            replies, _ = await self.fail_reset(bot, gid="634012345", guild="1122334455667788")
        self.assertIn("被禁言300秒", replies[0])
        self.assertEqual(len(bot.muted), 1)

    async def test_no_mute_when_duration_is_zero(self):
        self.plugin.reset_mute_duration = 0
        bot = _stubs.QQOfficialClient()
        with self.fake_botpy():
            replies, _ = await self.fail_reset(bot)
        self.assertEqual(replies, [self.plugin._say("reset_fail", 昵称="群友E1F0", 简称="牛")])
        self.assertEqual((bot.requests, bot.muted), ([], []))


class MentionHelperTest(PluginCase):
    async def test_everyone_and_self_are_not_targets(self):
        event = _stubs.Event("牛老婆", at=("all", "10000", "1002"))
        self.assertEqual(self.plugin.parse_at_target(event), "1002")
        event = _stubs.Event("牛老婆", at=("all", "10000"))
        self.assertIsNone(self.plugin.parse_at_target(event))
        event = _stubs.Event("牛老婆", platform="qq_official", markup=True)
        event.message_str = "牛老婆 <@everyone> <@!BOT0PENID>"
        self.assertIsNone(self.plugin.parse_at_target(event))
        self.assertEqual(self.plugin._clean_text(event), "牛老婆")

    async def test_other_platforms_get_no_special_handling(self):
        """没有专门适配的平台、取不到平台名时：@ 带的标识当作用户 ID，群标识原样使用"""
        for platform in ("telegram", "discord"):
            event = _stubs.Event("牛老婆", at=("1002",), platform=platform, gid="abc#12")
            self.assertEqual(self.plugin.parse_at_target(event), "1002", platform)
            self.assertEqual(self.plugin._gid(event), "abc#12", platform)
            # 不知道怎么禁言的平台：重置失败时不提禁言
            self.assertFalse(self.plugin._can_mute(event), platform)
            # 文字里的 / 和 <@…> 不去动
            event = _stubs.Event("/抽老婆 <@1002>", platform=platform)
            self.assertEqual(self.plugin._clean_text(event), "/抽老婆 <@1002>", platform)
        for platform in ("aiocqhttp", "qq_official", "qq_official_webhook"):
            self.assertTrue(self.plugin._can_mute(_stubs.Event("x", platform=platform)), platform)
        del _stubs.Event.get_platform_name
        try:
            event = _stubs.Event("牛老婆", at=("1002",))
            self.assertEqual(self.plugin._platform(event), "")
            self.assertEqual(self.plugin._gid(event), "555")
            self.assertEqual(self.plugin.parse_at_target(event), "1002")
        finally:
            _stubs.Event.get_platform_name = lambda self: self.platform

    async def test_missing_nickname_on_any_platform(self):
        replies, _ = await self.say("抽老婆", uid="12345678", nick="")
        self.assertIn("群友5678，你今天的老婆是", replies[0])
        replies, _ = await self.say("抽老婆", uid="1002", nick="Unknown")
        self.assertIn("Unknown，你今天的老婆是", replies[0])

class FakeListServer:
    """aiohttp.ClientSession 的替身：图片列表 URL 返回指定的内容

    gate 是一个 asyncio.Event 时，请求会一直等到它被 set 才返回，用来模拟很慢的网络。
    sizes 是图床大小清单（sizes.txt）的内容，不传表示图床没有这份清单（返回 404）。
    calls 只数图片列表的请求，大小清单的请求数在 sizes_calls。
    """

    def __init__(self, body, status=200, gate=None, sizes=None):
        self.body = body
        self.status = status
        self.gate = gate
        self.sizes = sizes
        self.calls = 0
        self.sizes_calls = 0

    def __call__(self, *args, **kwargs):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def get(self, url):
        if url.endswith("/sizes.txt"):
            self.sizes_calls += 1
            if self.sizes is None:
                return FakeListServer("not found", 404)
            return FakeListServer(self.sizes)
        self.calls += 1
        return self

    async def text(self):
        if self.gate is not None:
            await self.gate.wait()
        return self.body


class WifePoolTest(PluginCase):
    def cache_path(self):
        return os.path.join(self.data_dir, "config", "wife_list_cache.txt")

    def expire_cache(self):
        os.utime(self.cache_path(), (0, 0))

    async def fetch(self, body, status=200):
        server = FakeListServer(body, status)
        with mock.patch.object(main.aiohttp, "ClientSession", server):
            pool = await self.plugin._load_wife_pool()
        return pool, server

    async def test_fresh_cache_skips_network(self):
        pool, server = await self.fetch("img1/新作!新人.jpg")
        self.assertEqual((pool, server.calls), (POOL, 0))

    async def test_good_list_replaces_cache(self):
        self.expire_cache()
        pool, server = await self.fetch("img1/新作!新人.jpg\n\nimg1/新作!路人.png\n")
        self.assertEqual(pool, ["img1/新作!新人.jpg", "img1/新作!路人.png"])
        self.assertEqual(server.calls, 1)
        self.assertEqual(read_source_file(self.cache_path()), "img1/新作!新人.jpg\nimg1/新作!路人.png")
        self.assertFalse(os.path.exists(self.cache_path() + ".tmp"))

    async def test_web_page_keeps_old_list(self):
        """地址失效后返回的网页不能变成老婆，也不能冲掉原来的缓存"""
        self.expire_cache()
        before = read_bytes(self.cache_path())
        page = "<!DOCTYPE html>\n<html>\n<body>domain parked</body>\n</html>"
        for body, status in ((page, 200), ("img1/新作!新人.jpg", 502), ("", 200)):
            pool, server = await self.fetch(body, status)
            self.assertEqual((pool, server.calls), (POOL, 1))
            self.assertEqual(read_bytes(self.cache_path()), before)
        replies, _ = await self.say("抽老婆")
        self.assertIn("你今天的老婆是", replies[0])
        self.assertNotIn("html", replies[0])

    async def test_poisoned_cache_is_filtered(self):
        self.write_pool(["<html>", "img1/原神!胡桃.jpg", "README.md"])
        self.assertEqual(await self.plugin._load_wife_pool(refresh=False), ["img1/原神!胡桃.jpg"])

    async def test_local_gallery_ignores_other_files(self):
        img_dir = os.path.join(self.data_dir, "img", "wife")
        for name in ("原神!胡桃.JPG", "说明.txt", "Thumbs.db"):
            with open(os.path.join(img_dir, name), "wb") as f:
                f.write(b"x")
        self.assertEqual(await self.plugin._load_wife_pool(), ["原神!胡桃.JPG"])


class DrawPoolTest(PluginCase):
    """抽老婆、换老婆不等图片列表的网络请求，也不拿着群锁等"""

    NEW_LIST = "img1/新作!新人.jpg\nimg1/新作!路人.png"

    def cache_path(self):
        return os.path.join(self.data_dir, "config", "wife_list_cache.txt")

    def expire_cache(self):
        os.utime(self.cache_path(), (0, 0))

    def serve(self, body=NEW_LIST, status=200, blocked=True):
        """接管图片列表的请求；blocked 时请求一直不返回，直到 server.gate.set()"""
        server = FakeListServer(body, status, asyncio.Event() if blocked else None)
        patcher = mock.patch.object(main.aiohttp, "ClientSession", server)
        patcher.start()
        self.addCleanup(patcher.stop)
        return server

    async def quick(self, *args, **kwargs):
        """发一条指令，两秒内必须有回复：网络一直不返回时不能跟着卡住"""
        return await asyncio.wait_for(self.say(*args, **kwargs), 2)

    async def finish_refresh(self, server):
        server.gate.set()
        return await self.plugin._list_refresh_task

    async def test_stale_list_is_used_while_refreshing(self):
        self.expire_cache()
        server = self.serve()
        replies, _ = await self.quick("抽老婆")
        self.assertIn("你今天的老婆是", replies[0])
        self.assertNotIn("新作", replies[0], "这一次用的是手上的旧列表")
        self.assertFalse(self.plugin._list_refresh_task.done(), "同时在后台开始刷新")
        await asyncio.sleep(0)
        self.assertEqual(server.calls, 1)
        # 换老婆同样不等
        replies, _ = await self.quick("换老婆")
        self.assertIn("你今天的老婆是", replies[0])
        self.assertEqual(server.calls, 1, "刷新还没结束时不会再发一次请求")
        # 刷新完成后，下一次就用上新列表
        lines = await self.finish_refresh(server)
        self.assertEqual(lines, self.NEW_LIST.split("\n"))
        self.assertEqual(read_source_file(self.cache_path()), self.NEW_LIST)
        replies, _ = await self.quick("抽老婆", uid="1002")
        self.assertIn("来自《新作》的", replies[0])
        self.assertEqual(server.calls, 1, "缓存已经是新的，不再请求")

    async def test_first_draw_waits_outside_the_lock(self):
        """一份列表都没有时才等网络，等的时候不占着群锁"""
        os.remove(self.cache_path())
        server = self.serve()
        draw = asyncio.ensure_future(self.say("抽老婆"))
        other = asyncio.ensure_future(self.say("抽老婆", uid="1002"))
        await asyncio.sleep(0.05)
        self.assertFalse(draw.done(), "没有列表可用，只能等")
        self.assertFalse(self.plugin.get_group_lock(GID).locked())
        # 同群其他要用锁的指令照常执行
        replies, _ = await self.quick("切换ntr开关状态", uid="9999")
        self.assertEqual(replies, ["群友9999，NTR已关闭"])
        server.gate.set()
        (replies, _), (others, _) = await asyncio.wait_for(asyncio.gather(draw, other), 2)
        self.assertIn("来自《新作》的", replies[0])
        self.assertIn("来自《新作》的", others[0])
        self.assertEqual(server.calls, 1, "同时等着的人共用一次请求")

    async def test_first_draw_fails_cleanly_without_list(self):
        os.remove(self.cache_path())
        self.serve(status=502, blocked=False)
        replies, _ = await self.quick("抽老婆")
        self.assertEqual(replies, [texts.HINT_DEFAULTS["fetch_fail"]])
        self.assertFalse(self.plugin.get_group_lock(GID).locked())

    async def test_failing_list_url_is_not_hit_on_every_draw(self):
        """图床连不上时照常抽老婆，而且不是每抽一次就去连一遍"""
        self.expire_cache()
        before = read_bytes(self.cache_path())
        server = self.serve(status=502, blocked=False)
        for uid in ("1001", "1002", "1003", "1004"):
            replies, _ = await self.quick("抽老婆", uid=uid)
            self.assertIn("你今天的老婆是", replies[0])
            await self.plugin._list_refresh_task
        self.assertEqual(server.calls, 1)
        self.assertEqual(read_bytes(self.cache_path()), before)
        # 过了重试间隔才再试一次
        self.plugin._list_tried_at -= main.LIST_RETRY_SECONDS + 1
        await self.quick("抽老婆", uid="1005")
        await self.plugin._list_refresh_task
        self.assertEqual(server.calls, 2)

    async def test_fresh_cache_and_local_gallery_never_refresh(self):
        server = self.serve(blocked=False)
        await self.quick("抽老婆")
        self.assertIsNone(self.plugin._list_refresh_task)
        # 有本地图库时只用本地图库，缓存过期也不联网
        self.expire_cache()
        with open(os.path.join(self.data_dir, "img", "wife", "本地!本地人.png"), "wb") as f:
            f.write(b"x")
        replies, _ = await self.quick("抽老婆", uid="1002")
        self.assertIn("来自《本地》的本地人", replies[0])
        self.assertEqual(server.calls, 0)

    async def test_change_wife_never_returns_the_same_character(self):
        self.write_pool(["img1/甲!一号.jpg", "img1/甲!一号.png", "img1/乙!二号.jpg"])
        await self.say("抽老婆")
        for _ in range(3):
            before = storage.wife_key(self.plugin.load_group_config(GID)["1001"]["img"])
            replies, _ = await self.say("换老婆")
            after = storage.wife_key(self.plugin.load_group_config(GID)["1001"]["img"])
            self.assertNotEqual(before, after, replies)

    async def test_cleanup_waits_for_the_new_list(self):
        """清理图鉴要以最新的列表为准，所以它会等刷新结束"""
        self.expire_cache()
        self.write_profiles({"1001": {"nick": "甲", "wives": {"新作!新人": TODAY}, "stats": {}}})
        server = self.serve()
        preview = asyncio.ensure_future(self.say("清理图鉴", uid="9999"))
        await asyncio.sleep(0.05)
        self.assertFalse(preview.done())
        server.gate.set()
        replies, _ = await asyncio.wait_for(preview, 2)
        self.assertIn("没有需要清理的旧记录", replies[0])

    async def test_terminate_cancels_refresh(self):
        self.expire_cache()
        self.serve()
        await self.quick("抽老婆")
        task = self.plugin._list_refresh_task
        self.assertFalse(task.done())
        await self.plugin.terminate()
        self.assertTrue(task.cancelled())


class DailyFileTest(PluginCase):
    """当天的老婆记录文件读不出来时，不能当成空的继续，否则保存时会把全群的老婆冲掉"""

    BUSY = "数据暂时读不出来，这次没有处理，请稍后再试~"

    def seed(self):
        self.write_wives({"1001": POOL[0], "1002": POOL[2], "1003": POOL[3]})

    def wives_path(self):
        return os.path.join(self.data_dir, "config", f"{GID}.json")

    def locked_file(self):
        """让老婆记录文件读不出来（像是被别的程序占用），其他文件照常"""
        path = self.wives_path()
        real_open = open

        def flaky(file, mode="r", *args, **kwargs):
            if os.path.abspath(str(file)) == os.path.abspath(path) and "r" in mode:
                raise PermissionError(13, "file is locked", path)
            return real_open(file, mode, *args, **kwargs)

        return mock.patch.object(storage, "open", flaky, create=True)

    async def test_nothing_is_changed_while_unreadable(self):
        await self.say("交换老婆", uid="1002", at=("1003",))
        before = read_bytes(self.wives_path())

        def counters():
            """各人已用的次数；指令开头顺手建的空群条目不算改动"""
            used = {k: {g: r for g, r in v.items() if r} for k, v in self.plugin.records.items()}
            return json.dumps(used, sort_keys=True)

        records = counters()
        requests = json.dumps(self.plugin.swap_requests, sort_keys=True)
        commands = [
            ("抽老婆", "1009", ()),
            ("抽老婆", "1001", ()),
            ("换老婆", "1001", ()),
            ("牛老婆", "1001", ("1002",)),
            ("牛老婆 群友1002", "1001", ()),
            ("复仇", "1002", ()),
            ("交换老婆", "1001", ("1002",)),
            ("同意交换", "1003", ("1002",)),
            ("查老婆", "1001", ()),
            ("查老婆", "1001", ("1002",)),
            ("群老婆", "1001", ()),
            ("查看交换请求", "1002", ()),
        ]
        with self.locked_file():
            for command, uid, at in commands:
                replies, _ = await self.say(command, uid=uid, at=at, roll=0.0)
                self.assertEqual(replies, [self.BUSY], command)
                self.assertFalse(self.plugin.get_group_lock(GID).locked(), command)
        self.assertEqual(read_bytes(self.wives_path()), before, "文件保持原样")
        # 次数没有被扣，交换请求也还在
        self.assertEqual(counters(), records)
        self.assertEqual(json.dumps(self.plugin.swap_requests, sort_keys=True), requests)
        self.assertFalse(os.path.exists(self.wives_path() + ".broken"))

        # 文件能读了之后一切照常，大家的老婆都还在
        replies, _ = await self.say("抽老婆", uid="1009")
        self.assertIn("你今天的老婆是", replies[0])
        self.assertEqual(set(self.plugin.load_group_config(GID)), {"1001", "1002", "1003", "1009"})
        replies, _ = await self.say("同意交换", uid="1003", at=("1002",))
        self.assertIn("交换成功", replies[0])

    async def test_commands_that_do_not_read_the_file_still_work(self):
        self.write_profiles(make_profiles({"1001": 3}))
        with self.locked_file():
            for command in ("老婆帮助", "老婆图鉴", "群老婆图鉴", "老婆排行"):
                replies, _ = await self.say(command)
                self.assertNotEqual(replies, [self.BUSY], command)
                self.assertTrue(replies, command)

    async def test_corrupt_file_is_kept_as_broken(self):
        with open(self.wives_path(), "w", encoding="utf-8") as f:
            f.write("{这不是 JSON")
        replies, _ = await self.say("抽老婆", uid="1009")
        self.assertIn("你今天的老婆是", replies[0])
        self.assertEqual(read_source_file(self.wives_path() + ".broken"), "{这不是 JSON")
        self.assertEqual(set(self.plugin.load_group_config(GID)), {"1009"})

    async def test_message_is_customizable(self):
        self.plugin.reply_texts["data_busy"] = "稍等一下再来"
        with self.locked_file():
            replies, _ = await self.say("抽老婆")
        self.assertEqual(replies, ["稍等一下再来"])


class ImageUrlTest(PluginCase):
    BASE = "http://127.0.0.1:9/"

    def url_of(self, img):
        component = self.plugin._build_image_component(img)
        self.assertEqual(component.kind, "url")
        return component.value

    async def test_special_characters_are_escaped(self):
        img = "img1/作品#1!角色?a%b c.jpg"
        self.write_pool([img])
        url = self.url_of(img)
        self.assertEqual(
            url, self.BASE + "img1/%E4%BD%9C%E5%93%81%231!%E8%A7%92%E8%89%B2%3Fa%25b%20c.jpg"
        )
        # 转义之后地址里不再有会截断它的字符，% 后面都跟着两位十六进制
        tail = url[len(self.BASE) :]
        self.assertFalse(set("#? ") & set(tail))
        self.assertIsNone(re.search(r"%(?![0-9A-F]{2})", tail))
        self.assertEqual(unquote(url), self.BASE + img)
        # 和卡片里下载缩略图用的是同一个地址
        self.assertEqual(url, render.image_url(self.BASE, img))

    async def test_every_name_round_trips(self):
        names = [
            "img1/86 -不存在的战区-!芙拉蒂蕾娜·米利杰.jpg",
            "img1/艾尔登法环!米凯拉&托莉娜.jpg",
            "img1/Fate!阿尔托莉雅·潘德拉贡(lancer).png",
            "img2/突然＊恋人!北大路可怜.webp",
            "img2/战舰少女R!列克星敦（CV-16）.jpg",
        ]
        self.write_pool(names)
        for img in names:
            url = self.url_of(img)
            self.assertTrue(url.isascii(), img)
            self.assertNotIn(" ", url)
            self.assertEqual(unquote(url), self.BASE + img)

    async def test_wife_message_uses_escaped_url(self):
        self.write_pool(["img1/作品#1!角色.jpg"])
        _, event = await self.say("抽老婆")
        image = event.replies[0].chain[-1]
        self.assertEqual(image.value, self.BASE + "img1/%E4%BD%9C%E5%93%81%231!%E8%A7%92%E8%89%B2.jpg")

    async def test_local_file_is_sent_as_file(self):
        path = os.path.join(self.data_dir, "img", "wife", "作品#1!角色.png")
        with open(path, "wb") as f:
            f.write(b"x")
        component = self.plugin._build_image_component("作品#1!角色.png")
        self.assertEqual((component.kind, component.value), ("file", os.path.abspath(path)))


class ImageSourceTest(PluginCase):
    """今天的老婆记下的图片，在图片池换过之后从哪里取"""

    BASE = "http://127.0.0.1:9/"

    @property
    def img_dir(self):
        return os.path.join(self.data_dir, "img", "wife")

    def put(self, name):
        with open(os.path.join(self.img_dir, name), "wb") as f:
            f.write(tiny_png())

    def source(self, img):
        path, url = self.plugin._image_source(img)
        return (os.path.basename(path) if path else None, unquote(url) if url else None)

    async def test_where_an_image_comes_from(self):
        self.put("原神!甘雨.jpg")
        # 本地有：用本地文件。记下的是图床里带目录的路径时，按文件名找到本地的同名图片
        self.assertEqual(self.source("原神!甘雨.jpg"), ("原神!甘雨.jpg", None))
        self.assertEqual(self.source("img1/原神!甘雨.jpg"), ("原神!甘雨.jpg", None))
        # 本地没有、图床列表里有：用图床的
        self.assertEqual(self.source("img1/原神!刻晴.jpg"), (None, self.BASE + "img1/原神!刻晴.jpg"))
        # 记下的是本地文件名（本地图片被删除、改名了）：按文件名找回图床里带目录的路径，
        # 不分大小写
        self.assertEqual(self.source("原神!刻晴.jpg"), (None, self.BASE + "img1/原神!刻晴.jpg"))
        self.assertEqual(self.source("fate!远坂凛.JPG"), (None, self.BASE + "img1/Fate!远坂凛.jpg"))
        # 两边都没有：不拼一个不存在的地址
        self.assertEqual(self.source("自己加的.png"), (None, None))
        self.assertEqual(self.source("img9/图床已经删除!路人.jpg"), (None, None))
        # 路径不会逃出图库目录
        self.assertEqual(self.source("../config/records.json"), (None, None))

    async def test_without_a_saved_list_the_address_is_used_as_is(self):
        os.remove(os.path.join(self.data_dir, "config", "wife_list_cache.txt"))
        self.assertEqual(self.source("img1/原神!刻晴.jpg"), (None, self.BASE + "img1/原神!刻晴.jpg"))
        self.assertEqual(self.source("自己加的.png"), (None, self.BASE + "自己加的.png"))

    async def test_saved_list_is_reread_when_it_changes(self):
        self.assertEqual(self.source("新作!新人.jpg"), (None, None))
        self.write_pool(["img3/新作!新人.jpg"])
        self.assertEqual(self.source("新作!新人.jpg"), (None, self.BASE + "img3/新作!新人.jpg"))

    async def test_query_after_local_image_is_gone(self):
        """今天抽到的本地图片之后被删除：图床有同名图片时改发图床的，没有时只发文字"""
        self.put("原神!刻晴.jpg")
        self.put("自己加的.png")
        self.write_wives({"1001": "原神!刻晴.jpg", "1002": "自己加的.png"})
        _, event = await self.say("查老婆", uid="1001")
        self.assertEqual(event.replies[0].chain[-1].kind, "file")

        os.remove(os.path.join(self.img_dir, "原神!刻晴.jpg"))
        os.remove(os.path.join(self.img_dir, "自己加的.png"))
        replies, event = await self.say("查老婆", uid="1001")
        image = event.replies[0].chain[-1]
        self.assertEqual((image.kind, unquote(image.value)), ("url", self.BASE + "img1/原神!刻晴.jpg"))
        replies, event = await self.say("查老婆", uid="1002")
        self.assertIn("自己加的", replies[0])
        self.assertEqual(len(event.replies[0].chain), 1, "只有文字，没有图片")

    async def test_query_after_pool_switches_to_local(self):
        """今天从图床抽到的老婆，之后本地有了同名图片：改用本地文件"""
        self.write_wives({"1001": "img1/原神!甘雨.jpg"})
        self.put("原神!甘雨.jpg")
        _, event = await self.say("查老婆", uid="1001")
        image = event.replies[0].chain[-1]
        self.assertEqual((image.kind, os.path.basename(image.value)), ("file", "原神!甘雨.jpg"))

    async def test_local_list_is_cached_until_the_folder_changes(self):
        plugin = self.plugin
        self.put("原神!甘雨.jpg")
        stale = time.time() - 60
        os.utime(self.img_dir, (stale, stale))
        self.assertEqual(plugin._local_images(), ["原神!甘雨.jpg"])
        with mock.patch("os.scandir", side_effect=AssertionError("不应该重新读目录")):
            self.assertEqual(plugin._local_images(), ["原神!甘雨.jpg"])
            self.assertTrue(plugin._pool_is_local())
            self.assertEqual(await plugin._load_wife_pool(), ["原神!甘雨.jpg"])
        # 目录变了：重新读
        self.put("原神!刻晴.jpg")
        self.assertEqual(sorted(plugin._local_images()), ["原神!刻晴.jpg", "原神!甘雨.jpg"])
        # 刚变动过的目录不留用上一次的结果
        os.remove(os.path.join(self.img_dir, "原神!刻晴.jpg"))
        self.assertEqual(plugin._local_images(), ["原神!甘雨.jpg"])
        os.remove(os.path.join(self.img_dir, "原神!甘雨.jpg"))
        self.assertEqual(plugin._local_images(), [])
        self.assertFalse(plugin._pool_is_local())
        # 调用方改动拿到的图片池，不影响缓存
        self.put("原神!甘雨.jpg")
        os.utime(self.img_dir, (stale, stale))
        plugin._local_images()
        (await plugin._load_wife_pool()).append("x.jpg")
        self.assertEqual(plugin._local_images(), ["原神!甘雨.jpg"])
        # 留用有期限：目录的修改时间没变（个别文件系统增删文件后不更新它），过期后也会重新读
        with open(os.path.join(self.img_dir, "原神!刻晴.jpg"), "wb") as f:
            f.write(tiny_png())
        os.utime(self.img_dir, (stale, stale))
        self.assertEqual(plugin._local_images(), ["原神!甘雨.jpg"])
        with mock.patch.object(main, "LOCAL_LIST_MAX_AGE", 0):
            self.assertEqual(sorted(plugin._local_images()), ["原神!刻晴.jpg", "原神!甘雨.jpg"])


class CommandMatchTest(PluginCase):
    async def test_match(self):
        match = self.plugin._match_command
        self.assertEqual(match("清理图鉴"), "清理图鉴")
        self.assertEqual(match("清理图鉴 确认"), "清理图鉴")
        self.assertEqual(match("清理图鉴 确认！"), "清理图鉴")
        self.assertIsNone(match("清理图鉴是什么"))
        self.assertIsNone(match("清理图鉴 2"))
        self.assertEqual(match("老婆图鉴 第2页"), "老婆图鉴")
        self.assertEqual(match("群老婆图鉴"), "群老婆图鉴")
        self.assertEqual(match("群老婆图鉴 2"), "群老婆图鉴")
        self.assertEqual(match("群老婆图鉴 第2页！"), "群老婆图鉴")
        # 页码前不空格也认，和「老婆图鉴2」一样
        self.assertEqual(match("群老婆图鉴2"), "群老婆图鉴")
        self.assertEqual(match("老婆图鉴2"), "老婆图鉴")
        self.assertIsNone(match("群老婆图鉴有多少"))
        # 加了页码之后，更短的「群老婆」「老婆图鉴」不会把它截走
        self.assertEqual(match("群老婆"), "群老婆")
        self.assertEqual(match("群老婆 2"), "群老婆")
        self.assertEqual(match("群老婆 第2页"), "群老婆")
        self.assertEqual(match("群老婆2"), "群老婆")
        self.assertIsNone(match("群老婆 图鉴"))
        self.assertIsNone(match("群老婆都有谁"))
        self.assertEqual(match("老婆排行榜 牛王"), "老婆排行")
        self.assertIsNone(match("换老婆次数还剩几次"))


class HintTextTest(PluginCase):
    config = {
        "ntr_max": 2,
        "reset_success_rate": 0.5,
        "hint_texts": {
            "ntr_limit": "【{昵称}】今天 {上限} 次都牛完了",
            "no_permission": "只有管理员能用，{昵称}",
            "reset_admin": "管理员帮{功能}清零了",
            "swap_rejected": "被拒绝了 {目标} 别难过",
            "reset_fail_muted": "{昵称} 重置{简称}失败，禁言 {秒数} 秒（{功能}）",
            "gallery_empty": "空空如也",
        },
        "reply_texts": {"ntr_fail": "{昵称} 没牛到，还剩 {剩余次数} 次"},
    }

    def seed(self):
        self.write_wives({"1001": POOL[0], "1002": POOL[2], "1003": POOL[3]})

    async def test_custom_and_default_hints(self):
        replies, _ = await self.say("牛老婆", at=("1002",), roll=0.99)
        self.assertEqual(replies, ["群友1001 没牛到，还剩 1 次"])
        await self.say("牛老婆", at=("1002",), roll=0.99)
        replies, _ = await self.say("牛老婆", at=("1002",), roll=0.99)
        self.assertEqual(replies, ["【群友1001】今天 2 次都牛完了"])

        replies, _ = await self.say("切换ntr开关状态")
        self.assertEqual(replies, ["只有管理员能用，群友1001"])
        replies, _ = await self.say("清理图鉴")
        self.assertEqual(replies, ["只有管理员能用，群友1001"])
        replies, _ = await self.say("老婆图鉴")
        self.assertEqual(replies, ["空空如也"])
        # 没改的提示保持默认
        replies, _ = await self.say("牛老婆")
        self.assertEqual(replies, ["群友1001，请@你想牛的对象，或输入完整的昵称哦~"])
        replies, _ = await self.say("群老婆图鉴")
        self.assertEqual(replies, [texts.HINT_DEFAULTS["group_gallery_empty"]])

    async def test_at_placeholder(self):
        # 文案里去掉 {目标} 就不 @ 人
        _, event = await self.say("重置牛", uid="9999", at=("1001",))
        self.assertEqual([type(c).__name__ for c in event.replies[0].chain], ["Plain"])
        self.assertEqual(event.replies[0].text, "管理员帮牛老婆清零了")
        # {目标} 可以挪到句子中间
        await self.say("交换老婆", uid="1001", at=("1002",))
        replies, event = await self.say("拒绝交换", uid="1002", at=("1001",))
        self.assertEqual(replies, ["被拒绝了 [@1001] 别难过"])
        # 默认文案的 @ 位置与原来一致
        replies, _ = await self.say("交换老婆", uid="1001", at=("1003",))
        self.assertEqual(
            replies,
            ['群友1001 想和 [@1003] 交换老婆啦！请对方用"同意交换 @发起者"或"拒绝交换 @发起者"来回应~'],
        )

    async def test_reset_fail(self):
        await self.say("牛老婆", at=("1002",), roll=0.99)
        bot = _stubs.Bot(can_mute=True)
        replies, _ = await self.say("重置牛", uid="1003", at=("1001",), roll=0.99, bot=bot)
        self.assertEqual(replies, ["群友1003 重置牛失败，禁言 300 秒（牛老婆）"])
        self.assertEqual(bot.bans, [(int(GID), 1003, 300)])
        replies, _ = await self.say(
            "重置牛", uid="1003", at=("1001",), roll=0.99, bot=_stubs.Bot(can_mute=False)
        )
        self.assertEqual(
            replies, ["群友1003，重置牛失败了！本来要禁言300秒，这次没禁成，算你走运~"]
        )
        replies, _ = await self.say("重置牛", uid="1003", at=("1001",), roll=0.0)
        self.assertEqual(replies, ["已重置[@1001]的牛老婆次数。"])


class NtrFlowTest(PluginCase):
    def seed(self):
        self.write_wives({"1001": POOL[0], "1002": POOL[2], "1003": POOL[3]})

    async def test_ntr_and_revenge(self):
        replies, event = await self.say("牛老婆", at=("1002",), roll=0.0)
        self.assertEqual(
            replies[0],
            "群友1001，牛老婆成功！老婆已归你所有，恭喜恭喜~\n下次再牛同一个人，成功率会降低哦~\n"
            "[@1002] 你的老婆被牛走了！今天内发送「复仇」可以反击一次~",
        )
        self.assertIn("你今天的老婆是来自《原神》的甘雨", replies[1])
        self.assertIn("🆕 新老婆！图鉴已收集 1 位~", replies[1])
        # 带图片的回复不交给全局文本转图像
        self.assertIs(event.replies[1].t2i, False)

        replies, _ = await self.say("复仇", uid="1003")
        self.assertEqual(replies, ["群友1003，今天没有人牛走你的老婆，无仇可报哦~"])
        replies, _ = await self.say("复仇", uid="1002", roll=0.99)
        self.assertEqual(
            replies, ["群友1002，复仇失败了……这次机会已经用掉啦，下次看好老婆吧~"]
        )
        replies, _ = await self.say("牛老婆", at=("1002",))
        self.assertEqual(replies, ["对方今天还没有老婆可牛哦~"])

    async def test_streak_notes(self):
        await self.say("牛老婆", at=("1002",), roll=0.0)
        await self.say("抽老婆", uid="1002")
        replies, _ = await self.say("牛老婆", at=("1002",), roll=0.0)
        self.assertIn("\n你已连续 2 次牛到对方，成功率还会继续降低~\n", replies[0])
        await self.say("抽老婆", uid="1002")
        replies, _ = await self.say("牛老婆", at=("1002",), roll=0.99)
        self.assertEqual(
            replies,
            [
                "群友1001，很遗憾，牛失败了！你今天还可以再试0次~\n"
                "（你已连续 2 次牛到对方，成功率降低了，换个人试试吧）"
            ],
        )


class CleanGalleryTest(PluginCase):
    def seed(self):
        self.write_profiles(
            {
                "1001": {
                    "nick": "甲",
                    "wives": {
                        "原神!胡桃": f"{TODAY}T08:00:00",
                        "崩坏3!爱莉希雅": f"{TODAY}T09:00:00",
                        "已删除!路人": f"{TODAY}T10:00:00",
                    },
                    "stats": {"ntr_ok": 1},
                },
                "1002": {"nick": "乙", "wives": {"原神!甘雨": TODAY}, "stats": {}},
            }
        )

    def backups(self):
        return sorted(glob.glob(self.profile_path() + ".*.bak"))

    async def test_preview_then_confirm(self):
        before = read_bytes(self.profile_path())
        replies, _ = await self.say("清理图鉴", uid="9999")
        self.assertEqual(len(replies), 1)
        self.assertIn("【图鉴清理预览】", replies[0])
        self.assertIn("本群图鉴 4 条记录里有 2 条对不上，涉及 1 人", replies[0])
        self.assertIn(
            "作品改名 1 条，按角色名认出，改成新名字（请留意是不是同一个角色）："
            "《崩坏3》爱莉希雅 → 《崩坏系列》爱莉希雅",
            replies[0],
        )
        self.assertNotIn("写法变了", replies[0])
        self.assertIn("删除 1 条，图片列表里已经没有：《已删除》路人", replies[0])
        self.assertIn("在 10 分钟内发送「清理图鉴 确认」执行", replies[0])
        self.assertEqual(read_bytes(self.profile_path()), before, "预览不能改动图鉴")
        self.assertEqual(self.backups(), [])

        replies, _ = await self.say("清理图鉴 确认", uid="9999")
        self.assertIn("【图鉴清理完成】处理了 2 条旧记录，涉及 1 人", replies[0])
        (backup,) = self.backups()
        self.assertIn(f"profile/{os.path.basename(backup)}", replies[0])
        self.assertEqual(read_bytes(backup), before, "备份是清理前的原样")
        after = self.read_profiles()
        self.assertEqual(
            after["1001"]["wives"],
            {"原神!胡桃": f"{TODAY}T08:00:00", "崩坏系列!爱莉希雅": f"{TODAY}T09:00:00"},
        )
        self.assertEqual(after["1001"]["stats"], {"ntr_ok": 1})
        self.assertEqual(after["1002"]["wives"], {"原神!甘雨": TODAY})

        replies, _ = await self.say("清理图鉴 确认", uid="9999")
        self.assertIn("没有需要清理的旧记录", replies[0])
        self.assertEqual(len(self.backups()), 1)
        # 图鉴里的收集数跟着变了
        replies, _ = await self.say("老婆图鉴")
        self.assertIn("已收集 2 / 9 位", replies[0])

    async def test_progress_before_and_after_cleanup(self):
        """图片列表 10 张图、9 个角色；1001 的 3 条记录里有 2 条对不上"""
        replies, _ = await self.say("老婆图鉴")
        self.assertEqual(
            replies[0].split("\n")[1],
            "已收集 1 / 9 位（11.1%），本群第 1 名，另有 2 位已不在图库",
        )
        replies, _ = await self.say("群老婆图鉴")
        self.assertEqual(
            replies[0].split("\n")[1],
            "全群已收集 2 / 9 位（22.2%），2 人参与，另有 2 位已不在图库",
        )
        self.assertIn("1. 甲 — 3 位（你）", replies[0])
        await self.say("清理图鉴", uid="9999")
        await self.say("清理图鉴 确认", uid="9999")
        # 改名的那位找回来了，删除的那位不再提
        replies, _ = await self.say("老婆图鉴")
        self.assertEqual(replies[0].split("\n")[1], "已收集 2 / 9 位（22.2%），本群第 1 名")
        replies, _ = await self.say("群老婆图鉴")
        self.assertEqual(replies[0].split("\n")[1], "全群已收集 3 / 9 位（33.3%），2 人参与")
        # 拿不到图片列表时只显示数量
        self.write_pool([])
        replies, _ = await self.say("老婆图鉴")
        self.assertEqual(replies[0].split("\n")[1], "已收集 2 位，本群第 1 名")

    async def test_confirm_without_preview_only_previews(self):
        before = read_bytes(self.profile_path())
        replies, _ = await self.say("清理图鉴 确认", uid="9999")
        self.assertIn("【图鉴清理预览】", replies[0])
        self.assertIn("还没有预览过", replies[0])
        self.assertEqual(read_bytes(self.profile_path()), before)
        self.assertEqual(self.backups(), [])
        # 这一次算作预览，再确认一次才执行
        replies, _ = await self.say("清理图鉴 确认", uid="9999")
        self.assertIn("【图鉴清理完成】", replies[0])

    async def test_confirm_after_expiry_only_previews(self):
        before = read_bytes(self.profile_path())
        await self.say("清理图鉴", uid="9999")
        scheme, when = self.plugin._cleanup_previews[GID]
        self.plugin._cleanup_previews[GID] = (scheme, when - main.CLEANUP_CONFIRM_SECONDS - 1)
        replies, _ = await self.say("清理图鉴 确认", uid="9999")
        self.assertIn("上次预览已经超过 10 分钟", replies[0])
        self.assertEqual(read_bytes(self.profile_path()), before)

    async def test_confirm_after_list_change_only_previews(self):
        """预览之后图片列表变了：确认时要处理的内容和看到的不一样，不能直接执行"""
        before = read_bytes(self.profile_path())
        await self.say("清理图鉴", uid="9999")
        self.write_pool([img for img in POOL if "胡桃" not in img])
        replies, _ = await self.say("清理图鉴 确认", uid="9999")
        self.assertIn("和上次预览时不一样了", replies[0])
        self.assertIn("有 3 条对不上", replies[0])
        self.assertEqual(read_bytes(self.profile_path()), before)
        self.assertEqual(self.backups(), [])
        # 另一个群的预览不能拿来确认这个群
        replies, _ = await self.say("清理图鉴 确认", uid="9999", gid="777")
        self.assertEqual(replies, ["本群还没有图鉴记录，不需要清理~"])

    async def test_backups_are_not_overwritten(self):
        original = read_bytes(self.profile_path())
        with mock.patch.object(storage, "datetime") as clock:
            clock.now.return_value = datetime(2026, 1, 2, 3, 4, 5)
            await self.say("清理图鉴", uid="9999")
            await self.say("清理图鉴 确认", uid="9999")
            # 再清理一次（图片列表又少了一位）
            self.write_pool([img for img in POOL if "胡桃" not in img])
            clock.now.return_value = datetime(2026, 1, 2, 3, 9, 0)
            await self.say("清理图鉴", uid="9999")
            replies, _ = await self.say("清理图鉴 确认", uid="9999")
        self.assertIn("【图鉴清理完成】", replies[0])
        first, second = self.backups()
        self.assertTrue(first.endswith(".20260102-030405.bak"))
        self.assertEqual(read_bytes(first), original, "第一次清理之前的原样还在")
        self.assertNotEqual(read_bytes(second), original)

    async def test_refuses_without_pool(self):
        self.write_pool([])
        before = read_bytes(self.profile_path())
        for _ in range(2):
            replies, _ = await self.say("清理图鉴 确认", uid="9999")
            self.assertEqual(replies, ["拿不到图片列表，没法判断哪些是旧记录，请稍后再试~"])
        self.assertEqual(read_bytes(self.profile_path()), before)

    async def test_warns_when_most_records_are_stale(self):
        self.write_pool(["img1/别的图库!某人.jpg"])
        replies, _ = await self.say("清理图鉴", uid="9999")
        self.assertIn("超过一半的记录都对不上", replies[0])

    async def test_prune_thumbs(self):
        thumbs = self.plugin.thumbs
        os.makedirs(thumbs.cache_dir, exist_ok=True)
        keep = thumbs._cache_path(POOL[0], None)
        stale = thumbs._cache_path("img1/旧名字!某人.jpg", None)
        for path in (keep, stale):
            with open(path, "wb") as f:
                f.write(b"x")
        await self.plugin._prune_thumbs()
        self.assertTrue(os.path.exists(keep))
        self.assertFalse(os.path.exists(stale))
        # 拿不到图片列表时不动缓存
        self.write_pool([])
        await self.plugin._prune_thumbs()
        self.assertTrue(os.path.exists(keep))


class ImageModeTest(PluginCase):
    config = {"render_mode": "image", "render_text_commands": ["老婆帮助"]}

    def seed(self):
        self.write_wives({"1001": POOL[0], "1002": POOL[2]})
        self.write_profiles(make_profiles({"1001": 6, "1002": 3}))

    async def text_of(self, command):
        """同一条指令在文字模式下的回复"""
        self.plugin.render_mode = "text"
        try:
            replies, _ = await self.say(command)
        finally:
            self.plugin.render_mode = "image"
        return replies

    async def test_group_wives_paging(self):
        # 今天 6 个人各有一位老婆，每页 4 位
        self.plugin.group_wives_max = 4
        self.write_wives({str(1001 + i): POOL[i + 2] for i in range(6)})
        hint = "发送「群老婆 2」查看下一页"
        _, event = await self.say("群老婆")
        self.assertEqual([r.text for r in event.sent], ["[图片]"])
        card = self.plugin.rendered[-1][1]
        self.assertEqual(card["footer"], ["第 1 / 2 页", hint])
        self.assertEqual(len(card["sections"][0]["items"]), 4)
        self.assertTrue(card["sections"][0]["items"][0]["mine"])
        await self.say("群老婆 2")
        card = self.plugin.rendered[-1][1]
        self.assertEqual(card["footer"], ["第 2 / 2 页"])
        self.assertEqual(len(card["sections"][0]["items"]), 2)
        for item in card["sections"][0]["items"]:
            self.assertIn("thumb", item)
        await self.say("群老婆 3")
        self.assertEqual(
            self.plugin.rendered[-1][1]["footer"],
            ["第 2 / 2 页", "没有第 3 页，已显示最后一页（共 2 页）"],
        )
        (reply,) = await self.text_of("群老婆 第2页")
        lines = reply.split("\n")
        self.assertEqual(lines[1], "—— 第 2/2 页 ——")
        self.assertEqual(len(lines), 4)
        (reply,) = await self.text_of("群老婆")
        self.assertEqual(reply.split("\n")[-1], hint)

    async def test_group_gallery_paging(self):
        # 全群 13 位：第 1 页 10 位，第 2 页 3 位
        self.write_profiles(make_profiles({"1001": 13, "1002": 3}))
        hint = "发送「群老婆图鉴 2」查看更早解锁的老婆"
        await self.say("群老婆图鉴")
        card = self.plugin.rendered[-1][1]
        self.assertEqual(card["footer"], ["第 1 / 2 页", hint])
        self.assertEqual(len(card["sections"][-1]["items"]), 10)
        _, event = await self.say("群老婆图鉴 2")
        self.assertEqual([r.text for r in event.sent], ["[图片]"])
        card = self.plugin.rendered[-1][1]
        self.assertEqual(card["footer"], ["第 2 / 2 页"])
        self.assertEqual([s["title"] for s in card["sections"]], ["更早解锁"])
        self.assertEqual(len(card["sections"][0]["items"]), 3)
        for item in card["sections"][0]["items"]:
            self.assertIn("thumb", item)
        await self.say("群老婆图鉴 3")
        self.assertEqual(
            self.plugin.rendered[-1][1]["footer"],
            ["第 2 / 2 页", "没有第 3 页，已显示最后一页（共 2 页）"],
        )
        (reply,) = await self.text_of("群老婆图鉴 第2页")
        lines = reply.split("\n")
        self.assertEqual(lines[2:4], ["—— 第 2/2 页 ——", "更早解锁："])
        self.assertEqual(len(lines), 7)
        (reply,) = await self.text_of("群老婆图鉴")
        self.assertEqual(reply.split("\n")[-1], hint)

    async def test_page_out_of_range_is_explained(self):
        note = "没有第 2 页，已显示最后一页（共 1 页）"
        # 图片模式：说明在卡片页脚里
        _, event = await self.say("老婆图鉴 2")
        self.assertEqual([r.text for r in event.sent], ["[图片]"])
        self.assertEqual(self.plugin.rendered[-1][1]["footer"], [note])
        _, event = await self.say("老婆图鉴 第2页", at=("1002",))
        self.assertEqual(self.plugin.rendered[-1][1]["footer"], [note])
        self.assertIn("群友1002的老婆图鉴", self.plugin.rendered[-1][1]["title"])
        await self.say("老婆图鉴")
        self.assertEqual(self.plugin.rendered[-1][1]["footer"], [])
        # 文字模式：说明在列表前面
        (reply,) = await self.text_of("老婆图鉴 2")
        self.assertIn(note, reply.split("\n"))
        (reply,) = await self.text_of("老婆图鉴 1")
        self.assertNotIn("没有第", reply)

    async def test_card_is_sent_as_image(self):
        for command in ("群老婆", "老婆图鉴", "群老婆图鉴", "老婆排行", "老婆排行 图鉴"):
            before = len(self.plugin.rendered)
            replies, event = await self.say(command)
            self.assertEqual(replies, [], command)
            self.assertEqual([r.text for r in event.sent], ["[图片]"], command)
            self.assertEqual(len(self.plugin.rendered), before + 1)
            _, card, options = self.plugin.rendered[-1]
            self.assertEqual(options["type"], "jpeg")
            for section in card["sections"]:
                for item in section["items"]:
                    # 交给渲染服务的格子里只留缩略图，不带内部用的字段
                    self.assertNotIn("img", item)
                    self.assertNotIn("key", item)
                    if section["kind"] == "grid":
                        self.assertIn("thumb", item)

    async def test_text_only_command(self):
        replies, event = await self.say("老婆帮助")
        self.assertEqual(event.sent, [])
        self.assertIn("• 抽老婆 - 每天抽取一个二次元老婆", replies[0])

    async def test_falls_back_to_same_text(self):
        for command in ("群老婆", "老婆图鉴", "群老婆图鉴", "老婆排行"):
            expected = await self.text_of(command)
            # 渲染失败
            self.plugin.render_error = RuntimeError("t2i down")
            replies, event = await self.say(command)
            self.assertEqual((replies, event.sent), (expected, []), command)
            self.plugin.render_error = None
            # 渲染成功但图片没发出去
            event = _stubs.Event(command, uid="1001", nick="群友1001", gid=GID)
            event.send_error = RuntimeError("retcode=1200")
            replies = [r.text async for r in self.plugin.on_all_messages(event)]
            self.assertEqual(replies, expected, command)


# ==================== WebUI 面板 ====================


class WebCase(PluginCase):
    """直接调用插件注册的 WebUI 接口"""

    async def call(self, endpoint, query=None, body=None, upload=None):
        handler, _ = self.plugin.context.web_apis[f"/{_stubs.PACKAGE}/{endpoint}"]
        main.request.query = _stubs.WebQuery(query or {})
        main.request.body = body
        main.request.upload = upload
        return await handler()

    async def ok(self, endpoint, query=None, body=None, upload=None):
        response = await self.call(endpoint, query, body, upload)
        self.assertEqual(response.status_code, 200, response.data)
        # 页面的 bridge 会把带 status 或 data 的响应当作信封拆开，业务数据里不能有这两个键
        self.assertNotIn("status", response.data)
        self.assertNotIn("data", response.data)
        json.dumps(response.data)
        return response.data


class WebPanelTest(WebCase):
    """页面本身（views/panel）要在 AstrBot 的 WebUI 里实测，这里只测它调用的后端接口"""

    def seed(self):
        # 1001 和 1002 抽到的是同一个角色的两张图，算撞老婆
        self.write_wives({"1001": POOL[0], "1002": POOL[1], "1003": POOL[2]})
        self.write_profiles(
            {
                "1001": {
                    "nick": "甲",
                    "wives": {
                        "原神!胡桃": f"{TODAY}T08:00:00",
                        "崩坏3!爱莉希雅": f"{TODAY}T09:00:00",
                        "已删除!路人": f"{TODAY}T10:00:00",
                    },
                    "stats": {"ntr_ok": 2},
                },
                "1002": {"nick": "乙", "wives": {"原神!甘雨": TODAY}, "stats": {}},
            }
        )

    def backups(self):
        return sorted(glob.glob(self.profile_path() + ".*.bak"))

    async def test_routes_match_the_page(self):
        """每个接口都以插件名开头；页面里调用的接口和注册的一一对应"""
        prefix = f"/{_stubs.PACKAGE}/"
        routes = self.plugin.context.web_apis
        self.assertTrue(routes)
        for route in routes:
            self.assertTrue(route.startswith(prefix), route)
        script = read_source(os.path.join("views", "panel", "app.js"))
        used = set(re.findall(r'(?:apiGet|apiPost|mutate|upload)\(\s*"([\w/]+)"', script))
        self.assertEqual(used, {route[len(prefix) :] for route in routes})
        for route, (_, methods) in routes.items():
            calls = "apiGet" if methods == ["GET"] else "(?:apiPost|mutate|upload)"
            self.assertRegex(
                script, rf'{calls}\(\s*"{route[len(prefix) :]}"', f"{route} 的方法对不上"
            )

    def test_page_files(self):
        page = read_source(os.path.join("views", "panel", "index.html"))
        for asset in re.findall(r'(?:src|href)="\./([^"]+)"', page):
            self.assertTrue(
                os.path.isfile(os.path.join(_stubs.ROOT, "views", "panel", asset)), asset
            )
        self.assertIn('type="module"', page)
        locale = json.loads(read_source(os.path.join(".astrbot-plugin", "i18n", "zh-CN.json")))
        self.assertTrue(locale["views"]["panel"]["title"])

    async def test_old_astrbot_without_plugin_pages(self):
        """没有插件页面功能的旧版里不注册接口，插件照常加载，指令照常可用"""
        config = _stubs.Config({"render_mode": "text"})
        plugin = main.WifePlugin(_stubs.OldContext(), config)
        self.addAsyncCleanup(plugin.terminate)
        event = _stubs.Event("查老婆", uid="1001", nick="群友1001", gid=GID)
        replies = [r.text async for r in plugin.on_all_messages(event)]
        self.assertIn("胡桃", replies[0])

        with mock.patch.object(main, "json_response", None):
            context = _stubs.Context()
            plugin = main.WifePlugin(context, config)
            self.addAsyncCleanup(plugin.terminate)
        self.assertEqual(context.web_apis, {})

    async def test_overview(self):
        data = await self.ok("overview")
        self.assertEqual(data["today"], TODAY)
        self.assertEqual(
            data["groups"],
            [{"gid": GID, "wives_today": 3, "members": 2, "collected": 4, "ntr_on": True}],
        )
        self.assertEqual(data["pool"], {"images": 10, "characters": 9, "local": False})

    async def test_group(self):
        await self.say("牛老婆", uid="1003", at=("1001",), roll=0.99)
        await self.say("交换老婆", uid="1001", at=("1003",))
        data = await self.ok("group", {"gid": GID})
        self.assertEqual(
            [(w["uid"], w["name"], w["source"], w["clash"]) for w in data["wives"]],
            [
                ("1001", "胡桃", "原神", True),
                ("1002", "胡桃", "原神", True),
                ("1003", "甘雨", "原神", False),
            ],
        )
        self.assertEqual(data["wives"][0]["img"], POOL[0])
        self.assertEqual(data["wives"][0]["owner"], "群友1001")
        # 图鉴 4 位角色里只有 2 位还在图片池里
        self.assertEqual(data["progress"], {"count": 2, "total": 9, "gone": 2})
        self.assertEqual(
            [(m["uid"], m["name"], m["collected"], m["ntr_ok"]) for m in data["members"]],
            [("1001", "甲", 3, 2), ("1002", "乙", 1, 0)],
        )
        boards = {board["id"]: board for board in data["boards"]}
        self.assertEqual(boards["gallery"]["title"], "图鉴榜")
        self.assertEqual(
            [(e["rank"], e["uid"], e["value"]) for e in boards["gallery"]["items"]],
            [(1, "1001", 3), (2, "1002", 1)],
        )
        self.assertEqual(boards["ntr_lost"]["items"], [])
        self.assertEqual(data["limits"], {"ntr": 3, "change": 3, "reset": 3, "swap": 2})
        usage = {row["uid"]: row for row in data["usage"]}
        self.assertEqual(usage["1003"]["ntr"], 1)
        self.assertEqual(usage["1001"]["swap"], 1)
        self.assertEqual(
            data["swaps"],
            [{"uid": "1001", "name": "甲", "target": "1003", "target_name": "群友1003"}],
        )

    async def test_group_id_is_checked(self):
        """页面传来的群号只有是有数据的群才会被用到，不会被拿去拼别的路径"""
        outside = os.path.join(self.data_dir, "secret.json")
        with open(outside, "w", encoding="utf-8") as f:
            json.dump({"1001": {"img": POOL[0], "date": TODAY, "owner": "x"}}, f)
        for gid in ("", "999", "../secret", "..\\secret", "records", f"{GID}.json", None):
            query = {} if gid is None else {"gid": gid}
            response = await self.call("group", query)
            self.assertEqual(response.status_code, 404, gid)
            self.assertEqual(response.data["status"], "error")
            response = await self.call("cleanup", body={"gid": gid})
            self.assertEqual(response.status_code, 404, gid)
        self.assertEqual(os.listdir(os.path.join(self.data_dir, "profile")), [f"{GID}.json"])

    async def test_unreadable_file(self):
        error = storage.DataUnreadable("x")
        with mock.patch.object(self.plugin, "load_group_config", side_effect=error):
            response = await self.call("group", {"gid": GID})
            self.assertEqual(response.status_code, 503)
            # 总览里其余的内容照常给出
            data = await self.ok("overview")
            self.assertEqual(data["groups"][0]["wives_today"], 0)
        with mock.patch.object(self.plugin, "load_group_config", side_effect=ValueError):
            response = await self.call("group", {"gid": GID})
            self.assertEqual(response.status_code, 500)
            self.assertNotIn("ValueError", response.data["message"])

    async def test_gallery(self):
        data = await self.ok("gallery", {"gid": GID, "uid": "1001", "size": "2"})
        self.assertEqual((data["name"], data["page"], data["pages"]), ("甲", 1, 2))
        self.assertEqual(data["progress"], {"count": 1, "total": 9, "gone": 2})
        self.assertEqual(data["stats"], {"ntr_ok": 2, "ntr_lost": 0, "revenge_ok": 0})
        self.assertEqual(
            [(i["name"], i["date"], i["gone"], i["img"]) for i in data["items"]],
            [("路人", TODAY, True, None), ("爱莉希雅", TODAY, True, None)],
        )
        data = await self.ok("gallery", {"gid": GID, "uid": "1001", "size": "2", "page": "9"})
        self.assertEqual(data["page"], 2)
        self.assertEqual(
            [(i["name"], i["gone"], i["img"]) for i in data["items"]],
            [("胡桃", False, POOL[0])],
        )
        response = await self.call("gallery", {"gid": GID, "uid": "4040"})
        self.assertEqual(response.status_code, 404)

    async def test_pool(self):
        data = await self.ok("pool")
        self.assertEqual(
            (data["images"], data["characters"], data["sources"], data["matched"]),
            (10, 9, 5, 9),
        )
        hutao = next(item for item in data["items"] if item["name"] == "胡桃")
        self.assertEqual((hutao["count"], hutao["img"]), (2, POOL[0]))
        # 没有作品名的排在最后
        self.assertEqual(data["items"][-1]["name"], "独立角色")
        data = await self.ok("pool", {"q": " 樱 ", "size": "2", "page": "2"})
        self.assertEqual((data["matched"], data["page"], data["pages"]), (3, 2, 2))
        self.assertEqual(len(data["items"]), 1)
        data = await self.ok("pool", {"q": "ＦＡＴＥ", "size": "999", "page": "abc"})
        self.assertEqual([item["source"] for item in data["items"]], ["Fate", "Fate"])
        data = await self.ok("pool", {"q": "没有这个角色"})
        self.assertEqual((data["matched"], data["items"]), (0, []))

    async def test_thumbs_only_for_pool_images(self):
        load = mock.AsyncMock(return_value={POOL[0]: "data:image/jpeg;base64,AAAA"})
        with mock.patch.object(self.plugin.thumbs, "load", load):
            imgs = [POOL[0], POOL[0], "../../secret.jpg", "不在列表里.jpg", 5, None, ["x"]]
            data = await self.ok("thumbs", body={"imgs": imgs})
        self.assertEqual(data, {"thumbs": {POOL[0]: "data:image/jpeg;base64,AAAA"}})
        (sources,) = load.call_args.args
        self.assertEqual(list(sources), [POOL[0]])
        local_path, url = sources[POOL[0]]
        self.assertIsNone(local_path)
        self.assertTrue(url.startswith("http://127.0.0.1:9/img1/"))
        for body in (None, {"imgs": "x"}, ["x"]):
            response = await self.call("thumbs", body=body)
            self.assertEqual(response.status_code, 400)

    async def test_ntr_switch(self):
        data = await self.ok("ntr", body={"gid": GID, "enabled": False})
        self.assertEqual(data, {"ntr_on": False})
        replies, _ = await self.say("牛老婆", uid="1003", at=("1001",))
        self.assertEqual(replies, [texts.HINT_DEFAULTS["ntr_off"]])
        self.assertFalse((await self.ok("group", {"gid": GID}))["ntr_on"])
        with open(os.path.join(self.data_dir, "config", "ntr_status.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f), {GID: False})
        await self.ok("ntr", body={"gid": GID, "enabled": True})
        replies, _ = await self.say("牛老婆", uid="1003", at=("1001",), roll=0.99)
        self.assertNotEqual(replies, [texts.HINT_DEFAULTS["ntr_off"]])
        for enabled in (None, "false", 0):
            response = await self.call("ntr", body={"gid": GID, "enabled": enabled})
            self.assertEqual(response.status_code, 400)

    async def test_delete_group_data(self):
        """删除一个群的全部数据：文件、备份、各类记录都删掉，别的群和本地图片不动"""
        other = "777"
        # 两个群都有次数、交换请求和开关；本群另有清理图鉴留下的备份和损坏留档
        for gid in (GID, other):
            await self.say("抽老婆", uid="2001", gid=gid)
            await self.say("抽老婆", uid="2002", gid=gid)
            await self.say("牛老婆", uid="2001", at=("2002",), roll=0.99, gid=gid)
            await self.say("交换老婆", uid="2001", at=("2002",), gid=gid)
            await self.ok("ntr", body={"gid": gid, "enabled": False})
        for suffix in (".20260101-000000.bak", ".broken"):
            with open(self.profile_path() + suffix, "w", encoding="utf-8") as f:
                f.write("{}")
        # 群号是别的群号的开头：不能连带删掉
        longer = os.path.join(self.data_dir, "config", f"{GID}0.json")
        with open(longer, "w", encoding="utf-8") as f:
            json.dump({"1": {"img": POOL[0], "date": TODAY, "owner": "x"}}, f)
        image = os.path.join(self.data_dir, "img", "wife", "原神!胡桃.jpg")
        with open(image, "wb") as f:
            f.write(tiny_png())
        self.plugin._cleanup_previews[GID] = ("plan", 0)
        plugin = self.plugin
        self.assertTrue(all(GID in plugin.records[key] for key in ("ntr", "swap")))

        # 没有确认、群不存在时不执行
        for body, status in (
            ({"gid": GID}, 400),
            ({"gid": GID, "confirm": "true"}, 400),
            ({"gid": "999", "confirm": True}, 404),
            ({"gid": "../config/records", "confirm": True}, 404),
            ({"confirm": True}, 404),
        ):
            response = await self.call("group/delete", body=body)
            self.assertEqual(response.status_code, status, body)
        self.assertTrue(os.path.isfile(self.profile_path()))

        data = await self.ok("group/delete", body={"gid": GID, "confirm": True})
        # 老婆记录、图鉴档案、一份备份、一份损坏留档
        self.assertEqual(data, {"deleted": True, "files": 4, "failed": []})
        listing = lambda name: sorted(os.listdir(os.path.join(self.data_dir, name)))  # noqa: E731
        self.assertEqual(
            listing("config"),
            sorted([f"{other}.json", f"{GID}0.json", "ntr_status.json", "records.json",
                    "swap_requests.json", "wife_list_cache.txt"]),
        )
        self.assertEqual(listing("profile"), [f"{other}.json"])
        for key, recs in plugin.records.items():
            self.assertNotIn(GID, recs, key)
        self.assertEqual(sorted(plugin.records["ntr"]), [other])
        self.assertEqual(sorted(plugin.swap_requests), [other])
        self.assertEqual(plugin.ntr_statuses, {other: False})
        self.assertNotIn(GID, plugin._cleanup_previews)
        # 落盘的内容也没有这个群了
        for name in ("records.json", "swap_requests.json", "ntr_status.json"):
            self.assertNotIn(f'"{GID}"', read_source_file(os.path.join(self.data_dir, "config", name)), name)
        self.assertTrue(os.path.isfile(image))

        # 面板上不再有这个群；别的群照旧
        groups = [g["gid"] for g in (await self.ok("overview"))["groups"]]
        self.assertEqual(groups, [other, f"{GID}0"])
        self.assertEqual((await self.call("group", {"gid": GID})).status_code, 404)
        self.assertFalse((await self.ok("group", {"gid": other}))["ntr_on"])
        self.assertEqual((await self.call("group/delete", body={"gid": GID, "confirm": True})).status_code, 404)

        # 这个群再用时从空数据开始，牛老婆功能回到默认的开启
        replies, _ = await self.say("老婆图鉴", uid="1001")
        self.assertNotIn("胡桃", replies[0])
        replies, _ = await self.say("抽老婆", uid="1001")
        self.assertIn("图鉴已收集 1 位", replies[0])
        self.assertTrue((await self.ok("group", {"gid": GID}))["ntr_on"])

    async def test_delete_group_reports_files_it_could_not_remove(self):
        real_remove = os.remove

        def remove(path):
            if os.path.dirname(path).endswith("profile"):
                raise PermissionError("locked")
            real_remove(path)

        with mock.patch("os.remove", remove):
            data = await self.ok("group/delete", body={"gid": GID, "confirm": True})
        self.assertEqual(data, {"deleted": False, "files": 1, "failed": [f"{GID}.json"]})
        # 没删掉的图鉴还在，群也还在列表里
        self.assertTrue(os.path.isfile(self.profile_path()))
        self.assertEqual([g["gid"] for g in (await self.ok("overview"))["groups"]], [GID])

    async def test_reset(self):
        for _ in range(3):
            await self.say("牛老婆", uid="1003", at=("1001",), roll=0.99)
        replies, _ = await self.say("牛老婆", uid="1003", at=("1001",), roll=0.99)
        self.assertIn("已经牛了3次", replies[0])

        body = {"gid": GID, "uid": "1003", "category": "ntr"}
        self.assertEqual(await self.ok("reset", body=body), {"reset": True})
        self.assertEqual((await self.ok("group", {"gid": GID}))["usage"], [])
        replies, _ = await self.say("牛老婆", uid="1003", at=("1001",), roll=0.99)
        self.assertIn("还可以再试2次", replies[0])
        with open(os.path.join(self.data_dir, "config", "records.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["ntr"][GID]["1003"]["count"], 1)

        # 没有次数可重置、类别不对时都不改动
        for bad, status in (
            ({**body, "uid": "1002"}, 409),
            ({**body, "uid": None}, 409),
            ({**body, "category": "reset"}, 400),
            ({**body, "category": "revenge"}, 400),
        ):
            response = await self.call("reset", body=bad)
            self.assertEqual(response.status_code, status, bad)
        self.assertEqual(self.plugin.records["ntr"][GID]["1003"]["count"], 1)

    async def test_swap_cancel(self):
        await self.say("交换老婆", uid="1001", at=("1003",))
        self.assertEqual(self.plugin.records["swap"][GID]["1001"]["count"], 1)
        data = await self.ok("swap/cancel", body={"gid": GID, "uid": "1001"})
        self.assertEqual(data, {"cancelled": True, "refunded": True})
        self.assertEqual(self.plugin.records["swap"][GID]["1001"]["count"], 0)
        self.assertEqual(self.plugin.swap_requests, {})
        with open(
            os.path.join(self.data_dir, "config", "swap_requests.json"), encoding="utf-8"
        ) as f:
            self.assertEqual(json.load(f), {})
        replies, _ = await self.say("同意交换", uid="1003", at=("1001",))
        self.assertIn("查看交换请求", replies[0])
        response = await self.call("swap/cancel", body={"gid": GID, "uid": "1001"})
        self.assertEqual(response.status_code, 409)

    async def test_cleanup_preview_then_confirm(self):
        before = read_bytes(self.profile_path())
        preview = await self.ok("cleanup", body={"gid": GID})
        self.assertEqual(preview["state"], "preview")
        self.assertEqual(
            (preview["total"], preview["stale"], preview["users"], preview["pool_size"]),
            (4, 2, 1, 9),
        )
        self.assertEqual(
            preview["rename"],
            [{"from": "《崩坏3》爱莉希雅", "to": "《崩坏系列》爱莉希雅", "guessed": True}],
        )
        self.assertEqual(preview["remove"], ["《已删除》路人"])
        self.assertFalse(preview["majority"])
        self.assertEqual(read_bytes(self.profile_path()), before, "预览不能改动图鉴")
        self.assertEqual(self.backups(), [])

        # 带着别的方案的指纹来确认：不执行，交回新的预览
        changed = await self.ok("cleanup", body={"gid": GID, "token": "0" * 64})
        self.assertEqual(changed["state"], "changed")
        self.assertEqual(changed["token"], preview["token"])
        self.assertEqual(read_bytes(self.profile_path()), before)
        self.assertEqual(self.backups(), [])

        done = await self.ok("cleanup", body={"gid": GID, "token": preview["token"]})
        self.assertEqual(done["state"], "done")
        (backup,) = self.backups()
        self.assertEqual(done["backup"], f"profile/{os.path.basename(backup)}")
        self.assertEqual(read_bytes(backup), before, "备份是清理前的原样")
        after = self.read_profiles()
        self.assertEqual(
            after["1001"]["wives"],
            {"原神!胡桃": f"{TODAY}T08:00:00", "崩坏系列!爱莉希雅": f"{TODAY}T09:00:00"},
        )
        self.assertEqual(after["1002"]["wives"], {"原神!甘雨": TODAY})

        again = await self.ok("cleanup", body={"gid": GID, "token": preview["token"]})
        self.assertEqual(again["state"], "clean")
        self.assertEqual(len(self.backups()), 1)
        self.assertEqual(
            (await self.ok("group", {"gid": GID}))["progress"],
            {"count": 3, "total": 9, "gone": 0},
        )

    async def test_cleanup_confirm_after_list_change(self):
        """预览之后图片列表变了：方案不同，不执行"""
        preview = await self.ok("cleanup", body={"gid": GID})
        before = read_bytes(self.profile_path())
        self.write_pool([img for img in POOL if "甘雨" not in img])
        result = await self.ok("cleanup", body={"gid": GID, "token": preview["token"]})
        self.assertEqual(result["state"], "changed")
        self.assertEqual(result["remove"], ["《原神》甘雨", "《已删除》路人"])
        self.assertEqual(read_bytes(self.profile_path()), before)
        self.assertEqual(self.backups(), [])

    async def test_cleanup_refuses_without_pool(self):
        os.remove(os.path.join(self.data_dir, "config", "wife_list_cache.txt"))
        response = await self.call("cleanup", body={"gid": GID})
        self.assertEqual(response.status_code, 503)
        self.assertIn("无法获取图片列表", response.data["message"])


class SettingsTest(WebCase):
    """WebUI 面板的设置页：按 _conf_schema.json 生成，改的是插件配置本身"""

    def seed(self):
        self.write_wives({"1001": POOL[0]})
        self.schema = json.loads(read_source("_conf_schema.json"))

    async def save(self, values):
        return await self.call("settings/save", body={"values": values})

    def test_groups_cover_every_option(self):
        """每个配置项都在设置页的某个分组里出现一次；有范围的都是数值配置"""
        keys = [key for _, group in panel.SETTING_GROUPS for key in group]
        self.assertEqual(len(keys), len(set(keys)))
        self.assertEqual(set(keys), set(self.schema))
        for key in panel.SETTING_RANGES:
            self.assertIn(self.schema[key]["type"], ("int", "float"), key)
        for key in panel.URL_SETTINGS:
            self.assertEqual(self.schema[key]["type"], "string", key)

    async def test_current_values(self):
        data = await self.ok("settings")
        self.assertEqual(data["schema"], self.schema)
        self.assertEqual(
            [group["title"] for group in data["groups"]],
            [title for title, _ in panel.SETTING_GROUPS],
        )
        values = data["values"]
        self.assertEqual(set(values), set(self.schema))
        # 配置里写了的用配置里的，没写的用默认值
        self.assertEqual(values["admins"], ["9999"])
        self.assertEqual(values["render_mode"], "text")
        self.assertEqual(values["ntr_max"], 3)
        self.assertEqual(values["random_templates"], ["sweet", "starry", "sakura", "manga"])
        self.assertEqual(values["reply_texts"], texts.REPLY_DEFAULTS)
        self.assertEqual(values["hint_texts"], texts.HINT_DEFAULTS)
        self.assertEqual(data["ranges"]["gallery_page_size"], [4, 40])
        self.assertEqual(data["ranges"]["ntr_max"], [0, None])

    async def test_values_follow_what_the_plugin_uses(self):
        """配置被填成超出范围或类型不对的内容时，设置页显示的是插件实际采用的值"""
        config = _stubs.Config(
            {
                "admins": [123, " 456 "],
                "gallery_page_size": 100,
                "ntr_possibility": "很高",
                "render_mode": "html",
                "need_prefix": "yes",
                "reply_texts": {"wife": "   ", "query": "自定义 {昵称}"},
                # 手工改配置文件时常见的写法：数字写成了文字，选项大小写不同
                "ntr_max": "5",
                "rank_top_n": "7.0",
                "reset_success_rate": "0.5",
                "render_scale": " HIGH ",
                "render_image_type": "PNG",
                "render_send_mode": "Base64",
                "card_template": "Starry",
                "render_text_commands": ["老婆帮助", "抽老婆", 5],
                "random_templates": ["SWEET", "manga", "none"],
            }
        )
        plugin = main.WifePlugin(_stubs.Context(), config)
        self.addAsyncCleanup(plugin.terminate)
        values = panel.current_settings(self.schema, config)
        self.assertEqual(values["admins"], ["123", "456"])
        self.assertEqual(values["gallery_page_size"], plugin.gallery_page_size)
        self.assertEqual(values["ntr_possibility"], plugin.ntr_possibility)
        self.assertEqual(values["render_mode"], plugin.render_mode)
        self.assertEqual(values["need_prefix"], plugin.need_prefix)
        for key, expected in (
            ("ntr_max", 5),
            ("rank_top_n", 7),
            ("reset_success_rate", 0.5),
        ):
            self.assertEqual((values[key], getattr(plugin, key)), (expected, expected), key)
        self.assertEqual((values["render_scale"], plugin.render_scale), ("high", "high"))
        self.assertEqual(
            (values["render_image_type"], plugin.render_image_type), ("png", "png")
        )
        self.assertEqual(
            (values["render_send_mode"], plugin.render_send_mode), ("base64", "base64")
        )
        self.assertEqual(values["render_text_commands"], ["老婆帮助"])
        self.assertEqual(values["random_templates"], ["sweet", "manga"])
        # 「文字」是展示方式的旧写法
        config["render_mode"] = "文字"
        plugin._init_config()
        self.assertEqual(
            (panel.current_settings(self.schema, config)["render_mode"], plugin.render_mode),
            ("text", "text"),
        )
        self.assertEqual(values["reply_texts"]["wife"], plugin.reply_texts["wife"])
        self.assertEqual(values["reply_texts"]["query"], "自定义 {昵称}")

    async def test_save_takes_effect_immediately(self):
        config = self.plugin.config
        config["reply_texts"] = {"query": "原来改过的"}
        response = await self.save(
            {
                "ntr_max": 5.0,
                "need_prefix": True,
                "admins": ["1", " 2 ", "1", ""],
                "render_text_commands": ["老婆排行", "老婆帮助"],
                "reply_texts": {"no_wife": "没有老婆"},
                "image_list_url": "",
            }
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(config.saved, 1)
        # 写进配置的是整理好的值
        self.assertEqual(config["ntr_max"], 5)
        self.assertIsInstance(config["ntr_max"], int)
        self.assertEqual(config["admins"], ["1", "2"])
        self.assertEqual(config["render_text_commands"], ["老婆帮助", "老婆排行"])
        # 文案只提交了一条，原来改过的另一条还在
        self.assertEqual(config["reply_texts"], {"query": "原来改过的", "no_wife": "没有老婆"})
        # 返回的是保存后的设置页内容
        self.assertEqual(response.data["values"]["ntr_max"], 5)
        self.assertEqual(response.data["values"]["reply_texts"]["no_wife"], "没有老婆")
        # 不用重载插件就生效
        self.assertEqual(self.plugin.ntr_max, 5)
        self.assertEqual(self.plugin.admins, ["1", "2"])
        self.assertEqual((await self.ok("group", {"gid": GID}))["limits"]["ntr"], 5)
        self.plugin.config["need_prefix"] = False
        self.plugin._init_config()
        replies, _ = await self.say("查老婆", uid="1002")
        self.assertEqual(replies, ["没有老婆"])
        # 清空的文案恢复默认
        await self.save({"reply_texts": {"no_wife": ""}})
        replies, _ = await self.say("查老婆", uid="1002")
        self.assertEqual(replies, [texts.REPLY_DEFAULTS["no_wife"]])

    async def test_need_prefix_takes_effect(self):
        replies, _ = await self.say("查老婆")
        self.assertEqual(len(replies), 1)
        # 未开启触发前缀时，带触发前缀/唤醒的消息不触发插件
        wake_event = _stubs.Event("查老婆", uid="1001", nick="群友1001", gid=GID)
        wake_event.is_at_or_wake_command = True
        self.assertEqual([r async for r in self.plugin.on_all_messages(wake_event)], [])
        await self.save({"need_prefix": True})
        replies, _ = await self.say("查老婆")
        self.assertEqual(replies, [])
        # 开启触发前缀后，带触发前缀/唤醒的消息才会触发插件
        wake_event = _stubs.Event("查老婆", uid="1001", nick="群友1001", gid=GID)
        wake_event.is_at_or_wake_command = True
        self.assertEqual(len([r async for r in self.plugin.on_all_messages(wake_event)]), 1)

    async def test_bad_values_are_rejected_as_a_whole(self):
        before = dict(self.plugin.config)
        cases = [
            None,
            {},
            ["ntr_max"],
            {"no_such_option": 1},
            {"ntr_max": "3"},
            {"ntr_max": -1},
            {"ntr_max": 2.5},
            {"ntr_max": True},
            {"ntr_max": float("inf")},
            {"ntr_possibility": 1.5},
            {"need_prefix": "yes"},
            {"render_mode": "html"},
            {"render_scale": "huge"},
            {"render_text_commands": ["抽老婆"]},
            {"render_text_commands": "老婆帮助"},
            {"admins": [["1"]]},
            {"admins": ["1"] * 501},
            {"image_list_url": "ftp://example.com/list.txt"},
            {"image_base_url": "javascript:alert(1)"},
            {"image_base_url": "x" * 1001},
            {"reply_texts": {"no_such_text": "x"}},
            {"reply_texts": {"wife": 5}},
            {"reply_texts": ["wife"]},
            {"reply_texts": {"wife": "a\x00b"}},
        ]
        for values in cases:
            # 同一批里合格的那一项也不保存
            if isinstance(values, dict) and values:
                values = {"change_max_per_day": 9, **values}
            response = await self.save(values)
            self.assertEqual(response.status_code, 400, values)
            self.assertEqual(response.data["status"], "error")
        self.assertEqual(dict(self.plugin.config), before)
        self.assertEqual(self.plugin.config.saved, 0)
        self.assertEqual(self.plugin.change_max_per_day, 3)

    async def test_ranges_match_the_plugin(self):
        """设置页允许保存的范围，和插件读取配置时的限制是同一个"""
        for key, (low, high) in panel.SETTING_RANGES.items():
            for value in (low, high):
                response = await self.save({key: value})
                self.assertEqual(response.status_code, 200, (key, value))
                self.assertEqual(getattr(self.plugin, key), value, key)
            for value in (low - 1, high + 1):
                response = await self.save({key: value})
                self.assertEqual(response.status_code, 400, (key, value))
                self.assertEqual(getattr(self.plugin, key), high, key)

    async def test_failed_save_changes_nothing(self):
        config = self.plugin.config
        before = dict(config)
        config.save_error = OSError("disk full")
        response = await self.save({"ntr_max": 9, "clash_notice": False, "reply_texts": {"wife": "x"}})
        self.assertEqual(response.status_code, 500)
        self.assertNotIn("disk full", response.data["message"])
        self.assertEqual(dict(config), before)
        # 原来配置里没有的键，退回之后仍然没有
        self.assertNotIn("clash_notice", config)
        self.assertEqual(self.plugin.ntr_max, 3)


class PanelThemeTest(WebCase):
    """面板的日间 / 夜间外观：由右上角的按钮切换，不是插件配置项"""

    def test_not_a_config_option(self):
        schema = json.loads(read_source("_conf_schema.json"))
        self.assertFalse([key for key in schema if "theme" in key])

    async def test_switch_and_remember(self):
        self.assertEqual((await self.ok("overview"))["theme"], "auto")
        for theme in ("dark", "light", "auto"):
            data = await self.ok("theme", body={"theme": theme})
            self.assertEqual(data, {"theme": theme})
            self.assertEqual((await self.ok("overview"))["theme"], theme)
        await self.ok("theme", body={"theme": "dark"})
        # 没有写进插件配置
        self.assertNotIn("dark", json.dumps(dict(self.plugin.config)))
        self.assertEqual(self.plugin.config.saved, 0)
        # 记在数据目录里：重载插件后还是它
        plugin = main.WifePlugin(_stubs.Context(), _stubs.Config({}))
        self.addAsyncCleanup(plugin.terminate)
        await plugin._ensure_ready()
        self.assertEqual(plugin.panel_theme, "dark")
        # 记录文件不在 config 目录里，不会被当成一个群
        self.assertEqual([g["gid"] for g in (await self.ok("overview"))["groups"]], [])

    async def test_bad_values(self):
        for theme in (None, "pink", 1, ["dark"], ""):
            response = await self.call("theme", body={"theme": theme})
            self.assertEqual(response.status_code, 400, theme)
        self.assertEqual((await self.ok("overview"))["theme"], "auto")
        # 记录文件被改坏时回到跟随 WebUI
        with open(self.plugin.panel_file, "w", encoding="utf-8") as f:
            json.dump({"theme": "neon"}, f)
        plugin = main.WifePlugin(_stubs.Context(), _stubs.Config({}))
        self.addAsyncCleanup(plugin.terminate)
        await plugin._ensure_ready()
        self.assertEqual(plugin.panel_theme, "auto")

    def test_page_has_the_button(self):
        """样式表里两套配色都认页面脚本写上的 data-skin；页面里有切换按钮"""
        style = read_source(os.path.join("views", "panel", "style.css"))
        script = read_source(os.path.join("views", "panel", "app.js"))
        self.assertIn('[data-skin="dark"]', style)
        self.assertIn("dataset.skin", script)
        self.assertIn("themeButton()", script)


def tiny_png(color=b"\xff\x00\x00", pad=0) -> bytes:
    """一张 1×1 的 PNG，内容完整，能被正常解码

    pad 不为 0 时多带一段这么长的文字说明，用来得到大小不同的图片。
    """

    def chunk(tag, data):
        body = tag + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    header = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + (chunk(b"tEXt", b"Comment\x00" + b"x" * pad) if pad else b"")
        + chunk(b"IDAT", zlib.compress(b"\x00" + color))
        + chunk(b"IEND", b"")
    )


class LocalNameTest(unittest.TestCase):
    def test_names(self):
        ok = panel.local_image_name
        self.assertEqual(ok("原神!胡桃.jpg"), "原神!胡桃.jpg")
        self.assertEqual(ok("  独立角色.PNG "), "独立角色.png")
        self.assertEqual(ok("Re.Zero!雷姆.webp"), "Re.Zero!雷姆.webp")
        # macOS 传来的文件名是拆开的写法，存成合起来的
        self.assertEqual(ok("Poke\u0301mon!Lillie.jpg"), "Pok\u00e9mon!Lillie.jpg")
        for bad in (
            None,
            5,
            "",
            ".jpg",
            "胡桃",
            "胡桃.txt",
            "胡桃.jpg.exe",
            "../胡桃.jpg",
            "a/胡桃.jpg",
            "a\\胡桃.jpg",
            "C:胡桃.jpg",
            "胡桃?.jpg",
            "胡<桃>.jpg",
            "胡\n桃.jpg",
            "胡\x00桃.jpg",
            ".hidden.jpg",
            "!胡桃.jpg",
            "原神!.jpg",
            "胡桃..jpg",
            "NUL.jpg",
            "con.png",
            "LPT1.backup.jpg",
            "长" * 80 + ".jpg",
        ):
            self.assertIsNone(ok(bad), repr(bad))
        # 通过校验的名字，抽老婆时也认它是图片
        for good in ("原神!胡桃.jpg", "Re.Zero!雷姆.webp", "a" * 196 + ".jpg"):
            self.assertTrue(storage.is_image_name(ok(good)), good)

    def test_sniff(self):
        sniff = panel.sniff_image_ext
        self.assertEqual(sniff(tiny_png()), ".png")
        self.assertEqual(sniff(b"\xff\xd8\xff\xe0rest"), ".jpg")
        self.assertEqual(sniff(b"GIF89a...."), ".gif")
        self.assertEqual(sniff(b"RIFF\x00\x00\x00\x00WEBPVP8 "), ".webp")
        self.assertEqual(sniff(b"BM\x00\x00"), ".bmp")
        for data in (b"", b"<html>", b"<svg xmlns=", b"RIFF\x00\x00\x00\x00WAVE", b"MZ\x90"):
            self.assertIsNone(sniff(data), data)

    def test_same_name(self):
        names = ["原神!胡桃.jpg", "Fate!Rin.png"]
        self.assertEqual(panel.find_same_name(names, "fate!rin.PNG"), "Fate!Rin.png")
        self.assertIsNone(panel.find_same_name(names, "fate!rin.png", ignore="Fate!Rin.png"))
        self.assertIsNone(panel.find_same_name(names, "原神!甘雨.jpg"))


class LocalGalleryTest(WebCase):
    """WebUI 面板管理本地图片（数据目录的 img/wife）"""

    def seed(self):
        self.write_wives({"1001": POOL[0]})

    @property
    def img_dir(self):
        return os.path.join(self.data_dir, "img", "wife")

    def files(self):
        return sorted(os.listdir(self.img_dir))

    def put(self, name, data=None):
        with open(os.path.join(self.img_dir, name), "wb") as f:
            f.write(tiny_png() if data is None else data)

    async def upload(self, name, data=None, replace=False):
        file = _stubs.WebUpload(name, tiny_png() if data is None else data)
        return await self.call("local/replace" if replace else "local/upload", upload=file)

    def list_cache(self):
        return os.path.join(self.data_dir, "config", "wife_list_cache.txt")

    def list_time(self):
        return datetime.fromtimestamp(
            os.path.getmtime(self.list_cache()), ZoneInfo("Asia/Shanghai")
        ).strftime("%Y-%m-%d %H:%M")

    async def test_empty_gallery(self):
        data = await self.ok("local")
        self.assertEqual((data["images"], data["characters"], data["items"]), (0, 0, []))
        # 已保存的图床列表里有 9 位角色，本地一位都没有
        self.assertEqual(
            data["remote"], {"characters": 9, "covered": 0, "updated": self.list_time()}
        )
        self.assertFalse((await self.ok("overview"))["pool"]["local"])

    async def test_remote_coverage(self):
        """本地的图片可能就是图床的同一批：按角色对照，说明图床的角色里本地有多少位"""
        for name in ("原神!胡桃.png", "原神!胡桃 2.png", "Fate!远坂凛.webp", "自己加的.png"):
            self.put(name)
        data = await self.ok("local")
        self.assertEqual((data["images"], data["characters"]), (4, 4))
        # 同一角色扩展名不同也算本地已有
        self.assertEqual(
            data["remote"], {"characters": 9, "covered": 2, "updated": self.list_time()}
        )
        # 本地包含了图床的全部角色
        for img in POOL:
            self.put(img.rsplit("/", 1)[-1])
        remote = (await self.ok("local"))["remote"]
        self.assertEqual((remote["characters"], remote["covered"]), (9, 9))
        # 图床列表换了一份：对照和更新时间跟着变
        self.write_pool(["img3/新作!新人.jpg"])
        os.utime(self.list_cache(), (1_700_000_000, 1_700_000_000))
        self.assertEqual(
            (await self.ok("local"))["remote"],
            {"characters": 1, "covered": 0, "updated": "2023-11-15 06:13"},
        )

    async def test_viewing_the_page_never_fetches_the_list(self):
        """打开本地图片页只读已保存的图床列表，不联网；列表过期、没有列表时也一样"""
        self.put("原神!胡桃.png")
        with mock.patch.object(self.plugin, "_download_image_list") as download:
            self.assertEqual((await self.ok("local"))["remote"]["characters"], 9)
            os.utime(self.list_cache(), (0, 0))
            self.assertEqual((await self.ok("local"))["remote"]["characters"], 9)
            os.remove(self.list_cache())
            self.assertEqual(
                (await self.ok("local"))["remote"],
                {"characters": 0, "covered": 0, "updated": ""},
            )
        download.assert_not_called()
        self.assertIsNone(self.plugin._list_refresh_task)

    async def test_in_use_marks_local_file_of_a_wife_drawn_from_the_host(self):
        """今天的老婆是从图床抽的（记的是带目录的路径），本地的同名图片同样标为今日在用"""
        self.put("原神!胡桃.jpg")
        self.put("原神!甘雨.jpg")
        self.write_wives({"1001": "img1/原神!胡桃.jpg"})
        data = await self.ok("local", {"sort": "name"})
        self.assertEqual(
            [(item["img"], item["used"]) for item in data["items"]],
            [("原神!甘雨.jpg", False), ("原神!胡桃.jpg", True)],
        )

    async def test_upload_switches_pool_to_local(self):
        response = await self.upload("原神!胡桃.jpg")
        # 内容是 PNG：扩展名以实际格式为准
        self.assertEqual(
            response.data,
            {"saved": True, "name": "原神!胡桃.png", "replaced": False, "first": True},
        )
        self.assertEqual(self.files(), ["原神!胡桃.png"])
        with open(os.path.join(self.img_dir, "原神!胡桃.png"), "rb") as f:
            self.assertEqual(f.read(), tiny_png())
        response = await self.upload("C:\\fakepath\\独立角色.PNG")
        self.assertEqual(response.data["name"], "独立角色.png")
        self.assertFalse(response.data["first"])

        # 本地有图片之后，抽老婆只用本地图片
        overview = await self.ok("overview")
        self.assertEqual(overview["pool"], {"images": 2, "characters": 2, "local": True})
        replies, event = await self.say("抽老婆", uid="1005")
        self.assertRegex(replies[0], "胡桃|独立角色")
        image = event.replies[0].chain[-1]
        self.assertEqual(image.kind, "file")
        self.assertEqual(os.path.dirname(image.value), os.path.abspath(self.img_dir))

    async def test_upload_rejects_bad_files(self):
        cases = [
            ("胡桃.jpg", b"<html><body>not an image</body></html>", 415),
            ("胡桃.jpg", b"", 415),
            ("胡桃.svg", tiny_png(), 400),
            ("../../胡桃.txt", tiny_png(), 400),
            ("..", tiny_png(), 400),
            ("NUL.png", tiny_png(), 400),
            ("胡<桃>.png", tiny_png(), 400),
            ("", tiny_png(), 400),
            (None, tiny_png(), 400),
        ]
        if importlib.util.find_spec("PIL"):
            # 文件头像 PNG，后面是坏的
            cases.append(("胡桃.png", tiny_png()[:20] + b"broken", 415))
        for name, data, status in cases:
            response = await self.upload(name, data)
            self.assertEqual(response.status_code, status, (name, data[:12]))
            self.assertEqual(response.data["status"], "error")
        response = await self.call("local/upload")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.files(), [], "不合格的文件不能留在图库目录里")
        # 目录以外也没有多出文件
        self.assertEqual(sorted(os.listdir(os.path.join(self.data_dir, "img"))), ["wife"])

    async def test_upload_path_is_stripped_not_followed(self):
        """文件名里带的目录只取最后一段，存进图库目录本身"""
        response = await self.upload("../../config/原神!刻晴.png")
        self.assertEqual(response.data["name"], "原神!刻晴.png")
        self.assertEqual(self.files(), ["原神!刻晴.png"])
        self.assertNotIn("原神!刻晴.png", os.listdir(os.path.join(self.data_dir, "config")))

    async def test_upload_size_limit(self):
        with mock.patch.object(main, "MAX_UPLOAD_BYTES", 64):
            response = await self.upload("胡桃.png", tiny_png() + b"\x00" * 64)
        self.assertEqual(response.status_code, 413)
        self.assertEqual(self.files(), [])

    async def test_thumbs_for_todays_wives_outside_the_pool(self):
        """今天的老婆是从图床抽的，之后图片池换成了本地图片：她的缩略图照样能取"""
        self.put("独立角色.png")
        self.assertNotIn(POOL[0], await self.plugin._load_wife_pool(refresh=False))
        load = mock.AsyncMock(return_value={})
        with mock.patch.object(self.plugin.thumbs, "load", load):
            await self.ok("thumbs", body={"imgs": [POOL[0], POOL[3], "../x.png"]})
        (sources,) = load.call_args.args
        self.assertEqual(list(sources), [POOL[0]])
        self.assertEqual(sources[POOL[0]][0], None)

    async def test_upload_same_name(self):
        self.put("Fate!Rin.png", tiny_png(b"\x00\x00\xff"))
        before = read_bytes(os.path.join(self.img_dir, "Fate!Rin.png"))
        response = await self.upload("fate!rin.png")
        self.assertEqual(
            response.data, {"saved": False, "reason": "exists", "name": "Fate!Rin.png"}
        )
        self.assertEqual(read_bytes(os.path.join(self.img_dir, "Fate!Rin.png")), before)

        response = await self.upload("fate!rin.png", replace=True)
        self.assertEqual(
            response.data,
            {"saved": True, "name": "Fate!Rin.png", "replaced": True, "first": False},
        )
        # 替换的是原来那个文件，没有多出一个只差大小写的
        self.assertEqual(self.files(), ["Fate!Rin.png"])
        self.assertEqual(read_bytes(os.path.join(self.img_dir, "Fate!Rin.png")), tiny_png())

    async def test_list_search_sort_and_in_use(self):
        for index, name in enumerate(["原神!胡桃.jpg", "原神!胡桃.png", "Fate!远坂凛.jpg", "独立角色.png"]):
            self.put(name)
            stamp = 1_700_000_000 + index * 60
            os.utime(os.path.join(self.img_dir, name), (stamp, stamp))
        # 目录里别的东西不算图片
        self.put("说明.txt", b"hello")
        os.makedirs(os.path.join(self.img_dir, "子目录.jpg"))
        self.write_wives({"1001": "原神!胡桃.png"})

        data = await self.ok("local")
        self.assertEqual((data["images"], data["characters"], data["sort"]), (4, 3, "recent"))
        self.assertEqual(data["bytes"], len(tiny_png()) * 4)
        self.assertEqual(
            [item["img"] for item in data["items"]],
            ["独立角色.png", "Fate!远坂凛.jpg", "原神!胡桃.png", "原神!胡桃.jpg"],
        )
        self.assertEqual(
            [item["img"] for item in data["items"] if item["used"]], ["原神!胡桃.png"]
        )
        item = data["items"][1]
        self.assertEqual((item["name"], item["source"], item["bytes"]), ("远坂凛", "Fate", len(tiny_png())))
        self.assertNotIn("mtime", item)

        data = await self.ok("local", {"sort": "name", "size": "3", "page": "2"})
        self.assertEqual((data["page"], data["pages"]), (2, 2))
        self.assertEqual([item["img"] for item in data["items"]], ["独立角色.png"])
        data = await self.ok("local", {"q": "胡桃", "sort": "乱写"})
        self.assertEqual((data["matched"], data["images"], data["sort"]), (2, 4, "recent"))

        # 缩略图接口认本地图片，用的是本地文件
        load = mock.AsyncMock(return_value={})
        with mock.patch.object(self.plugin.thumbs, "load", load):
            await self.ok("thumbs", body={"imgs": ["独立角色.png", "说明.txt", "../x.png"]})
        (sources,) = load.call_args.args
        self.assertEqual(
            sources, {"独立角色.png": (os.path.join(os.path.abspath(self.img_dir), "独立角色.png"), None)}
        )

    async def test_rename(self):
        self.put("原神!胡桃.jpg")
        self.put("原神!甘雨.jpg")
        body = {"name": "原神!胡桃.jpg", "new_name": "原神!胡桃 新春.png"}
        data = await self.ok("local/rename", body=body)
        # 扩展名保持原来的，不听页面的
        self.assertEqual(data, {"name": "原神!胡桃 新春.jpg", "key_changed": True})
        self.assertEqual(self.files(), ["原神!甘雨.jpg", "原神!胡桃 新春.jpg"])

        for body, status in (
            ({"name": "原神!胡桃.jpg", "new_name": "原神!刻晴.jpg"}, 409),  # 已经不在了
            ({"name": "原神!甘雨.jpg", "new_name": "原神!胡桃 新春.jpg"}, 409),  # 重名
            ({"name": "原神!甘雨.jpg", "new_name": "原神!甘雨.jpg"}, 400),  # 没变
            ({"name": "原神!甘雨.jpg", "new_name": "../原神!甘雨.jpg"}, 400),
            ({"name": "原神!甘雨.jpg", "new_name": "原神!.jpg"}, 400),
            ({"name": "../config/records.json", "new_name": "原神!刻晴.jpg"}, 409),
            ({"name": None, "new_name": "原神!刻晴.jpg"}, 409),
            ({"new_name": None}, 400),
        ):
            response = await self.call("local/rename", body=body)
            self.assertEqual(response.status_code, status, body)
        self.assertEqual(self.files(), ["原神!甘雨.jpg", "原神!胡桃 新春.jpg"])

    async def test_delete(self):
        for name in ("原神!胡桃.jpg", "原神!甘雨.jpg", "原神!刻晴.jpg"):
            self.put(name)
        self.put("说明.txt", b"keep me")
        outside = os.path.join(self.data_dir, "config", "records.json")
        with open(outside, "w", encoding="utf-8") as f:
            f.write("{}")

        names = ["原神!胡桃.jpg", "原神!胡桃.jpg", "不存在.jpg", "说明.txt", "../config/records.json", 7]
        data = await self.ok("local/delete", body={"names": names})
        self.assertEqual(data, {"removed": 1, "failed": [], "left": 2})
        self.assertEqual(self.files(), ["原神!刻晴.jpg", "原神!甘雨.jpg", "说明.txt"])
        self.assertTrue(os.path.isfile(outside))

        with mock.patch("os.remove", side_effect=PermissionError("locked")):
            data = await self.ok("local/delete", body={"names": ["原神!甘雨.jpg"]})
        self.assertEqual(data, {"removed": 0, "failed": ["原神!甘雨.jpg"], "left": 2})

        data = await self.ok("local/delete", body={"names": ["原神!甘雨.jpg", "原神!刻晴.jpg"]})
        self.assertEqual(data, {"removed": 2, "failed": [], "left": 0})
        # 本地删空之后改回图床的图片列表
        self.assertFalse((await self.ok("overview"))["pool"]["local"])
        self.assertEqual((await self.ok("pool"))["images"], 10)

        for body in ({}, {"names": []}, {"names": "原神!胡桃.jpg"}, {"names": ["x.jpg"] * 201}):
            response = await self.call("local/delete", body=body)
            self.assertEqual(response.status_code, 400, body)

    async def test_clear_deletes_every_image_and_nothing_else(self):
        names = [f"作品!角色{i}.jpg" for i in range(205)]
        for name in names:
            self.put(name)
        self.put("说明.txt", b"keep me")
        os.makedirs(os.path.join(self.data_dir, "img", "wife", "子目录"))
        with open(os.path.join(self.data_dir, "img", "wife", "子目录", "里面的.jpg"), "wb") as f:
            f.write(tiny_png())
        self.write_wives({"1001": names[0], "1002": names[1], "1003": "img1/原神!胡桃.jpg"})
        data = await self.ok("local")
        # 今日在用的张数是整个图库的，不只是这一页
        self.assertEqual((data["images"], data["used"], len(data["items"])), (205, 2, 30))

        # 没有确认、张数不是数字的请求不执行
        for body in ({}, {"count": 205}, {"confirm": True}, {"confirm": "true", "count": 205},
                     {"confirm": True, "count": "205"}, {"confirm": True, "count": True}):
            response = await self.call("local/clear", body=body)
            self.assertEqual(response.status_code, 400, body)
        # 弹窗打开之后图库变了（张数对不上）：不执行
        response = await self.call("local/clear", body={"confirm": True, "count": 204})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(len(self.files()), 207)

        # 一次删完，不受「一次最多 200 张」的限制；别的文件和子目录不动
        data = await self.ok("local/clear", body={"confirm": True, "count": 205})
        self.assertEqual(data, {"removed": 205, "failed": 0, "left": 0})
        self.assertEqual(self.files(), ["子目录", "说明.txt"])
        self.assertTrue(os.path.isfile(os.path.join(self.data_dir, "img", "wife", "子目录", "里面的.jpg")))
        # 抽老婆改回图床的图片列表
        self.assertFalse((await self.ok("overview"))["pool"]["local"])
        self.assertEqual((await self.ok("pool"))["images"], 10)
        replies, _ = await self.say("抽老婆", uid="1009")
        self.assertIn("你今天的老婆是", replies[0])
        # 已经没有图片了
        response = await self.call("local/clear", body={"confirm": True, "count": 0})
        self.assertEqual(response.status_code, 400)

    async def test_clear_reports_files_that_could_not_be_deleted(self):
        for name in ("原神!胡桃.jpg", "原神!甘雨.jpg", "原神!刻晴.jpg"):
            self.put(name)
        real_remove = os.remove

        def remove(path):
            if path.endswith("原神!甘雨.jpg"):
                raise PermissionError("locked")
            real_remove(path)

        with mock.patch("os.remove", remove):
            data = await self.ok("local/clear", body={"confirm": True, "count": 3})
        self.assertEqual(data, {"removed": 2, "failed": 1, "left": 1})
        self.assertEqual(self.files(), ["原神!甘雨.jpg"])
        # 还剩图片：仍然只用本地图片
        self.assertTrue((await self.ok("overview"))["pool"]["local"])

    async def test_clear_is_blocked_while_syncing(self):
        self.put("原神!胡桃.jpg")
        with mock.patch.object(self.plugin.sync, "running", return_value=True):
            response = await self.call("local/clear", body={"confirm": True, "count": 1})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.files(), ["原神!胡桃.jpg"])


class SyncPlanTest(unittest.TestCase):
    def test_plan(self):
        remote = [
            "img1/原神!胡桃.jpg",
            "img2/Fate!远坂凛.PNG",
            "img2/新作品!新角色.webp",
            # 和第一张只差大小写与扩展名的写法：重名，跳过
            "img3/原神!胡桃.JPG",
            # 文件名不能用于本地保存
            "img1/坏<名字>.jpg",
            "img1/NUL.png",
        ]
        local = ["原神!胡桃.jpg", "fate!远坂凛.png", "旧作品!旧角色.jpg", "自己加的.png"]
        plan = sync.plan_sync(remote, local, {"原神!胡桃.jpg", "旧作品!旧角色.jpg"})
        self.assertEqual(plan["download"], [("img2/新作品!新角色.webp", "新作品!新角色.webp")])
        # 本地那张只是大小写不同，算两边都有，不重新下载
        self.assertEqual(plan["kept"], ["fate!远坂凛.png", "原神!胡桃.jpg"])
        self.assertEqual(plan["removed"], ["旧作品!旧角色.jpg"])
        self.assertEqual(plan["extra"], ["自己加的.png"])
        self.assertEqual(
            plan["skipped"], ["img3/原神!胡桃.JPG", "img1/坏<名字>.jpg", "img1/NUL.png"]
        )

        # 还没有同步过：本地有、图床没有的都无从判断来历，一张都不会自动删
        first = sync.plan_sync(remote, local, None)
        self.assertEqual(first["removed"], [])
        self.assertEqual(first["extra"], ["旧作品!旧角色.jpg", "自己加的.png"])
        self.assertNotEqual(sync.plan_token(first), sync.plan_token(plan))
        self.assertEqual(sync.plan_token(plan), sync.plan_token(sync.plan_sync(remote, local[::-1], {"旧作品!旧角色.jpg"})))

    def test_report(self):
        known = {f"作品!角色{i}.jpg" for i in range(4)}
        plan = sync.plan_sync(["img1/作品!角色0.jpg"], sorted(known), known)
        report = sync.sync_report(plan, known, 4, True)
        self.assertEqual(report["state"], "preview")
        self.assertEqual((report["remote_images"], report["matched"]), (1, 1))
        self.assertEqual(report["removed"]["count"], 3)
        # 以前来自图床的图片大半不在列表里了：提醒检查列表地址
        self.assertTrue(report["many_removed"])
        self.assertFalse(report["first"])
        self.assertTrue(report["sizes"])
        report = sync.sync_report(sync.plan_sync(["a/作品!角色0.jpg"], ["作品!角色0.jpg"], None), None, 1, False)
        self.assertEqual((report["state"], report["first"], report["many_removed"]), ("synced", True, False))
        self.assertFalse(report["sizes"])

    def test_many_removed_warning(self):
        """图床列表不完整时，没取回的图片都会被当成图床删除的：删得多时要提醒"""

        def warned(known_count, removed_count):
            known = {f"作品!角色{i}.jpg" for i in range(known_count)}
            remote = [f"img1/作品!角色{i}.jpg" for i in range(removed_count, known_count)]
            plan = sync.plan_sync(remote, sorted(known), known)
            self.assertEqual(len(plan["removed"]), removed_count)
            return sync.sync_report(plan, known, known_count, False)["many_removed"]

        # 图床有两个目录、只取回了一个：2722 张里少了 722 张，不到一半也要提醒
        self.assertTrue(warned(2722, 722))
        self.assertTrue(warned(2722, 137))
        # 平时图床删掉几张、十几张是正常的
        self.assertFalse(warned(2722, 5))
        self.assertFalse(warned(2722, 19))
        # 图库很小时按比例：超过一半才提醒
        self.assertFalse(warned(10, 5))
        self.assertTrue(warned(10, 6))
        # 图库很大时，删了不少但比例很小不提醒
        self.assertFalse(warned(1000, 50))
        self.assertTrue(warned(1000, 51))

    def test_in_use_images_are_flagged(self):
        """会被删除的图片里今天被群友抽到的，在方案里标出来"""
        remote = ["img1/甲.jpg"]
        local = ["甲.jpg", "乙.jpg", "丙.jpg", "丁.png", "戊.png"]
        plan = sync.plan_sync(remote, local, {"甲.jpg", "乙.jpg", "丙.jpg"})
        # 今天的老婆记下的可能是图床里带目录的路径，也可能是本地文件名，大小写也可能不同
        in_use = {"img1/乙.jpg", "丁.PNG", "img1/甲.jpg", "img2/别的.jpg", None}
        report = sync.sync_report(plan, {"甲.jpg"}, 5, False, in_use)
        self.assertEqual(report["in_use"], {"removed": ["乙.jpg"], "extra": ["丁.png"]})
        self.assertEqual(
            sync.sync_report(plan, {"甲.jpg"}, 5, False)["in_use"],
            {"removed": [], "extra": []},
        )

    def test_parse_sizes(self):
        remote = ["img1/原神!胡桃.jpg", "img1/86 -不存在的战区-!蕾娜.png", "img2/独立角色.png"]
        text = "\n".join(
            [
                "386564\timg1/原神!胡桃.jpg",
                # 路径里有空格：分隔符是 Tab
                "  2510119\timg1/86 -不存在的战区-!蕾娜.png\r",
                "0\timg2/独立角色.png",
                # 不在图片列表里的、格式不对的都忽略
                "100\timg9/别的图.jpg",
                "一百\timg1/原神!胡桃.jpg",
                "-5\timg1/原神!胡桃.jpg",
                "９９\timg2/独立角色.png",
                "1" * 13 + "\timg2/独立角色.png",
                "386564 img1/原神!胡桃.jpg",
                "img1/原神!胡桃.jpg\t386564",
                "",
            ]
        )
        self.assertEqual(
            sync.parse_sizes(text, remote),
            {"img1/原神!胡桃.jpg": 386564, "img1/86 -不存在的战区-!蕾娜.png": 2510119, "img2/独立角色.png": 0},
        )
        self.assertEqual(sync.parse_sizes("<html><body>404</body></html>", remote), {})
        self.assertEqual(sync.parse_sizes("\n".join(remote), remote), {})

    def test_plan_by_size(self):
        """同名的图片靠大小认出图床替换过内容的"""
        remote = ["img1/甲.jpg", "img1/乙.jpg", "img1/丙.jpg", "img1/丁.jpg", "img2/戊.PNG", "img2/己.jpg"]
        remote_sizes = {"img1/甲.jpg": 100, "img1/乙.jpg": 200, "img1/丙.jpg": 300, "img2/戊.PNG": 500, "img2/己.jpg": 600}
        local_sizes = {"甲.jpg": 100, "乙.jpg": 222, "丙.jpg": 333, "丁.jpg": 444, "戊.png": 555}
        plan = sync.plan_sync(remote, list(local_sizes), {"甲.jpg", "乙.jpg", "戊.png"}, remote_sizes, local_sizes)
        self.assertEqual(plan["download"], [("img2/己.jpg", "己.jpg")])
        # 以前来自图床、大小变了：更新。写回本地现有的那个文件名
        self.assertEqual(plan["update"], [("img1/乙.jpg", "乙.jpg"), ("img2/戊.PNG", "戊.png")])
        # 大小不同但不是来自图床的：只列出
        self.assertEqual(plan["differ"], [("img1/丙.jpg", "丙.jpg")])
        # 大小相同，或者清单里没有这张（丁）：当作一致
        self.assertEqual(plan["kept"], ["丁.jpg", "甲.jpg"])
        self.assertEqual((plan["removed"], plan["extra"]), ([], []))

        # 第一次同步：大小不同的都只列出，不自动覆盖
        first = sync.plan_sync(remote, list(local_sizes), None, remote_sizes, local_sizes)
        self.assertEqual(first["update"], [])
        self.assertEqual([name for _, name in first["differ"]], ["丙.jpg", "乙.jpg", "戊.png"])
        # 没有大小清单：只按文件名，认不出替换过的
        plain = sync.plan_sync(remote, list(local_sizes), {"乙.jpg"})
        self.assertEqual((plain["update"], plain["differ"]), ([], []))
        self.assertEqual(len(plain["kept"]), 5)
        self.assertEqual(len({sync.plan_token(p) for p in (plan, first, plain)}), 3)

        report = sync.sync_report(plan, {"甲.jpg"}, 5, True)
        self.assertEqual(report["update"], {"count": 2, "items": ["乙.jpg", "戊.png"]})
        self.assertEqual(report["differ"], {"count": 1, "items": ["丙.jpg"]})
        self.assertEqual((report["remote_images"], report["matched"], report["state"]), (6, 2, "preview"))
        # 只有无法判断来历的不同：没有会自动执行的内容
        report = sync.sync_report(sync.plan_sync(remote[:3], ["甲.jpg", "乙.jpg", "丙.jpg"], None, remote_sizes, local_sizes), None, 3, True)
        self.assertEqual((report["state"], report["differ"]["count"]), ("synced", 2))


class SyncDownloadTest(unittest.IsolatedAsyncioTestCase):
    """下载单张图片（真正连图床的那一步用替身代替 aiohttp 的响应）"""

    class Response:
        def __init__(self, status, chunks):
            self.status = status
            self.content = self
            self.chunks = chunks

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def iter_chunked(self, size):
            for chunk in self.chunks:
                yield chunk

    class Session:
        def __init__(self, response):
            self.response = response
            self.urls = []

        def get(self, url):
            self.urls.append(url)
            return self.response

    async def test_download(self):
        download = sync.GallerySync._download
        session = self.Session(self.Response(200, [b"abc", b"def"]))
        self.assertEqual(await download(session, "http://x/a.jpg"), b"abcdef")
        self.assertEqual(session.urls, ["http://x/a.jpg"])
        with self.assertRaisesRegex(ValueError, "HTTP 404"):
            await download(self.Session(self.Response(404, [b"not found"])), "http://x/a.jpg")
        # 体积超过上限时中途停下，不把整张读进内存
        with mock.patch.object(sync, "MAX_UPLOAD_BYTES", 4):
            with self.assertRaisesRegex(ValueError, "过大"):
                await download(self.Session(self.Response(200, [b"abc", b"def"])), "http://x/a.jpg")


class SyncTest(WebCase):
    """WebUI 面板的「与图床同步」：下载图床新增的图片，删除图床已删除的"""

    REMOTE = ["img1/原神!胡桃.jpg", "img1/原神!甘雨.jpg", "img2/Fate!远坂凛.png", "img2/独立角色.png"]

    @property
    def img_dir(self):
        return os.path.join(self.data_dir, "img", "wife")

    @property
    def staging(self):
        return os.path.join(self.data_dir, "img", "sync_tmp")

    def files(self):
        return sorted(os.listdir(self.img_dir))

    def staged(self):
        return sorted(os.listdir(self.staging)) if os.path.isdir(self.staging) else []

    def put(self, name):
        with open(os.path.join(self.img_dir, name), "wb") as f:
            f.write(tiny_png())

    def known(self):
        with open(os.path.join(self.data_dir, "img", "sync_state.json"), encoding="utf-8") as f:
            return json.load(f)["known"]

    def serve(self, remote=None, broken=(), gate=None, sizes=None, content=None):
        """图床的替身，返回下载过的地址

        remote:  图片列表；broken 里的图片下载不下来
        sizes:   大小清单 {图片标识: 字节数}，不传表示图床没有提供清单
        content: {文件名: 下载到的内容}，没写的是一张最小的 PNG
        """
        fetched = []

        async def download(session, url):
            if gate is not None:
                await gate.wait()
            fetched.append(unquote(url))
            name = unquote(url).rsplit("/", 1)[-1]
            if name in broken:
                raise ValueError("HTTP 404")
            return (content or {}).get(name, tiny_png())

        remote = list(self.REMOTE if remote is None else remote)
        for target, attr, value in (
            (self.plugin, "_download_image_list", mock.AsyncMock(return_value=remote)),
            (self.plugin, "_download_image_sizes", mock.AsyncMock(return_value=dict(sizes or {}))),
            (self.plugin.sync, "_download", download),
        ):
            patcher = mock.patch.object(target, attr, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        return fetched

    async def preview(self):
        return await self.ok("sync/preview", body={})

    async def start(self, plan, extras=(), replaces=()):
        body = {"token": plan["token"], "extras": list(extras), "replaces": list(replaces)}
        return await self.call("sync/start", body=body)

    async def finish(self):
        await self.plugin.sync.task
        return await self.ok("sync/progress")

    async def test_first_sync_downloads_and_keeps_local_only_images(self):
        self.put("原神!胡桃.jpg")
        self.put("旧作品!旧角色.jpg")
        self.put("自己加的.png")
        fetched = self.serve()
        plan = await self.preview()
        self.assertEqual((plan["state"], plan["first"]), ("preview", True))
        self.assertEqual((plan["remote_images"], plan["local_images"], plan["matched"]), (4, 3, 1))
        self.assertEqual(
            plan["download"],
            {"count": 3, "items": ["Fate!远坂凛.png", "原神!甘雨.jpg", "独立角色.png"]},
        )
        # 第一次同步没有记录：本地有、图床没有的只列出来，不会自动删
        self.assertEqual(plan["removed"], {"count": 0, "items": []})
        self.assertEqual(plan["extra"], {"count": 2, "items": ["旧作品!旧角色.jpg", "自己加的.png"]})
        self.assertEqual(self.files(), ["原神!胡桃.jpg", "旧作品!旧角色.jpg", "自己加的.png"], "预览不动文件")
        self.assertEqual(fetched, [])

        # 勾选了其中一张一并删除
        response = await self.start(plan, extras=["旧作品!旧角色.jpg"])
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["state"], "running")
        progress = await self.finish()
        self.assertEqual(
            {key: progress[key] for key in ("state", "total", "done", "downloaded", "failed", "added", "deleted", "delete_failed")},
            {"state": "done", "total": 3, "done": 3, "downloaded": 3, "failed": 0, "added": 3, "deleted": 1, "delete_failed": 0},
        )
        self.assertEqual(
            self.files(),
            ["Fate!远坂凛.png", "原神!甘雨.jpg", "原神!胡桃.jpg", "独立角色.png", "自己加的.png"],
        )
        # 下载用的是图床里带目录的地址
        self.assertEqual(
            sorted(fetched),
            ["http://127.0.0.1:9/img1/原神!甘雨.jpg", "http://127.0.0.1:9/img2/Fate!远坂凛.png", "http://127.0.0.1:9/img2/独立角色.png"],
        )
        self.assertEqual(self.staged(), [])
        # 彻底删除，没有留在别的目录里
        self.assertEqual(sorted(os.listdir(os.path.join(self.data_dir, "img"))), ["sync_state.json", "sync_tmp", "wife"])
        # 记下了哪些图片来自图床；自己加的不在里面
        self.assertEqual(self.known(), ["Fate!远坂凛.png", "原神!甘雨.jpg", "原神!胡桃.jpg", "独立角色.png"])
        # 同步记录不会被当成一个群
        self.assertNotIn("sync_state", [g["gid"] for g in (await self.ok("overview"))["groups"]])

        again = await self.preview()
        self.assertEqual((again["state"], again["first"]), ("synced", False))
        self.assertEqual(again["extra"], {"count": 1, "items": ["自己加的.png"]})
        response = await self.start(again)
        self.assertEqual(response.status_code, 400)

    async def test_images_removed_from_the_host_are_deleted(self):
        for name in ("原神!胡桃.jpg", "原神!甘雨.jpg", "Fate!远坂凛.png", "独立角色.png", "自己加的.png"):
            self.put(name)
        self.serve()
        # 本地已经和图床一致：预览时就记下这些图片来自图床
        plan = await self.preview()
        self.assertEqual(plan["state"], "synced")
        self.assertEqual(len(self.known()), 4)

        # 图床删了一张、改名了一张（改名 = 删除旧的 + 新增新的）
        self.serve(["img1/原神!胡桃.jpg", "img2/Fate!远坂凛.png", "img2/独立角色 新.png"])
        plan = await self.preview()
        self.assertEqual(plan["download"], {"count": 1, "items": ["独立角色 新.png"]})
        self.assertEqual(plan["removed"], {"count": 2, "items": ["原神!甘雨.jpg", "独立角色.png"]})
        self.assertEqual(plan["extra"], {"count": 1, "items": ["自己加的.png"]})
        self.assertFalse(plan["many_removed"])

        # 指纹不对、勾选了方案之外的图片，都不执行
        for body, status in (
            ({"token": "0" * 64, "extras": []}, 409),
            ({"token": plan["token"], "extras": ["原神!胡桃.jpg"]}, 409),
            ({"token": plan["token"], "extras": ["../config/records.json"]}, 409),
            ({"token": plan["token"], "extras": "自己加的.png"}, 400),
            ({"token": plan["token"], "extras": [1]}, 400),
        ):
            response = await self.call("sync/start", body=body)
            self.assertEqual(response.status_code, status, body)
        self.assertEqual(len(self.files()), 5)

        response = await self.start(plan)
        self.assertEqual(response.status_code, 200, response.data)
        progress = await self.finish()
        self.assertEqual((progress["state"], progress["added"], progress["deleted"]), ("done", 1, 2))
        self.assertEqual(self.files(), ["Fate!远坂凛.png", "原神!胡桃.jpg", "独立角色 新.png", "自己加的.png"])
        self.assertEqual(self.known(), ["Fate!远坂凛.png", "原神!胡桃.jpg", "独立角色 新.png"])
        # 同一份预览不能用两次
        response = await self.start(plan)
        self.assertEqual(response.status_code, 409)

    async def test_gallery_is_untouched_until_downloads_finish(self):
        """本地原来没有图片：下载期间图库保持为空，抽老婆照常用图床；期间不能改本地图片"""
        gate = asyncio.Event()
        self.serve(gate=gate)
        plan = await self.preview()
        self.assertEqual((plan["local_images"], plan["download"]["count"]), (0, 4))
        response = await self.start(plan)
        self.assertEqual(response.status_code, 200)
        await asyncio.sleep(0)

        self.assertEqual((await self.ok("sync/progress"))["state"], "running")
        self.assertTrue((await self.ok("local"))["syncing"])
        self.assertEqual(self.files(), [])
        self.assertFalse((await self.ok("overview"))["pool"]["local"])
        upload = _stubs.WebUpload("新角色.png", tiny_png())
        for endpoint, kwargs in (
            ("local/upload", {"upload": upload}),
            ("local/rename", {"body": {"name": "a.png", "new_name": "b.png"}}),
            ("local/delete", {"body": {"names": ["a.png"]}}),
            ("sync/preview", {"body": {}}),
            ("sync/start", {"body": {"token": plan["token"], "extras": []}}),
        ):
            response = await self.call(endpoint, **kwargs)
            self.assertEqual(response.status_code, 409, endpoint)

        gate.set()
        progress = await self.finish()
        self.assertEqual((progress["state"], progress["added"]), ("done", 4))
        self.assertEqual(len(self.files()), 4)
        self.assertTrue((await self.ok("overview"))["pool"]["local"])
        self.assertFalse((await self.ok("local"))["syncing"])

    async def test_cancel_changes_nothing_and_next_sync_resumes(self):
        self.put("旧作品!旧角色.jpg")
        self.plugin.sync.save_known(["旧作品!旧角色.jpg"])
        release = asyncio.Event()
        calls = []

        async def download(session, url):
            calls.append(unquote(url).rsplit("/", 1)[-1])
            # 第一张下载完，其余的卡住
            if len(calls) > 1:
                await release.wait()
            return tiny_png()

        self.serve()
        with mock.patch.object(self.plugin.sync, "_download", download):
            plan = await self.preview()
            self.assertEqual(plan["removed"]["items"], ["旧作品!旧角色.jpg"])
            await self.start(plan)
            for _ in range(20):
                await asyncio.sleep(0.01)
                if self.staged():
                    break
            data = await self.ok("sync/cancel", body={})
        self.assertEqual(data["state"], "cancelled")
        self.assertEqual(data["downloaded"], 1)
        # 图库没有改动：没放进新图片，要删的也没删
        self.assertEqual(self.files(), ["旧作品!旧角色.jpg"])
        self.assertEqual(self.known(), ["旧作品!旧角色.jpg"])
        self.assertEqual(len(self.staged()), 1)
        # 没有在同步时再点停止，什么都不会发生
        self.assertEqual((await self.ok("sync/cancel", body={}))["state"], "cancelled")

        # 再同步一次：暂存目录里已经有的那一张不重新下载
        fetched = self.serve()
        plan = await self.preview()
        await self.start(plan)
        progress = await self.finish()
        self.assertEqual((progress["state"], progress["added"], progress["deleted"]), ("done", 4, 1))
        self.assertEqual(len(fetched), 3)
        self.assertNotIn(calls[0], [url.rsplit("/", 1)[-1] for url in fetched])
        self.assertEqual(len(self.files()), 4)
        self.assertEqual(self.staged(), [])

    async def test_cannot_stop_once_the_gallery_is_being_changed(self):
        """图片开始放进图库之后点停止：停不下来，等它做完，报告的是完成而不是「没有改动」"""
        self.put("旧作品!旧角色.jpg")
        self.plugin.sync.save_known(["旧作品!旧角色.jpg"])
        self.serve()
        real_apply = self.plugin.sync._apply
        entered = asyncio.Event()
        loop = asyncio.get_running_loop()

        def slow_apply(*args):
            # 线程里正在搬文件
            loop.call_soon_threadsafe(entered.set)
            threading.Event().wait(0.2)
            return real_apply(*args)

        with mock.patch.object(self.plugin.sync, "_apply", slow_apply):
            await self.start(await self.preview())
            await entered.wait()
            self.assertEqual((await self.ok("sync/progress"))["phase"], "apply")
            # 这期间仍然算在同步：不能改本地图片，也不能再发起一次
            self.assertTrue((await self.ok("local"))["syncing"])
            response = await self.call("local/delete", body={"names": ["旧作品!旧角色.jpg"]})
            self.assertEqual(response.status_code, 409)
            data = await self.ok("sync/cancel", body={})
        # 停止的请求返回时，图库已经改完，状态如实是完成
        self.assertEqual((data["state"], data["added"], data["deleted"]), ("done", 4, 1))
        self.assertEqual(len(self.files()), 4)
        self.assertNotIn("旧作品!旧角色.jpg", self.files())
        self.assertFalse(self.plugin.sync.running())
        self.assertFalse((await self.ok("local"))["syncing"])
        self.assertEqual(len(self.known()), 4)

    async def test_terminate_waits_for_the_gallery_change(self):
        """插件停用、重载时同步正在改动图库：等它做完，不留下还在后台改文件的线程"""
        self.serve()
        real_apply = self.plugin.sync._apply
        entered = asyncio.Event()
        loop = asyncio.get_running_loop()

        def slow_apply(*args):
            loop.call_soon_threadsafe(entered.set)
            threading.Event().wait(0.2)
            return real_apply(*args)

        with mock.patch.object(self.plugin.sync, "_apply", slow_apply):
            await self.start(await self.preview())
            await entered.wait()
            await self.plugin.terminate()
        self.assertEqual(self.plugin.sync.status["state"], "done")
        self.assertEqual(len(self.files()), 4)

    async def test_local_changes_are_rechecked_under_the_lock(self):
        """上传的内容还在读取时同步开始了：拿到锁之后再确认一次，不往图库里放"""
        gate = asyncio.Event()
        self.serve(gate=gate)
        plan = await self.preview()
        reading = asyncio.Event()
        resume = asyncio.Event()

        class SlowUpload(_stubs.WebUpload):
            async def read(self, size=-1):
                reading.set()
                await resume.wait()
                return await super().read(size)

        upload = asyncio.ensure_future(
            self.call("local/upload", upload=SlowUpload("新角色.png", tiny_png()))
        )
        await reading.wait()
        # 上传通过了开头的检查，正在读内容；这时同步开始
        self.assertEqual((await self.start(plan)).status_code, 200)
        resume.set()
        response = await upload
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.files(), [])
        gate.set()
        await self.finish()
        self.assertNotIn("新角色.png", self.files())

    async def test_in_use_images_are_flagged_in_the_plan(self):
        for name in ("原神!胡桃.jpg", "旧作品!旧角色.jpg", "自己加的.png"):
            self.put(name)
        self.plugin.sync.save_known(["原神!胡桃.jpg", "旧作品!旧角色.jpg"])
        self.write_wives({"1001": "旧作品!旧角色.jpg", "1002": "自己加的.png", "1003": "原神!胡桃.jpg"})
        self.serve()
        plan = await self.preview()
        self.assertEqual(
            plan["in_use"], {"removed": ["旧作品!旧角色.jpg"], "extra": ["自己加的.png"]}
        )
        await self.start(plan)
        await self.finish()
        # 图床已经删除、本地也删掉了的今日老婆：查老婆时只发文字
        replies, event = await self.say("查老婆", uid="1001")
        self.assertIn("旧角色", replies[0])
        self.assertEqual(len(event.replies[0].chain), 1)

    async def test_mostly_failed_downloads_change_nothing(self):
        self.put("旧作品!旧角色.jpg")
        self.plugin.sync.save_known(["旧作品!旧角色.jpg"])
        self.serve(broken={"原神!胡桃.jpg", "原神!甘雨.jpg", "Fate!远坂凛.png"})
        plan = await self.preview()
        await self.start(plan)
        progress = await self.finish()
        self.assertEqual((progress["state"], progress["failed"], progress["downloaded"]), ("failed", 3, 1))
        self.assertEqual(sorted(progress["failed_names"]), ["Fate!远坂凛.png", "原神!甘雨.jpg", "原神!胡桃.jpg"])
        self.assertEqual((progress["added"], progress["deleted"]), (0, 0))
        self.assertEqual(self.files(), ["旧作品!旧角色.jpg"])
        self.assertEqual(self.staged(), ["独立角色.png"])

    async def test_a_few_failed_downloads_are_retried_next_time(self):
        self.serve(broken={"原神!甘雨.jpg"})
        plan = await self.preview()
        await self.start(plan)
        progress = await self.finish()
        self.assertEqual((progress["state"], progress["added"], progress["failed"]), ("done", 3, 1))
        self.assertEqual(progress["failed_names"], ["原神!甘雨.jpg"])
        self.assertEqual(self.files(), ["Fate!远坂凛.png", "原神!胡桃.jpg", "独立角色.png"])
        self.assertNotIn("原神!甘雨.jpg", self.known())
        plan = await self.preview()
        self.assertEqual(plan["download"], {"count": 1, "items": ["原神!甘雨.jpg"]})

    async def test_downloaded_content_must_be_an_image(self):
        async def download(session, url):
            return b"<html>404</html>" if "甘雨" in unquote(url) else tiny_png()

        self.serve()
        with mock.patch.object(self.plugin.sync, "_download", download):
            plan = await self.preview()
            await self.start(plan)
            progress = await self.finish()
        self.assertEqual((progress["added"], progress["failed_names"]), (3, ["原神!甘雨.jpg"]))
        self.assertNotIn("原神!甘雨.jpg", self.files())
        self.assertEqual(self.staged(), [])

    async def test_delete_failure_is_reported_and_retried(self):
        self.put("原神!胡桃.jpg")
        self.put("旧作品!旧角色.jpg")
        self.plugin.sync.save_known(["原神!胡桃.jpg", "旧作品!旧角色.jpg"])
        self.serve(["img1/原神!胡桃.jpg"])
        plan = await self.preview()
        self.assertEqual(plan["removed"]["items"], ["旧作品!旧角色.jpg"])
        with mock.patch("os.remove", side_effect=PermissionError("locked")):
            await self.start(plan)
            progress = await self.finish()
        self.assertEqual((progress["state"], progress["deleted"], progress["delete_failed"]), ("done", 0, 1))
        self.assertEqual(self.files(), ["原神!胡桃.jpg", "旧作品!旧角色.jpg"])
        # 仍然记着它来自图床，下次同步再删
        self.assertEqual(self.known(), ["原神!胡桃.jpg", "旧作品!旧角色.jpg"])
        plan = await self.preview()
        self.assertEqual(plan["removed"]["items"], ["旧作品!旧角色.jpg"])

    async def test_preview_needs_a_fresh_list_and_expires(self):
        self.put("原神!胡桃.jpg")
        self.serve([])
        response = await self.call("sync/preview", body={})
        self.assertEqual(response.status_code, 503)
        response = await self.call("sync/start", body={"token": "x", "extras": []})
        self.assertEqual(response.status_code, 409)

        self.serve()
        plan = await self.preview()
        with mock.patch.object(main, "SYNC_PREVIEW_SECONDS", -1):
            response = await self.start(plan)
        self.assertEqual(response.status_code, 409)
        self.assertIn("过期", response.data["message"])
        # 预览之后本地图片变了：方案不一样，不执行
        self.put("新加的.png")
        response = await self.start(plan)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.files(), ["原神!胡桃.jpg", "新加的.png"])

    # ---------- 按大小认出图床替换过内容的图片 ----------

    NEW = tiny_png(b"\x00\xff\x00", pad=40)  # 图床替换之后的内容，比 tiny_png() 大

    def put_bytes(self, name, data):
        with open(os.path.join(self.img_dir, name), "wb") as f:
            f.write(data)

    def read(self, name):
        return read_bytes(os.path.join(self.img_dir, name))

    def manifest(self, changed=()):
        """大小清单：changed 里的图片是替换过的新内容，其余是 tiny_png()"""
        return {
            img: len(self.NEW if img.rsplit("/", 1)[-1] in changed else tiny_png())
            for img in self.REMOTE
        }

    async def test_replaced_images_are_updated_by_size(self):
        for name in ("原神!胡桃.jpg", "原神!甘雨.jpg", "Fate!远坂凛.png", "自己加的.png"):
            self.put(name)
        self.plugin.sync.save_known(["原神!胡桃.jpg", "原神!甘雨.jpg", "Fate!远坂凛.png"])
        # 图床替换了胡桃的图片内容，文件名没变
        fetched = self.serve(sizes=self.manifest(changed={"原神!胡桃.jpg"}), content={"原神!胡桃.jpg": self.NEW})
        plan = await self.preview()
        self.assertTrue(plan["sizes"])
        self.assertEqual(plan["update"], {"count": 1, "items": ["原神!胡桃.jpg"]})
        self.assertEqual(plan["download"], {"count": 1, "items": ["独立角色.png"]})
        self.assertEqual(plan["differ"], {"count": 0, "items": []})
        self.assertEqual((plan["matched"], plan["remote_images"]), (2, 4))
        self.assertEqual(self.read("原神!胡桃.jpg"), tiny_png(), "预览不动文件")

        response = await self.start(plan)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["total"], 2)
        progress = await self.finish()
        self.assertEqual(
            {key: progress[key] for key in ("state", "added", "updated", "deleted", "failed", "mismatched")},
            {"state": "done", "added": 1, "updated": 1, "deleted": 0, "failed": 0, "mismatched": 0},
        )
        self.assertEqual(self.read("原神!胡桃.jpg"), self.NEW)
        self.assertEqual(self.read("原神!甘雨.jpg"), tiny_png(), "大小相同的不重新下载")
        self.assertEqual(len(fetched), 2)
        self.assertEqual(self.staged(), [])
        # 再预览：已经一致
        plan = await self.preview()
        self.assertEqual((plan["state"], plan["update"]["count"], plan["matched"]), ("synced", 0, 4))

    async def test_differing_images_of_unknown_origin_are_only_listed(self):
        """第一次同步没有记录：同名、大小不同的图片不自动覆盖，勾选了才覆盖"""
        self.put("原神!胡桃.jpg")
        self.put("原神!甘雨.jpg")
        self.put_bytes("独立角色.png", tiny_png(pad=7))  # 自己放的同名图片
        sizes = self.manifest(changed={"原神!胡桃.jpg"})
        self.serve(sizes=sizes, content={"原神!胡桃.jpg": self.NEW})
        plan = await self.preview()
        self.assertTrue(plan["first"])
        self.assertEqual(plan["update"], {"count": 0, "items": []})
        self.assertEqual(plan["differ"], {"count": 2, "items": ["原神!胡桃.jpg", "独立角色.png"]})
        self.assertEqual(plan["download"]["items"], ["Fate!远坂凛.png"])

        # 勾选的必须在方案的范围内
        for replaces, status in ((["原神!甘雨.jpg"], 409), (["../x.png"], 409), ("原神!胡桃.jpg", 400)):
            response = await self.call("sync/start", body={"token": plan["token"], "replaces": replaces})
            self.assertEqual(response.status_code, status, replaces)

        await self.start(plan, replaces=["原神!胡桃.jpg"])
        progress = await self.finish()
        self.assertEqual((progress["added"], progress["updated"]), (1, 1))
        self.assertEqual(self.read("原神!胡桃.jpg"), self.NEW)
        self.assertEqual(self.read("独立角色.png"), tiny_png(pad=7), "没勾选的保持原样")
        # 没勾选的那张不算来自图床：以后图床改了、删了它，同步也不会自动动它
        self.assertEqual(self.known(), ["Fate!远坂凛.png", "原神!甘雨.jpg", "原神!胡桃.jpg"])
        plan = await self.preview()
        self.assertEqual((plan["state"], plan["first"]), ("synced", False))
        self.assertEqual(plan["differ"], {"count": 1, "items": ["独立角色.png"]})
        self.assertEqual(plan["update"]["count"], 0)

    async def test_stale_download_does_not_overwrite(self):
        """图床刚替换过图片、CDN 还在给旧内容：下载到的大小和清单对不上，不采用"""
        for name in ("原神!胡桃.jpg", "原神!甘雨.jpg", "Fate!远坂凛.png", "独立角色.png"):
            self.put(name)
        self.plugin.sync.save_known(self.files())
        # 清单说胡桃和甘雨都换了，但下载甘雨拿到的还是旧内容
        self.serve(
            sizes=self.manifest(changed={"原神!胡桃.jpg", "原神!甘雨.jpg"}),
            content={"原神!胡桃.jpg": self.NEW},
        )
        plan = await self.preview()
        self.assertEqual(plan["update"]["items"], ["原神!甘雨.jpg", "原神!胡桃.jpg"])
        await self.start(plan)
        progress = await self.finish()
        self.assertEqual(
            (progress["state"], progress["updated"], progress["failed"], progress["mismatched"]),
            ("done", 1, 1, 1),
        )
        self.assertEqual(progress["failed_names"], ["原神!甘雨.jpg"])
        self.assertEqual(self.read("原神!甘雨.jpg"), tiny_png())
        self.assertEqual(self.staged(), [])
        # 仍然记着它来自图床，下次同步再更新
        self.assertIn("原神!甘雨.jpg", self.known())
        plan = await self.preview()
        self.assertEqual(plan["update"]["items"], ["原神!甘雨.jpg"])

    async def test_outdated_staged_file_is_downloaded_again(self):
        """上次没做完的同步留在暂存目录里的图片，大小和现在的清单对不上时重新下载"""
        os.makedirs(self.staging)
        with open(os.path.join(self.staging, "原神!胡桃.jpg"), "wb") as f:
            f.write(tiny_png())
        with open(os.path.join(self.staging, "原神!甘雨.jpg"), "wb") as f:
            f.write(tiny_png())
        with open(os.path.join(self.staging, "早就不要的.jpg"), "wb") as f:
            f.write(tiny_png())
        fetched = self.serve(sizes=self.manifest(changed={"原神!胡桃.jpg"}), content={"原神!胡桃.jpg": self.NEW})
        await self.start(await self.preview())
        progress = await self.finish()
        self.assertEqual((progress["state"], progress["added"]), ("done", 4))
        self.assertEqual(self.read("原神!胡桃.jpg"), self.NEW)
        names = sorted(url.rsplit("/", 1)[-1] for url in fetched)
        # 甘雨的大小对得上，不用再下载
        self.assertEqual(names, ["Fate!远坂凛.png", "原神!胡桃.jpg", "独立角色.png"])
        # 同步完成后暂存目录清空，更早留下的也一并清掉
        self.assertEqual(self.staged(), [])

    async def test_without_manifest_only_names_are_compared(self):
        self.put_bytes("原神!胡桃.jpg", tiny_png(pad=9))
        self.plugin.sync.save_known(["原神!胡桃.jpg"])
        self.serve()
        plan = await self.preview()
        self.assertFalse(plan["sizes"])
        self.assertEqual((plan["update"]["count"], plan["differ"]["count"], plan["matched"]), (0, 0, 1))
        await self.start(plan)
        await self.finish()
        self.assertEqual(self.read("原神!胡桃.jpg"), tiny_png(pad=9))

    async def test_manifest_url_and_fetch(self):
        """大小清单在图片列表的同一个目录下；取不到、内容不对时当作没有"""
        plugin = self.plugin
        for list_url, expected in (
            ("https://animewife.dpdns.org/list.txt", "https://animewife.dpdns.org/sizes.txt"),
            ("https://example.com/a/b/list.txt?v=1#top", "https://example.com/a/b/sizes.txt"),
            ("http://127.0.0.1:8000/list", "http://127.0.0.1:8000/sizes.txt"),
        ):
            plugin.image_list_url = list_url
            self.assertEqual(plugin._sizes_url(), expected)

        async def fetch(sizes):
            server = FakeListServer("", sizes=sizes)
            with mock.patch.object(main.aiohttp, "ClientSession", server):
                return await plugin._download_image_sizes(self.REMOTE), server

        sizes, server = await fetch("69\timg1/原神!胡桃.jpg\n70\timg2/独立角色.png\n1\timg9/别的.jpg\n")
        self.assertEqual(sizes, {"img1/原神!胡桃.jpg": 69, "img2/独立角色.png": 70})
        self.assertEqual((server.sizes_calls, server.calls), (1, 0))
        # 图床没有这份清单（404）、返回的是别的内容
        self.assertEqual((await fetch(None))[0], {})
        self.assertEqual((await fetch("<html>hello</html>"))[0], {})
        with mock.patch.object(main.aiohttp, "ClientSession", side_effect=OSError("offline")):
            self.assertEqual(await plugin._download_image_sizes(self.REMOTE), {})

    async def test_list_refresh_also_fetches_sizes_for_thumbnails(self):
        """刷新图片列表时顺带取大小清单：图床换图后（大小变了），缩略图缓存跟着换"""
        plugin = self.plugin
        img = "img1/原神!胡桃.jpg"
        os.utime(os.path.join(self.data_dir, "config", "wife_list_cache.txt"), (0, 0))
        before = plugin.thumbs._cache_path(img, None)

        async def refresh(size):
            server = FakeListServer("\n".join(self.REMOTE), sizes=f"{size}\t{img}\n")
            with mock.patch.object(main.aiohttp, "ClientSession", server):
                await plugin._start_list_refresh()
                await plugin._sizes_task
            return server

        server = await refresh(100)
        self.assertEqual((server.calls, server.sizes_calls), (1, 1))
        self.assertEqual(plugin.thumbs.versions, {img: "100"})
        first = plugin.thumbs._cache_path(img, None)
        self.assertNotEqual(first, before)
        await refresh(100)
        self.assertEqual(plugin.thumbs._cache_path(img, None), first, "大小没变，缓存照用")
        await refresh(200)
        self.assertNotEqual(plugin.thumbs._cache_path(img, None), first, "图床换了图")
        # 清单里没有的图片、本地图片不受影响
        other = plugin.thumbs._cache_path("img2/独立角色.png", None)
        self.put("原神!胡桃.jpg")
        local = os.path.join(self.img_dir, "原神!胡桃.jpg")
        self.assertNotEqual(plugin.thumbs._cache_path(img, local), plugin.thumbs._cache_path(img, None))
        # 重载插件后还认得上次的大小
        again = main.WifePlugin(_stubs.Context(), _stubs.Config({}))
        self.addAsyncCleanup(again.terminate)
        await again._ensure_ready()
        self.assertEqual(again.thumbs.versions, {img: "200"})
        self.assertEqual(again.thumbs._cache_path("img2/独立角色.png", None), other)
        # 图床没有清单时不影响列表的刷新，原来记下的大小保留
        server = FakeListServer("\n".join(self.REMOTE))
        with mock.patch.object(main.aiohttp, "ClientSession", server):
            self.assertEqual(await plugin._start_list_refresh(), self.REMOTE)
            self.assertEqual(await plugin._sizes_task, {})
        self.assertEqual(plugin.thumbs.versions, {img: "200"})

    async def test_terminate_stops_the_sync(self):
        gate = asyncio.Event()
        self.serve(gate=gate)
        await self.start(await self.preview())
        task = self.plugin.sync.task
        await asyncio.sleep(0)
        await self.plugin.terminate()
        self.assertTrue(task.cancelled())
        self.assertEqual(self.plugin.sync.status["state"], "cancelled")
        self.assertEqual(self.files(), [])


def read_source_file(path: str) -> str:
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


def read_bytes(path: str) -> bytes:
    with open(path, "rb") as f:
        return f.read()


if __name__ == "__main__":
    unittest.main()
