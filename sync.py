"""本地图片与图床的同步：下载本地没有的，更新图床替换过内容的，删除图床已经删除的

图床的图片分在几个目录里（img1/、img2/ …），本地图库只有一层，按文件名对应。
同步由 WebUI 面板发起：先算出方案给人看（plan_sync、sync_report），确认后在后台执行
（GallerySync）。哪些接口能发起、什么时候加锁由 main.py 决定。

图床替换了内容的同名图片，靠文件大小认出来：图床在图片列表旁边发布一份大小清单
（SIZES_FILE，每行「大小<Tab>路径」），本地文件的大小和它不一样就是被替换过。
图床没有这份清单时只按文件名对照，认不出被替换的图片。

只删除、覆盖「来自图床」的图片：每次同步完，把本地和图床都有的文件名记在状态文件里；
以后图床列表里没有了、或者大小变了，而状态文件里记着的，才自动处理。自行添加的图片
不在记录里，同步不会动它们（除非在方案里明确勾选）。删除和覆盖都不能恢复，
所以只在页面上确认过方案之后才执行。
"""

import asyncio
import hashlib
import json
import os
import unicodedata
from datetime import datetime

import aiohttp

from astrbot.api import logger

from .panel import MAX_UPLOAD_BYTES, local_image_name, sniff_image_ext
from .render import image_url, is_decodable_image
from .storage import load_json, save_bytes, save_json

# 图床的图片大小清单：和图片列表放在同一个目录下的这个文件
SIZES_FILE = "sizes.txt"
# 同时下载的图片数，以及单张图片的超时秒数
SYNC_CONCURRENCY = 4
SYNC_TIMEOUT = 60
# 方案里各类图片最多列出的条数，其余只给总数；要逐张勾选的两类多列一些
LIST_LIMIT = 300
PICK_LIMIT = 500
# 进度里最多记下多少个下载失败的文件名
FAILED_LIMIT = 50
# 以前来自图床的图片，这次要删除的超过一半，或者不少于这么多张且超过这个比例时，
# 在方案里提醒先确认图床列表是否完整：列表只取回一部分时，没取回的都会被当成图床删除的
REMOVED_WARN_COUNT = 20
REMOVED_WARN_RATIO = 0.05


def name_key(name: str) -> str:
    """比较文件名用的键：不分大小写，也不分 Unicode 的合成与拆开两种写法

    Windows 和 macOS 的文件系统默认不分大小写；macOS 存下来的文件名是拆开的写法。
    """
    return unicodedata.normalize("NFC", name).casefold()


def base_name(img: str) -> str:
    """图片标识里的文件名部分（去掉图床的目录）"""
    return img.replace("\\", "/").rsplit("/", 1)[-1]


def parse_sizes(text: str, remote) -> dict[str, int]:
    """解析图床的大小清单，返回 {图片标识: 字节数}；只留图床列表里有的图片

    每行是「大小<Tab>路径」，路径和图片列表里的写法相同。格式不对的行直接忽略：
    清单取不到、取到的是别的内容时得到空字典，同步退回只按文件名对照。
    """
    wanted = set(remote)
    sizes = {}
    for line in text.splitlines():
        size, sep, path = line.partition("\t")
        size = size.strip()
        path = path.strip()
        if not sep or path not in wanted:
            continue
        if size.isascii() and size.isdigit() and len(size) <= 12:
            sizes[path] = int(size)
    return sizes


