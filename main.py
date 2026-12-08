import asyncio
import functools
import os
import random
import re
import time
from zoneinfo import ZoneInfo

import aiohttp

from astrbot.api import logger, AstrBotConfig
from astrbot.api.star import Star, Context, StarTools
from astrbot.api.event import filter, AstrMessageEvent
from astrbot.api.event.filter import EventMessageType
from astrbot.api.message_components import At, Plain, Image

try:
    from astrbot.api.web import error_response, json_response, request
except ImportError:
    # 没有插件页面功能的旧版 AstrBot：不注册 WebUI 面板，其余功能照常
    error_response = json_response = request = None

from .panel import (
    MAX_DELETE,
    MAX_UPLOAD_BYTES,
    PanelError,
    cleanup_report,
    cleanup_token,
    find_same_name,
    group_detail,
    group_summary,
    list_group_ids,
    local_image_name,
    local_page,
    member_gallery,
    pool_page,
    sniff_image_ext,
)
from .render import (
    DEFAULT_IMAGE_TYPE,
    DEFAULT_JPEG_QUALITY,
    DEFAULT_RENDER_TIMEOUT,
    DEFAULT_SCALE,
    DEFAULT_TEMPLATE,
    IMAGE_TYPES,
    RANDOM_TEMPLATE,
    RENDER_ATTEMPTS,
    SCALE_LEVELS,
    ThumbnailStore,
    image_url,
    is_decodable_image,
    list_templates,
    load_card_template,
    load_rendered,
    render_options,
    store_card,
)
from .storage import (
    DataUnreadable,
    apply_gallery_cleanup,
    backup_file,
    format_wife,
    get_today,
    has_today_wife,
    is_image_name,
    load_json,
    migrate_wife_data,
    normalize_profile,
    parse_image_list,
    plan_gallery_cleanup,
    sanitize_group_records,
    save_bytes,
    save_json,
    save_text,
    seconds_until_next_midnight,
    split_wife_key,
    streak_count,
    unlock_stamp,
    wife_key,
)
from .texts import fill_text, load_texts, split_at
from .views import (
    ListView,
    gallery_view,
    group_gallery_view,
    group_wives_view,
    help_view,
    pick_boards,
    rank_view,
)

# 插件类必须定义在 main.py：这里放插件类、配置读取、指令分发，以及各条指令的处理
# （要加群锁、读写群数据的部分）。不保存状态的部分在别的文件里：
#   storage.py  数据文件的读写与记录结构
#   texts.py    帮助内容、可自定义的回复与提示文案
#   views.py    列表类回复（帮助、群老婆、图鉴、排行）的文字与卡片内容
#   render.py   图片渲染辅助（模板、截图参数、缩略图）
#   panel.py    WebUI 面板的数据
# views/ 目录是 AstrBot 规定的插件页面目录（WebUI 面板的网页），和 views.py 没有关系

PLUGIN_NAME = "astrbot_plugin_animewifex"

# IANA 时区数据由 requirements.txt 声明的 tzdata 保证
DEFAULT_TIMEZONE = "Asia/Shanghai"

# 下面四项是默认值，实际数值来自插件配置（见 _init_config）
# 图鉴每页显示的老婆数量
GALLERY_PAGE_SIZE = 20
# 综合排行每个榜单显示的人数 / 单独查看某个榜单时显示的人数
RANK_TOP_N = 5
RANK_SINGLE_TOP_N = 10
# 群老婆一览每页显示的老婆数，避免大群刷屏
GROUP_WIVES_MAX_LINES = 30

# 撞老婆播报中最多列出的群友数量
CLASH_MAX_NAMES = 5
# 清理图鉴的预览和结果里，改名、删除各举几个例子
CLEANUP_EXAMPLES = 5
# 清理图鉴的预览在这么多秒内有效：「清理图鉴 确认」只执行这段时间里预览过的方案
CLEANUP_CONFIRM_SECONDS = 600
# 图片列表缓存的有效期（秒），过期后下次抽老婆时在后台重新获取
LIST_CACHE_SECONDS = 3600
# 后台刷新图片列表的最短间隔（秒）：图床连不上时，不让每一次抽老婆都去连一遍
LIST_RETRY_SECONDS = 60

# 指令后面允许带的参数种类，用于判断一句话是不是指令（闲聊里碰巧以指令开头的不算）
ARG_NONE = "none"  # 不带文字参数（可以 @人）
ARG_NAME = "name"  # 可以空一格再写昵称
ARG_PAGE = "page"  # 可以带页码
ARG_BOARD = "board"  # 可以带榜单名
ARG_CONFIRM = "confirm"  # 可以带「确认」
CONFIRM_WORD = "确认"
# 指令末尾可以带的标点和语气符号，「抽老婆！」「抽老婆~」同样算指令
TRAILING_PUNCT = " \t\r\n!！?？。.~～,，、…"
# 页码只认独立的一段（「2」「第2页」）；限制位数，避免超长数字串触发整数转换上限
PAGE_TOKEN = re.compile(r"第?(\d{1,6})页?")
# 榜单参数：若干个榜单名，可带「榜」字和分隔符；开头的「榜」是为了让「老婆排行榜」也能用
BOARD_ARG = re.compile(r"榜?(?:[\s/、,，]*(?:图鉴|牛王|苦主)榜?)*")

# 可以单独指定「始终发文字」的列表类指令
VIEW_COMMANDS = ("老婆帮助", "群老婆", "老婆图鉴", "群老婆图鉴", "老婆排行")

# WebUI 面板一次请求最多取多少张缩略图
THUMBS_PER_REQUEST = 60
# WebUI 面板里可以重置的次数类别
RESET_LABELS = {"ntr": "牛老婆", "change": "换老婆"}
# 本地图库的文件名不合要求时给页面的说明
FILE_NAME_RULE = (
    "这个名字不能用：角色名不能为空，不能含有 \\ / : * ? \" < > | 这些字符，"
    "不能以点或 ! 开头，也不能太长"
)


def web_api(handler):
    """WebUI 面板的后端接口：把处理过程中的各种失败转成页面能显示的错误响应"""

    @functools.wraps(handler)
    async def wrapper(self, *_args, **_kwargs):
        # 这些接口的路由里没有动态片段，AstrBot 传来的额外参数用不上
        try:
            return await handler(self)
        except PanelError as exc:
            return error_response(str(exc), status_code=exc.status)
        except DataUnreadable:
            return error_response(
                "数据暂时读不出来，这次没有处理，请稍后再试", status_code=503
            )
        except Exception:
            logger.error("WebUI 面板的请求处理失败", exc_info=True)
            return error_response(
                "处理失败了，详细原因请看 AstrBot 日志", status_code=500
            )

    return wrapper


# ==================== 主插件类 ====================


