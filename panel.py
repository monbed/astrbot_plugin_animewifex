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

from .storage import (
    IMAGE_EXTENSIONS,
    format_wife,
    has_today_wife,
    normalize_name,
    split_wife_key,
    wife_key,
)
from .views import RANK_BOARDS, rank

# 群号只认这些字符：它会被拼进数据文件的路径，页面传来的值必须先过这一关
GROUP_ID = re.compile(r"[0-9A-Za-z_-]{1,64}")
# config 目录里不是群数据的 JSON 文件
RESERVED_NAMES = {"records", "swap_requests", "ntr_status"}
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


def local_page(files, in_use, remote_images: int, query, sort, page, size) -> dict:
    """本地图库里的图片，一个文件一格

    files: [(文件名, 字节数, 修改时间)]
    in_use: 今天被某位群友抽到的图片标识，这些图片删除或改名后，今天查老婆时就发不出图了
    remote_images: 图床图片列表（缓存）里的图片数，用来说明现在用的是哪一边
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
    characters = len({item["key"] for item in items})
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
        "characters": characters,
        "bytes": total_bytes,
        "remote_images": remote_images,
        "matched": len(items),
        "sort": sort,
        "page": page,
        "pages": pages,
        "items": shown,
        "max_upload_bytes": MAX_UPLOAD_BYTES,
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
