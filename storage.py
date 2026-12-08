"""数据文件的读写与记录结构：JSON 存取、图片列表、老婆记录、图鉴档案、图鉴旧记录的清理方案

这里的函数不保存状态，也不接触消息事件；哪个群用哪个文件、什么时候加锁由 main.py 决定。
"""

import json
import os
import shutil
import unicodedata
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from astrbot.api import logger

# 连续牛到同一人的记录保留天数：超过这么多天没再牛到对方，成功率恢复
STREAK_KEEP_DAYS = 7
# 只把这些扩展名的文件当作老婆图片
IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp")
# 图片文件名（含目录）的长度上限
MAX_IMAGE_NAME = 255
# config 目录里不是群数据的 JSON 文件（不带扩展名）
RESERVED_NAMES = {"records", "swap_requests", "ntr_status"}


def is_group_file_id(gid) -> bool:
    """群标识能不能用作数据文件名

    各群的数据按「<群标识>.json」存放。QQ 的群号是纯数字；别的平台的群标识如果带着
    路径分隔符，拼出来的路径会落到数据目录外面，和插件自己的文件重名时会互相覆盖。
    """
    return (
        isinstance(gid, str)
        and 0 < len(gid) <= 128
        and gid not in RESERVED_NAMES
        and not gid.startswith(".")
        and not any(ch in "/\\" or ord(ch) < 32 for ch in gid)
    )


class DataUnreadable(Exception):
    """数据文件存在，但暂时读不出来（被占用、没有权限等）

    这时不能把它当成「没有数据」接着往下做：那样做完再保存，就把文件里原有的内容冲掉了。
    """


def get_today(tz: ZoneInfo) -> str:
    """获取指定时区的当前日期字符串"""
    return datetime.now(tz).date().isoformat()


def seconds_until_next_midnight(tz: ZoneInfo) -> float:
    """距指定时区下一个零点的秒数"""
    now = datetime.now(tz)
    next_midnight = datetime.combine(
        (now + timedelta(days=1)).date(), datetime.min.time(), tzinfo=tz
    )
    return (next_midnight - now).total_seconds()


def load_json(path: str, durable: bool = False) -> dict:
    """安全加载 JSON 文件，文件不存在或内容无效时返回空字典

    durable 用于读出来之后还会写回去、不能被空数据冲掉的文件（图鉴档案、当天的老婆记录），此时：
    - 内容无法解析的文件改名为 .broken 保留，避免随后的保存把它彻底覆盖；
    - 文件存在但读不出来（被占用、权限等临时故障）时抛出 OSError，
      调用方不能把这种情况当成「没有数据」再写回去。
    """
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (json.JSONDecodeError, UnicodeDecodeError):
        logger.error(f"JSON 文件解析失败，可能已损坏，将以空数据载入: {path}")
        if durable:
            _backup_broken_file(path)
        return {}
    except OSError:
        if durable:
            logger.error(f"读取 JSON 文件失败: {path}", exc_info=True)
            raise
        logger.error(f"读取 JSON 文件失败，将以空数据载入: {path}")
        return {}
    if not isinstance(data, dict):
        logger.error(f"JSON 文件顶层不是字典，可能被外部修改，将以空数据载入: {path}")
        if durable:
            _backup_broken_file(path)
        return {}
    return data


def _backup_broken_file(path: str) -> None:
    """把损坏的数据文件改名为 .broken 留作人工恢复，失败只记日志"""
    try:
        os.replace(path, f"{path}.broken")
        logger.error(f"已将损坏的文件备份为: {path}.broken")
    except OSError:
        logger.error(f"备份损坏的文件失败: {path}", exc_info=True)


def save_json(path: str, data: dict, compact: bool = False) -> None:
    """原子方式保存 JSON 文件：先写临时文件再替换，避免写入中断导致文件损坏

    compact 为 True 时不缩进，用于条目多、无需手工编辑的文件（如图鉴档案）。

    注意：函数内不能引入 await 点，全程同步执行才能保证
    不同群锁下的并发协程不会交错写同一文件。
    """
    tmp_path = f"{path}.tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            if compact:
                json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
            else:
                json.dump(data, f, ensure_ascii=False, indent=4)
        os.replace(tmp_path, path)
    except Exception:
        logger.exception(f"保存 JSON 文件失败: {path}")
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        raise