class WifePlugin(Star):
    """二次元老婆插件主类"""

    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self._init_config()
        self._init_commands()
        self._init_storage()
        # {群: (预览过的清理方案, 预览的时间)}，见 clean_gallery
        self._cleanup_previews = {}
        self._daily_cleanup_task = None
        # 正在刷新图片列表的任务，以及最近一次开始刷新的时间（time.monotonic）
        self._list_refresh_task = None
        self._list_tried_at = None
        # 保护本地图库目录：WebUI 面板上传、改名、删除图片时，先看有没有重名再动文件
        self._local_lock = asyncio.Lock()
        self._register_web_apis()

    async def initialize(self):
        """插件加载完成后启动每天零点的清理任务

        放在这里而不是 __init__：加载流程在实例化之后还有别的步骤，
        中途失败的话，__init__ 里启动的任务没有人来取消。
        """
        if self._daily_cleanup_task is None or self._daily_cleanup_task.done():
            self._daily_cleanup_task = asyncio.create_task(self._daily_cleanup_loop())

    def _init_config(self):
        """初始化配置参数（带默认值兜底，避免配置缺项导致加载失败）"""
        self.tz = self._resolve_timezone()
        admins = self.config.get("admins")
        self.admins = [str(x) for x in admins] if isinstance(admins, list) else []
        self.need_prefix = bool(self.config.get("need_prefix", False))
        self.ntr_max = self._conf_int("ntr_max", 3, 0)
        self.ntr_possibility = self._conf_float("ntr_possibility", 0.20, 0.0, 1.0)
        # 对同一人每连续牛成功一次，成功率降低的比例；0 表示不递减
        self.ntr_streak_penalty = self._conf_float("ntr_streak_penalty", 0.5, 0.0, 1.0)
        # 复仇成功率 = 牛老婆成功率 × 该倍率；0 表示关闭复仇
        self.revenge_multiplier = self._conf_float("revenge_multiplier", 2.0, 0.0)
        self.change_max_per_day = self._conf_int("change_max_per_day", 3, 0)
        self.swap_max_per_day = self._conf_int("swap_max_per_day", 2, 0)
        self.reset_max_uses_per_day = self._conf_int("reset_max_uses_per_day", 3, 0)
        self.reset_success_rate = self._conf_float("reset_success_rate", 0.30, 0.0, 1.0)
        self.reset_mute_duration = self._conf_int("reset_mute_duration", 300, 0)
        self.clash_notice = bool(self.config.get("clash_notice", True))
        # 列表类回复（帮助、群老婆、图鉴、排行）的展示方式："image" 或 "text"
        mode = str(self.config.get("render_mode", "image")).strip().lower()
        self.render_mode = "text" if mode in ("text", "文字") else "image"
        # 图片卡片用哪套模板；RANDOM_TEMPLATE 表示每次随机。名字是否有效到渲染时再核对
        self.card_template = (
            str(self.config.get("card_template") or DEFAULT_TEMPLATE).strip().lower()
        )
        # 「每次随机」时参与抽取的模板；空表示全部
        pool = self.config.get("random_templates")
        self.random_templates = (
            [str(x).strip().lower() for x in pool] if isinstance(pool, list) else []
        )
        # 图片输出：清晰度、格式、质量、超时、发送方式
        self.render_scale = self._conf_choice("render_scale", SCALE_LEVELS, DEFAULT_SCALE)
        self.render_image_type = self._conf_choice(
            "render_image_type", IMAGE_TYPES, DEFAULT_IMAGE_TYPE
        )
        self.render_jpeg_quality = self._conf_int(
            "render_jpeg_quality", DEFAULT_JPEG_QUALITY, 1, 100
        )
        self.render_timeout = self._conf_int(
            "render_timeout", DEFAULT_RENDER_TIMEOUT, 10, 120
        )
        # 成品图片怎么交给 AstrBot：存成本地文件，或在内存里转成 Base64
        self.render_send_mode = self._conf_choice(
            "render_send_mode", ("file", "base64"), "file"
        )
        # 图片由插件自己发出并检查结果，发送失败时这一次改发文字
        self.render_send_fallback = bool(self.config.get("render_send_fallback", True))
        # 图片模式下仍然始终发文字的指令
        text_commands = self.config.get("render_text_commands")
        self.render_text_commands = {
            str(x).strip()
            for x in (text_commands if isinstance(text_commands, list) else [])
        } & set(VIEW_COMMANDS)
        # 回复与提示文案 {文案键: 文字}：没填或填的不是文字时用默认文案
        self.reply_texts = load_texts(self.config)
        # 各类列表的条目上限；上限同时决定了图片的最大长度，所以限制在合理范围内
        self.group_wives_max = self._conf_int(
            "group_wives_max", GROUP_WIVES_MAX_LINES, 4, 40
        )
        self.gallery_page_size = self._conf_int(
            "gallery_page_size", GALLERY_PAGE_SIZE, 4, 40
        )
        self.rank_top_n = self._conf_int("rank_top_n", RANK_TOP_N, 3, 10)
        self.rank_single_top_n = self._conf_int(
            "rank_single_top_n", RANK_SINGLE_TOP_N, 3, 30
        )
        base_url = (
            self.config.get("image_base_url")
            or "https://cdn.jsdmirror.com/gh/monbed/wife@main"
        )
        self.image_base_url = str(base_url).rstrip("/") + "/"
        self.image_list_url = str(
            self.config.get("image_list_url") or "https://animewife.dpdns.org/list.txt"
        )

    def _conf_float(
        self, key: str, default: float, low: float, high: float | None = None
    ) -> float:
        """读取数值型配置并限制在 [low, high] 内，类型不对或不是有效数字时用默认值"""
        value = self.config.get(key, default)
        if isinstance(value, bool):
            # 布尔值不是有效的数字配置，不能让 True 被当成 1
            value = default
        elif not isinstance(value, (int, float)):
            try:
                value = float(value)
            except (TypeError, ValueError):
                value = default
        if value != value:  # NaN
            value = default
        value = max(low, value)
        return value if high is None else min(high, value)

    def _conf_int(
        self, key: str, default: int, low: int, high: int | None = None
    ) -> int:
        """读取整数配置并限制在 [low, high] 内，类型不对时用默认值"""
        value = self._conf_float(key, default, low, high)
        try:
            return int(value)
        except (OverflowError, ValueError):
            return default

    def _conf_choice(self, key: str, choices, default: str) -> str:
        """读取单选配置，取值不在 choices 里时用默认值"""
        value = str(self.config.get(key) or default).strip().lower()
        return value if value in choices else default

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
        """初始化命令映射表：指令名 -> (处理函数, 允许的参数种类)"""
        table = {
            "老婆帮助": (self.wife_help, ARG_NONE),
            "抽老婆": (self.animewife, ARG_NONE),
            "查老婆": (self.search_wife, ARG_NAME),
            "群老婆": (self.group_wives, ARG_PAGE),
            "老婆图鉴": (self.wife_gallery, ARG_PAGE),
            "群老婆图鉴": (self.group_gallery, ARG_PAGE),
            "老婆排行": (self.wife_rank, ARG_BOARD),
            "牛老婆": (self.ntr_wife, ARG_NAME),
            "复仇": (self.revenge_wife, ARG_NONE),
            "重置牛": (self.reset_ntr, ARG_NONE),
            "切换ntr开关状态": (self.switch_ntr, ARG_NONE),
            "切换NTR开关状态": (self.switch_ntr, ARG_NONE),
            "换老婆": (self.change_wife, ARG_NONE),
            "重置换": (self.reset_change_wife, ARG_NONE),
            "交换老婆": (self.swap_wife, ARG_NONE),
            "同意交换": (self.agree_swap_wife, ARG_NONE),
            "拒绝交换": (self.reject_swap_wife, ARG_NONE),
            "查看交换请求": (self.view_swap_requests, ARG_NONE),
            "清理图鉴": (self.clean_gallery, ARG_CONFIRM),
        }
        self.commands = {cmd: handler for cmd, (handler, _) in table.items()}
        self._arg_kinds = {cmd: kind for cmd, (_, kind) in table.items()}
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
        # 图片模式用的老婆缩略图缓存，可以随时整个删除，会按需重新生成
        self.thumbs = ThumbnailStore(os.path.join(plugin_dir, "thumb"))
        # 以「本地文件」方式发送时存放成品卡片的目录，里面的图片过几分钟会自动清理
        self.card_dir = os.path.join(plugin_dir, "card")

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
        """加载群组配置，旧版列表格式的老婆数据自动迁移为字典，无法识别的条目丢弃

        文件存在但暂时读不出来（被占用等）时抛出 DataUnreadable，由 on_all_messages
        统一回复「稍后再试」：当成空数据继续的话，下一次保存会把全群今天的老婆冲掉。
        内容损坏的文件改名为 .broken 保留。
        """
        path = os.path.join(self.config_dir, f"{group_id}.json")
        try:
            raw = load_json(path, durable=True)
        except OSError as exc:
            raise DataUnreadable(path) from exc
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
            stamp = unlock_stamp(self.tz, today)
            for uid, nick, img in unlocks:
                profile = self._touch_profile(profiles, uid, nick)
                key = wife_key(img)
                if key and key not in profile["wives"]:
                    profile["wives"][key] = stamp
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
        return self._say("clash", 群友=shown, 角色=chara)

    def _new_wife_notes(
        self, gid: str, cfg: dict, uid: str, nick: str, img: str, today: str
    ) -> list[str]:
        """抽到或换到新老婆后的附加处理（需在群锁内调用）

        记入图鉴并检测撞老婆，返回要追加到老婆消息里的提示行。
        """
        notes = []
        unlocked = self._record_profile_events(gid, today, unlocks=[(uid, nick, img)])
        if uid in unlocked:
            notes.append(self._say("new_wife", 收集数=unlocked[uid]))
        clash = self._clash_note(cfg, uid, img, today)
        if clash:
            notes.append(clash)
        return notes

    # ==================== 目标解析 ====================

    def parse_at_target(self, event: AstrMessageEvent) -> str | None:
        """解析消息中的@目标用户

        跳过指向机器人自身的 At 和「@全体成员」，返回第一个有效的目标用户 QQ 号；
        未找到时返回 None。不排除「@全体成员」的话，回复里 @目标 时机器人会跟着 @全体。
        """
        if not event.message_obj or not hasattr(event.message_obj, "message"):
            return None
        self_id = str(event.get_self_id())
        for comp in event.message_obj.message:
            if not isinstance(comp, At):
                continue
            qq = str(comp.qq).strip()
            if qq and qq.lower() != "all" and qq != self_id:
                return qq
        return None

    def parse_target(self, event: AstrMessageEvent, command: str) -> str | None:
        """解析命令目标用户：优先取 @ 的人，其次按指令后面写的昵称在今天的老婆记录里找"""
        target = self.parse_at_target(event)
        if target:
            return target

        name = self._command_arg(event, command)
        if not name:
            return None
        cfg = self.load_group_config(str(event.message_obj.group_id))
        # 先按原样找，找不到再去掉末尾的标点找一次（「查老婆 小明！」）
        for candidate in dict.fromkeys((name, name.rstrip(TRAILING_PUNCT))):
            if not candidate:
                continue
            for uid, wife in cfg.items():
                if wife.get("owner") == candidate:
                    return uid
        return None

    @staticmethod
    def _clean_text(event: AstrMessageEvent) -> str:
        """消息文字去掉 @ 产生的文本后的内容

        aiocqhttp 会把「@昵称(QQ号)」拼进 message_str，位置跟着 @ 在消息里的位置走；
        去掉之后「@小红 查老婆」和「查老婆 @小红」都能认出指令，其中的数字也不会被当作参数。
        """
        text = event.message_str or ""
        for comp in getattr(event.message_obj, "message", None) or []:
            if isinstance(comp, At):
                name = getattr(comp, "name", "") or ""
                text = text.replace(f"@{name}({comp.qq})", " ")
        return text.strip()

    def _command_arg(self, event: AstrMessageEvent, command: str) -> str:
        """取命令名之后的文字参数（已去掉 @ 产生的文本）"""
        text = self._clean_text(event)
        if text.startswith(command):
            text = text[len(command) :].strip()
        return text

    def _match_command(self, text: str) -> str | None:
        """判断一句话是不是指令，是则返回指令名

        指令必须是整句话：指令名后面只能跟这条指令认得的参数，末尾可以带标点。
        「换老婆次数还剩几次」这类碰巧以指令开头的闲聊不算指令。
        """
        for cmd in self._command_names:
            if not text.startswith(cmd):
                continue
            rest = text[len(cmd) :]
            arg = rest.strip(TRAILING_PUNCT)
            kind = self._arg_kinds[cmd]
            if not arg:
                return cmd
            if kind == ARG_NAME and rest[0].isspace():
                return cmd
            if kind == ARG_PAGE and all(
                PAGE_TOKEN.fullmatch(token) for token in arg.split()
            ):
                return cmd
            if kind == ARG_BOARD and BOARD_ARG.fullmatch(arg):
                return cmd
            if kind == ARG_CONFIRM and arg == CONFIRM_WORD:
                return cmd
        return None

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
        # AstrBot ≥ 4.30.0 的定时任务、后台工具结果也会走到这里，它们的文字是触发指令而不是群友发言
        if getattr(event, "event_kind", "message") != "message":
            return
        if not event.message_obj or not hasattr(event.message_obj, "group_id"):
            return

        if self.need_prefix and not event.is_at_or_wake_command:
            return

        cmd = self._match_command(self._clean_text(event))
        if not cmd:
            return
        try:
            async for res in self.commands[cmd](event):
                yield res
        except DataUnreadable:
            # 各条指令都是先读数据、再改动和回复，读不出来时什么都还没做；原因已记进日志
            yield event.plain_result(self._say("data_busy"))

    # ==================== 抽老婆与查询 ====================

    async def animewife(self, event: AstrMessageEvent):
        """抽老婆"""
        gid = str(event.message_obj.group_id)
        uid = str(event.get_sender_id())
        nick = event.get_sender_name()
        today = get_today(self.tz)

        # 图片列表在加锁之前取：需要等网络时，不让本群的其他指令跟着排队
        pool = await self._wife_pool_for_draw()
        notes = []
        async with self.get_group_lock(gid):
            cfg = self.load_group_config(gid)

            if not has_today_wife(cfg, uid, today):
                img = self._pick_wife(pool)
                if img:
                    cfg[uid] = {"img": img, "date": today, "owner": nick}
                    self.save_group_config(gid, cfg)
                    notes = self._new_wife_notes(gid, cfg, uid, nick, img, today)
            else:
                img = cfg[uid]["img"]

        if not img:
            yield event.plain_result(self._say("fetch_fail"))
            return
        yield self._plain(
            event.chain_result(self._build_wife_message(img, nick, notes))
        )

    async def search_wife(self, event: AstrMessageEvent):
        """查老婆"""
        gid = str(event.message_obj.group_id)
        tid = self.parse_target(event, "查老婆")
        if not tid:
            name = self._command_arg(event, "查老婆").rstrip(TRAILING_PUNCT)
            if name:
                # 写了昵称却没找到时明确告知，而不是悄悄改查发送者自己
                yield event.plain_result(self._say("query_not_found", 名字=name))
                return
            tid = str(event.get_sender_id())
        today = get_today(self.tz)

        cfg = self.load_group_config(gid)

        if not has_today_wife(cfg, tid, today):
            yield event.plain_result(self._say("no_wife"))
            return

        img = cfg[tid]["img"]
        owner = cfg[tid].get("owner") or "神秘群友"
        text = self._say("query", 昵称=owner, **self._wife_values(img))
        yield self._plain(event.chain_result(self._build_chain(text, img)))

    def _read_wife_pool(self) -> tuple[list[str], bool]:
        """读出手上现有的图片标识列表，返回 (列表, 是否该刷新了)；不联网

        本地图库里有图片时只用本地图库，不需要刷新；否则用图片列表的缓存，
        缓存超过有效期或还没有缓存时该刷新了。
        不像图片文件名的条目不会进入图片池，见 is_image_name。
        """
        try:
            with os.scandir(self.img_dir) as entries:
                local_imgs = [
                    e.name for e in entries if e.is_file() and is_image_name(e.name)
                ]
            if local_imgs:
                return local_imgs, False
        except OSError:
            pass

        cached_lines = []
        cache_expired = True
        if os.path.exists(self.wife_list_cache_file):
            try:
                cache_expired = (
                    time.time() - os.path.getmtime(self.wife_list_cache_file)
                ) >= LIST_CACHE_SECONDS
                with open(self.wife_list_cache_file, "r", encoding="utf-8") as f:
                    cached_lines, _ = parse_image_list(f.read())
            except (OSError, UnicodeDecodeError):
                pass
        return cached_lines, cache_expired or not cached_lines

    async def _load_wife_pool(self, refresh: bool = True) -> list[str]:
        """获取图片标识列表，依次尝试：本地图库 → 有效缓存 → 网络列表 → 过期缓存兜底

        缓存过期时会等网络返回，用于要以最新列表为准的场合（清理图鉴）；不要在群锁里调用。
        refresh 为 False 时不发起网络请求，有缓存就直接用（即使已过期），
        供图鉴统计总数等只读场景使用，避免为显示一个数字等待网络。
        抽老婆用的是 _wife_pool_for_draw。
        """
        lines, stale = self._read_wife_pool()
        if not refresh or not stale:
            return lines
        return await asyncio.shield(self._start_list_refresh()) or lines

    async def _wife_pool_for_draw(self) -> list[str]:
        """抽老婆、换老婆用的图片标识列表：手上有列表就马上用，不等网络

        缓存过期时照样用旧列表，同时在后台刷新，下一次抽老婆就能用上新的；
        图床连不上时也不影响抽老婆。只有一份列表都没有（刚安装）时才等网络返回。
        要在加群锁之前调用，这样等网络的时候不会卡住本群的其他指令。
        """
        lines, stale = self._read_wife_pool()
        if not stale:
            return lines
        if not lines:
            return await asyncio.shield(self._start_list_refresh())
        tried = self._list_tried_at
        if tried is None or time.monotonic() - tried >= LIST_RETRY_SECONDS:
            self._start_list_refresh()
        return lines

    def _start_list_refresh(self) -> asyncio.Task:
        """开始刷新图片列表，返回刷新任务；已经有一个在进行时直接返回它

        任务的结果是新的图片标识列表，没取到时为空列表。等结果的一方用 asyncio.shield
        包住，自己被取消时不会连带取消大家共用的这个任务。
        """
        task = self._list_refresh_task
        if task is None or task.done():
            self._list_tried_at = time.monotonic()
            task = asyncio.create_task(self._refresh_wife_list())
            self._list_refresh_task = task
        return task

    async def _refresh_wife_list(self) -> list[str]:
        """下载图片列表并写进缓存，返回新列表；没取到时返回空列表，缓存保持原样"""
        lines = await self._download_image_list()
        if lines:
            # 缓存写入失败不影响本次结果
            try:
                save_text(self.wife_list_cache_file, "\n".join(lines))
            except OSError:
                pass
        return lines

    async def _download_image_list(self) -> list[str]:
        """从图片列表 URL 取回图片标识列表；取不到或内容不像图片列表时记日志并返回空列表

        地址失效、被接管或中间有网关拦截时，状态码可能照样是 200，内容却是一个网页。
        直接采用的话网页里的每一行都会被当成老婆抽出来，还会让图鉴清理把所有记录判成旧记录。
        """
        try:
            timeout = aiohttp.ClientTimeout(total=10)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(self.image_list_url) as resp:
                    if resp.status != 200:
                        logger.warning(f"获取图片列表失败: HTTP {resp.status}")
                        return []
                    text = await resp.text()
        except Exception as exc:
            logger.warning(f"获取图片列表失败: {exc!r}")
            return []
        lines, dropped = parse_image_list(text)
        if dropped > len(lines):
            logger.warning(
                f"图片列表 URL 返回的内容不像图片列表（{len(lines)} 行是图片文件名，"
                f"{dropped} 行不是），本次不采用，请检查「图片列表 URL」"
            )
            return []
        if dropped:
            logger.warning(f"图片列表里有 {dropped} 行不是图片文件名，已忽略")
        return lines

    @staticmethod
    def _pick_wife(pool: list[str], exclude_key: str | None = None) -> str | None:
        """从图片池中随机抽取一张老婆图片，图片池为空时返回 None

        exclude_key: 不想抽到的角色键（换老婆时传当前老婆，避免换来换去还是同一位）；
        图片池里只有这一位时仍然返回她。
        """
        if exclude_key:
            others = [img for img in pool if wife_key(img) != exclude_key]
            pool = others or pool
        return random.choice(pool) if pool else None

    async def _wife_pool_keys(self) -> set[str]:
        """图片池里的全部角色键（同一角色的多张图只算一个），拿不到列表时为空

        只用已有的列表，不发起网络请求：图鉴里显示进度用，不值得为它等网络。
        """
        pool = await self._load_wife_pool(refresh=False)
        return {wife_key(img) for img in pool} - {""}

    def _parse_wife_name(self, img: str) -> tuple[str, str | None]:
        """从图片标识解析出 (角色名, 作品来源)，无来源时来源为 None"""
        return split_wife_key(wife_key(img))

    def _local_image_path(self, img: str) -> str | None:
        """图片标识对应的本地图库文件路径；不在本地图库里时返回 None

        图片标识来自远程列表，读取前校验路径没有逃逸出图库目录。
        """
        base = os.path.abspath(self.img_dir)
        path = os.path.abspath(os.path.join(base, img))
        try:
            inside = os.path.commonpath([base, path]) == base
        except ValueError:
            # Windows 上两个路径不在同一盘符
            return None
        return path if inside and os.path.isfile(path) else None

    def _build_image_component(self, img: str):
        """根据图片标识构建图片消息组件（本地优先，回退到 URL），失败返回 None"""
        try:
            path = self._local_image_path(img)
            if path:
                return Image.fromFileSystem(path)
            # 文件名里的 #、?、% 等要转义，否则地址会从这些字符处被截断，图片发不出来
            return Image.fromURL(image_url(self.image_base_url, img))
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
        text = self._say("wife", 昵称=nick, **self._wife_values(img))
        if notes:
            text = "\n".join([text, *notes])
        return self._build_chain(text, img)

    def _wife_values(self, img: str) -> dict:
        """文案里和老婆有关的占位符：{角色} {作品}，以及连成一句的 {老婆}"""
        chara, source = self._parse_wife_name(img)
        return {
            "角色": chara,
            "作品": source or "",
            "老婆": f"来自《{source}》的{chara}" if source else chara,
        }

    def _say(self, key: str, **values) -> str:
        """取一条回复文案（配置里改过就用改过的）并填入占位符"""
        return fill_text(self.reply_texts[key], values)

    def _say_at(self, key: str, qq: str, **values) -> list:
        """取一条带 {目标} 的文案拼成消息链：{目标} 的位置换成 @qq

        文案被改得不含 {目标} 时只有文字，不 @ 人。
        """
        before, after = split_at(self.reply_texts[key], values)
        if after is None:
            return [Plain(before)]
        chain = [Plain(before)] if before else []
        chain.append(At(qq=qq))
        if after:
            chain.append(Plain(after))
        return chain

    # ==================== 图文切换 ====================

    async def _send_view(
        self,
        event: AstrMessageEvent,
        command: str,
        view: ListView | None,
        empty: str = "",
    ):
        """发出一个列表类回复；view 为 None 表示列表还没有内容，改发 empty 这条提示"""
        if view is None:
            yield event.plain_result(self._say(empty))
            return
        result = await self._view_result(event, command, view)
        if result is not None:
            yield result

    async def _view_result(
        self, event: AstrMessageEvent, command: str, view: ListView
    ):
        """列表类回复的统一出口，返回要发送的结果；图片已经由这里发出时返回 None

        图片模式下把内容渲染成卡片；文字模式、该指令被设为始终发文字、渲染失败，
        或图片没发出去时，返回文字结果。两种结果的内容都来自同一个 view。
        """
        if self.render_mode == "image" and command not in self.render_text_commands:
            data = await self._render_card(view.card)
            if data:
                result = event.chain_result([await self._card_image(data)])
                if not self.render_send_fallback:
                    return result
                # 交给 AstrBot 发送的话，发送失败只会记日志，群里什么都收不到；
                # 这里自己发，协议端报错时还能改发文字
                try:
                    await event.send(result)
                    return None
                except Exception:
                    logger.error("图片发送失败，本次改用文字回复", exc_info=True)
        return self._plain(event.plain_result(view.text))

    async def _card_image(self, data: bytes):
        """按配置的发送方式把成品图片包装成图片消息组件"""
        if self.render_send_mode == "file":
            try:
                path = await asyncio.to_thread(store_card, self.card_dir, data)
                return Image.fromFileSystem(path)
            except OSError:
                logger.error("保存卡片图片失败，本次改用 Base64 发送", exc_info=True)
        return Image.fromBytes(data)

    @staticmethod
    def _load_templates() -> dict[str, dict]:
        """可用的卡片模板 {模板名: {"title", "desc"}}；同步读文件，放到线程里调用"""
        templates = list_templates()
        if not templates:
            raise ValueError("模板目录里没有可用的卡片模板")
        return templates

    def _pick_template(self, templates: dict) -> str:
        """按配置选出这次渲染用的模板名；配置的名字不存在时用默认模板"""
        if self.card_template == RANDOM_TEMPLATE:
            # 随机模板池里勾选的参与抽取；没勾选或勾选的都不存在时全部参与
            pool = [name for name in templates if name in self.random_templates]
            return random.choice(pool or list(templates))
        if self.card_template in templates:
            return self.card_template
        return DEFAULT_TEMPLATE if DEFAULT_TEMPLATE in templates else next(iter(templates))

    async def _render_card(self, card: dict) -> bytes | None:
        """用 AstrBot 的文转图服务把卡片渲染成图片，返回检查过的图片内容；失败返回 None"""
        try:
            await self._attach_thumbs(card)
            templates = await asyncio.to_thread(self._load_templates)
            template = await asyncio.to_thread(
                load_card_template, self._pick_template(templates)
            )
            options = render_options(
                self.render_scale, self.render_image_type, self.render_jpeg_quality
            )
            return await asyncio.wait_for(
                self._request_card(template, card, options), self.render_timeout
            )
        except Exception:
            logger.error("图片渲染失败，本次改用文字回复", exc_info=True)
            return None

    async def _request_card(self, template: str, card: dict, options: dict) -> bytes:
        """请求文转图服务出图并取回图片内容；拿到的不是图片时再试一次，仍不行抛出 ValueError

        让服务直接回传图片（而不是先拿地址再去取），少一次请求，
        也不依赖协议端或 AstrBot 之后还能访问到那个地址。
        """
        error = None
        for attempt in range(RENDER_ATTEMPTS):
            if attempt:
                logger.warning(f"文转图服务没有返回有效的图片，重试一次: {error}")
            path = await self.html_render(
                template, card, return_url=False, options=options
            )
            try:
                return await asyncio.to_thread(load_rendered, path)
            except ValueError as exc:
                error = exc
        raise ValueError(f"文转图服务没有返回有效的图片: {error}")

    async def _attach_thumbs(self, card: dict) -> None:
        """给卡片里每一格老婆配上内嵌缩略图 "thumb"；拿不到的留空，由模板显示占位

        每一格带着 "key"（角色键）和 "img"（图片标识）。图鉴里的老婆只记了角色键，
        这里用图片池找回一张图片；群老婆的格子本来就带着今天抽到的那张。
        """
        items = [
            item
            for section in card.get("sections", ())
            if section.get("kind") == "grid"
            for item in section["items"]
        ]
        if not items:
            return
        if any(not item.get("img") for item in items):
            images = await self._wife_images_by_key()
            for item in items:
                item["img"] = item.get("img") or images.get(item.get("key"))
        sources = {}
        for item in items:
            img = item.get("img")
            if img and img not in sources:
                local_path = self._local_image_path(img)
                url = None if local_path else image_url(self.image_base_url, img)
                sources[img] = (local_path, url)
        thumbs = await self.thumbs.load(sources)
        for item in items:
            item.pop("key", None)
            item["thumb"] = thumbs.get(item.pop("img", None), "")

    async def _wife_images_by_key(self) -> dict[str, str]:
        """{角色键: 图片标识}，用图片池把图鉴里的角色对应回一张图片；同一角色取第一张"""
        images = {}
        for img in await self._load_wife_pool(refresh=False):
            images.setdefault(wife_key(img), img)
        return images

    @staticmethod
    def _page_arg(arg: str) -> int:
        """从指令后面的参数里取页码（「2」「第2页」），没写时为 1"""
        for token in arg.strip(TRAILING_PUNCT).split():
            match = PAGE_TOKEN.fullmatch(token)
            if match:
                return int(match.group(1))
        return 1

    # ==================== 帮助、群老婆一览、图鉴与排行 ====================
    # 这几条指令在这里只取数据，文字和卡片的内容都由 views.py 生成

    async def wife_help(self, event: AstrMessageEvent):
        """显示帮助信息"""
        async for res in self._send_view(event, "老婆帮助", help_view()):
            yield res

    async def group_wives(self, event: AstrMessageEvent):
        """群老婆一览：列出今天群里所有人的老婆"""
        gid = str(event.message_obj.group_id)
        uid = str(event.get_sender_id())
        view = group_wives_view(
            self.load_group_config(gid),
            uid,
            self._page_arg(self._command_arg(event, "群老婆")),
            get_today(self.tz),
            self.group_wives_max,
        )
        async for res in self._send_view(event, "群老婆", view, "group_wives_empty"):
            yield res

    async def wife_gallery(self, event: AstrMessageEvent):
        """老婆图鉴：查看自己或 @用户 已解锁的老婆"""
        gid = str(event.message_obj.group_id)
        uid = str(event.get_sender_id())
        tid = self.parse_at_target(event) or uid
        profiles = self.load_group_profiles(gid)

        view = None
        if (profiles.get(tid) or {}).get("wives"):
            view = gallery_view(
                profiles,
                tid,
                uid,
                event.get_sender_name(),
                self._page_arg(self._command_arg(event, "老婆图鉴")),
                get_today(self.tz),
                self.gallery_page_size,
                await self._wife_pool_keys(),
            )
        empty = "gallery_empty" if tid == uid else "gallery_empty_other"
        async for res in self._send_view(event, "老婆图鉴", view, empty):
            yield res

    async def group_gallery(self, event: AstrMessageEvent):
        """群老婆图鉴：全群合计的收集进度；带页码时翻看更早解锁的老婆"""
        gid = str(event.message_obj.group_id)
        uid = str(event.get_sender_id())
        profiles = self.load_group_profiles(gid)

        view = None
        if any(profile["wives"] for profile in profiles.values()):
            view = group_gallery_view(
                profiles,
                uid,
                self._page_arg(self._command_arg(event, "群老婆图鉴")),
                get_today(self.tz),
                self.gallery_page_size,
                await self._wife_pool_keys(),
            )
        async for res in self._send_view(
            event, "群老婆图鉴", view, "group_gallery_empty"
        ):
            yield res

    async def wife_rank(self, event: AstrMessageEvent):
        """老婆排行：图鉴榜、牛王榜、苦主榜；带榜单名时只看该榜"""
        gid = str(event.message_obj.group_id)
        uid = str(event.get_sender_id())
        view = rank_view(
            self.load_group_profiles(gid),
            uid,
            event.get_sender_name(),
            pick_boards(self._command_arg(event, "老婆排行")),
            self.rank_top_n,
            self.rank_single_top_n,
        )
        async for res in self._send_view(event, "老婆排行", view, "rank_empty"):
            yield res

    # ==================== 牛老婆相关 ====================

    async def ntr_wife(self, event: AstrMessageEvent):
        """牛老婆"""
        gid = str(event.message_obj.group_id)
        uid = str(event.get_sender_id())
        nick = event.get_sender_name()
        today = get_today(self.tz)

        tid = self.parse_target(event, "牛老婆")

        # 锁内只收集回复、出锁后统一发送，避免持锁等待消息发送
        replies = []
        async with self.get_group_lock(gid):
            grp = self.records["ntr"].setdefault(gid, {})
            rec = grp.get(uid, {"date": today, "count": 0})
            if rec["date"] != today:
                rec = {"date": today, "count": 0}

            cfg = self.load_group_config(gid)
            if not self.ntr_statuses.get(gid, True):
                replies.append(event.plain_result(self._say("ntr_off")))
            elif not tid or tid == uid:
                key = "ntr_no_target" if not tid else "ntr_self"
                replies.append(event.plain_result(self._say(key, 昵称=nick)))
            elif rec["count"] >= self.ntr_max:
                replies.append(
                    event.plain_result(
                        self._say("ntr_limit", 昵称=nick, 上限=self.ntr_max)
                    )
                )
            elif not has_today_wife(cfg, tid, today):
                replies.append(event.plain_result(self._say("ntr_no_wife")))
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
                        [self._say("new_wife", 收集数=unlocked[uid])]
                        if uid in unlocked
                        else []
                    )

                    text = self._say(
                        "ntr_success",
                        昵称=nick,
                        对方=victim_nick or "对方",
                        **self._wife_values(img),
                    )
                    if self.ntr_streak_penalty > 0:
                        text += "\n" + (
                            self._say("streak_more", 连续次数=streak + 1)
                            if streak
                            else self._say("streak_first")
                        )
                    success = [Plain(text)]
                    if self.revenge_multiplier > 0:
                        # 记下这笔账：被牛的人今天可以找回来一次
                        self._add_revenge(gid, tid, uid, wife_key(img), today)
                        success = [
                            Plain(text + "\n"),
                            At(qq=tid),
                            Plain(" " + self._say("ntr_victim", 昵称=nick)),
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
                    fail = self._say("ntr_fail", 昵称=nick, 剩余次数=remaining)
                    if streak:
                        fail += "\n" + self._say("streak_fail", 连续次数=streak)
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
                replies.append(event.plain_result(self._say("revenge_off")))
            elif not self.ntr_statuses.get(gid, True):
                replies.append(event.plain_result(self._say("ntr_off")))
            elif not foes:
                replies.append(
                    event.plain_result(self._say("revenge_none", 昵称=nick))
                )
            elif tid not in foes:
                replies.append(
                    event.plain_result(self._say("revenge_wrong_target", 昵称=nick))
                )
            elif not has_today_wife(cfg, tid, today):
                # 对方手里没有老婆时不消耗机会
                replies.append(
                    event.plain_result(self._say("revenge_no_wife", 昵称=nick))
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
                        [self._say("new_wife", 收集数=unlocked[uid])]
                        if uid in unlocked
                        else []
                    )
                    outcome = (
                        "老婆夺回来啦"
                        if stolen_key and wife_key(img) == stolen_key
                        else "对方现在的老婆归你了"
                    )
                    replies.append(
                        event.plain_result(
                            self._say("revenge_success", 昵称=nick, 结果=outcome)
                        )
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
                        event.plain_result(self._say("revenge_fail", 昵称=nick))
                    )

        for reply in replies:
            yield reply

    async def switch_ntr(self, event: AstrMessageEvent):
        """切换 NTR 开关（仅管理员）"""
        uid = str(event.get_sender_id())
        nick = event.get_sender_name()

        if uid not in self.admins:
            yield event.plain_result(self._say("no_permission", 昵称=nick))
            return

        gid = str(event.message_obj.group_id)
        async with self.get_group_lock(gid):
            new_status = not self.ntr_statuses.get(gid, True)
            self.ntr_statuses[gid] = new_status
            self.save_ntr_statuses()

        state = "开启" if new_status else "关闭"
        yield event.plain_result(self._say("ntr_switched", 昵称=nick, 状态=state))

    # ==================== 换老婆相关 ====================

    async def change_wife(self, event: AstrMessageEvent):
        """换老婆"""
        gid = str(event.message_obj.group_id)
        uid = str(event.get_sender_id())
        nick = event.get_sender_name()
        today = get_today(self.tz)

        # 图片列表在加锁之前取：需要等网络时，不让本群的其他指令跟着排队
        pool = await self._wife_pool_for_draw()
        replies = []
        # 次数检查、自增与更换老婆在同一临界区内完成，避免并发绕过每日上限
        async with self.get_group_lock(gid):
            recs = self.records["change"].setdefault(gid, {})
            rec = recs.get(uid, {"date": "", "count": 0})

            cfg = self.load_group_config(gid)
            if rec["date"] == today and rec["count"] >= self.change_max_per_day:
                replies.append(
                    event.plain_result(
                        self._say(
                            "change_limit", 昵称=nick, 上限=self.change_max_per_day
                        )
                    )
                )
            elif not has_today_wife(cfg, uid, today):
                replies.append(
                    event.plain_result(self._say("change_no_wife", 昵称=nick))
                )
            else:
                # 先抽到新老婆再替换；抽取失败时老婆和次数都保持不动。
                # 不会再抽到现在这位，否则白白消耗一次次数
                img = self._pick_wife(
                    pool, exclude_key=wife_key(cfg[uid].get("img"))
                )
                if not img:
                    replies.append(
                        event.plain_result(self._say("change_fetch_fail"))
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
            yield event.chain_result(self._say_at("reset_admin", tid, 功能=label))
            return

        # 限额检查与自增在同一临界区内完成
        replies = []
        failed = False
        async with self.get_group_lock(gid):
            grp_reset = self.records["reset"].setdefault(gid, {})
            rec = grp_reset.get(uid, {"date": today, "count": 0})
            if rec.get("date") != today:
                rec = {"date": today, "count": 0}

            # 要重置的那个人今天已经用掉的次数
            target_rec = self.records[category].get(gid, {}).get(tid) or {}
            used = target_rec.get("count", 0) if target_rec.get("date") == today else 0

            if rec["count"] >= self.reset_max_uses_per_day:
                replies.append(
                    event.plain_result(
                        self._say(
                            "reset_limit", 昵称=nick, 上限=self.reset_max_uses_per_day
                        )
                    )
                )
            elif not used:
                # 没有次数可重置时不消耗机会，也不冒被禁言的风险
                who = "你" if tid == uid else "对方"
                replies.append(
                    event.plain_result(
                        self._say("reset_no_need", 昵称=nick, 对象=who, 功能=label)
                    )
                )
            else:
                rec["count"] += 1
                grp_reset[uid] = rec

                if random.random() < self.reset_success_rate:
                    self.records[category].setdefault(gid, {}).pop(tid, None)
                    replies.append(
                        event.chain_result(
                            self._say_at("reset_success", tid, 功能=label)
                        )
                    )
                else:
                    failed = True

                # 自增与可能的删除合并为一次落盘
                self.save_records()

        if failed:
            # 禁言放在锁外；提示按实际结果说，不把没禁成的说成禁言了
            duration = self.reset_mute_duration
            if duration <= 0:
                key = "reset_fail"
            elif await self._mute(event, gid, uid, duration):
                key = "reset_fail_muted"
            else:
                key = "reset_fail_unmuted"
            replies.append(
                event.plain_result(
                    self._say(key, 昵称=nick, 功能=label, 简称=short, 秒数=duration)
                )
            )

        for reply in replies:
            yield reply

    @staticmethod
    async def _mute(event: AstrMessageEvent, gid: str, uid: str, duration: int) -> bool:
        """禁言群成员，返回是否成功

        机器人不是群管理员、对方是群主或管理员、平台不支持禁言时都会失败，只记日志。
        """
        try:
            await event.bot.set_group_ban(
                group_id=int(gid), user_id=int(uid), duration=duration
            )
            return True
        except Exception:
            logger.warning(
                f"群 {gid} 禁言 {uid} 失败：机器人可能不是群管理员，或对方是群主 / 管理员",
                exc_info=True,
            )
            return False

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
                        self._say("swap_limit", 昵称=nick, 上限=self.swap_max_per_day)
                    )
                )
            elif not tid or tid == uid:
                # 次数未用完，再校验是否@了交换对象（保持原版校验顺序）
                replies.append(
                    event.plain_result(self._say("swap_no_target", 昵称=nick))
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
                            self._say("swap_no_wife", 对象=no_wife_who)
                        )
                    )
                else:
                    cancel_note = None
                    if old_req is not None:
                        rec_lim["count"] -= refundable
                        cancel_note = self._say(
                            "swap_replaced_refund" if refundable else "swap_replaced"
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
                            self._say_at("swap_request", tid, 昵称=nick)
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
                replies.append(event.plain_result(self._say("swap_expired")))
            elif not rec or rec.get("target") != tid:
                replies.append(
                    event.plain_result(self._say("swap_no_request", 昵称=nick))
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
                    replies.append(event.plain_result(self._say("swap_changed")))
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
                    success_msg = self._say("swap_success")
                    if unlocked:
                        shown = "、".join(
                            str(names[x] or "对方") for x in (uid, tid) if x in unlocked
                        )
                        success_msg += "\n" + self._say("swap_unlock", 群友=shown)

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
                replies.append(
                    event.plain_result(self._say("swap_expired_reject"))
                )
            elif not rec or rec.get("target") != tid:
                replies.append(
                    event.plain_result(self._say("swap_no_request", 昵称=nick))
                )
            else:
                del grp[uid]
                self.save_swap_requests()
                replies.append(event.chain_result(self._say_at("swap_rejected", uid)))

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
            yield event.plain_result(self._say("swap_none"))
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

        return self._say("swap_cancelled", 数量=len(to_cancel))

    # ==================== 图鉴清理 ====================

    async def clean_gallery(self, event: AstrMessageEvent):
        """清理图鉴（仅管理员）：处理本群图鉴里对不上图片列表的旧记录

        图床给图片改名或删图之后，图鉴里按旧名字记下的角色会一直留着。
        不带参数只预览要改什么；带「确认」时，只有和最近一次预览完全相同的方案才会执行，
        没预览过、预览已过期或图片列表在这期间变了，都改为再预览一次。执行前备份图鉴文件。
        """
        if str(event.get_sender_id()) not in self.admins:
            yield event.plain_result(
                self._say("no_permission", 昵称=event.get_sender_name())
            )
            return

        gid = str(event.message_obj.group_id)
        arg = self._command_arg(event, "清理图鉴").strip(TRAILING_PUNCT)
        confirmed = arg == CONFIRM_WORD
        # 以现在能拿到的图片列表为准；拿不到列表时无从判断，什么都不做
        pool_keys = {wife_key(img) for img in await self._load_wife_pool()} - {""}
        if not pool_keys:
            yield event.plain_result(
                "拿不到图片列表，没法判断哪些是旧记录，请稍后再试~"
            )
            return

        path = os.path.join(self.profile_dir, f"{gid}.json")
        # preview=预览 unseen=要求确认但没有可用的预览 changed=方案和预览时不同 done=已执行
        state = "preview"
        backup = ""
        async with self.get_group_lock(gid):
            try:
                profiles = self.load_group_profiles(gid, strict=True)
                plan = plan_gallery_cleanup(profiles, pool_keys)
                seen = self._cleanup_previews.pop(gid, None)
                if plan["stale"]:
                    scheme = (plan["rename"], plan["remove"])
                    now = time.monotonic()
                    fresh = seen is not None and now - seen[1] <= CLEANUP_CONFIRM_SECONDS
                    if confirmed and fresh and seen[0] == scheme:
                        # 先备份再改；备份或保存失败时图鉴文件保持原样
                        backup = backup_file(path, self.tz)
                        apply_gallery_cleanup(profiles, plan)
                        self.save_group_profiles(gid, profiles)
                        state = "done"
                    else:
                        if confirmed:
                            state = "changed" if fresh else "unseen"
                        self._cleanup_previews[gid] = (scheme, now)
            except Exception:
                logger.error(f"清理群 {gid} 的图鉴失败", exc_info=True)
                plan = None

        if plan is None:
            yield event.plain_result(
                "图鉴清理失败了，图鉴没有被改动，详细原因请看日志~"
            )
            return
        if plan["stale"]:
            # 群里的回复只举几个例子，完整的清单写进日志，方便执行前逐条核对
            logger.info(
                f"群 {gid} 图鉴清理{'已执行' if state == 'done' else '预览'}："
                f"改名 {plan['renamed']} 条 {plan['rename']}"
                f"（其中按角色名认出的：{plan['guessed']}）；"
                f"删除 {plan['removed']} 条 {plan['remove']}"
                + (f"；备份在 {backup}" if backup else "")
            )
        report = self._cleanup_report(
            plan, len(pool_keys), state, f"profile/{os.path.basename(backup)}"
        )
        yield self._plain(event.plain_result(report))

    @staticmethod
    def _cleanup_report(plan: dict, pool_size: int, state: str, backup: str) -> str:
        """图鉴清理的预览或结果；state 的取值见 clean_gallery"""
        if not plan["total"]:
            return "本群还没有图鉴记录，不需要清理~"
        if not plan["stale"]:
            return (
                f"本群图鉴的 {plan['total']} 条记录都能在图片列表里找到，"
                "没有需要清理的旧记录~"
            )

        def examples(keys) -> str:
            names = [
                f"{format_wife(key)} → {format_wife(plan['rename'][key])}"
                if key in plan["rename"]
                else format_wife(key)
                for key in keys
            ]
            shown = "、".join(names[:CLEANUP_EXAMPLES])
            more = len(names) > CLEANUP_EXAMPLES
            return shown + (f" 等 {len(names)} 位角色" if more else "")

        minutes = CLEANUP_CONFIRM_SECONDS // 60
        if state == "done":
            lines = [
                f"【图鉴清理完成】处理了 {plan['stale']} 条旧记录，"
                f"涉及 {plan['users']} 人："
            ]
        else:
            lines = ["【图鉴清理预览】"]
            if state == "unseen":
                lines.append(
                    f"还没有预览过，或者上次预览已经超过 {minutes} 分钟，这次先不执行，请核对："
                )
            elif state == "changed":
                lines.append("要处理的内容和上次预览时不一样了，这次先不执行，请重新核对：")
            lines.append(
                f"图片列表共 {pool_size} 位角色，本群图鉴 {plan['total']} 条记录里"
                f"有 {plan['stale']} 条对不上，涉及 {plan['users']} 人："
            )
        guessed = set(plan["guessed"])
        exact = [key for key in plan["rename"] if key not in guessed]
        if exact:
            count = plan["renamed"] - plan["renamed_guess"]
            lines.append(f"· 写法变了 {count} 条，改成新名字：{examples(exact)}")
        if guessed:
            lines.append(
                f"· 作品改名 {plan['renamed_guess']} 条，按角色名认出，改成新名字"
                f"（请留意是不是同一个角色）：{examples(plan['guessed'])}"
            )
        if plan["remove"]:
            lines.append(
                f"· 删除 {plan['removed']} 条，图片列表里已经没有：{examples(plan['remove'])}"
            )
        if state == "done":
            lines.append(f"清理前的图鉴已备份为数据目录下的 {backup}")
        else:
            if plan["stale"] * 2 > plan["total"]:
                lines.append(
                    "⚠️ 超过一半的记录都对不上，请先确认图片列表地址和本地图库没有配错"
                )
            lines.append(
                f"完整清单见日志。确认无误后在 {minutes} 分钟内发送"
                f"「清理图鉴 {CONFIRM_WORD}」执行，执行前会自动备份图鉴文件"
            )
        return "\n".join(lines)

    # ==================== WebUI 面板 ====================
    # 网页在 views/panel/，从 AstrBot WebUI 的插件详情页打开；下面是它调用的后端接口。
    # 数据怎么整理成页面要的样子在 panel.py，这里负责校验参数、读写文件和加群锁。
    # 接口由 AstrBot 按 WebUI 的登录状态鉴权。能登录 WebUI 的人本来就能改插件配置
    # （包括管理员列表），所以这里不再另设权限；页面传来的参数仍然逐项校验。

    def _register_web_apis(self):
        """注册 WebUI 面板的后端接口；AstrBot 没有插件页面功能时什么都不做"""
        register = getattr(self.context, "register_web_api", None)
        if json_response is None or not callable(register):
            return
        routes = (
            ("overview", self.web_overview, "GET", "面板总览"),
            ("group", self.web_group, "GET", "一个群的数据"),
            ("gallery", self.web_gallery, "GET", "某位群友的图鉴"),
            ("pool", self.web_pool, "GET", "图库里的角色"),
            ("thumbs", self.web_thumbs, "POST", "老婆缩略图"),
            ("ntr", self.web_ntr, "POST", "开关牛老婆功能"),
            ("reset", self.web_reset, "POST", "重置次数"),
            ("swap/cancel", self.web_swap_cancel, "POST", "取消交换请求"),
            ("cleanup", self.web_cleanup, "POST", "清理图鉴"),
            ("local", self.web_local, "GET", "本地图库里的图片"),
            ("local/upload", self.web_local_upload, "POST", "上传图片到本地图库"),
            ("local/replace", self.web_local_replace, "POST", "上传并替换同名图片"),
            ("local/rename", self.web_local_rename, "POST", "给本地图片改名"),
            ("local/delete", self.web_local_delete, "POST", "删除本地图片"),
        )
        try:
            for endpoint, handler, method, desc in routes:
                # 路由必须以插件名开头，页面里调用时只写后面这一段
                register(f"/{PLUGIN_NAME}/{endpoint}", handler, [method], desc)
        except Exception:
            logger.error(
                "注册 WebUI 面板的接口失败，面板用不了，群里的指令不受影响", exc_info=True
            )

    def _known_groups(self) -> list[str]:
        """有数据的群号。页面传来的群号只有在这里面才会被用来拼文件路径"""
        return list_group_ids(
            (self.config_dir, self.profile_dir),
            (*self.records.values(), self.swap_requests, self.ntr_statuses),
        )

    def _web_group_id(self, value) -> str:
        """校验页面传来的群号，不是有数据的群时抛出 PanelError"""
        gid = str(value).strip() if isinstance(value, (str, int)) else ""
        if gid not in self._known_groups():
            raise PanelError("没有这个群的数据，刷新页面再试试", 404)
        return gid

    @staticmethod
    async def _web_body() -> dict:
        """POST 请求里的 JSON；不是 JSON 对象时当作空的"""
        body = await request.json(default={})
        return body if isinstance(body, dict) else {}

    @staticmethod
    def _web_user() -> str:
        """当前登录 WebUI 的用户名，写日志用"""
        return str(getattr(request, "username", None) or "未知用户")

    def _pool_is_local(self) -> bool:
        """现在用的是不是本地图库（img/wife 目录里有图片时只用本地图库）"""
        try:
            with os.scandir(self.img_dir) as entries:
                return any(e.is_file() and is_image_name(e.name) for e in entries)
        except OSError:
            return False

    @web_api
    async def web_overview(self):
        """面板总览：有数据的群，以及图片池的情况"""
        today = get_today(self.tz)
        groups = []
        for gid in self._known_groups():
            try:
                cfg = self.load_group_config(gid)
            except DataUnreadable:
                # 一个群的文件暂时读不出来时，其余的群照常显示
                cfg = {}
            groups.append(
                group_summary(
                    gid,
                    cfg,
                    self.load_group_profiles(gid),
                    today,
                    self.ntr_statuses.get(gid, True),
                )
            )
            # 群多的时候让出事件循环，不卡住群里的指令
            await asyncio.sleep(0)
        groups.sort(key=lambda group: -group["wives_today"])
        pool = await self._load_wife_pool(refresh=False)
        return json_response(
            {
                "today": today,
                "groups": groups,
                "pool": {
                    "images": len(pool),
                    "characters": len({wife_key(img) for img in pool} - {""}),
                    "local": self._pool_is_local(),
                },
            }
        )

    @web_api
    async def web_group(self):
        """一个群的数据：今天的老婆、图鉴、排行、今天用掉的次数、交换请求"""
        gid = self._web_group_id(request.query.get("gid"))
        return json_response(
            group_detail(
                gid,
                self.load_group_config(gid),
                self.load_group_profiles(gid),
                get_today(self.tz),
                self.ntr_statuses.get(gid, True),
                self.records,
                self.swap_requests,
                {
                    "ntr": self.ntr_max,
                    "change": self.change_max_per_day,
                    "reset": self.reset_max_uses_per_day,
                    "swap": self.swap_max_per_day,
                },
                await self._wife_pool_keys(),
            )
        )

    @web_api
    async def web_gallery(self):
        """某位群友的图鉴，带分页"""
        gid = self._web_group_id(request.query.get("gid"))
        uid = request.query.get("uid")
        profiles = self.load_group_profiles(gid)
        if not isinstance(uid, str) or uid not in profiles:
            raise PanelError("这位群友还没有图鉴记录", 404)
        return json_response(
            member_gallery(
                profiles,
                uid,
                request.query.get("page", 1, type=int),
                request.query.get("size", 24, type=int),
                await self._wife_pool_keys(),
                await self._wife_images_by_key(),
            )
        )

    @web_api
    async def web_pool(self):
        """图库里的角色，可以搜索，带分页；只用手上已有的图片列表，不联网"""
        return json_response(
            pool_page(
                await self._load_wife_pool(refresh=False),
                request.query.get("q", ""),
                request.query.get("page", 1, type=int),
                request.query.get("size", 30, type=int),
            )
        )

    @web_api
    async def web_thumbs(self):
        """一批老婆缩略图 {图片标识: data URI}，和图片卡片用的是同一份缓存

        页面在受限的 iframe 里，带不了登录信息去直接取图片，所以缩略图内嵌在 JSON 里。
        只认图片池里有的、或今天被群友抽到的图片标识：它会被用来读本地文件、拼图床地址。
        """
        imgs = (await self._web_body()).get("imgs")
        if not isinstance(imgs, list):
            raise PanelError("imgs 必须是一个列表")
        wanted = list(
            dict.fromkeys(img for img in imgs[:THUMBS_PER_REQUEST] if isinstance(img, str))
        )
        allowed = set(await self._load_wife_pool(refresh=False))
        if any(img not in allowed for img in wanted):
            # 今天的老婆可能不在现在的图片池里：抽到之后图片池从图床换成了本地图片，或者反过来
            allowed |= self._images_in_use()
        sources = {}
        for img in wanted:
            if img in allowed:
                local_path = self._local_image_path(img)
                url = None if local_path else image_url(self.image_base_url, img)
                sources[img] = (local_path, url)
        return json_response({"thumbs": await self.thumbs.load(sources)})

    # ---------- 本地图库 ----------
    # 管理数据目录 img/wife 里的图片。这个目录里有图片时，抽老婆只用这里的图片，
    # 不再使用图床（见 _read_wife_pool）；这条规则不在这里改，页面上会写明。
    # 页面传来的文件名只在两种情况下被用来动文件：通过了 local_image_name 的校验（新建），
    # 或者和目录里现有的文件名完全相同（改名、删除）。

    def _scan_local_images(self) -> list[tuple[str, int, float]]:
        """本地图库里的图片 [(文件名, 字节数, 修改时间)]；同步读目录，放到线程里调用

        只看目录的第一层，认图片的规则和抽老婆时一致；目录读不了时抛出 OSError。
        """
        files = []
        with os.scandir(self.img_dir) as entries:
            for entry in entries:
                if entry.is_file() and is_image_name(entry.name):
                    stat = entry.stat()
                    files.append((entry.name, stat.st_size, stat.st_mtime))
        return files

    def _images_in_use(self) -> set[str]:
        """今天被某位群友抽到的图片标识（所有群）"""
        today = get_today(self.tz)
        used = set()
        for gid in self._known_groups():
            try:
                cfg = self.load_group_config(gid)
            except DataUnreadable:
                continue
            for uid, wife in cfg.items():
                if has_today_wife(cfg, uid, today) and isinstance(wife.get("img"), str):
                    used.add(wife["img"])
        return used

    def _cached_list_size(self) -> int:
        """图床图片列表的缓存里有多少张图片；不联网，没有缓存时为 0"""
        try:
            with open(self.wife_list_cache_file, "r", encoding="utf-8") as f:
                return len(parse_image_list(f.read())[0])
        except (OSError, UnicodeDecodeError):
            return 0

    @staticmethod
    async def _read_upload(upload) -> bytes:
        """把上传的文件读进内存，超过体积上限时抛出 PanelError

        先整个读进来、确认是图片之后再落盘，图库目录里不会留下半截文件或不是图片的东西。
        """
        try:
            await upload.seek(0)
        except Exception:
            pass
        chunks = []
        total = 0
        while True:
            block = await upload.read(1024 * 1024)
            if not block:
                break
            total += len(block)
            if total > MAX_UPLOAD_BYTES:
                limit = MAX_UPLOAD_BYTES // (1024 * 1024)
                raise PanelError(f"图片太大了，单张不能超过 {limit} MB", 413)
            chunks.append(block)
        return b"".join(chunks)

    @web_api
    async def web_local(self):
        """本地图库里的图片，可以搜索、换排序方式，带分页"""
        files = await asyncio.to_thread(self._scan_local_images)
        return json_response(
            local_page(
                files,
                self._images_in_use(),
                self._cached_list_size(),
                request.query.get("q", ""),
                request.query.get("sort", ""),
                request.query.get("page", 1, type=int),
                request.query.get("size", 30, type=int),
            )
        )

    async def _web_local_save(self, overwrite: bool):
        """把上传的一张图片存进本地图库

        文件名就是角色的名字（「作品!角色.jpg」），由页面在上传前拼好；扩展名以图片的
        实际格式为准。已经有同名图片时，overwrite 为 False 不动它，回一个 saved=False。
        """
        upload = (await request.files()).get("file")
        if upload is None or not callable(getattr(upload, "read", None)):
            raise PanelError("没有收到图片")
        # 有的浏览器会带上本机的目录，只取最后一段
        raw = str(getattr(upload, "filename", None) or "").replace("\\", "/")
        name = local_image_name(raw.rsplit("/", 1)[-1])
        if not name:
            raise PanelError(FILE_NAME_RULE)
        data = await self._read_upload(upload)
        ext = sniff_image_ext(data)
        if ext is None or not await asyncio.to_thread(is_decodable_image, data):
            raise PanelError(
                "这个文件不是能用的图片，支持 JPG、PNG、WebP、GIF、BMP", 415
            )
        name = os.path.splitext(name)[0] + ext

        async with self._local_lock:
            existing = [f[0] for f in await asyncio.to_thread(self._scan_local_images)]
            same = find_same_name(existing, name)
            if same and not overwrite:
                return json_response({"saved": False, "reason": "exists", "name": same})
            # 替换时沿用原来那个文件的名字：只有大小写不同时不会多出一个文件
            target = same or name
            await asyncio.to_thread(
                save_bytes, os.path.join(self.img_dir, target), data
            )
        logger.info(
            f"WebUI 面板（{self._web_user()}）往本地图库"
            f"{'替换' if same else '添加'}了图片 {target}（{len(data)} 字节）"
        )
        return json_response(
            {
                "saved": True,
                "name": target,
                "replaced": bool(same),
                # 这是本地图库的第一张图片：从现在起抽老婆只用本地图库
                "first": not existing,
            }
        )

    @web_api
    async def web_local_upload(self):
        """上传一张图片；已经有同名图片时不覆盖"""
        return await self._web_local_save(overwrite=False)

    @web_api
    async def web_local_replace(self):
        """上传一张图片；已经有同名图片时替换它"""
        return await self._web_local_save(overwrite=True)

    @web_api
    async def web_local_rename(self):
        """给本地图库里的一张图片改名（改的是「作品!角色」，扩展名保持不变）"""
        body = await self._web_body()
        old = body.get("name")
        new = local_image_name(body.get("new_name"))
        if not new:
            raise PanelError(FILE_NAME_RULE)
        async with self._local_lock:
            existing = [f[0] for f in await asyncio.to_thread(self._scan_local_images)]
            if not isinstance(old, str) or old not in existing:
                raise PanelError("这张图片已经不在本地图库里了，刷新页面再试试", 409)
            new = os.path.splitext(new)[0] + os.path.splitext(old)[1]
            if new == old:
                raise PanelError("新名字和原来的一样")
            if find_same_name(existing, new, ignore=old):
                raise PanelError("本地图库里已经有同名的图片了", 409)
            os.rename(os.path.join(self.img_dir, old), os.path.join(self.img_dir, new))
        logger.info(
            f"WebUI 面板（{self._web_user()}）把本地图片 {old} 改名为 {new}"
        )
        return json_response(
            {
                "name": new,
                # 角色变了：图鉴里按旧名字记下的记录要用「清理图鉴」处理
                "key_changed": wife_key(old) != wife_key(new),
            }
        )

    @web_api
    async def web_local_delete(self):
        """删除本地图库里的图片；只删目录里确实有的，已经不在的当作删掉了"""
        names = (await self._web_body()).get("names")
        if not isinstance(names, list) or not names:
            raise PanelError("没有选中要删除的图片")
        if len(names) > MAX_DELETE:
            raise PanelError(f"一次最多删除 {MAX_DELETE} 张，请分几次删")
        removed = []
        failed = []
        async with self._local_lock:
            existing = {f[0] for f in await asyncio.to_thread(self._scan_local_images)}
            for name in dict.fromkeys(n for n in names if isinstance(n, str)):
                if name not in existing:
                    continue
                try:
                    os.remove(os.path.join(self.img_dir, name))
                    removed.append(name)
                except OSError:
                    logger.error(f"删除本地图片 {name} 失败", exc_info=True)
                    failed.append(name)
        if removed:
            logger.info(
                f"WebUI 面板（{self._web_user()}）删除了 {len(removed)} 张本地图片：{removed}"
            )
        return json_response(
            {
                "removed": len(removed),
                "failed": failed,
                # 本地图库删空之后，抽老婆改回使用图床的图片列表
                "left": len(existing) - len(removed),
            }
        )

    @web_api
    async def web_ntr(self):
        """开启或关闭一个群的牛老婆功能，和群里的「切换ntr开关状态」改的是同一个开关"""
        body = await self._web_body()
        gid = self._web_group_id(body.get("gid"))
        enabled = body.get("enabled")
        if not isinstance(enabled, bool):
            raise PanelError("enabled 必须是 true 或 false")
        async with self.get_group_lock(gid):
            self.ntr_statuses[gid] = enabled
            self.save_ntr_statuses()
        logger.info(
            f"WebUI 面板（{self._web_user()}）{'开启' if enabled else '关闭'}了"
            f"群 {gid} 的牛老婆功能"
        )
        return json_response({"ntr_on": enabled})

    @web_api
    async def web_reset(self):
        """重置某位群友今天的牛老婆或换老婆次数，等同于管理员在群里「重置牛 / 重置换 @TA」"""
        body = await self._web_body()
        gid = self._web_group_id(body.get("gid"))
        category = body.get("category")
        uid = body.get("uid")
        if category not in RESET_LABELS:
            raise PanelError("只能重置牛老婆或换老婆的次数")
        async with self.get_group_lock(gid):
            grp = self.records[category].get(gid, {})
            if not isinstance(uid, str) or uid not in grp:
                raise PanelError("这位群友今天没有用过次数，不需要重置", 409)
            del grp[uid]
            self.save_records()
        logger.info(
            f"WebUI 面板（{self._web_user()}）重置了群 {gid} 用户 {uid} 的"
            f"{RESET_LABELS[category]}次数"
        )
        return json_response({"reset": True})

    @web_api
    async def web_swap_cancel(self):
        """取消一条待处理的交换请求；今天发起的请求用掉的次数返还给发起者"""
        body = await self._web_body()
        gid = self._web_group_id(body.get("gid"))
        uid = body.get("uid")
        today = get_today(self.tz)
        refunded = False
        async with self.get_group_lock(gid):
            grp = self.swap_requests.get(gid, {})
            if not isinstance(uid, str) or uid not in grp:
                raise PanelError("这条交换请求已经不在了", 409)
            req = grp.pop(uid)
            if not grp:
                self.swap_requests.pop(gid, None)
            rec = self.records["swap"].get(gid, {}).get(uid)
            if (
                req.get("date") == today
                and rec
                and rec.get("date") == today
                and rec.get("count", 0) > 0
            ):
                rec["count"] -= 1
                refunded = True
                self.save_records()
            self.save_swap_requests()
        logger.info(
            f"WebUI 面板（{self._web_user()}）取消了群 {gid} 用户 {uid} 发起的交换请求"
        )
        return json_response({"cancelled": True, "refunded": refunded})

    @web_api
    async def web_cleanup(self):
        """清理图鉴：不带 token 时只预览；带着预览时拿到的 token 才执行

        规则和群里的「清理图鉴」相同（见 clean_gallery）。执行前重新算一遍方案，
        和预览时的不一样（图鉴或图片列表在这期间变了）就不执行，把新的预览交回去。
        执行前同样先备份图鉴文件。
        """
        body = await self._web_body()
        gid = self._web_group_id(body.get("gid"))
        token = body.get("token")
        # 以现在能拿到的图片列表为准；拿不到列表时无从判断，什么都不做
        pool_keys = {wife_key(img) for img in await self._load_wife_pool()} - {""}
        if not pool_keys:
            raise PanelError("拿不到图片列表，没法判断哪些是旧记录，请稍后再试", 503)

        path = os.path.join(self.profile_dir, f"{gid}.json")
        state = "preview"
        backup = ""
        async with self.get_group_lock(gid):
            try:
                profiles = self.load_group_profiles(gid, strict=True)
            except OSError as exc:
                raise DataUnreadable(path) from exc
            plan = plan_gallery_cleanup(profiles, pool_keys)
            digest = cleanup_token(gid, plan)
            if token is not None and plan["stale"]:
                if token == digest:
                    # 先备份再改；备份或保存失败时图鉴文件保持原样
                    backup = backup_file(path, self.tz)
                    apply_gallery_cleanup(profiles, plan)
                    self.save_group_profiles(gid, profiles)
                    # 群里预览过的方案也跟着作废
                    self._cleanup_previews.pop(gid, None)
                    state = "done"
                else:
                    state = "changed"
        if state == "done":
            logger.info(
                f"WebUI 面板（{self._web_user()}）清理了群 {gid} 的图鉴："
                f"改名 {plan['renamed']} 条 {plan['rename']}"
                f"（其中按角色名认出的：{plan['guessed']}）；"
                f"删除 {plan['removed']} 条 {plan['remove']}；备份在 {backup}"
            )
        return json_response(
            cleanup_report(
                plan,
                len(pool_keys),
                state,
                digest,
                f"profile/{os.path.basename(backup)}" if backup else "",
            )
        )

    # ==================== 定时清理 ====================

    async def _daily_cleanup_loop(self):
        """每天零点清理跨天失效的数据：过期交换请求、历史次数记录，以及用不上的缩略图"""
        while True:
            try:
                # 多等一分钟，避免时钟误差导致在日期变更前执行
                await asyncio.sleep(seconds_until_next_midnight(self.tz) + 60)
                await self._cleanup_expired_swap_requests()
                await self._cleanup_expired_records()
                await self._prune_thumbs()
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

    async def _prune_thumbs(self):
        """删掉图片列表里已经没有的图片留下的缩略图缓存

        图床改名、删图，或本地图库里的图片被替换之后，旧的缩略图不会再被用到。
        只看已有的列表缓存，不为这件事发网络请求；拿不到列表时不动缓存。
        """
        pool = await self._load_wife_pool(refresh=False)
        if not pool:
            return

        def prune() -> int:
            return self.thumbs.prune(
                {img: self._local_image_path(img) for img in pool}
            )

        removed = await asyncio.to_thread(prune)
        if removed:
            logger.info(f"已清理 {removed} 张不再使用的老婆缩略图")

    async def terminate(self):
        """插件卸载时停止后台任务：每天零点的清理，以及可能正在进行的图片列表刷新"""
        for name in ("_daily_cleanup_task", "_list_refresh_task"):
            task = getattr(self, name, None)
            if task and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
