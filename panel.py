"""WebUI 面板的数据：把群数据整理成页面（views/panel）要的 JSON

这里不保存状态，也不接触请求对象；读哪个群的文件、什么时候加锁由 main.py 决定。
返回值都是可以直接转成 JSON 的字典和列表。
"""

import hashlib
import json
import os
import re
import unicodedata
from collections import Counter
from functools import lru_cache

from .storage import (
    IMAGE_EXTENSIONS,
    RESERVED_NAMES,
    format_wife,
    has_today_wife,
    normalize_name,
    split_wife_key,
    wife_key,
)
from .views import RANK_BOARDS, rank

# 群号只认这些字符：它会被拼进数据文件的路径，页面传来的值必须先过这一关
GROUP_ID = re.compile(r"[0-9A-Za-z_-]{1,64}")
# 每日次数的类别，与 records.json 里的键一致
USAGE_KINDS = ("ntr", "change", "reset", "swap")
# 页面上每个榜单最多列出的人数
BOARD_SIZE = 50
# 分页接口每页条数的上限，以及搜索词的最大长度
MAX_PAGE_SIZE = 60
MAX_QUERY = 50
# 图鉴清理的清单里，改名、删除各自最多列出的条数，其余只给总数
CLEANUP_LIST_LIMIT = 300

# ---- 本地图库（数据目录的 img/wife）的管理 ----
# 单张上传图片的体积上限
MAX_UPLOAD_BYTES = 20 * 1024 * 1024
# 文件名（UTF-8 字节数）的上限：多数文件系统是 255，留出写临时文件时加的后缀
MAX_FILE_NAME_BYTES = 200
# 一次最多删除多少张
MAX_DELETE = 200
# 文件名里不能有的字符：路径分隔符，以及 Windows 不允许的字符。
# AstrBot 可能跑在 Windows 上，数据目录也可能被拷到 Windows 上，所以两边都按最严的来
FORBIDDEN_NAME_CHARS = set('\\/:*?"<>|')
# Windows 的保留设备名，不能用作文件名（不管带什么扩展名）
WINDOWS_DEVICE_NAMES = {
    "con",
    "prn",
    "aux",
    "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
}
# 本地图片的排序方式：最近添加的在前 / 按作品和角色名
LOCAL_SORTS = ("recent", "name")


class PanelError(Exception):
    """页面传来的参数不对，或者要操作的东西已经不在了；message 会显示在页面上"""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def list_group_ids(dirs, mappings) -> list[str]:
    """有数据的群号：数据目录里的 <群号>.json，加上各类记录里出现过的群

    dirs: 要扫描的目录（当天的老婆记录、图鉴档案）；mappings: 以群号为键的字典。
    备份、损坏留档和临时文件（.bak / .broken / .tmp）不算。
    """
    found = set()
    for path in dirs:
        try:
            with os.scandir(path) as entries:
                names = [entry.name for entry in entries if entry.is_file()]
        except OSError:
            continue
        for name in names:
            stem, ext = os.path.splitext(name)
            if ext == ".json" and stem not in RESERVED_NAMES:
                found.add(stem)
    for mapping in mappings:
        found.update(key for key in mapping if isinstance(key, str))
    return sorted(
        (gid for gid in found if GROUP_ID.fullmatch(gid)),
        key=lambda gid: (len(gid), gid),
    )


def clamp_int(value, default: int, low: int, high: int) -> int:
    """把页面传来的数字限制在 [low, high] 内，不是整数时用默认值"""
    if isinstance(value, bool) or not isinstance(value, int):
        value = default
    return max(low, min(high, value))


def _wife_item(key: str, img=None, **extra) -> dict:
    """页面上的一格老婆"""
    chara, source = split_wife_key(key)
    return {
        "key": key,
        "name": chara,
        "source": source or "",
        "initial": chara[:1],
        "img": img if isinstance(img, str) else None,
        **extra,
    }


