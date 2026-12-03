import asyncio
import json
import os
import random
import re
import time
from collections import Counter
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import aiohttp

from astrbot.api import logger, AstrBotConfig
from astrbot.api.star import Star, Context, StarTools
from astrbot.api.event import filter, AstrMessageEvent
from astrbot.api.event.filter import EventMessageType
from astrbot.api.message_components import At, Plain, Image

# IANA 时区数据由 requirements.txt 声明的 tzdata 保证
DEFAULT_TIMEZONE = "Asia/Shanghai"

# 图鉴每页显示的老婆数量
GALLERY_PAGE_SIZE = 20
# 图鉴首页「常遇作品」与群图鉴「收集最多」显示的条目数
GALLERY_TOP_N = 3
# 群图鉴「最近解锁」显示的条目数
GALLERY_RECENT_N = 10
# 综合排行每个榜单显示的人数 / 单独查看某个榜单时显示的人数
RANK_TOP_N = 5
RANK_SINGLE_TOP_N = 10
# 群老婆一览最多显示的行数，避免大群刷屏
GROUP_WIVES_MAX_LINES = 30
# 撞老婆播报中最多列出的群友数量
CLASH_MAX_NAMES = 5
# 连续牛到同一人的记录保留天数：超过这么多天没再牛到对方，成功率恢复
STREAK_KEEP_DAYS = 7

# 排行榜定义：(榜单名, 单独查看时的关键词, 数值单位)
RANK_BOARDS = {
    "gallery": ("📖 图鉴榜", "图鉴", "位"),
    "ntr_ok": ("🐂 牛王榜", "牛王", "次"),
    "ntr_lost": ("😭 苦主榜", "苦主", "次"),
}

# ==================== 通用工具函数 ====================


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

    durable 用于长期累积、丢了无法重建的数据（如图鉴档案），此时：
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
            logger.error(f"读取 JSON 文件失败: {path}")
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
    """ISO 日期的简短展示：今年的只显示月-日"""
    if len(date) == 10 and date[:4] == today[:4]:
        return date[5:]
    return date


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

    档案结构：{"nick": 昵称, "wives": {角色键: 首次解锁日期}, "stats": {统计项: 次数}}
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


# ==================== 主插件类 ====================


