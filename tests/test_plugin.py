"""插件的离线测试：用 _stubs.py 里的替身代替 AstrBot，不联网、不需要安装 AstrBot

在插件目录下运行：python -m unittest discover -s tests -v
"""

import ast
import glob
import json
import os
import random
import re
import shutil
import tempfile
import unittest
from datetime import datetime
from unittest import mock
from zoneinfo import ZoneInfo

import _stubs

main = _stubs.load_plugin()
storage = __import__(f"{_stubs.PACKAGE}.storage", fromlist=["storage"])
texts = __import__(f"{_stubs.PACKAGE}.texts", fromlist=["texts"])
views = __import__(f"{_stubs.PACKAGE}.views", fromlist=["views"])
render = __import__(f"{_stubs.PACKAGE}.render", fromlist=["render"])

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
            for limit in (4, 30):
                view = views.group_wives_view(self.group_cfg(), uid, TODAY, limit)
                self.assert_card_in_text(view)
                self.assertNotIn("昨天的人", view.text)
        view = views.group_wives_view(self.group_cfg(), "1005", TODAY, 4)
        # 自己的老婆排第一并做了标记，两边都一样
        self.assertTrue(view.card["sections"][0]["items"][0]["mine"])
        self.assertTrue(view.text.split("\n")[1].startswith("👉 "))
        self.assertIn("共 7 人 · 6 位老婆 · 撞老婆 1 组", view.text)
        self.assertIsNone(views.group_wives_view({}, "1003", TODAY, 30))

    def test_gallery(self):
        profiles = make_profiles(
            {"1": 26, "2": 9, "3": 9, "4": 1},
            {"1": {"ntr_ok": 4, "ntr_lost": 1, "revenge_ok": 2}, "2": {"ntr_lost": 3}},
        )
        for tid, uid in (("1", "1"), ("2", "1"), ("4", "4")):
            for page in (1, 2, 99):
                for total in (0, 300):
                    view = views.gallery_view(profiles, tid, uid, "发送者", page, TODAY, 20, total)
                    self.assert_card_in_text(view)
        first = views.gallery_view(profiles, "1", "1", "发送者", 1, TODAY, 20, 300)
        second = views.gallery_view(profiles, "1", "1", "发送者", 2, TODAY, 20, 300)
        self.assertIn("常遇作品", first.text)
        self.assertTrue(first.card["tags"])
        # 常遇作品只在第一页，两边都一样
        self.assertNotIn("常遇作品", second.text)
        self.assertFalse(second.card["tags"])
        self.assertEqual(len(second.card["sections"][0]["items"]), 6)
        self.assertIsNone(views.gallery_view(profiles, "9", "1", "", 1, TODAY, 20, 0))

    def test_group_gallery(self):
        profiles = make_profiles({"1": 26, "2": 9, "3": 9, "4": 5, "5": 1})
        for uid in ("1", "3", "5", "404"):
            view = views.group_gallery_view(profiles, uid, TODAY, 300)
            self.assert_card_in_text(view)
        # 并列第二的两个人名次相同，文字版和卡片一致
        view = views.group_gallery_view(profiles, "5", TODAY, 0)
        self.assertIn("2. 群友2 — 9 位\n2. 群友3 — 9 位", view.text)
        self.assertEqual([m["rank"] for m in view.card["sections"][0]["items"]], [1, 2, 2, 5])
        self.assertIsNone(views.group_gallery_view(make_profiles({"1": 0}), "1", TODAY, 0))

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
        event = _stubs.Event(text, uid=uid, nick=f"群友{uid}", at=at, **kwargs)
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


class FakeListServer:
    """aiohttp.ClientSession 的替身：图片列表 URL 返回指定的内容"""

    def __init__(self, body, status=200):
        self.body = body
        self.status = status
        self.calls = 0

    def __call__(self, *args, **kwargs):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def get(self, url):
        self.calls += 1
        return self

    async def text(self):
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


def read_source_file(path: str) -> str:
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


def read_bytes(path: str) -> bytes:
    with open(path, "rb") as f:
        return f.read()


if __name__ == "__main__":
    unittest.main()