def _progress(keys, pool_keys) -> dict:
    """收集进度；只算图片池里还有的角色，其余计入 gone。拿不到图片列表时 total 为 0"""
    keys = set(keys)
    if not pool_keys:
        return {"count": len(keys), "total": 0, "gone": 0}
    have = sum(1 for key in keys if key in pool_keys)
    return {"count": have, "total": len(pool_keys), "gone": len(keys) - have}


def _names(cfg: dict, profiles: dict) -> dict[str, str]:
    """{用户: 昵称}：图鉴档案里的昵称优先，其次是今天老婆记录里的"""
    names = {}
    for uid, wife in cfg.items():
        owner = wife.get("owner") if isinstance(wife, dict) else None
        if isinstance(owner, str) and owner:
            names[uid] = owner
    for uid, profile in profiles.items():
        if profile["nick"]:
            names[uid] = profile["nick"]
    return names


def _today_wives(cfg: dict, today: str) -> list[tuple[str, str, dict]]:
    """今天有老婆的人 [(用户, 角色键, 老婆记录)]"""
    wives = []
    for uid, wife in cfg.items():
        if not has_today_wife(cfg, uid, today):
            continue
        key = wife_key(wife.get("img"))
        if key:
            wives.append((uid, key, wife))
    return wives


def group_summary(gid: str, cfg: dict, profiles: dict, today: str, ntr_on) -> dict:
    """总览里的一个群"""
    return {
        "gid": gid,
        "wives_today": len(_today_wives(cfg, today)),
        "members": sum(1 for profile in profiles.values() if profile["wives"]),
        "collected": len({key for p in profiles.values() for key in p["wives"]}),
        "ntr_on": bool(ntr_on),
    }


def group_detail(
    gid: str,
    cfg: dict,
    profiles: dict,
    today: str,
    ntr_on,
    records: dict,
    swap_requests: dict,
    limits: dict,
    pool_keys,
) -> dict:
    """一个群的全部数据：今天的老婆、图鉴进度、成员、排行、今天用掉的次数、交换请求

    records: 插件的次数记录 {类别: {群: {用户: {"date", "count"}}}}
    swap_requests: 交换请求 {群: {发起者: {"target", "date"}}}
    limits: 各类别的每日上限 {类别: 次数}
    """
    names = _names(cfg, profiles)

    def name_of(uid) -> str:
        return names.get(uid) or str(uid)

    today_wives = _today_wives(cfg, today)
    owners = Counter(key for _, key, _ in today_wives)
    wives = [
        _wife_item(
            key,
            wife.get("img"),
            uid=uid,
            owner=str(wife.get("owner") or "神秘群友"),
            clash=owners[key] > 1,
        )
        for uid, key, wife in today_wives
    ]
    # 撞老婆的排在前面，其余保持原有顺序
    wives.sort(key=lambda item: not item["clash"])

    usage: dict[str, dict] = {}
    for kind in USAGE_KINDS:
        for uid, rec in (records.get(kind, {}).get(gid) or {}).items():
            count = rec.get("count")
            if rec.get("date") == today and isinstance(count, int) and count > 0:
                row = usage.setdefault(
                    uid, {"uid": uid, "name": name_of(uid), **dict.fromkeys(USAGE_KINDS, 0)}
                )
                row[kind] = count

    swaps = []
    for uid, rec in (swap_requests.get(gid) or {}).items():
        if rec.get("date") != today:
            continue
        target = str(rec.get("target") or "")
        swaps.append(
            {
                "uid": uid,
                "name": name_of(uid),
                "target": target,
                "target_name": name_of(target),
            }
        )

    members = [
        {
            "uid": uid,
            "name": profile["nick"] or uid,
            "collected": len(profile["wives"]),
            "ntr_ok": profile["stats"].get("ntr_ok", 0),
            "ntr_lost": profile["stats"].get("ntr_lost", 0),
            "revenge_ok": profile["stats"].get("revenge_ok", 0),
        }
        for uid, profile in profiles.items()
    ]
    members.sort(key=lambda member: -member["collected"])

    boards = []
    for board, (title, _, unit) in RANK_BOARDS.items():
        entries = rank(profiles, board)
        boards.append(
            {
                "id": board,
                # 榜单名前面的表情只用于群里的文字版
                "title": title.split(" ", 1)[-1],
                "unit": unit,
                "total": len(entries),
                "items": [
                    {key: entry[key] for key in ("rank", "uid", "name", "value")}
                    for entry in entries[:BOARD_SIZE]
                ],
            }
        )

    return {
        "gid": gid,
        "today": today,
        "ntr_on": bool(ntr_on),
        "wives": wives,
        "progress": _progress(
            (key for profile in profiles.values() for key in profile["wives"]),
            pool_keys,
        ),
        "members": members,
        "boards": boards,
        "limits": limits,
        "usage": list(usage.values()),
        "swaps": swaps,
    }


