"""列表类回复的内容：老婆帮助、群老婆、老婆图鉴、群老婆图鉴、老婆排行

每个列表只算一遍数据，同时给出文字版和图片卡片的数据，两种展示方式的内容由此保持一致：
一边有的信息另一边也要有，改其中一边时记得改另一边（tests 里有对照检查）。

这里不读写文件，也不接触消息事件；卡片里的老婆缩略图由 main.py 在渲染前补上。
"""

from collections import Counter
from dataclasses import dataclass

from .render import clip_text
from .storage import format_wife, has_today_wife, short_date, split_wife_key, wife_key
from .texts import HELP_SECTIONS, HELP_TIP

# 图鉴首页「常遇作品」与群图鉴「收集最多」显示的条目数
GALLERY_TOP_N = 3
# 群图鉴第一页「最近解锁」显示的条目数；更早解锁的从第二页起按图鉴每页数量列出
GALLERY_RECENT_N = 10
# 图片模式下标题里昵称的最大长度，超出部分显示省略号
CARD_NAME_LIMIT = 12
# 图鉴里有、现在图片池里已经没有的角色，在进度旁边这样称呼
GONE_LABEL = "已不在图库"

# 排行榜定义：(榜单名, 单独查看时的关键词, 数值单位)
RANK_BOARDS = {
    "gallery": ("📖 图鉴榜", "图鉴", "位"),
    "ntr_ok": ("🐂 牛王榜", "牛王", "次"),
    "ntr_lost": ("😭 苦主榜", "苦主", "次"),
}


@dataclass
class ListView:
    """一个列表的两种展示

    text: 文字版全文
    card: 图片卡片的数据（templates/base.html 的模板变量）。其中 kind 为 "grid" 的分区里，
          每一格带着 "key"（角色键）和 "img"（图片标识，可能为 None），渲染前换成缩略图
    """

    text: str
    card: dict


# ==================== 共用的小件 ====================


def rank(profiles: dict, board: str) -> list[dict]:
    """计算某个榜单的完整排名，数值为 0 的不上榜

    返回 [{"uid", "name", "value", "rank"}]，按数值从高到低排列。
    数值相同的人名次相同（1、1、3），彼此的先后保持档案里的顺序。
    """
    entries = []
    for uid, profile in profiles.items():
        if board == "gallery":
            value = len(profile["wives"])
        else:
            value = profile["stats"].get(board, 0)
        if value > 0:
            entries.append({"uid": uid, "name": profile["nick"] or uid, "value": value})
    entries.sort(key=lambda entry: -entry["value"])
    for index, entry in enumerate(entries):
        tied = index > 0 and entries[index - 1]["value"] == entry["value"]
        entry["rank"] = entries[index - 1]["rank"] if tied else index + 1
    return entries


def pick_boards(arg: str) -> list[str]:
    """从「老婆排行」后面的参数里找出点名要看的榜单，一个都没写时返回空列表"""
    return [board for board, (_, keyword, _) in RANK_BOARDS.items() if keyword in arg]


def _rank_line(entry: dict, unit: str, me) -> str:
    """文字版榜单里的一行；各个榜单（包括群图鉴的「收集最多」）都用同一种写法"""
    mark = "（你）" if entry is me else ""
    return f"{entry['rank']}. {entry['name']} — {entry['value']} {unit}{mark}"


def _my_rank_line(me: dict, unit: str) -> str:
    """自己不在显示范围内时，榜单下面补的那一行"""
    return f"你：第 {me['rank']} 名 — {me['value']} {unit}"


def _wife_item(key: str, img: str | None = None, **extra) -> dict:
    """卡片里的一格老婆：名字、出处，加上调用方给的角标等"""
    chara, source = split_wife_key(key)
    return {
        "key": key,
        "img": img,
        "initial": chara[:1],
        "name": chara,
        "source": source or "",
        **extra,
    }


def _progress(label: str, keys, pool_keys) -> tuple[str, dict, int]:
    """收集进度，返回 (文字, 卡片数据, 已不在图库的角色数)

    keys: 图鉴里的角色键；pool_keys: 现在图片池里的角色键，拿不到图片列表时为空。
    进度只算图片池里还有的角色：图床改名、删图，或换了一套图库之后，图鉴里按旧名字
    记下的角色不在图片池里，算进去的话已收集数会虚高，甚至超过总数。这些角色单独
    计数，由调用方另起一句说明。拿不到图片列表时无从区分，只显示图鉴里的角色数。
    """
    keys = set(keys)
    if not pool_keys:
        card = {
            "label": label,
            "count": len(keys),
            "total": 0,
            "percent": "0.0",
            "width": 0.0,
        }
        return f"{label} {len(keys)} 位", card, 0
    have = sum(1 for key in keys if key in pool_keys)
    total = len(pool_keys)
    percent = have / total * 100
    card = {
        "label": label,
        "count": have,
        "total": total,
        "percent": f"{percent:.1f}",
        "width": round(percent, 1),
    }
    text = f"{label} {have} / {total} 位（{percent:.1f}%）"
    return text, card, len(keys) - have