def plan_sync(remote, local, known, remote_sizes=None, local_sizes=None) -> dict:
    """对照图床列表和本地图库，算出同步方案；不联网，不动文件

    remote: 图床列表里的图片标识（带目录，如 img1/作品!角色.jpg）
    local:  本地图库里的文件名
    known:  上次同步后记下的「来自图床」的本地文件名；None 表示还没有同步过
    remote_sizes: 图床大小清单 {图片标识: 字节数}，没有清单时不传
    local_sizes:  本地图片的大小 {文件名: 字节数}

    返回 {
        "download": [(图片标识, 存到本地的文件名)]，图床有、本地没有
        "update":   [(图片标识, 本地文件名)]，同名、大小不同，而且以前来自图床：
                    图床替换了内容，重新下载覆盖
        "differ":   [(图片标识, 本地文件名)]，同名、大小不同，但不在 known 里（自行添加的，
                    或者第一次同步时无法判断来历的）；默认保留
        "removed":  [本地文件名]，以前来自图床、现在图床列表里没有了
        "extra":    [本地文件名]，本地有、图床没有，也不在 known 里；默认保留
        "kept":     [本地文件名]，本地和图床都有，大小相同（或者无从比较）
        "skipped":  [图片标识]，文件名不能用于本地保存，或者和前面的重名
    }
    """
    remote_sizes = remote_sizes or {}
    local_sizes = local_sizes or {}
    local_by_key = {name_key(name): name for name in local}
    targets = {}
    skipped = []
    for img in remote:
        # 文件名来自网络，先过一遍本地文件名的校验
        name = local_image_name(base_name(img))
        key = name_key(name) if name else ""
        if not name or key in targets:
            skipped.append(img)
            continue
        targets[key] = (img, name)

    known_keys = {name_key(name) for name in known or ()}
    download, update, differ, kept = [], [], [], []
    for key, (img, name) in targets.items():
        local_name = local_by_key.get(key)
        if local_name is None:
            download.append((img, name))
            continue
        want = remote_sizes.get(img)
        have = local_sizes.get(local_name)
        if want is None or have is None or want == have:
            kept.append(local_name)
        elif key in known_keys:
            # 覆盖的是本地现有的那个文件，文件名的大小写保持本地的写法
            update.append((img, local_name))
        else:
            differ.append((img, local_name))
    removed = []
    extra = []
    for key, name in local_by_key.items():
        if key in targets:
            continue
        (removed if key in known_keys else extra).append(name)
    return {
        "download": download,
        "update": sorted(update, key=lambda pair: pair[1]),
        "differ": sorted(differ, key=lambda pair: pair[1]),
        "removed": sorted(removed),
        "extra": sorted(extra),
        "kept": sorted(kept),
        "skipped": skipped,
    }


def _names(pairs) -> list[str]:
    return sorted(name for _, name in pairs)