def member_gallery(
    profiles: dict, uid: str, page, size, pool_keys, images: dict
) -> dict:
    """某位群友的图鉴，最近解锁的排在前面

    images: {角色键: 图片标识}，用来给每一格配缩略图；图片池里已经没有的角色标 gone。
    """
    profile = profiles[uid]
    wives = sorted(profile["wives"].items(), key=lambda kv: (kv[1], kv[0]), reverse=True)
    size = clamp_int(size, 24, 1, MAX_PAGE_SIZE)
    pages = max(1, (len(wives) - 1) // size + 1)
    page = clamp_int(page, 1, 1, pages)
    start = (page - 1) * size
    return {
        "uid": uid,
        "name": profile["nick"] or uid,
        "progress": _progress(profile["wives"], pool_keys),
        "stats": {
            key: profile["stats"].get(key, 0)
            for key in ("ntr_ok", "ntr_lost", "revenge_ok")
        },
        "page": page,
        "pages": pages,
        "items": [
            _wife_item(
                key,
                images.get(key),
                # 解锁时间是「日期」或「日期T时:分:秒」，页面上只显示日期
                date=date[:10],
                gone=bool(pool_keys) and key not in pool_keys,
            )
            for key, date in wives[start : start + size]
        ],
    }


def pool_page(pool: list[str], query, page, size) -> dict:
    """图片池里的角色（同一角色的多张图并成一格），按作品、角色名排列

    query: 搜索词，在「作品 + 角色名」里找，忽略大小写、全半角和空白。
    """
    groups: dict[str, dict] = {}
    for img in pool:
        key = wife_key(img)
        if not key:
            continue
        entry = groups.get(key)
        if entry is None:
            groups[key] = _wife_item(key, img, count=1)
        else:
            entry["count"] += 1
    items = sorted(
        groups.values(), key=lambda e: (not e["source"], e["source"], e["name"])
    )
    needle = normalize_name(query[:MAX_QUERY]) if isinstance(query, str) else ""
    if needle:
        items = [e for e in items if needle in normalize_name(e["key"])]
    size = clamp_int(size, 30, 1, MAX_PAGE_SIZE)
    pages = max(1, (len(items) - 1) // size + 1)
    page = clamp_int(page, 1, 1, pages)
    start = (page - 1) * size
    return {
        "images": len(pool),
        "characters": len(groups),
        "sources": len({e["source"] for e in groups.values() if e["source"]}),
        "matched": len(items),
        "page": page,
        "pages": pages,
        "items": items[start : start + size],
    }


# ==================== 本地图库 ====================


def local_image_name(name) -> str | None:
    """校验要放进本地图库的文件名，返回整理好的文件名；不能用时返回 None

    文件名来自页面（上传的文件名、改名时填的新名字），会被用来在图库目录里建文件，
    所以只接受「不带目录、各个系统都能用」的名字：
    - 以图片扩展名结尾，扩展名统一成小写；
    - 不含路径分隔符、Windows 不允许的字符和控制字符，不以点开头，主名不以点结尾；
    - 不是 Windows 的保留设备名；长度不超过 MAX_FILE_NAME_BYTES；
    - 能解析出角色名（「作品!角色」里的角色不能为空，也不以 ! 开头）。
    名字统一成 NFC：macOS 传来的文件名是拆开的写法，不统一的话同一个角色会被当成两个。
    """
    if not isinstance(name, str):
        return None
    name = unicodedata.normalize("NFC", name).strip()
    stem, ext = os.path.splitext(name)
    stem = stem.strip()
    ext = ext.lower()
    if ext not in IMAGE_EXTENSIONS or not stem:
        return None
    if any(ch in FORBIDDEN_NAME_CHARS or ord(ch) < 32 or ord(ch) == 127 for ch in stem):
        return None
    if stem.startswith((".", "!")) or stem.endswith("."):
        return None
    if stem.split(".", 1)[0].strip().casefold() in WINDOWS_DEVICE_NAMES:
        return None
    if not split_wife_key(stem)[0].strip():
        return None
    name = stem + ext
    if len(name.encode("utf-8")) > MAX_FILE_NAME_BYTES:
        return None
    return name


def sniff_image_ext(data: bytes) -> str | None:
    """按文件头认出图片格式，返回对应的扩展名；不是支持的图片格式时返回 None

    上传的文件叫什么扩展名不作数：存盘时扩展名以实际内容为准。
    """
    if data[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if data[:2] == b"BM":
        return ".bmp"
    return None


def find_same_name(names, name: str, ignore: str | None = None) -> str | None:
    """names 里和 name 重名的那一个（不分大小写），没有时返回 None

    Windows 和 macOS 的文件系统默认不分大小写，只有大小写不同的两个名字是同一个文件。
    ignore: 不算在内的名字（改名时是这张图片原来的名字）。
    """
    folded = name.casefold()
    for other in names:
        if other != ignore and other.casefold() == folded:
            return other
    return None


def local_page(
    files, in_use, remote_keys, remote_updated, query, sort, page, size
) -> dict:
    """本地图库里的图片，一个文件一格

    files: [(文件名, 字节数, 修改时间)]
    in_use: 今天被某位群友抽到的图片标识，这些图片删除或改名后，今天查老婆时可能发不出图
    remote_keys: 已保存的图床图片列表里的角色键。本地有图片时抽老婆不再用图床，
                 页面据此说明图床的角色里有多少位本地也有、多少位现在抽不到
    remote_updated: 这份图床列表是什么时候取回来的（已经排好的文字），没有列表时为空
    query: 搜索词，在「作品 + 角色名」里找；sort: LOCAL_SORTS 之一
    """
    items = [
        _wife_item(
            wife_key(name),
            name,
            bytes=size_,
            used=name in in_use,
            mtime=mtime,
        )
        for name, size_, mtime in files
    ]
    total_bytes = sum(item["bytes"] for item in items)
    local_keys = {item["key"] for item in items}
    remote_keys = set(remote_keys)
    needle = normalize_name(query[:MAX_QUERY]) if isinstance(query, str) else ""
    if needle:
        items = [item for item in items if needle in normalize_name(item["key"])]
    if sort not in LOCAL_SORTS:
        sort = LOCAL_SORTS[0]
    if sort == "recent":
        items.sort(key=lambda item: (-item["mtime"], item["img"]))
    else:
        items.sort(
            key=lambda item: (not item["source"], item["source"], item["name"], item["img"])
        )
    size = clamp_int(size, 30, 1, MAX_PAGE_SIZE)
    pages = max(1, (len(items) - 1) // size + 1)
    page = clamp_int(page, 1, 1, pages)
    start = (page - 1) * size
    shown = items[start : start + size]
    for item in shown:
        del item["mtime"]
    return {
        "images": len(files),
        "characters": len(local_keys),
        "bytes": total_bytes,
        # 已保存的图床列表里的角色数、其中本地也有的角色数，以及这份列表的更新时间
        "remote": {
            "characters": len(remote_keys),
            "covered": len(remote_keys & local_keys),
            "updated": remote_updated,
        },
        "matched": len(items),
        "sort": sort,
        "page": page,
        "pages": pages,
        "items": shown,
        "max_upload_bytes": MAX_UPLOAD_BYTES,
    }


# ==================== 设置 ====================
# 「设置」页按 _conf_schema.json 生成，和 AstrBot 插件配置页读写的是同一份配置。

SCHEMA_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_conf_schema.json")

# 设置页的分组：(分组名, [配置键])。每个配置键都要出现一次（tests 里有检查）
SETTING_GROUPS = (
    ("基础", ("admins", "need_prefix")),
    (
        "列表展示",
        ("render_mode", "render_text_commands", "card_template", "random_templates"),
    ),
    (
        "图片输出",
        (
            "render_scale",
            "render_image_type",
            "render_jpeg_quality",
            "render_timeout",
            "render_send_mode",
            "render_send_fallback",
        ),
    ),
    (
        "列表条目",
        ("group_wives_max", "gallery_page_size", "rank_top_n", "rank_single_top_n"),
    ),
    (
        "玩法",
        (
            "ntr_max",
            "ntr_possibility",
            "ntr_streak_penalty",
            "revenge_multiplier",
            "change_max_per_day",
            "swap_max_per_day",
            "reset_max_uses_per_day",
            "reset_success_rate",
            "reset_mute_duration",
            "clash_notice",
        ),
    ),
    ("图片来源", ("image_base_url", "image_list_url")),
    ("回复文案", ("reply_texts",)),
    ("提示文案", ("hint_texts",)),
)
# 没有写明上限的数值配置，保存时的上限
MAX_NUMBER = 1_000_000_000
# 数值配置的取值范围 {配置键: (下限, 上限)}，与 main.py 读取配置时的限制一致（tests 里有检查）
SETTING_RANGES = {
    "render_jpeg_quality": (1, 100),
    "render_timeout": (10, 120),
    "group_wives_max": (4, 40),
    "gallery_page_size": (4, 40),
    "rank_top_n": (3, 10),
    "rank_single_top_n": (3, 30),
    "ntr_max": (0, MAX_NUMBER),
    "ntr_possibility": (0, 1),
    "ntr_streak_penalty": (0, 1),
    "revenge_multiplier": (0, MAX_NUMBER),
    "change_max_per_day": (0, MAX_NUMBER),
    "swap_max_per_day": (0, MAX_NUMBER),
    "reset_max_uses_per_day": (0, MAX_NUMBER),
    "reset_success_rate": (0, 1),
    "reset_mute_duration": (0, MAX_NUMBER),
}
# 要填网址的配置项：留空表示用默认地址
URL_SETTINGS = ("image_base_url", "image_list_url")
# 文字类配置的长度上限，以及列表（管理员）的条数上限
MAX_TEXT = 1000
MAX_LIST = 500

# 面板的外观：auto=跟随 WebUI 的亮暗主题，light / dark=固定为日间 / 夜间。
# 它不是插件配置项：由面板右上角的按钮切换，记在数据目录里（见 main.py）
PANEL_THEMES = ("auto", "light", "dark")


@lru_cache(maxsize=1)
def load_settings_schema() -> dict:
    """读出插件的配置定义（_conf_schema.json）；同步读文件且结果会缓存，首次调用放到线程里"""
    with open(SCHEMA_FILE, "r", encoding="utf-8") as f:
        schema = json.load(f)
    if not isinstance(schema, dict):
        raise ValueError("_conf_schema.json 的顶层不是对象")
    return schema


def _check_number(key: str, spec: dict, value):
    """校验一个数值配置，返回 int 或 float"""
    name = spec.get("description") or key
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise PanelError(f"「{name}」需要填写数字")
    if value != value or value in (float("inf"), float("-inf")):
        raise PanelError(f"「{name}」需要填写数字")
    if spec["type"] == "int":
        if isinstance(value, float) and not value.is_integer():
            raise PanelError(f"「{name}」需要填写整数")
        value = int(value)
    low, high = SETTING_RANGES.get(key, (-MAX_NUMBER, MAX_NUMBER))
    if not low <= value <= high:
        if high < MAX_NUMBER:
            raise PanelError(f"「{name}」的取值范围是 [{low}, {high}]")
        raise PanelError(f"「{name}」不能小于 {low}")
    return value


def _check_text(name: str, value) -> str:
    if not isinstance(value, str):
        raise PanelError(f"「{name}」需要填写文字")
    if len(value) > MAX_TEXT:
        raise PanelError(f"「{name}」不能超过 {MAX_TEXT} 个字")
    if any(ord(ch) < 32 and ch not in "\n\t" for ch in value):
        raise PanelError(f"「{name}」中含有无法使用的控制字符")
    return value


def check_setting(key: str, spec: dict, value):
    """按配置定义校验页面传来的一个值，返回整理好的值；不合要求时抛出 PanelError

    object 类型（回复文案、提示文案）可以只传其中几条，返回的也只有这几条。
    """
    name = spec.get("description") or key
    kind = spec.get("type")
    options = spec.get("options")
    if kind == "bool":
        if not isinstance(value, bool):
            raise PanelError(f"「{name}」只能是开启或关闭")
        return value
    if kind in ("int", "float"):
        return _check_number(key, spec, value)
    if kind == "string":
        value = _check_text(name, value).strip()
        if options is not None:
            if value not in options:
                raise PanelError(f"「{name}」的取值不在可选范围内")
        elif key in URL_SETTINGS and value:
            if not value.lower().startswith(("http://", "https://")):
                raise PanelError(f"「{name}」需要以 http:// 或 https:// 开头")
        return value
    if kind == "list":
        if not isinstance(value, list) or len(value) > MAX_LIST:
            raise PanelError(f"「{name}」的格式不正确")
        items = []
        for item in value:
            # 旧配置里的管理员可能是数字
            if isinstance(item, int) and not isinstance(item, bool):
                item = str(item)
            item = _check_text(name, item).strip()
            if options is not None and item not in options:
                raise PanelError(f"「{name}」的取值不在可选范围内")
            if item and item not in items:
                items.append(item)
        # 勾选类的列表按配置定义里的顺序保存
        return [o for o in options if o in items] if options is not None else items
    if kind == "object":
        children = spec.get("items") or {}
        if not isinstance(value, dict):
            raise PanelError(f"「{name}」的格式不正确")
        checked = {}
        for sub, text in value.items():
            if sub not in children:
                raise PanelError(f"「{name}」中没有 {sub!r} 这一项")
            sub_name = children[sub].get("description") or sub
            checked[sub] = _check_text(sub_name, text)
        return checked
    raise PanelError(f"「{name}」不支持在面板中修改")


def check_settings(schema: dict, values) -> dict:
    """校验页面提交的一批设置 {配置键: 值}，返回整理好的值；不合要求时抛出 PanelError"""
    if not isinstance(values, dict) or not values:
        raise PanelError("没有需要保存的修改")
    checked = {}
    for key, value in values.items():
        if key not in schema:
            raise PanelError(f"没有 {key!r} 这个配置项")
        checked[key] = check_setting(key, schema[key], value)
    return checked


def _loose_value(key: str, spec: dict, raw):
    """把已保存的配置值按插件读取配置时的宽松规则整理一遍

    插件读配置时会容错：数字写成了文字也认，选项不分大小写，「文字」算作 text。
    设置页显示的值要和插件实际采用的一致，所以这里用同样的规则；整理不了的原样交回，
    由调用方换成默认值。
    """
    kind = spec.get("type")
    options = spec.get("options")
    default = spec.get("default")
    if kind == "bool":
        return default if raw is None else bool(raw)
    if kind in ("int", "float"):
        if isinstance(raw, bool):
            return default
        if not isinstance(raw, (int, float)):
            try:
                raw = float(raw)
            except (TypeError, ValueError):
                return default
        if raw != raw:  # NaN
            return default
        low, high = SETTING_RANGES.get(key, (-MAX_NUMBER, MAX_NUMBER))
        raw = max(low, min(high, raw))
        return int(raw) if kind == "int" else raw
    if kind == "string":
        text = "" if raw is None else str(raw).strip()
        if options is not None:
            text = text.lower()
            if key == "render_mode" and text == "文字":
                text = "text"
        return text
    if kind == "list" and isinstance(raw, list):
        items = [
            str(item).strip()
            for item in raw
            if isinstance(item, (str, int)) and not isinstance(item, bool)
        ]
        if options is not None:
            by_lower = {option.lower(): option for option in options}
            items = [by_lower[i.lower()] for i in items if i.lower() in by_lower]
        return items
    return raw


def current_settings(schema: dict, config) -> dict:
    """各配置项现在的值 {配置键: 值}，和插件实际采用的保持一致

    缺失或整理不了的用默认值，超出范围的数值取最近的边界；
    文案类（object）里没填或清空的条目显示默认文案。
    """
    values = {}
    for key, spec in schema.items():
        raw = config.get(key)
        if spec.get("type") == "object":
            stored = raw if isinstance(raw, dict) else {}
            values[key] = {
                sub: stored[sub]
                if isinstance(stored.get(sub), str) and stored[sub].strip()
                else child.get("default", "")
                for sub, child in (spec.get("items") or {}).items()
            }
            continue
        try:
            values[key] = check_setting(key, spec, _loose_value(key, spec, raw))
        except PanelError:
            values[key] = spec.get("default")
    return values


def settings_payload(schema: dict, config) -> dict:
    """设置页要的全部内容：分组、配置定义、现在的值、数值范围"""
    return {
        "groups": [
            {"title": title, "keys": list(keys)} for title, keys in SETTING_GROUPS
        ],
        "schema": schema,
        "values": current_settings(schema, config),
        "ranges": {
            key: [low, high if high < MAX_NUMBER else None]
            for key, (low, high) in SETTING_RANGES.items()
        },
    }


def cleanup_token(gid: str, plan: dict) -> str:
    """一份图鉴清理方案的指纹：页面预览时拿到它，确认执行时带回来

    确认时重新算一遍方案，指纹对不上（图鉴或图片列表在这期间变了）就不执行，
    保证执行的内容和页面上看到的预览完全相同。
    """
    scheme = [gid, sorted(plan["rename"].items()), sorted(plan["remove"])]
    text = json.dumps(scheme, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def cleanup_report(
    plan: dict, pool_size: int, state: str, token: str, backup: str = ""
) -> dict:
    """图鉴清理的预览或结果

    state: preview=预览 changed=方案和预览时不同，没有执行 done=已执行；
    图鉴里没有记录、或没有要清理的记录时，这里改成 empty / clean。
    """
    if not plan["total"]:
        state = "empty"
    elif not plan["stale"]:
        state = "clean"
    guessed = set(plan["guessed"])
    rename = [
        {"from": format_wife(old), "to": format_wife(new), "guessed": old in guessed}
        for old, new in plan["rename"].items()
    ]
    # 按角色名猜出来的排在前面，方便核对
    rename.sort(key=lambda item: not item["guessed"])
    return {
        "state": state,
        "pool_size": pool_size,
        **{
            key: plan[key]
            for key in ("total", "stale", "users", "renamed", "renamed_guess", "removed")
        },
        "rename": rename[:CLEANUP_LIST_LIMIT],
        "rename_total": len(rename),
        "remove": [format_wife(key) for key in plan["remove"][:CLEANUP_LIST_LIMIT]],
        "remove_total": len(plan["remove"]),
        # 超过一半的记录都对不上，多半是图片列表地址或本地图库配错了
        "majority": plan["stale"] * 2 > plan["total"],
        "token": token,
        "backup": backup,
    }