def _gone_text(gone: int) -> str:
    """进度后面补的那一句：图鉴里有、图片池里已经没有的角色数"""
    return f"另有 {gone} 位{GONE_LABEL}"


def _gone_stat(gone: int) -> dict:
    return {"label": GONE_LABEL, "value": str(gone), "unit": "位"}


def _top_sources(keys) -> list[tuple[str, int]]:
    """角色键中出现最多的几个作品 [(作品, 数量)]；没有重复出现的作品时返回空列表"""
    counter = Counter(
        source for source in (split_wife_key(key)[1] for key in keys) if source
    )
    top = counter.most_common(GALLERY_TOP_N)
    return top if top and top[0][1] >= 2 else []


def _top_sources_text(top: list[tuple[str, int]]) -> str:
    return "常遇作品：" + "、".join(f"{source}×{n}" for source, n in top)


def _pick_page(asked: int, pages: int) -> tuple[int, str]:
    """把想看的页码落到实际有的页上，返回 (要显示的页码, 说明)

    页码不存在时照样显示最近的一页，但附一句说明，免得以为翻页成功了；
    页码存在时说明为空。群老婆、老婆图鉴和群老婆图鉴共用。
    """
    if asked > pages:
        return pages, f"没有第 {asked} 页，已显示最后一页（共 {pages} 页）"
    if asked < 1:
        return 1, f"页码从 1 开始，已显示第 1 页（共 {pages} 页）"
    return asked, ""


# ==================== 老婆帮助 ====================


def help_view() -> ListView:
    """老婆帮助"""
    blocks = []
    for title, note, _, commands in HELP_SECTIONS:
        rows = [f"【{title}】{note}"]
        for cmd, args, desc in commands:
            usage = f"{cmd} {args}" if args else cmd
            rows.append(f"• {usage} - {desc}")
        blocks.append("\n".join(rows))
    blocks.append(f"💡 提示：{HELP_TIP}")

    card = {
        "accent": "sky",
        "kicker": "HOW TO PLAY",
        "title": "老婆帮助",
        "sections": [
            {
                "kind": "help",
                "title": title,
                "note": card_note,
                "items": [
                    {"cmd": cmd, "args": args, "desc": desc}
                    for cmd, args, desc in commands
                ],
            }
            for title, _, card_note, commands in HELP_SECTIONS
        ],
        "footer": [HELP_TIP],
    }
    return ListView("\n\n".join(blocks), card)


# ==================== 群老婆 ====================