def plan_token(plan: dict) -> str:
    """一份同步方案的指纹：预览时交给页面，开始同步时带回来

    开始前重新算一遍方案，指纹对不上（本地图片在预览之后变了）就不执行。
    """
    scheme = [
        _names(plan["download"]),
        _names(plan["update"]),
        _names(plan["differ"]),
        plan["removed"],
        plan["extra"],
    ]
    text = json.dumps(scheme, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sync_report(
    plan: dict, known, local_count: int, has_sizes: bool, in_use=()
) -> dict:
    """给页面看的同步方案

    has_sizes: 这次有没有拿到图床的大小清单
    in_use:    今天被群友抽到的图片标识，用来标出删除后当天发不出图的那几张
    """

    def group(names, limit=LIST_LIMIT):
        return {"count": len(names), "items": names[:limit]}

    download = _names(plan["download"])
    update = _names(plan["update"])
    differ = _names(plan["differ"])
    removed = len(plan["removed"])
    todo = bool(download or update or plan["removed"])
    used_keys = {name_key(base_name(img)) for img in in_use if isinstance(img, str)}
    return {
        # preview=有要下载、更新或删除的图片 synced=本地已经和图床一致
        "state": "preview" if todo else "synced",
        # 还没有同步过：本地图片的来历无从判断，只列出来由人决定
        "first": known is None,
        # 没有拿到大小清单：只按文件名对照，认不出内容被替换的同名图片
        "sizes": bool(has_sizes),
        "local_images": local_count,
        "remote_images": len(download) + len(update) + len(differ) + len(plan["kept"]),
        "matched": len(plan["kept"]),
        "download": group(download),
        "update": group(update),
        "differ": group(differ, PICK_LIMIT),
        "removed": group(plan["removed"]),
        "extra": group(plan["extra"], PICK_LIMIT),
        "skipped": len(plan["skipped"]),
        # 可能被删除的图片里，今天被群友抽到的那些：图床已删除的（会被删除），
        # 和本地独有的（勾选了才删除）
        "in_use": {
            "removed": [n for n in plan["removed"] if name_key(n) in used_keys],
            "extra": [n for n in plan["extra"] if name_key(n) in used_keys],
        },
        # 以前来自图床的图片这次要删除的很多：多半是图床列表不完整或地址配错了
        "many_removed": bool(known)
        and (
            removed * 2 > len(known)
            or (
                removed >= REMOVED_WARN_COUNT
                and removed > len(known) * REMOVED_WARN_RATIO
            )
        ),
        "token": plan_token(plan),
    }


class GallerySync:
    """执行同步：后台下载到暂存目录，下载完再一起放进图库，然后删除该删除的

    先放暂存目录再一起搬进图库：图库里一有图片，抽老婆就只用本地图片，
    下载到一半就放进去的话，这段时间只能抽到已经下载的那几张。
    停止或多数下载失败时不动图库，暂存目录里已经下载的留着，下次同步接着用。
    """

    def __init__(self, img_dir: str, staging_dir: str, state_file: str, tz):
        self.img_dir = img_dir
        self.staging_dir = staging_dir
        self.state_file = state_file
        self.tz = tz
        self.task: asyncio.Task | None = None
        # 最近一次同步的进度或结果，见 _new_status
        self.status = {"state": "idle"}
        # 同步改动过图库的次数；别处缓存了图库文件列表的，据此知道该重新读了
        self.changes = 0

    # ---------- 状态文件 ----------

    def load_known(self) -> set[str] | None:
        """上次同步后记下的「来自图床」的本地文件名；还没有同步过时返回 None"""
        names = load_json(self.state_file).get("known")
        if not isinstance(names, list):
            return None
        return {name for name in names if isinstance(name, str)}

    def save_known(self, names) -> None:
        save_json(
            self.state_file,
            {
                "known": sorted(set(names)),
                "time": datetime.now(self.tz).strftime("%Y-%m-%d %H:%M:%S"),
            },
            compact=True,
        )

    # ---------- 进度 ----------

    def running(self) -> bool:
        return self.task is not None and not self.task.done()

    def snapshot(self) -> dict:
        """现在的进度，交给页面用；是一份副本，之后进度再变不会跟着变"""
        status = dict(self.status)
        if "failed_names" in status:
            status["failed_names"] = list(status["failed_names"])
        return status

    def _now(self) -> str:
        return datetime.now(self.tz).strftime("%Y-%m-%d %H:%M")

    def _new_status(self, total: int) -> dict:
        return {
            # running=进行中 done=完成 cancelled=被停止 failed=没有完成，图库没有改动
            "state": "running",
            # download=正在下载 apply=正在把图片放进图库、删除该删除的
            "phase": "download",
            "total": total,
            "done": 0,
            "downloaded": 0,
            "failed": 0,
            # failed 里有多少张是「下载到的内容和大小清单对不上」
            "mismatched": 0,
            "failed_names": [],
            "added": 0,
            "updated": 0,
            "deleted": 0,
            "delete_failed": 0,
            "started": self._now(),
            "finished": "",
        }

    # ---------- 执行 ----------

    def start(self, plan: dict, extras, replaces, base_url: str, sizes=None) -> None:
        """在后台开始同步

        extras:   方案的 extra 里勾选了要一并删除的文件名
        replaces: 方案的 differ 里勾选了要用图床的图片覆盖的文件名
        sizes:    图床大小清单 {图片标识: 字节数}，用来核对下载到的内容
        """
        if self.running():
            raise RuntimeError("sync is already running")
        chosen = set(replaces)
        # (图片标识, 本地文件名, 是不是覆盖本地已有的图片)
        jobs = [(img, name, False) for img, name in plan["download"]]
        jobs += [(img, name, True) for img, name in plan["update"]]
        jobs += [(img, name, True) for img, name in plan["differ"] if name in chosen]
        self.status = self._new_status(len(jobs))
        self.task = asyncio.create_task(
            self._run(plan, jobs, list(extras), base_url, dict(sizes or {}))
        )

    async def cancel(self) -> None:
        """停止正在进行的同步并等它收尾；没有在同步时什么都不做

        还在下载时停得下来，图库不会被改动。已经开始把图片放进图库时停不下来：
        这里会等它做完，结束后的状态是「完成」而不是「已停止」。
        """
        task = self.task
        if task is None or task.done():
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    @staticmethod
    async def _finish(work) -> None:
        """等一个不能中途停下的步骤做完：期间被取消也接着等，做完才返回

        work 在线程里执行，线程停不下来。不等的话，会出现一边报告「已停止、
        图库没有改动」，一边线程还在往图库里放图片、删图片的情况。
        """
        task = asyncio.ensure_future(work)
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                if task.cancelled():
                    raise
        task.result()

    async def _run(self, plan, jobs, extras, base_url, sizes) -> None:
        status = self.status
        try:
            await self._download_all(jobs, base_url, sizes, status)
            total = status["total"]
            if total and status["failed"] * 2 > total:
                # 多数没下载下来（多半是网络或图床地址的问题）：不动图库
                status["state"] = "failed"
                logger.error(
                    f"与图床同步：{total} 张图片里有 {status['failed']} 张下载失败，"
                    "图库没有改动，已下载的留在暂存目录"
                )
                return
            status["phase"] = "apply"
            await self._finish(
                asyncio.to_thread(self._apply, plan, jobs, extras, status)
            )
            status["state"] = "done"
            logger.info(
                f"与图床同步完成：新增 {status['added']} 张，更新 {status['updated']} 张，"
                f"删除 {status['deleted']} 张，下载失败 {status['failed']} 张"
            )
        except asyncio.CancelledError:
            # 只会发生在下载阶段：放进图库的那一步不会被打断（见 _finish）
            status["state"] = "cancelled"
            # 被打断的那几张可能已经存好、还没来得及计数：以暂存目录里实际有的为准
            status["downloaded"] = sum(
                os.path.isfile(os.path.join(self.staging_dir, name))
                for _, name, _ in jobs
            )
            raise
        except Exception:
            status["state"] = "failed"
            logger.error("与图床同步失败", exc_info=True)
        finally:
            status["finished"] = self._now()

    @staticmethod
    def _staged_ok(path: str, expected) -> bool:
        """暂存目录里是不是已经有这张图片（上次同步没做完时留下的），而且大小对得上"""
        try:
            return os.path.isfile(path) and (
                expected is None or os.path.getsize(path) == expected
            )
        except OSError:
            return False

    async def _download_all(self, jobs, base_url: str, sizes: dict, status: dict) -> None:
        """把要下载的图片下载到暂存目录；单张失败只记数，不影响其余的"""
        if not jobs:
            return
        await asyncio.to_thread(os.makedirs, self.staging_dir, exist_ok=True)
        gate = asyncio.Semaphore(SYNC_CONCURRENCY)
        timeout = aiohttp.ClientTimeout(total=SYNC_TIMEOUT)

        async def one(session, img: str, name: str) -> None:
            async with gate:
                path = os.path.join(self.staging_dir, name)
                expected = sizes.get(img)
                try:
                    if not await asyncio.to_thread(self._staged_ok, path, expected):
                        data = await self._download(session, image_url(base_url, img))
                        if expected is not None and len(data) != expected:
                            # 图床刚替换过图片、CDN 还在给旧内容时会这样。不采用：
                            # 存下来的话，下次对照大小仍然不一样，每次同步都要再下载一遍
                            status["mismatched"] += 1
                            raise ValueError(
                                f"大小与图床的清单不一致（{len(data)} / {expected} 字节）"
                            )
                        if sniff_image_ext(data) is None or not await asyncio.to_thread(
                            is_decodable_image, data
                        ):
                            raise ValueError("不是有效的图片")
                        await asyncio.to_thread(save_bytes, path, data)
                    status["downloaded"] += 1
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    status["failed"] += 1
                    if len(status["failed_names"]) < FAILED_LIMIT:
                        status["failed_names"].append(name)
                    logger.warning(f"与图床同步：下载 {img} 失败: {exc!r}")
                status["done"] += 1

        async with aiohttp.ClientSession(timeout=timeout) as session:
            await asyncio.gather(*(one(session, img, name) for img, name, _ in jobs))

    @staticmethod
    async def _download(session, url: str) -> bytes:
        """下载一张图片，返回内容；状态码不对或体积超限时抛出 ValueError"""
        async with session.get(url) as resp:
            if resp.status != 200:
                raise ValueError(f"HTTP {resp.status}")
            chunks = []
            total = 0
            async for chunk in resp.content.iter_chunked(64 * 1024):
                total += len(chunk)
                if total > MAX_UPLOAD_BYTES:
                    raise ValueError("图片过大")
                chunks.append(chunk)
        return b"".join(chunks)

    def _apply(self, plan: dict, jobs: list, extras: list, status: dict) -> None:
        """把暂存目录里下载好的图片放进图库，再删除该删除的，并更新状态文件

        同步函数，放到线程里执行。先放进新的再删除旧的，图库不会在中间变空。
        """
        try:
            self._apply_changes(plan, jobs, extras, status)
        finally:
            self.changes += 1

    def _apply_changes(self, plan: dict, jobs: list, extras: list, status: dict) -> None:
        replaced = []
        for _, name, overwrite in jobs:
            staged = os.path.join(self.staging_dir, name)
            if not os.path.isfile(staged):
                continue
            try:
                os.replace(staged, os.path.join(self.img_dir, name))
            except OSError:
                logger.error(f"与图床同步：把 {name} 放进图库失败", exc_info=True)
                continue
            if overwrite:
                status["updated"] += 1
                replaced.append(name)
            else:
                status["added"] += 1
        if replaced:
            # 覆盖不能恢复，把覆盖了哪些完整地记进日志
            logger.info(f"与图床同步：更新了 {len(replaced)} 张本地图片：{replaced}")

        stuck = set()
        deleted = []
        for name in [*plan["removed"], *extras]:
            try:
                os.remove(os.path.join(self.img_dir, name))
                status["deleted"] += 1
                deleted.append(name)
            except OSError:
                status["delete_failed"] += 1
                stuck.add(name)
                logger.error(f"与图床同步：删除 {name} 失败", exc_info=True)
        if deleted:
            # 删除不能恢复，把删了哪些完整地记进日志
            logger.info(f"与图床同步：删除了 {len(deleted)} 张本地图片：{deleted}")

        # 记下现在哪些本地图片来自图床：两边都有的、刚下载的、以前就来自图床的
        # （这次没能更新的下次再更新）、这次勾选后覆盖了的，
        # 以及图床已经删除但没能删掉的（下次同步再删）
        present = {entry.name for entry in os.scandir(self.img_dir) if entry.is_file()}
        from_remote = {
            *plan["kept"],
            *(name for _, name in plan["download"]),
            *(name for _, name in plan["update"]),
            *replaced,
        }
        self.save_known((from_remote | (stuck & set(plan["removed"]))) & present)

        # 暂存目录里剩下的都是更早的同步留下、这次已经用不上的
        try:
            with os.scandir(self.staging_dir) as entries:
                for entry in entries:
                    if entry.is_file():
                        os.remove(entry.path)
        except OSError:
            pass