def save_text(path: str, text: str) -> None:
    """原子方式保存文本文件：先写临时文件再替换；写不进去时抛出 OSError"""
    tmp_path = f"{path}.tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp_path, path)
    except OSError:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        raise


def save_bytes(path: str, data: bytes) -> None:
    """原子方式保存二进制文件：先写临时文件再替换；写不进去时抛出 OSError

    替换是一步完成的：目标位置原来有文件时，要么还是原来那个，要么是完整的新文件。
    """
    tmp_path = f"{path}.tmp"
    try:
        with open(tmp_path, "wb") as f:
            f.write(data)
        os.replace(tmp_path, path)
    except OSError:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        raise


def backup_file(path: str, tz: ZoneInfo) -> str:
    """把文件复制一份留作备份，返回备份文件的路径；复制不了时抛出 OSError

    备份的文件名带上时间，不覆盖以前的备份：连着改两次时，第一次之前的原样还在。
    """
    stamp = datetime.now(tz).strftime("%Y%m%d-%H%M%S")
    backup = f"{path}.{stamp}.bak"
    shutil.copy2(path, backup)
    return backup


def is_image_name(name) -> bool:
    """是不是一个可以当作老婆图片的文件名（可以带目录）

    图片列表来自网络，地址失效或被接管时拿到的可能是报错页或别的网页，
    本地图库里也可能混着说明文件：只认以图片扩展名结尾、不含控制字符和尖括号的名字。
    """
    return (
        isinstance(name, str)
        and 0 < len(name) <= MAX_IMAGE_NAME
        and name.lower().endswith(IMAGE_EXTENSIONS)
        and not any(ch in "<>" or ord(ch) < 32 for ch in name)
        and bool(wife_key(name))
    )


def parse_image_list(text: str) -> tuple[list[str], int]:
    """把图片列表的文本拆成图片标识，返回 (图片标识列表, 被丢弃的非空行数)

    每行一个图片文件名；不像图片文件名的行丢弃，由调用方决定丢得太多时还信不信这份列表。
    """
    names, dropped = [], 0
    for line in text.splitlines():
        name = line.strip()
        if not name:
            continue
        if is_image_name(name):
            names.append(name)
        else:
            dropped += 1
    return names, dropped


def sanitize_group_records(data, desc: str) -> dict:
    """校验 {群: {用户: 记录字典}} 两层嵌套结构，被外部改坏的非法条目记 error 后丢弃

    load_json 只保证顶层是字典；内层结构损坏若不在加载时过滤，
    会在启动清理或命令处理中抛 AttributeError 导致插件加载失败。
    """
    if data is None:
        return {}
    if not isinstance(data, dict):
        logger.error(f"{desc} 不是字典，可能被外部修改，已丢弃")
        return {}
    cleaned = {}
    for gid, grp in data.items():
        if not isinstance(grp, dict):
            logger.error(f"{desc} 中群 {gid} 的数据不是字典，可能被外部修改，已丢弃")
            continue
        for uid, rec in grp.items():
            if not isinstance(rec, dict):
                logger.error(
                    f"{desc} 中群 {gid} 用户 {uid} 的记录不是字典，可能被外部修改，已丢弃"
                )
        cleaned[gid] = {uid: rec for uid, rec in grp.items() if isinstance(rec, dict)}
    return cleaned


def migrate_wife_data(data) -> dict | None:
    """老婆数据统一为 {"img", "date", "owner"} 字典；旧版位置列表自动迁移，无法识别返回 None"""
    if isinstance(data, dict) and "img" in data:
        return data
    if isinstance(data, list) and len(data) >= 3:
        return {"img": data[0], "date": data[1], "owner": data[2]}
    return None