def group_wives_view(
    cfg: dict, uid: str, page: int, today: str, page_size: int
) -> ListView | None:
    """群老婆一览：今天群里所有人的老婆；今天还没有人抽时返回 None

    cfg: 群的老婆记录 {用户: {"img", "date", "owner"}}
    uid: 发指令的人
    page: 想看的页码，超出范围时取最近的一页，并在内容里说明这个页码不存在
    page_size: 每页列出的老婆数
    """
    owners_by_wife = {}
    image_by_wife = {}
    for owner_id, wife in cfg.items():
        if not has_today_wife(cfg, owner_id, today):
            continue
        key = wife_key(wife.get("img"))
        if key:
            owner = str(wife.get("owner") or "神秘群友")
            owners_by_wife.setdefault(key, []).append(owner)
            image_by_wife.setdefault(key, wife.get("img"))
    if not owners_by_wife:
        return None

    # 发指令的人自己的老婆排在最前，不用翻页就看得到；
    # 其次是撞老婆的，其余保持原有顺序
    my_key = wife_key(cfg[uid].get("img")) if has_today_wife(cfg, uid, today) else ""
    items = sorted(owners_by_wife.items(), key=lambda kv: (kv[0] != my_key, -len(kv[1])))
    pages = (len(items) - 1) // page_size + 1
    page, page_note = _pick_page(page, pages)
    start = (page - 1) * page_size
    shown = items[start : start + page_size]
    next_hint = f"发送「群老婆 {page + 1}」查看下一页" if page < pages else ""
    total = sum(len(owners) for owners in owners_by_wife.values())
    clashes = sum(1 for _, owners in items if len(owners) > 1)

    head = f"【今日群老婆】共 {total} 人 · {len(items)} 位老婆"
    if clashes:
        head += f" · 撞老婆 {clashes} 组"
    lines = [head]
    if pages > 1:
        lines.append(f"—— 第 {page}/{pages} 页 ——")
    if page_note:
        lines.append(page_note)
    for key, owners in shown:
        mark = "💥 " if len(owners) > 1 else ""
        mine = "👉 " if key == my_key else ""
        lines.append(f"{mine}{mark}{'、'.join(owners)}：{format_wife(key)}")
    if next_hint:
        lines.append(next_hint)

    grid = [
        _wife_item(
            key,
            image_by_wife[key],
            foot="、".join(owners),
            mark="撞" if len(owners) > 1 else "",
            badge="我的" if key == my_key else "",
            mine=key == my_key,
        )
        for key, owners in shown
    ]
    stats = [
        {"label": "抽老婆", "value": str(total), "unit": "人"},
        {"label": "老婆", "value": str(len(items)), "unit": "位"},
    ]
    if clashes:
        stats.append({"label": "撞老婆", "value": str(clashes), "unit": "组"})
    footer = [f"第 {page} / {pages} 页"] if pages > 1 else []
    if page_note:
        footer.append(page_note)
    if next_hint:
        footer.append(next_hint)
    card = {
        "accent": "peach",
        "kicker": "TODAY'S WIVES",
        "title": "今日群老婆",
        "stats": stats,
        "sections": [{"kind": "grid", "cols": 4, "items": grid}],
        "footer": footer,
    }
    return ListView("\n".join(lines), card)


# ==================== 老婆图鉴 ====================


def gallery_view(
    profiles: dict,
    tid: str,
    uid: str,
    sender_name: str,
    page: int,
    today: str,
    page_size: int,
    pool_keys,
) -> ListView | None:
    """老婆图鉴：tid 已解锁的老婆；图鉴还是空的时返回 None

    profiles: 群图鉴档案 {用户: 档案}
    tid / uid: 图鉴的主人 / 发指令的人
    page: 想看的页码，超出范围时取最近的一页，并在内容里说明这个页码不存在
    pool_keys: 现在图片池里的角色键，拿不到图片列表时为空；进度只算其中有的角色。
               名次和排行榜仍按图鉴里的全部记录算，不随图片池变动
    """
    profile = profiles.get(tid)
    if not profile or not profile["wives"]:
        return None

    if tid == uid:
        name = sender_name or profile["nick"] or "你"
    else:
        name = profile["nick"] or "对方"
    # 图鉴主人在本群图鉴榜上的名次
    gallery_rank = next(
        (e["rank"] for e in rank(profiles, "gallery") if e["uid"] == tid), 0
    )
    # 最近解锁的排在前面
    wives = sorted(profile["wives"].items(), key=lambda kv: (kv[1], kv[0]), reverse=True)
    pages = (len(wives) - 1) // page_size + 1
    page, page_note = _pick_page(page, pages)
    start = (page - 1) * page_size
    page_wives = wives[start : start + page_size]

    ntr_ok = profile["stats"].get("ntr_ok", 0)
    ntr_lost = profile["stats"].get("ntr_lost", 0)
    revenge_ok = profile["stats"].get("revenge_ok", 0)
    next_hint = f"发送「老婆图鉴 {page + 1}」查看下一页" if page < pages else ""
    # 「常遇作品」只在第一页显示
    top_sources = _top_sources(profile["wives"]) if page == 1 else []

    progress, progress_card, gone = _progress("已收集", profile["wives"], pool_keys)
    if gallery_rank:
        progress += f"，本群第 {gallery_rank} 名"
    if gone:
        progress += "，" + _gone_text(gone)
    lines = [f"【{name}的老婆图鉴】", progress]
    if ntr_ok or ntr_lost:
        battle = f"牛到 {ntr_ok} 次 · 被牛 {ntr_lost} 次"
        if revenge_ok:
            battle += f" · 复仇成功 {revenge_ok} 次"
        lines.append(battle)
    if top_sources:
        lines.append(_top_sources_text(top_sources))
    if pages > 1:
        lines.append(f"—— 第 {page}/{pages} 页 ——")
    if page_note:
        lines.append(page_note)
    for key, date in page_wives:
        lines.append(f"{short_date(date, today)} {format_wife(key)}")
    if next_hint:
        lines.append(next_hint)

    grid = [_wife_item(key, badge=short_date(date, today)) for key, date in page_wives]
    stats = []
    if gallery_rank:
        stats.append({"label": "本群第", "value": str(gallery_rank), "unit": "名"})
    if ntr_ok or ntr_lost:
        stats += [
            {"label": "牛到", "value": str(ntr_ok), "unit": "次"},
            {"label": "被牛", "value": str(ntr_lost), "unit": "次"},
        ]
        if revenge_ok:
            stats.append({"label": "复仇成功", "value": str(revenge_ok), "unit": "次"})
    if gone:
        stats.append(_gone_stat(gone))
    footer = [f"第 {page} / {pages} 页"] if pages > 1 else []
    if page_note:
        footer.append(page_note)
    if next_hint:
        footer.append(next_hint)
    card = {
        "accent": "pink",
        "kicker": "WIFE GALLERY",
        "title": f"{clip_text(name, CARD_NAME_LIMIT)}的老婆图鉴",
        "progress": progress_card,
        "stats": stats,
        "tags_title": "常遇作品",
        "tags": [{"text": source, "count": n} for source, n in top_sources],
        "sections": [{"kind": "grid", "cols": 4, "items": grid}],
        "footer": footer,
    }
    return ListView("\n".join(lines), card)