class WifePlugin(Star):
    """二次元老婆插件主类"""

    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self._init_config()
        self._init_commands()
        self._init_storage()
        coro = self._daily_cleanup_loop()
        try:
            self._daily_cleanup_task = asyncio.create_task(coro)
        except RuntimeError:
            # 无运行中的事件循环时关闭协程，避免 "coroutine never awaited" 告警
            coro.close()
            self._daily_cleanup_task = None

    def _init_config(self):
        """初始化配置参数（带默认值兜底，避免配置缺项导致加载失败）"""
        self.tz = self._resolve_timezone()
        self.admins = self.config.get("admins", [])
        self.need_prefix = self.config.get("need_prefix", False)
        self.ntr_max = self.config.get("ntr_max", 3)
        self.ntr_possibility = self.config.get("ntr_possibility", 0.20)
        # 对同一人每连续牛成功一次，成功率降低的比例；0 表示不递减
        self.ntr_streak_penalty = self._conf_float("ntr_streak_penalty", 0.5, 0.0, 1.0)
        # 复仇成功率 = 牛老婆成功率 × 该倍率；0 表示关闭复仇
        self.revenge_multiplier = self._conf_float("revenge_multiplier", 2.0, 0.0)
        self.change_max_per_day = self.config.get("change_max_per_day", 3)
        self.swap_max_per_day = self.config.get("swap_max_per_day", 2)
        self.reset_max_uses_per_day = self.config.get("reset_max_uses_per_day", 3)
        self.reset_success_rate = self.config.get("reset_success_rate", 0.30)
        self.reset_mute_duration = self.config.get("reset_mute_duration", 300)
        self.clash_notice = bool(self.config.get("clash_notice", True))
        base_url = (
            self.config.get("image_base_url")
            or "https://cdn.jsdmirror.com/gh/monbed/wife@main"
        )
        self.image_base_url = base_url.rstrip("/") + "/"
        self.image_list_url = (
            self.config.get("image_list_url") or "https://animewife.dpdns.org/list.txt"
        )

    def _conf_float(
        self, key: str, default: float, low: float, high: float | None = None
    ) -> float:
        """读取数值型配置并限制在 [low, high] 内，类型不对或不是有效数字时用默认值"""
        value = self.config.get(key, default)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            try:
                value = float(value)
            except (TypeError, ValueError):
                value = default
        if value != value:  # NaN
            value = default
        value = max(low, value)
        return value if high is None else min(high, value)

    def _resolve_timezone(self) -> ZoneInfo:
        """读取 AstrBot 全局时区配置（WebUI 系统设置 timezone），缺失或无效时回退默认值"""
        tz_name = self.context.get_config().get("timezone")
        if not tz_name:
            return ZoneInfo(DEFAULT_TIMEZONE)
        try:
            return ZoneInfo(str(tz_name))
        except Exception:
            logger.error(
                f"AstrBot 全局时区配置无效: {tz_name!r}，已回退 {DEFAULT_TIMEZONE}"
            )
            return ZoneInfo(DEFAULT_TIMEZONE)

    def _init_commands(self):
        """初始化命令映射表"""
        self.commands = {
            "老婆帮助": self.wife_help,
            "抽老婆": self.animewife,
            "查老婆": self.search_wife,
            "群老婆": self.group_wives,
            "老婆图鉴": self.wife_gallery,
            "群老婆图鉴": self.group_gallery,
            "老婆排行": self.wife_rank,
            "牛老婆": self.ntr_wife,
            "复仇": self.revenge_wife,
            "重置牛": self.reset_ntr,
            "切换ntr开关状态": self.switch_ntr,
            "切换NTR开关状态": self.switch_ntr,
            "换老婆": self.change_wife,
            "重置换": self.reset_change_wife,
            "交换老婆": self.swap_wife,
            "同意交换": self.agree_swap_wife,
            "拒绝交换": self.reject_swap_wife,
            "查看交换请求": self.view_swap_requests,
        }
        # 按命令名长度降序排列，匹配时避免较短的命令意外截胡更长的命令
        self._command_names = sorted(self.commands, key=len, reverse=True)

    def _init_storage(self):
        """初始化数据目录并加载持久化数据"""
        plugin_dir = StarTools.get_data_dir("astrbot_plugin_animewifex")
        self.config_dir = os.path.join(plugin_dir, "config")
        self.img_dir = os.path.join(plugin_dir, "img", "wife")
        # 图鉴与统计档案按群分文件长期保存，与每日数据分开存放
        self.profile_dir = os.path.join(plugin_dir, "profile")
        os.makedirs(self.config_dir, exist_ok=True)
        os.makedirs(self.img_dir, exist_ok=True)
        os.makedirs(self.profile_dir, exist_ok=True)

        self.records_file = os.path.join(self.config_dir, "records.json")
        self.swap_requests_file = os.path.join(self.config_dir, "swap_requests.json")
        self.ntr_status_file = os.path.join(self.config_dir, "ntr_status.json")
        self.wife_list_cache_file = os.path.join(self.config_dir, "wife_list_cache.txt")

        # 群组级状态锁：保护该群的配置、各类次数记录与交换请求
        self.group_locks = {}

        raw = load_json(self.records_file)
        # ntr=牛老婆次数 change=换老婆次数 reset=重置机会次数 swap=交换请求次数
        # revenge=当天可复仇的对象 {被牛者: {"date", "from": {牛走老婆的人: 被牛走的角色键}}}
        self.records = {
            key: sanitize_group_records(raw.get(key), f"records.json[{key}]")
            for key in ("ntr", "change", "reset", "swap", "revenge")
        }
        # 启动阶段尚无并发，清理无需加锁；校验丢弃过非法条目时同样需要落盘
        today = get_today(self.tz)
        changed = any(self.records[key] != raw.get(key, {}) for key in self.records)
        for gid in {gid for recs in self.records.values() for gid in recs}:
            changed |= self._prune_group_records(gid, today)
        if changed:
            self.save_records()
        self.swap_requests = self._load_swap_requests()
        self.ntr_statuses = load_json(self.ntr_status_file)

    # ==================== 并发与持久化 ====================

    def get_group_lock(self, group_id: str) -> asyncio.Lock:
        """获取或创建群组级状态锁"""
        if group_id not in self.group_locks:
            self.group_locks[group_id] = asyncio.Lock()
        return self.group_locks[group_id]

    def save_records(self):
        save_json(self.records_file, self.records)

    def _prune_group_records(self, gid: str, today: str) -> bool:
        """删除某群各类别中日期不是今天的次数记录，群内清空后移除该群条目，返回是否有变动

        处理协程可能在群锁内持有群记录字典的引用跨越 await 点，
        运行期调用必须先持有该群的锁，避免删除群条目后协程写入悬空字典。
        """
        changed = False
        for recs in self.records.values():
            grp = recs.get(gid)
            if grp is None:
                continue
            stale = [uid for uid, rec in grp.items() if rec.get("date") != today]
            for uid in stale:
                del grp[uid]
            if stale or not grp:
                changed = True
            if not grp:
                del recs[gid]
        return changed

    def _load_swap_requests(self) -> dict:
        """加载交换请求，过滤结构非法的条目并清理过期数据"""
        raw = load_json(self.swap_requests_file)
        sanitized = sanitize_group_records(raw, "swap_requests.json")
        today = get_today(self.tz)
        cleaned = {}
        for gid, reqs in sanitized.items():
            valid = {uid: rec for uid, rec in reqs.items() if rec.get("date") == today}
            if valid:
                cleaned[gid] = valid
        if raw != cleaned:
            save_json(self.swap_requests_file, cleaned)
        return cleaned

    def save_swap_requests(self):
        save_json(self.swap_requests_file, self.swap_requests)

    def save_ntr_statuses(self):
        save_json(self.ntr_status_file, self.ntr_statuses)

    def load_group_config(self, group_id: str) -> dict:
        """加载群组配置，旧版列表格式的老婆数据自动迁移为字典，无法识别的条目丢弃"""
        raw = load_json(os.path.join(self.config_dir, f"{group_id}.json"))
        cfg = {}
        for uid, data in raw.items():
            wife = migrate_wife_data(data)
            if wife is not None:
                cfg[uid] = wife
        return cfg

    def save_group_config(self, group_id: str, cfg: dict):
        save_json(os.path.join(self.config_dir, f"{group_id}.json"), cfg)

    # ==================== 图鉴档案 ====================

    def load_group_profiles(self, group_id: str, strict: bool = False) -> dict:
        """加载群图鉴档案 {用户: 档案}，结构非法的条目记 error 后丢弃

        文件存在但暂时读不出来时：只读场景返回空档案；strict 为 True（写入前的加载）
        则抛出 OSError，避免把空档案保存回去、覆盖掉全群已有的图鉴。
        """
        path = os.path.join(self.profile_dir, f"{group_id}.json")
        try:
            raw = load_json(path, durable=True)
        except OSError:
            if strict:
                raise
            return {}
        profiles = {}
        for uid, rec in raw.items():
            profile = normalize_profile(rec)
            if profile is None:
                logger.error(
                    f"群 {group_id} 用户 {uid} 的图鉴档案不是字典，可能被外部修改，已丢弃"
                )
                continue
            profiles[uid] = profile
        return profiles

    def save_group_profiles(self, group_id: str, profiles: dict):
        path = os.path.join(self.profile_dir, f"{group_id}.json")
        save_json(path, profiles, compact=True)

    @staticmethod
    def _touch_profile(profiles: dict, uid: str, nick) -> dict:
        """取出（没有则新建）用户档案，并顺手更新昵称"""
        profile = profiles.setdefault(uid, {"nick": "", "wives": {}, "stats": {}})
        if nick and isinstance(nick, str):
            profile["nick"] = nick
        return profile

    def _record_profile_events(
        self,
        gid: str,
        today: str,
        unlocks=(),
        stats=(),
        streak=None,
        end_streak=None,
    ) -> dict[str, int]:
        """把解锁与统计写入群图鉴档案（需在群锁内调用）

        unlocks: [(用户, 昵称, 图片标识)]，首次获得的角色记入图鉴
        stats:   [(用户, 昵称, 统计项)]，对应统计项加一
        streak:  (用户, 对象)，用户又牛到了对象一次，连续次数加一（换了对象则从 1 重计）
        end_streak: (用户, 对象)，用户对该对象的连续记录作废
        返回 {本次有新解锁的用户: 解锁后的收集数}。
        档案只是附加记录，读写失败时记日志并返回空结果，不影响抽老婆等主流程。
        """
        try:
            profiles = self.load_group_profiles(gid, strict=True)
            unlocked = {}
            for uid, nick, img in unlocks:
                profile = self._touch_profile(profiles, uid, nick)
                key = wife_key(img)
                if key and key not in profile["wives"]:
                    profile["wives"][key] = today
                    unlocked[uid] = len(profile["wives"])
            for uid, nick, stat in stats:
                profile = self._touch_profile(profiles, uid, nick)
                profile["stats"][stat] = profile["stats"].get(stat, 0) + 1
            if streak:
                uid, target = streak
                profile = self._touch_profile(profiles, uid, None)
                profile["streak"] = {
                    "target": target,
                    "count": streak_count(profile, target, today) + 1,
                    "date": today,
                }
            if end_streak:
                uid, target = end_streak
                profile = profiles.get(uid)
                if profile and profile.get("streak", {}).get("target") == target:
                    del profile["streak"]
            self.save_group_profiles(gid, profiles)
            return unlocked
        except Exception:
            logger.error(f"更新群 {gid} 的图鉴档案失败，本次记录已跳过", exc_info=True)
            return {}

    def _clash_note(self, cfg: dict, uid: str, img: str, today: str) -> str | None:
        """撞老婆检测：今天有其他群友拥有同一角色时返回播报文本，否则返回 None"""
        if not self.clash_notice:
            return None
        key = wife_key(img)
        if not key:
            return None
        names = [
            str(wife.get("owner") or "神秘群友")
            for other, wife in cfg.items()
            if other != uid
            and has_today_wife(cfg, other, today)
            and wife_key(wife.get("img")) == key
        ]
        if not names:
            return None
        shown = "、".join(names[:CLASH_MAX_NAMES])
        if len(names) > CLASH_MAX_NAMES:
            shown += f" 等{len(names)}人"
        chara = split_wife_key(key)[0]
        return f"💥 撞老婆啦！{shown} 今天的老婆也是{chara}，要不要比比谁更爱她？"

    def _new_wife_notes(
        self, gid: str, cfg: dict, uid: str, nick: str, img: str, today: str
    ) -> list[str]:
        """抽到或换到新老婆后的附加处理（需在群锁内调用）

        记入图鉴并检测撞老婆，返回要追加到老婆消息里的提示行。
        """
        notes = []
        unlocked = self._record_profile_events(gid, today, unlocks=[(uid, nick, img)])
        if uid in unlocked:
            notes.append(f"🆕 新老婆！图鉴已收集 {unlocked[uid]} 位~")
        clash = self._clash_note(cfg, uid, img, today)
        if clash:
            notes.append(clash)
        return notes

    # ==================== 目标解析 ====================

    def parse_at_target(self, event: AstrMessageEvent) -> str | None:
        """解析消息中的@目标用户

        跳过所有指向机器人自身的 At，返回第一个有效的目标用户 QQ 号；未找到时返回 None
        """
        if not event.message_obj or not hasattr(event.message_obj, "message"):
            return None
        self_id = str(event.get_self_id())
        for comp in event.message_obj.message:
            if isinstance(comp, At) and str(comp.qq) != self_id:
                return str(comp.qq)
        return None

    def parse_target(self, event: AstrMessageEvent) -> str | None:
        """解析命令目标用户"""
        target = self.parse_at_target(event)
        if target:
            return target

        msg = event.message_str.strip()
        if msg.startswith("牛老婆") or msg.startswith("查老婆"):
            parts = msg.split(maxsplit=1)
            if len(parts) > 1:
                name = parts[1]
                group_id = str(event.message_obj.group_id)
                cfg = self.load_group_config(group_id)
                for uid, wife in cfg.items():
                    if wife.get("owner") == name:
                        return uid
        return None

    def _command_arg(self, event: AstrMessageEvent, command: str) -> str:
        """取命令名之后的文字参数，并去掉 @ 产生的文本

        aiocqhttp 会把「@昵称(QQ号)」拼进 message_str，其中的数字不能当作参数。
        """
        text = event.message_str
        for comp in getattr(event.message_obj, "message", None) or []:
            if isinstance(comp, At):
                name = getattr(comp, "name", "") or ""
                text = text.replace(f"@{name}({comp.qq})", " ")
        text = text.strip()
        if text.startswith(command):
            text = text[len(command) :].strip()
        return text

    @staticmethod
    def _plain(result):
        """让结果按原样发送，不交给全局「文本转图像」处理

        开启文本转图像后，超过字数阈值的消息会被整条替换成一张渲染图：
        带图片的消息会丢掉图片，多行列表会被 Markdown 合并成一段。
        """
        use_t2i = getattr(result, "use_t2i", None)
        if callable(use_t2i):
            use_t2i(False)
        return result

    # ==================== 消息处理 ====================

    @filter.event_message_type(EventMessageType.GROUP_MESSAGE)
    async def on_all_messages(self, event: AstrMessageEvent):
        """消息分发处理（仅群聊监听）"""
        if not event.message_obj or not hasattr(event.message_obj, "group_id"):
            return

        if self.need_prefix and not event.is_at_or_wake_command:
            return

        text = event.message_str.strip()
        for cmd in self._command_names:
            if text.startswith(cmd):
                async for res in self.commands[cmd](event):
                    yield res
                break

    # ==================== 抽老婆与查询 ====================

    async def animewife(self, event: AstrMessageEvent):
        """抽老婆"""
        gid = str(event.message_obj.group_id)
        uid = str(event.get_sender_id())
        nick = event.get_sender_name()
        today = get_today(self.tz)

        notes = []
        async with self.get_group_lock(gid):
            cfg = self.load_group_config(gid)

            if not has_today_wife(cfg, uid, today):
                img = await self._fetch_wife_image()
                if img:
                    cfg[uid] = {"img": img, "date": today, "owner": nick}
                    self.save_group_config(gid, cfg)
                    notes = self._new_wife_notes(gid, cfg, uid, nick, img, today)
            else:
                img = cfg[uid]["img"]

        if not img:
            yield event.plain_result("抱歉，今天的老婆获取失败了，请稍后再试~")
            return
        yield self._plain(
            event.chain_result(self._build_wife_message(img, nick, notes))
        )

    async def search_wife(self, event: AstrMessageEvent):
        """查老婆"""
        gid = str(event.message_obj.group_id)
        tid = self.parse_target(event) or str(event.get_sender_id())
        today = get_today(self.tz)

        cfg = self.load_group_config(gid)

        if not has_today_wife(cfg, tid, today):
            yield event.plain_result("没有发现老婆的踪迹，快去抽一个试试吧~")
            return

        img = cfg[tid]["img"]
        owner = cfg[tid].get("owner", "未知用户")
        chara, source = self._parse_wife_name(img)
        if source:
            text = f"{owner}的老婆是来自《{source}》的{chara}，羡慕吗？"
        else:
            text = f"{owner}的老婆是{chara}，羡慕吗？"
        yield self._plain(event.chain_result(self._build_chain(text, img)))

    async def _load_wife_pool(self, refresh: bool = True) -> list[str]:
        """获取可抽取的图片标识列表，依次尝试：本地图库 → 有效缓存 → 网络列表 → 过期缓存兜底

        refresh 为 False 时不发起网络请求，有缓存就直接用（即使已过期），
        供图鉴统计总数等只读场景使用，避免为显示一个数字等待网络。
        """
        try:
            with os.scandir(self.img_dir) as entries:
                local_imgs = [e.name for e in entries if e.is_file()]
            if local_imgs:
                return local_imgs
        except OSError:
            pass

        cached_lines = []
        cache_expired = True
        if os.path.exists(self.wife_list_cache_file):
            try:
                cache_expired = (
                    time.time() - os.path.getmtime(self.wife_list_cache_file)
                ) >= 3600
                with open(self.wife_list_cache_file, "r", encoding="utf-8") as f:
                    cached_lines = [
                        s for s in (line.strip() for line in f.read().splitlines()) if s
                    ]
            except (OSError, UnicodeDecodeError):
                pass

        if not refresh or (not cache_expired and cached_lines):
            return cached_lines

        try:
            timeout = aiohttp.ClientTimeout(total=10)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(self.image_list_url) as resp:
                    if resp.status == 200:
                        text = await resp.text()
                        lines = [
                            s for s in (line.strip() for line in text.splitlines()) if s
                        ]
                        if lines:
                            # 缓存写入失败不影响本次结果
                            try:
                                with open(
                                    self.wife_list_cache_file, "w", encoding="utf-8"
                                ) as f:
                                    f.write("\n".join(lines))
                            except OSError:
                                pass
                            return lines
        except Exception:
            pass

        return cached_lines

    async def _fetch_wife_image(self) -> str | None:
        """从图片池中随机抽取一张老婆图片，图片池为空时返回 None"""
        pool = await self._load_wife_pool()
        return random.choice(pool) if pool else None

    async def _wife_pool_size(self) -> int:
        """图片池中的角色总数（按角色键去重），拿不到列表时返回 0"""
        pool = await self._load_wife_pool(refresh=False)
        return len({wife_key(img) for img in pool} - {""})

    def _parse_wife_name(self, img: str) -> tuple[str, str | None]:
        """从图片标识解析出 (角色名, 作品来源)，无来源时来源为 None"""
        return split_wife_key(wife_key(img))

    def _build_image_component(self, img: str):
        """根据图片标识构建图片消息组件（本地优先，回退到 URL），失败返回 None"""
        try:
            # 图片标识来自远程列表，本地读取前校验路径未逃逸出图库目录
            base = os.path.abspath(self.img_dir)
            path = os.path.abspath(os.path.join(base, img))
            if os.path.commonpath([base, path]) == base and os.path.exists(path):
                return Image.fromFileSystem(path)
            return Image.fromURL(self.image_base_url + img)
        except Exception:
            return None

    def _build_chain(self, text: str, img: str) -> list:
        """构建「文字 + 图片」消息链，图片组件构建失败时仅保留文字"""
        chain = [Plain(text)]
        img_comp = self._build_image_component(img)
        if img_comp is not None:
            chain.append(img_comp)
        return chain

    def _build_wife_message(self, img: str, nick: str, notes=None) -> list:
        """构建「你今天的老婆是…」消息链，notes 为追加在正文后的提示行"""
        chara, source = self._parse_wife_name(img)
        if source:
            text = f"{nick}，你今天的老婆是来自《{source}》的{chara}，请好好珍惜哦~"
        else:
            text = f"{nick}，你今天的老婆是{chara}，请好好珍惜哦~"
        if notes:
            text = "\n".join([text, *notes])
        return self._build_chain(text, img)

    # ==================== 群老婆一览、图鉴与排行 ====================

    async def group_wives(self, event: AstrMessageEvent):
        """群老婆一览：列出今天群里所有人的老婆"""
        gid = str(event.message_obj.group_id)
        today = get_today(self.tz)
        cfg = self.load_group_config(gid)

        owners_by_wife = {}
        for uid, wife in cfg.items():
            if not has_today_wife(cfg, uid, today):
                continue
            key = wife_key(wife.get("img"))
            if key:
                owner = str(wife.get("owner") or "神秘群友")
                owners_by_wife.setdefault(key, []).append(owner)

        if not owners_by_wife:
            yield event.plain_result("今天群里还没有人抽老婆，快来抢第一个吧~")
            return

        # 撞老婆的排在前面，其余保持原有顺序
        items = sorted(owners_by_wife.items(), key=lambda kv: -len(kv[1]))
        total = sum(len(owners) for owners in owners_by_wife.values())
        lines = [f"【今日群老婆】共 {total} 人"]
        for key, owners in items[:GROUP_WIVES_MAX_LINES]:
            mark = "💥 " if len(owners) > 1 else ""
            lines.append(f"{mark}{'、'.join(owners)}：{format_wife(key)}")
        if len(items) > GROUP_WIVES_MAX_LINES:
            rest = len(items) - GROUP_WIVES_MAX_LINES
            lines.append(f"……还有 {rest} 位老婆没有列出")
        yield self._plain(event.plain_result("\n".join(lines)))

    @staticmethod
    def _progress_text(label: str, count: int, total: int) -> str:
        """收集进度文本；拿不到角色总数时只显示已收集数"""
        if total <= 0:
            return f"{label} {count} 位"
        percent = min(100.0, count / total * 100)
        return f"{label} {count} / {total} 位（{percent:.1f}%）"

    @staticmethod
    def _top_sources_text(keys) -> str | None:
        """统计角色键中出现最多的作品；没有重复出现的作品时返回 None"""
        counter = Counter(
            source for source in (split_wife_key(key)[1] for key in keys) if source
        )
        top = counter.most_common(GALLERY_TOP_N)
        if not top or top[0][1] < 2:
            return None
        return "常遇作品：" + "、".join(f"{source}×{n}" for source, n in top)

    async def wife_gallery(self, event: AstrMessageEvent):
        """老婆图鉴：查看自己或 @用户 已解锁的老婆"""
        gid = str(event.message_obj.group_id)
        uid = str(event.get_sender_id())
        tid = self.parse_at_target(event) or uid
        today = get_today(self.tz)

        profile = self.load_group_profiles(gid).get(tid)
        if not profile or not profile["wives"]:
            yield event.plain_result(
                "你的图鉴还是空的，快去抽老婆解锁吧~"
                if tid == uid
                else "对方的图鉴还是空的哦~"
            )
            return

        if tid == uid:
            name = event.get_sender_name() or profile["nick"] or "你"
        else:
            name = profile["nick"] or "对方"
        # 最近解锁的排在前面
        wives = sorted(
            profile["wives"].items(), key=lambda kv: (kv[1], kv[0]), reverse=True
        )
        pages = (len(wives) - 1) // GALLERY_PAGE_SIZE + 1
        # 页码只认独立的一段（「2」「第2页」），不从昵称等文字里抠数字；
        # 限制位数，避免超长数字串触发整数转换上限
        page = 1
        for token in self._command_arg(event, "老婆图鉴").split():
            match = re.fullmatch(r"第?(\d{1,6})页?", token)
            if match:
                page = min(max(int(match.group(1)), 1), pages)
                break

        total = await self._wife_pool_size()
        lines = [
            f"【{name}的老婆图鉴】",
            self._progress_text("已收集", len(wives), total),
        ]
        ntr_ok = profile["stats"].get("ntr_ok", 0)
        ntr_lost = profile["stats"].get("ntr_lost", 0)
        if ntr_ok or ntr_lost:
            battle = f"牛到 {ntr_ok} 次 · 被牛 {ntr_lost} 次"
            revenge_ok = profile["stats"].get("revenge_ok", 0)
            if revenge_ok:
                battle += f" · 复仇成功 {revenge_ok} 次"
            lines.append(battle)
        if page == 1:
            top_sources = self._top_sources_text(profile["wives"])
            if top_sources:
                lines.append(top_sources)
        if pages > 1:
            lines.append(f"—— 第 {page}/{pages} 页 ——")
        start = (page - 1) * GALLERY_PAGE_SIZE
        for key, date in wives[start : start + GALLERY_PAGE_SIZE]:
            lines.append(f"{short_date(date, today)} {format_wife(key)}")
        if page < pages:
            lines.append(f"发送「老婆图鉴 {page + 1}」查看下一页")
        yield self._plain(event.plain_result("\n".join(lines)))

    async def group_gallery(self, event: AstrMessageEvent):
        """群老婆图鉴：全群合计的收集进度"""
        gid = str(event.message_obj.group_id)
        today = get_today(self.tz)
        profiles = self.load_group_profiles(gid)

        # 每个角色在本群最早的解锁记录：{角色键: (日期, 解锁者)}
        first_unlock = {}
        for uid, profile in profiles.items():
            for key, date in profile["wives"].items():
                current = first_unlock.get(key)
                if current is None or date < current[0]:
                    first_unlock[key] = (date, profile["nick"] or uid)

        if not first_unlock:
            yield event.plain_result("本群图鉴还是空的，快去抽老婆解锁吧~")
            return

        collectors = sorted(
            (
                (profile["nick"] or uid, len(profile["wives"]))
                for uid, profile in profiles.items()
                if profile["wives"]
            ),
            key=lambda item: -item[1],
        )
        total = await self._wife_pool_size()
        lines = [
            "【本群老婆图鉴】",
            self._progress_text("全群已收集", len(first_unlock), total)
            + f"，{len(collectors)} 人参与",
            "收集最多："
            + "、".join(f"{name}（{n}）" for name, n in collectors[:GALLERY_TOP_N]),
        ]
        top_sources = self._top_sources_text(first_unlock)
        if top_sources:
            lines.append(top_sources)
        lines.append("最近解锁：")
        recent = sorted(
            first_unlock.items(), key=lambda kv: (kv[1][0], kv[0]), reverse=True
        )
        for key, (date, name) in recent[:GALLERY_RECENT_N]:
            lines.append(f"{short_date(date, today)} {format_wife(key)} — {name}")
        yield self._plain(event.plain_result("\n".join(lines)))

    @staticmethod
    def _rank(profiles: dict, board: str) -> list[tuple[str, int]]:
        """计算某个榜单的排名 [(昵称, 数值)]，数值为 0 的不上榜"""
        ranking = []
        for uid, profile in profiles.items():
            if board == "gallery":
                value = len(profile["wives"])
            else:
                value = profile["stats"].get(board, 0)
            if value > 0:
                ranking.append((profile["nick"] or uid, value))
        ranking.sort(key=lambda item: -item[1])
        return ranking

    async def wife_rank(self, event: AstrMessageEvent):
        """老婆排行：图鉴榜、牛王榜、苦主榜；带榜单名时只看该榜"""
        gid = str(event.message_obj.group_id)
        profiles = self.load_group_profiles(gid)

        arg = self._command_arg(event, "老婆排行")
        selected = [
            board for board, (_, keyword, _) in RANK_BOARDS.items() if keyword in arg
        ]
        boards = selected or list(RANK_BOARDS)
        top_n = RANK_SINGLE_TOP_N if len(boards) == 1 else RANK_TOP_N

        lines = ["【本群老婆排行】"]
        has_data = False
        for board in boards:
            title, _, unit = RANK_BOARDS[board]
            ranking = self._rank(profiles, board)[:top_n]
            lines.append(title)
            if not ranking:
                lines.append("暂无数据")
                continue
            has_data = True
            for index, (name, value) in enumerate(ranking, 1):
                lines.append(f"{index}. {name} — {value} {unit}")

        if not has_data and not selected:
            yield event.plain_result("本群还没有排行数据，快去抽老婆吧~")
            return
        yield self._plain(event.plain_result("\n".join(lines)))

    # ==================== 帮助命令 ====================

    async def wife_help(self, event: AstrMessageEvent):
        """显示帮助信息"""
        help_text = """
【基础命令】
• 抽老婆 - 每天抽取一个二次元老婆
• 查老婆 [@用户] - 查看别人的老婆
• 群老婆 - 查看今天群里所有人的老婆

【图鉴与排行】
• 老婆图鉴 [@用户] [页码] - 查看已解锁的老婆
• 群老婆图鉴 - 查看全群的收集进度
• 老婆排行 [图鉴/牛王/苦主] - 查看本群排行榜

【牛老婆功能】(概率较低😭)
• 牛老婆 [@用户] - 有概率抢走别人的老婆
• 复仇 [@用户] - 老婆被牛走后，当天可反击一次
• 重置牛 [@用户] - 重置牛的次数(失败会禁言)

【换老婆功能】
• 换老婆 - 丢弃当前老婆换新的
• 重置换 [@用户] - 重置换老婆的次数(失败会禁言)

【交换功能】
• 交换老婆 [@用户] - 向别人发起老婆交换请求
• 同意交换 [@发起者] - 同意交换请求
• 拒绝交换 [@发起者] - 拒绝交换请求
• 查看交换请求 - 查看当前的交换请求

【管理员命令】
• 切换ntr开关状态 - 开启/关闭NTR功能

💡 提示：部分命令有每日使用次数限制
"""
        yield self._plain(event.plain_result(help_text.strip()))

    # ==================== 牛老婆相关 ====================

    async def ntr_wife(self, event: AstrMessageEvent):
        """牛老婆"""
        gid = str(event.message_obj.group_id)
        uid = str(event.get_sender_id())
        nick = event.get_sender_name()
        today = get_today(self.tz)

        tid = self.parse_target(event)

        # 锁内只收集回复、出锁后统一发送，避免持锁等待消息发送
        replies = []
        async with self.get_group_lock(gid):
            grp = self.records["ntr"].setdefault(gid, {})
            rec = grp.get(uid, {"date": today, "count": 0})
            if rec["date"] != today:
                rec = {"date": today, "count": 0}

            cfg = self.load_group_config(gid)
            if not self.ntr_statuses.get(gid, True):
                replies.append(
                    event.plain_result("牛老婆功能还没开启哦，请联系管理员开启~")
                )
            elif not tid or tid == uid:
                msg = (
                    "请@你想牛的对象，或输入完整的昵称哦~"
                    if not tid
                    else "不能牛自己呀，换个人试试吧~"
                )
                replies.append(event.plain_result(f"{nick}，{msg}"))
            elif rec["count"] >= self.ntr_max:
                replies.append(
                    event.plain_result(
                        f"{nick}，你今天已经牛了{self.ntr_max}次啦，明天再来吧~"
                    )
                )
            elif not has_today_wife(cfg, tid, today):
                replies.append(event.plain_result("对方今天还没有老婆可牛哦~"))
            else:
                rec["count"] += 1
                grp[uid] = rec
                self.save_records()

                # 连续牛到同一个人时成功率逐次降低，避免盯着一个人牛
                streak = 0
                if self.ntr_streak_penalty > 0:
                    streak = streak_count(
                        self.load_group_profiles(gid).get(uid), tid, today
                    )
                chance = self.ntr_possibility * (1 - self.ntr_streak_penalty) ** streak

                if random.random() < chance:
                    img = cfg[tid]["img"]
                    victim_nick = cfg[tid].get("owner")
                    cfg[uid] = {"img": img, "date": today, "owner": nick}
                    del cfg[tid]
                    self.save_group_config(gid, cfg)
                    cancel_msg = self.cancel_swap_on_wife_change(gid, [uid, tid])
                    # 牛到的老婆记入图鉴，双方的战绩记入排行统计
                    unlocked = self._record_profile_events(
                        gid,
                        today,
                        unlocks=[(uid, nick, img)],
                        stats=[(uid, nick, "ntr_ok"), (tid, victim_nick, "ntr_lost")],
                        streak=(uid, tid),
                    )
                    notes = (
                        [f"🆕 新老婆！图鉴已收集 {unlocked[uid]} 位~"]
                        if uid in unlocked
                        else []
                    )

                    text = f"{nick}，牛老婆成功！老婆已归你所有，恭喜恭喜~"
                    if self.ntr_streak_penalty > 0:
                        text += (
                            f"\n你已连续 {streak + 1} 次牛到对方，成功率还会继续降低~"
                            if streak
                            else "\n下次再牛同一个人，成功率会降低哦~"
                        )
                    success = [Plain(text)]
                    if self.revenge_multiplier > 0:
                        # 记下这笔账：被牛的人今天可以找回来一次
                        self._add_revenge(gid, tid, uid, wife_key(img), today)
                        success = [
                            Plain(text + "\n"),
                            At(qq=tid),
                            Plain(" 你的老婆被牛走了！今天内发送「复仇」可以反击一次~"),
                        ]
                    replies.append(self._plain(event.chain_result(success)))
                    if cancel_msg:
                        replies.append(event.plain_result(cancel_msg))
                    replies.append(
                        self._plain(
                            event.chain_result(
                                self._build_wife_message(img, nick, notes)
                            )
                        )
                    )
                else:
                    remaining = self.ntr_max - rec["count"]
                    fail = f"{nick}，很遗憾，牛失败了！你今天还可以再试{remaining}次~"
                    if streak:
                        fail += f"\n（你已连续 {streak} 次牛到对方，成功率降低了，换个人试试吧）"
                    replies.append(event.plain_result(fail))

        for reply in replies:
            yield reply

    def _add_revenge(self, gid: str, victim: str, robber: str, key: str, today: str):
        """记录一次可复仇的机会并落盘（需在群锁内调用）"""
        grp = self.records["revenge"].setdefault(gid, {})
        rec = grp.get(victim)
        if not rec or rec.get("date") != today or not isinstance(rec.get("from"), dict):
            rec = {"date": today, "from": {}}
        # 先删再加，保证最近一次牛走老婆的人排在最后
        rec["from"].pop(robber, None)
        rec["from"][robber] = key
        grp[victim] = rec
        self.save_records()

    async def revenge_wife(self, event: AstrMessageEvent):
        """复仇：对今天牛走自己老婆的人反击一次，成功率加倍，不消耗牛老婆次数"""
        # 「复仇」是常用词的开头（如「复仇者联盟」），只响应单独的指令，避免闲聊误触发
        if self._command_arg(event, "复仇"):
            return

        gid = str(event.message_obj.group_id)
        uid = str(event.get_sender_id())
        nick = event.get_sender_name()
        today = get_today(self.tz)
        picked = self.parse_at_target(event)

        replies = []
        async with self.get_group_lock(gid):
            grp = self.records["revenge"].get(gid, {})
            rec = grp.get(uid)
            foes = rec.get("from") if rec and rec.get("date") == today else None
            if not isinstance(foes, dict):
                foes = {}
            # 不 @ 时默认找最近一次牛走老婆的人
            tid = picked or next(reversed(foes), None)
            cfg = self.load_group_config(gid)

            if self.revenge_multiplier <= 0:
                replies.append(event.plain_result("复仇功能没有开启哦~"))
            elif not self.ntr_statuses.get(gid, True):
                replies.append(
                    event.plain_result("牛老婆功能还没开启哦，请联系管理员开启~")
                )
            elif not foes:
                replies.append(
                    event.plain_result(f"{nick}，今天没有人牛走你的老婆，无仇可报哦~")
                )
            elif tid not in foes:
                replies.append(
                    event.plain_result(
                        f"{nick}，对方今天没有牛走过你的老婆，"
                        "直接发送「复仇」就能找到仇人哦~"
                    )
                )
            elif not has_today_wife(cfg, tid, today):
                # 对方手里没有老婆时不消耗机会
                replies.append(
                    event.plain_result(
                        f"{nick}，对方现在没有老婆，这笔账先记着，等 TA 有老婆了再来~"
                    )
                )
            else:
                # 每笔账只能复仇一次，成败都销账
                stolen_key = foes.pop(tid)
                if not foes:
                    del grp[uid]
                self.save_records()

                chance = min(1.0, self.ntr_possibility * self.revenge_multiplier)
                if random.random() < chance:
                    img = cfg[tid]["img"]
                    foe_nick = cfg[tid].get("owner")
                    cfg[uid] = {"img": img, "date": today, "owner": nick}
                    del cfg[tid]
                    self.save_group_config(gid, cfg)
                    cancel_msg = self.cancel_swap_on_wife_change(gid, [uid, tid])
                    # 复仇成功同样计入牛王榜与苦主榜；对方对自己的连续记录作废
                    unlocked = self._record_profile_events(
                        gid,
                        today,
                        unlocks=[(uid, nick, img)],
                        stats=[
                            (uid, nick, "ntr_ok"),
                            (uid, nick, "revenge_ok"),
                            (tid, foe_nick, "ntr_lost"),
                        ],
                        end_streak=(tid, uid),
                    )
                    notes = (
                        [f"🆕 新老婆！图鉴已收集 {unlocked[uid]} 位~"]
                        if uid in unlocked
                        else []
                    )
                    outcome = (
                        "老婆夺回来啦"
                        if stolen_key and wife_key(img) == stolen_key
                        else "对方现在的老婆归你了"
                    )
                    replies.append(
                        event.plain_result(f"{nick}，复仇成功！{outcome}，这下扯平啦~")
                    )
                    if cancel_msg:
                        replies.append(event.plain_result(cancel_msg))
                    replies.append(
                        self._plain(
                            event.chain_result(
                                self._build_wife_message(img, nick, notes)
                            )
                        )
                    )
                else:
                    replies.append(
                        event.plain_result(
                            f"{nick}，复仇失败了……这次机会已经用掉啦，下次看好老婆吧~"
                        )
                    )

        for reply in replies:
            yield reply

    async def switch_ntr(self, event: AstrMessageEvent):
        """切换 NTR 开关（仅管理员）"""
        uid = str(event.get_sender_id())
        nick = event.get_sender_name()

        if uid not in self.admins:
            yield event.plain_result(f"{nick}，你没有权限操作哦~")
            return

        gid = str(event.message_obj.group_id)
        async with self.get_group_lock(gid):
            new_status = not self.ntr_statuses.get(gid, True)
            self.ntr_statuses[gid] = new_status
            self.save_ntr_statuses()

        state = "开启" if new_status else "关闭"
        yield event.plain_result(f"{nick}，NTR已{state}")

    # ==================== 换老婆相关 ====================

    async def change_wife(self, event: AstrMessageEvent):
        """换老婆"""
        gid = str(event.message_obj.group_id)
        uid = str(event.get_sender_id())
        nick = event.get_sender_name()
        today = get_today(self.tz)

        replies = []
        # 次数检查、自增与更换老婆在同一临界区内完成，避免并发绕过每日上限
        async with self.get_group_lock(gid):
            recs = self.records["change"].setdefault(gid, {})
            rec = recs.get(uid, {"date": "", "count": 0})

            cfg = self.load_group_config(gid)
            if rec["date"] == today and rec["count"] >= self.change_max_per_day:
                replies.append(
                    event.plain_result(
                        f"{nick}，你今天已经换了{self.change_max_per_day}次老婆啦，明天再来吧~"
                    )
                )
            elif not has_today_wife(cfg, uid, today):
                replies.append(
                    event.plain_result(f"{nick}，你今天还没有老婆，先去抽一个再来换吧~")
                )
            else:
                # 先抽到新老婆再替换；抽取失败时老婆和次数都保持不动
                img = await self._fetch_wife_image()
                if not img:
                    replies.append(
                        event.plain_result(
                            "抱歉，新老婆获取失败了，本次更换未生效，请稍后再试~"
                        )
                    )
                else:
                    cfg[uid] = {"img": img, "date": today, "owner": nick}
                    self.save_group_config(gid, cfg)

                    if rec["date"] != today:
                        rec = {"date": today, "count": 1}
                    else:
                        rec["count"] += 1
                    recs[uid] = rec
                    self.save_records()

                    cancel_msg = self.cancel_swap_on_wife_change(gid, [uid])
                    notes = self._new_wife_notes(gid, cfg, uid, nick, img, today)
                    if cancel_msg:
                        replies.append(event.plain_result(cancel_msg))
                    replies.append(
                        self._plain(
                            event.chain_result(
                                self._build_wife_message(img, nick, notes)
                            )
                        )
                    )

        for reply in replies:
            yield reply

    # ==================== 重置相关 ====================

    async def _do_reset(
        self, event: AstrMessageEvent, category: str, label: str, short: str
    ):
        """通用重置逻辑

        category: records 中要被重置的类别键（"ntr" / "change"）
        label:    消息中的完整名称（如 "牛老婆"）
        short:    失败提示中的简称（如 "牛"）
        """
        gid = str(event.message_obj.group_id)
        uid = str(event.get_sender_id())
        nick = event.get_sender_name()
        today = get_today(self.tz)
        tid = self.parse_at_target(event) or uid

        if uid in self.admins:
            async with self.get_group_lock(gid):
                grp = self.records[category].setdefault(gid, {})
                if tid in grp:
                    del grp[tid]
                    self.save_records()
            yield event.chain_result(
                [Plain("管理员操作：已重置"), At(qq=tid), Plain(f"的{label}次数。")]
            )
            return

        # 限额检查与自增在同一临界区内完成
        replies = []
        do_ban = False
        async with self.get_group_lock(gid):
            grp_reset = self.records["reset"].setdefault(gid, {})
            rec = grp_reset.get(uid, {"date": today, "count": 0})
            if rec.get("date") != today:
                rec = {"date": today, "count": 0}

            if rec["count"] >= self.reset_max_uses_per_day:
                replies.append(
                    event.plain_result(
                        f"{nick}，你今天已经用完{self.reset_max_uses_per_day}次重置机会啦，明天再来吧~"
                    )
                )
            else:
                rec["count"] += 1
                grp_reset[uid] = rec

                if random.random() < self.reset_success_rate:
                    self.records[category].setdefault(gid, {}).pop(tid, None)
                    replies.append(
                        event.chain_result(
                            [Plain("已重置"), At(qq=tid), Plain(f"的{label}次数。")]
                        )
                    )
                else:
                    do_ban = True
                    replies.append(
                        event.plain_result(
                            f"{nick}，重置{short}失败，被禁言{self.reset_mute_duration}秒，下次记得再接再厉哦~"
                        )
                    )

                # 自增与可能的删除合并为一次落盘
                self.save_records()

        if do_ban:
            try:
                await event.bot.set_group_ban(
                    group_id=int(gid),
                    user_id=int(uid),
                    duration=self.reset_mute_duration,
                )
            except Exception:
                pass

        for reply in replies:
            yield reply

    async def reset_ntr(self, event: AstrMessageEvent):
        """重置牛老婆次数"""
        async for res in self._do_reset(event, "ntr", "牛老婆", "牛"):
            yield res

    async def reset_change_wife(self, event: AstrMessageEvent):
        """重置换老婆次数"""
        async for res in self._do_reset(event, "change", "换老婆", "换"):
            yield res

    # ==================== 交换老婆相关 ====================

    async def swap_wife(self, event: AstrMessageEvent):
        """发起交换老婆请求"""
        gid = str(event.message_obj.group_id)
        uid = str(event.get_sender_id())
        tid = self.parse_at_target(event)
        nick = event.get_sender_name()
        today = get_today(self.tz)

        replies = []
        # 次数检查、自增与请求记录在同一临界区内完成
        async with self.get_group_lock(gid):
            grp_limit = self.records["swap"].setdefault(gid, {})
            rec_lim = grp_limit.get(uid, {"date": "", "count": 0})
            if rec_lim["date"] != today:
                rec_lim = {"date": today, "count": 0}

            # 已有待处理请求时重复发起视为更换目标：旧请求取消、今天消耗的次数返还，
            # 因此限额按返还后的值校验，保证换目标不被当日上限挡住
            old_req = self.swap_requests.get(gid, {}).get(uid)
            refundable = (
                1
                if old_req and old_req.get("date") == today and rec_lim["count"] > 0
                else 0
            )

            if rec_lim["count"] - refundable >= self.swap_max_per_day:
                replies.append(
                    event.plain_result(
                        f"{nick}，你今天已经发起了{self.swap_max_per_day}次交换请求啦，明天再来吧~"
                    )
                )
            elif not tid or tid == uid:
                # 次数未用完，再校验是否@了交换对象（保持原版校验顺序）
                replies.append(
                    event.plain_result(f"{nick}，请在命令后@你想交换的对象哦~")
                )
            else:
                cfg = self.load_group_config(gid)
                no_wife_who = None
                for x in (uid, tid):
                    if not has_today_wife(cfg, x, today):
                        no_wife_who = nick if x == uid else "对方"
                        break

                if no_wife_who:
                    replies.append(
                        event.plain_result(
                            f"{no_wife_who}，今天还没有老婆，无法进行交换哦~"
                        )
                    )
                else:
                    cancel_note = None
                    if old_req is not None:
                        rec_lim["count"] -= refundable
                        cancel_note = (
                            "已自动取消你之前发起的交换请求并返还次数~"
                            if refundable
                            else "已自动取消你之前发起的交换请求~"
                        )

                    rec_lim["count"] += 1
                    grp_limit[uid] = rec_lim
                    self.save_records()

                    self.swap_requests.setdefault(gid, {})[uid] = {
                        "target": tid,
                        "date": today,
                    }
                    self.save_swap_requests()

                    if cancel_note:
                        replies.append(event.plain_result(cancel_note))
                    replies.append(
                        event.chain_result(
                            [
                                Plain(f"{nick} 想和 "),
                                At(qq=tid),
                                Plain(
                                    ' 交换老婆啦！请对方用"同意交换 @发起者"或"拒绝交换 @发起者"来回应~'
                                ),
                            ]
                        )
                    )

        for reply in replies:
            yield reply

    async def agree_swap_wife(self, event: AstrMessageEvent):
        """同意交换老婆"""
        gid = str(event.message_obj.group_id)
        tid = str(event.get_sender_id())
        uid = self.parse_at_target(event)
        nick = event.get_sender_name()
        today = get_today(self.tz)

        replies = []
        async with self.get_group_lock(gid):
            grp = self.swap_requests.get(gid, {})
            rec = grp.get(uid)

            if rec and rec.get("date") != today:
                # 跨天后的陈旧请求视为已过期（定时清理在每日零点执行，此处兜底）
                del grp[uid]
                self.save_swap_requests()
                replies.append(
                    event.plain_result("该交换请求已过期，请重新发起交换吧~")
                )
            elif not rec or rec.get("target") != tid:
                replies.append(
                    event.plain_result(
                        f'{nick}，请在命令后@发起者，或用"查看交换请求"命令查看当前请求哦~'
                    )
                )
            else:
                cfg = self.load_group_config(gid)
                # 兜底校验：插件内的老婆变动会同步取消请求，但配置文件被外部修改或损坏时，
                # 请求可能仍指向已不存在的老婆，直接交换会抛 KeyError，这里转为友好失败
                if not has_today_wife(cfg, uid, today) or not has_today_wife(
                    cfg, tid, today
                ):
                    del grp[uid]
                    self.save_swap_requests()
                    replies.append(
                        event.plain_result(
                            "交换失败，有一方的老婆已经发生变化，请重新发起交换吧~"
                        )
                    )
                else:
                    # 仅交换图片标识，各自保留昵称与日期
                    cfg[uid]["img"], cfg[tid]["img"] = cfg[tid]["img"], cfg[uid]["img"]
                    self.save_group_config(gid, cfg)

                    del grp[uid]
                    self.save_swap_requests()

                    cancel_msg = self.cancel_swap_on_wife_change(gid, [uid, tid])

                    # 换来的老婆各自记入图鉴
                    names = {uid: cfg[uid].get("owner"), tid: nick}
                    unlocked = self._record_profile_events(
                        gid,
                        today,
                        unlocks=[(x, names[x], cfg[x]["img"]) for x in (uid, tid)],
                    )
                    success_msg = "交换成功！你们的老婆已经互换啦，祝幸福~"
                    if unlocked:
                        shown = "、".join(
                            str(names[x] or "对方") for x in (uid, tid) if x in unlocked
                        )
                        success_msg += f"\n🆕 {shown} 的图鉴解锁了新老婆~"

                    replies.append(event.plain_result(success_msg))
                    if cancel_msg:
                        replies.append(event.plain_result(cancel_msg))

        for reply in replies:
            yield reply

    async def reject_swap_wife(self, event: AstrMessageEvent):
        """拒绝交换老婆"""
        gid = str(event.message_obj.group_id)
        tid = str(event.get_sender_id())
        uid = self.parse_at_target(event)
        nick = event.get_sender_name()
        today = get_today(self.tz)

        replies = []
        async with self.get_group_lock(gid):
            grp = self.swap_requests.get(gid, {})
            rec = grp.get(uid)

            if rec and rec.get("date") != today:
                # 跨天后的陈旧请求视为已过期（定时清理在每日零点执行，此处兜底）
                del grp[uid]
                self.save_swap_requests()
                replies.append(event.plain_result("该交换请求已过期，无需拒绝啦~"))
            elif not rec or rec.get("target") != tid:
                replies.append(
                    event.plain_result(
                        f'{nick}，请在命令后@发起者，或用"查看交换请求"命令查看当前请求哦~'
                    )
                )
            else:
                del grp[uid]
                self.save_swap_requests()
                replies.append(
                    event.chain_result(
                        [At(qq=uid), Plain("，对方婉拒了你的交换请求，下次加油吧~")]
                    )
                )

        for reply in replies:
            yield reply

    async def view_swap_requests(self, event: AstrMessageEvent):
        """查看当前交换请求"""
        gid = str(event.message_obj.group_id)
        me = str(event.get_sender_id())
        today = get_today(self.tz)

        grp = {
            uid: rec
            for uid, rec in self.swap_requests.get(gid, {}).items()
            if rec.get("date") == today
        }
        cfg = self.load_group_config(gid)

        my_req = grp.get(me)
        my_target = my_req.get("target") if my_req else None
        sent_targets = [my_target] if my_target else []
        received_from = [uid for uid, rec in grp.items() if rec.get("target") == me]

        if not sent_targets and not received_from:
            yield event.plain_result("你当前没有任何交换请求哦~")
            return

        parts = []
        for tid in sent_targets:
            name = (cfg.get(tid) or {}).get("owner", "未知用户")
            parts.append(f"→ 你发起给 {name} 的交换请求")

        for uid in received_from:
            name = (cfg.get(uid) or {}).get("owner", "未知用户")
            parts.append(f"→ {name} 发起给你的交换请求")

        text = (
            "当前交换请求如下：\n"
            + "\n".join(parts)
            + '\n请在"同意交换"或"拒绝交换"命令后@发起者进行操作~'
        )
        yield event.plain_result(text)

    def cancel_swap_on_wife_change(self, gid: str, user_ids: list) -> str | None:
        """老婆发生变动时，取消相关的交换请求并返还发起次数（需在群锁内调用）"""
        today = get_today(self.tz)
        grp = self.swap_requests.get(gid, {})
        grp_limit = self.records["swap"].setdefault(gid, {})

        # 只取消今天的活请求；昨日的死请求交给过期机制（兜底提示 + 零点清理），
        # 避免零点后清理前的窗口期把已过期请求误报为"因老婆变动取消"
        to_cancel = [
            req_uid
            for req_uid, req in grp.items()
            if req.get("date") == today
            and (req_uid in user_ids or req.get("target") in user_ids)
        ]

        if not to_cancel:
            return None

        for req_uid in to_cancel:
            rec_lim = grp_limit.get(req_uid, {"date": "", "count": 0})
            if rec_lim.get("date") == today and rec_lim.get("count", 0) > 0:
                rec_lim["count"] = max(0, rec_lim["count"] - 1)
                grp_limit[req_uid] = rec_lim
            del grp[req_uid]

        self.save_swap_requests()
        self.save_records()

        return f"已自动取消 {len(to_cancel)} 条相关的交换请求并返还次数~"

    # ==================== 定时清理 ====================

    async def _daily_cleanup_loop(self):
        """每天零点清理跨天失效的数据：过期交换请求与历史次数记录"""
        while True:
            try:
                # 多等一分钟，避免时钟误差导致在日期变更前执行
                await asyncio.sleep(seconds_until_next_midnight(self.tz) + 60)
                await self._cleanup_expired_swap_requests()
                await self._cleanup_expired_records()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("定时清理过期数据失败")

    async def _cleanup_expired_swap_requests(self):
        """逐群清理日期不是今天的交换请求"""
        today = get_today(self.tz)
        for gid in list(self.swap_requests.keys()):
            async with self.get_group_lock(gid):
                reqs = self.swap_requests.get(gid, {})
                expired = [uid for uid, rec in reqs.items() if rec.get("date") != today]
                for uid in expired:
                    del reqs[uid]
                if not reqs:
                    self.swap_requests.pop(gid, None)
                if expired:
                    self.save_swap_requests()

    async def _cleanup_expired_records(self):
        """逐群清理历史次数记录（在群锁内执行，避免与处理协程交错）"""
        today = get_today(self.tz)
        changed = False
        for gid in {gid for recs in self.records.values() for gid in recs}:
            async with self.get_group_lock(gid):
                if self._prune_group_records(gid, today):
                    changed = True
        if changed:
            self.save_records()

    async def terminate(self):
        """插件卸载时停止后台任务"""
        task = getattr(self, "_daily_cleanup_task", None)
        if task and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