def has_today_wife(cfg: dict, uid: str, today: str) -> bool:
    """判断用户在群配置中是否拥有今天的老婆"""
    wife = cfg.get(uid)
    return isinstance(wife, dict) and wife.get("date") == today


def wife_key(img) -> str:
    """图片标识对应的角色键：去掉目录与扩展名

    同一角色可能有多张图（扩展名不同），图床目录也可能调整，
    图鉴与撞老婆都按角色键判断，而不是按图片路径。
    """
    if not isinstance(img, str):
        return ""
    return os.path.splitext(img)[0].split("/")[-1]


def split_wife_key(key: str) -> tuple[str, str | None]:
    """把角色键拆成 (角色名, 作品来源)，无来源时来源为 None"""
    if "!" in key:
        source, chara = key.split("!", 1)
        return chara, source
    return key, None


def format_wife(key: str) -> str:
    """角色键的展示文本：《作品》角色名"""
    chara, source = split_wife_key(key)
    return f"《{source}》{chara}" if source else chara


def short_date(date: str, today: str) -> str:
    """解锁时间的简短展示：只取日期部分，今年的只显示月-日

    图鉴里的解锁时间是「日期」（旧记录）或「日期T时:分:秒」，显示时都只用日期。
    """
    day = date[:10]
    if len(day) == 10 and day[:4] == today[:4]:
        return day[5:]
    return day


def unlock_stamp(tz: ZoneInfo, today: str) -> str:
    """现在的解锁时间「日期T时:分:秒」，同一天解锁的老婆靠它分出先后

    日期以调用方的 today 为准；处理过程中恰好跨过零点时记为当天最后一秒。
    """
    now = datetime.now(tz)
    if now.date().isoformat() != today:
        return f"{today}T23:59:59"
    return now.strftime("%Y-%m-%dT%H:%M:%S")


def days_between(start, end) -> int | None:
    """两个 ISO 日期相差的天数（end - start），任一无法解析时返回 None"""
    try:
        gap = datetime.fromisoformat(end) - datetime.fromisoformat(start)
    except (TypeError, ValueError):
        return None
    return gap.days


def streak_count(profile, target: str, today: str) -> int:
    """档案主人已连续牛到 target 的次数；换了目标、记录过期或无记录时为 0"""
    streak = profile.get("streak") if isinstance(profile, dict) else None
    if not isinstance(streak, dict) or streak.get("target") != target:
        return 0
    gap = days_between(streak.get("date"), today)
    if gap is None or gap > STREAK_KEEP_DAYS:
        return 0
    return streak.get("count", 0)


def normalize_profile(rec) -> dict | None:
    """校验单个用户的图鉴档案，补全缺失字段并丢弃类型不对的条目；不是字典时返回 None

    档案结构：{"nick": 昵称, "wives": {角色键: 首次解锁时间}, "stats": {统计项: 次数}}
    解锁时间是「日期T时:分:秒」，v2.3.0 之前的记录只有日期。
    另有可选的 "streak": {"target": 用户, "count": 次数, "date": 最近一次日期}，
    记录正在连续牛到的对象，用于成功率递减。
    """
    if not isinstance(rec, dict):
        return None
    nick = rec.get("nick")
    wives = rec.get("wives")
    stats = rec.get("stats")
    profile = {
        "nick": nick if isinstance(nick, str) else "",
        "wives": {
            key: date
            for key, date in (wives.items() if isinstance(wives, dict) else ())
            if key and isinstance(date, str)
        },
        "stats": {
            key: count
            for key, count in (stats.items() if isinstance(stats, dict) else ())
            if isinstance(count, int) and not isinstance(count, bool) and count >= 0
        },
    }
    streak = rec.get("streak")
    if isinstance(streak, dict):
        target, count, when = (streak.get(k) for k in ("target", "count", "date"))
        if (
            isinstance(target, str)
            and target
            and isinstance(count, int)
            and not isinstance(count, bool)
            and count > 0
            and isinstance(when, str)
        ):
            profile["streak"] = {"target": target, "count": count, "date": when}
    return profile