# ==================== 群老婆图鉴 ====================


def group_gallery_view(
    profiles: dict, uid: str, page: int, today: str, page_size: int, pool_keys
) -> ListView | None:
    """群老婆图鉴：全群合计的收集进度与解锁记录；全群都还没有解锁记录时返回 None

    第一页是总览：进度、收集最多的人、常遇作品，加最近解锁的 GALLERY_RECENT_N 位。
    从第二页起只列更早解锁的角色，每页 page_size 位，一直能翻到本群最早解锁的那一位。

    profiles: 群图鉴档案 {用户: 档案}
    uid: 发指令的人
    page: 想看的页码，超出范围时取最近的一页，并在内容里说明这个页码不存在
    pool_keys: 现在图片池里的角色键，拿不到图片列表时为空；进度只算其中有的角色
    """
    # 每个角色在本群最早的解锁记录：{角色键: (日期, 解锁者)}
    first_unlock = {}
    for owner_id, profile in profiles.items():
        for key, date in profile["wives"].items():
            current = first_unlock.get(key)
            if current is None or date < current[0]:
                first_unlock[key] = (date, profile["nick"] or owner_id)
    if not first_unlock:
        return None

    # 最近解锁的排在前面
    unlocks = sorted(
        first_unlock.items(), key=lambda kv: (kv[1][0], kv[0]), reverse=True
    )
    earlier = max(len(unlocks) - GALLERY_RECENT_N, 0)
    pages = 1 + (earlier + page_size - 1) // page_size
    page, page_note = _pick_page(page, pages)
    if page == 1:
        shown = unlocks[:GALLERY_RECENT_N]
        list_title = "最近解锁"
    else:
        start = GALLERY_RECENT_N + (page - 2) * page_size
        shown = unlocks[start : start + page_size]
        list_title = "更早解锁"
    next_hint = (
        f"发送「群老婆图鉴 {page + 1}」查看更早解锁的老婆" if page < pages else ""
    )

    collectors = rank(profiles, "gallery")
    progress, progress_card, gone = _progress("全群已收集", first_unlock, pool_keys)
    progress += f"，{len(collectors)} 人参与"
    stats = [{"label": "参与", "value": str(len(collectors)), "unit": "人"}]
    if gone:
        progress += "，" + _gone_text(gone)
        stats.append(_gone_stat(gone))
    lines = ["【本群老婆图鉴】", progress]
    sections = []
    top_sources = []
    # 「收集最多」和「常遇作品」只在第一页显示
    if page == 1:
        top_collectors = collectors[:GALLERY_TOP_N]
        # 发指令的人自己的名次；已经在前几名里时只做标记，不重复列出
        me = next((e for e in collectors if e["uid"] == uid), None)
        me_listed = me is not None and me in top_collectors
        top_sources = _top_sources(first_unlock)

        lines.append("收集最多：")
        lines += [_rank_line(e, "位", me) for e in top_collectors]
        if me and not me_listed:
            lines.append(_my_rank_line(me, "位"))
        if top_sources:
            lines.append(_top_sources_text(top_sources))
        medals = [
            {
                "rank": e["rank"],
                "name": e["name"],
                "value": f"{e['value']} 位",
                "me": e is me,
            }
            for e in top_collectors + ([] if me is None or me_listed else [me])
        ]
        sections.append({"kind": "medals", "title": "收集最多", "items": medals})

    if pages > 1:
        lines.append(f"—— 第 {page}/{pages} 页 ——")
    if page_note:
        lines.append(page_note)
    lines.append(f"{list_title}：")
    for key, (date, name) in shown:
        lines.append(f"{short_date(date, today)} {format_wife(key)} — {name}")
    if next_hint:
        lines.append(next_hint)

    grid = [
        _wife_item(key, badge=short_date(date, today), foot=name)
        for key, (date, name) in shown
    ]
    sections.append({"kind": "grid", "title": list_title, "cols": 5, "items": grid})
    footer = [f"第 {page} / {pages} 页"] if pages > 1 else []
    if page_note:
        footer.append(page_note)
    if next_hint:
        footer.append(next_hint)
    card = {
        "accent": "violet",
        "kicker": "GROUP GALLERY",
        "title": "本群老婆图鉴",
        "progress": progress_card,
        "stats": stats,
        "tags_title": "常遇作品",
        "tags": [{"text": source, "count": n} for source, n in top_sources],
        "sections": sections,
        "footer": footer,
    }
    return ListView("\n".join(lines), card)


# ==================== 老婆排行 ====================


def rank_view(
    profiles: dict,
    uid: str,
    sender_name: str,
    selected: list[str],
    top_n: int,
    single_top_n: int,
) -> ListView | None:
    """老婆排行：图鉴榜、牛王榜、苦主榜；三个榜都看而本群还没有任何数据时返回 None

    selected: 点名要看的榜单（RANK_BOARDS 的键），空列表表示三个榜都看。
              点名的榜单没有数据时照常出榜，榜单里显示「暂无数据」
    top_n / single_top_n: 同时看几个榜时每个榜的人数 / 只看一个榜时的人数
    """
    boards = selected or list(RANK_BOARDS)
    limit = single_top_n if len(boards) == 1 else top_n
    full = {board: rank(profiles, board) for board in boards}
    if not selected and not any(full.values()):
        return None
    rankings = {board: entries[:limit] for board, entries in full.items()}
    # 发指令的人在各榜的名次；没有数据（未上榜）时为 None
    mine = {
        board: next((e for e in entries if e["uid"] == uid), None)
        for board, entries in full.items()
    }
    hint = (
        ""
        if selected
        else f"发送「老婆排行 图鉴 / 牛王 / 苦主」查看单个榜单的前 {single_top_n} 名"
    )

    lines = ["【本群老婆排行】"]
    sections = []
    for board in boards:
        title, _, unit = RANK_BOARDS[board]
        ranking = rankings[board]
        me = mine[board]
        best = ranking[0]["value"] if ranking else 1

        lines.append(f"{title}（前 {limit} 名）")
        rows = [
            {
                "rank": entry["rank"],
                "no": str(entry["rank"]),
                "name": entry["name"],
                "value": entry["value"],
                "unit": unit,
                "bar": max(6, round(entry["value"] / best * 100)),
                "me": entry is me,
            }
            for entry in ranking
        ]
        if not ranking:
            lines.append("暂无数据")
        else:
            lines += [_rank_line(entry, unit, me) for entry in ranking]
            # 自己不在榜上显示的范围内时，在榜单下面单独补一行
            if me is None:
                lines.append("你：未上榜")
                rows.append(
                    {
                        "rank": 0,
                        "no": "–",
                        "name": sender_name or "你",
                        "note": "未上榜",
                        "me": True,
                        "out": True,
                    }
                )
            elif me not in ranking:
                lines.append(_my_rank_line(me, unit))
                rows.append(
                    {
                        "rank": me["rank"],
                        "no": str(me["rank"]),
                        "name": me["name"],
                        "value": me["value"],
                        "unit": unit,
                        "bar": max(6, round(me["value"] / best * 100)),
                        "me": True,
                        "out": True,
                    }
                )
        sections.append(
            {
                "kind": "rank",
                # 榜单名前面的表情只用于文字版，渲染服务不一定有表情字体
                "title": title.split(" ", 1)[-1],
                "note": f"前 {limit} 名",
                "empty": "暂无数据",
                "items": rows,
            }
        )
    if hint:
        lines.append(hint)

    card = {
        "accent": "gold",
        "kicker": "WIFE RANKING",
        "title": "本群老婆排行",
        "sections": sections,
        "footer": [hint] if hint else [],
    }
    return ListView("\n".join(lines), card)