# ==================== 图鉴旧记录的清理 ====================


def normalize_name(text: str) -> str:
    """忽略大小写、全半角和空白之后的名字，用来认出只是换了写法的角色键"""
    return "".join(unicodedata.normalize("NFKC", text).casefold().split())


def plan_gallery_cleanup(profiles: dict, pool_keys) -> dict:
    """对照图片列表找出群图鉴里对不上的旧记录，给出清理方案；不改动 profiles

    图床给图片改名或删图之后，图鉴里按旧名字记下的角色就再也对不上了：
    收集数里多算一位，图片卡片上也只能显示占位格。对每个对不上的角色键，按下面的顺序判断：
    1. 图片列表里有且只有一个「只是写法不同」（大小写、全半角、空格）的键：算作改名；
    2. 它的作品在图片列表里已经一个角色都没有了（整部作品被改了名），
       而列表里有且只有一个角色名相同的键：算作改名。这一条是按角色名猜的，
       不同作品里有同名角色（尤其是单字的名字）时可能认错，所以单独列出来给人核对；
    3. 其余的算作已经从图床删除，记录删掉。作品还在、只是这个角色找不到时归在这里，
       不会去别的作品里找同名角色顶替。

    返回 {
        "total": 图鉴记录总数, "stale": 对不上的记录数, "users": 涉及的人数,
        "rename": {旧键: 新键}, "guessed": [按第 2 条认出的旧键], "remove": [旧键],
        "renamed": 改名的记录数, "renamed_guess": 其中按第 2 条认出的记录数,
        "removed": 删除的记录数,
    }
    """
    pool_keys = set(pool_keys)
    by_name: dict[str, set] = {}
    by_chara: dict[str, set] = {}
    sources = set()
    for key in pool_keys:
        chara, source = split_wife_key(key)
        by_name.setdefault(normalize_name(key), set()).add(key)
        by_chara.setdefault(normalize_name(chara), set()).add(key)
        if source:
            sources.add(normalize_name(source))

    stale = sorted(
        {key for p in profiles.values() for key in p["wives"] if key not in pool_keys}
    )
    rename, guessed, remove = {}, [], []
    for key in stale:
        chara, source = split_wife_key(key)
        candidates = by_name.get(normalize_name(key), ())
        by_guess = False
        if len(candidates) != 1 and not (source and normalize_name(source) in sources):
            candidates = by_chara.get(normalize_name(chara), ())
            by_guess = True
        if len(candidates) == 1:
            rename[key] = next(iter(candidates))
            if by_guess:
                guessed.append(key)
        else:
            remove.append(key)

    guessed_keys = set(guessed)
    renamed = renamed_guess = removed = users = total = 0
    for profile in profiles.values():
        total += len(profile["wives"])
        hit_rename = sum(1 for key in profile["wives"] if key in rename)
        hit_remove = sum(1 for key in profile["wives"] if key not in pool_keys) - hit_rename
        renamed += hit_rename
        renamed_guess += sum(1 for key in profile["wives"] if key in guessed_keys)
        removed += hit_remove
        users += bool(hit_rename or hit_remove)
    return {
        "total": total,
        "stale": renamed + removed,
        "users": users,
        "rename": rename,
        "guessed": guessed,
        "remove": remove,
        "renamed": renamed,
        "renamed_guess": renamed_guess,
        "removed": removed,
    }


def apply_gallery_cleanup(profiles: dict, plan: dict) -> None:
    """按 plan_gallery_cleanup 给出的方案就地修改 profiles

    改名时保留原来的解锁时间；新名字这个人也已经解锁过时，两条并成一条，留较早的时间。
    """
    rename = plan["rename"]
    remove = set(plan["remove"])
    for profile in profiles.values():
        wives = profile["wives"]
        for old in [key for key in wives if key in rename or key in remove]:
            date = wives.pop(old)
            new = rename.get(old)
            if new:
                wives[new] = min(date, wives[new]) if new in wives else date
