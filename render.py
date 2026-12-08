"""图片模式的渲染辅助：卡片模板的加载，截图参数，成品图片的检查与保存，老婆缩略图的生成与缓存

插件类必须定义在 main.py；这里只放与 AstrBot 无关的辅助逻辑，由 main.py 调用。
"""

import asyncio
import base64
import hashlib
import io
import json
import os
import time
import uuid
from functools import lru_cache
from urllib.parse import quote

import aiohttp

from astrbot.api import logger

# 卡片宽度（CSS 像素），与模板里的 viewport、body 宽度保持一致
CARD_WIDTH = 720
# 清晰度等级：文转图服务按对应倍率渲染，出图宽度 = 卡片宽度 × 倍率（720 / 936 / 1296 像素）
SCALE_LEVELS = ("normal", "high", "ultra")
DEFAULT_SCALE = "ultra"
IMAGE_TYPES = ("jpeg", "png")
DEFAULT_IMAGE_TYPE = "jpeg"
DEFAULT_JPEG_QUALITY = 90
# 一次渲染（上传模板、截图、取回成品）的最长等待秒数，超时改用文字回复
DEFAULT_RENDER_TIMEOUT = 40
# 成品图片的体积上限，超过视为异常
MAX_CARD_BYTES = 20 * 1024 * 1024
# 文转图服务偶尔会断开连接或返回错误页，拿到的不是图片时再试的次数（含第一次）
RENDER_ATTEMPTS = 2
# 以「本地文件」方式发送时，成品图片在数据目录里保留的秒数，过后自动清理
CARD_KEEP_SECONDS = 600


def render_options(
    scale: str = DEFAULT_SCALE,
    image_type: str = DEFAULT_IMAGE_TYPE,
    quality: int = DEFAULT_JPEG_QUALITY,
) -> dict:
    """传给 AstrBot 文转图服务的截图参数

    viewport_height 取很小的值：整页截图的高度会跟随内容，矮卡片下方不会留白；
    device_scale_factor_level 决定渲染倍率，倍率越高文字越清晰、图片越大（旧版服务会忽略它）。
    """
    options = {
        "full_page": True,
        "type": image_type if image_type in IMAGE_TYPES else DEFAULT_IMAGE_TYPE,
        "viewport_width": CARD_WIDTH,
        "viewport_height": 100,
        "device_scale_factor_level": scale if scale in SCALE_LEVELS else DEFAULT_SCALE,
    }
    # 截图接口只允许 JPEG 带 quality，PNG 带上会报错
    if options["type"] == "jpeg":
        options["quality"] = min(100, max(1, int(quality)))
    return options


def looks_like_image(data: bytes) -> bool:
    """按文件头判断是不是 JPEG / PNG，用来识别渲染服务返回的错误页"""
    return data[:3] == b"\xff\xd8\xff" or data[:8] == b"\x89PNG\r\n\x1a\n"


def load_rendered(path) -> bytes:
    """读取文转图服务回传并已存成文件的图片，检查后返回内容并删掉这个临时文件

    AstrBot 保存回传内容时不看状态码，服务出错时存下来的是一段报错文字，
    所以这里按文件头确认它确实是图片；不是图片、体积异常或读不到时抛出 ValueError。
    """
    if not isinstance(path, str) or not path:
        raise ValueError(f"文转图服务没有返回图片文件: {path!r}")
    try:
        with open(path, "rb") as f:
            data = f.read(MAX_CARD_BYTES + 1)
    except OSError as exc:
        raise ValueError(f"读取渲染结果失败: {exc!r}") from exc
    try:
        os.remove(path)
    except OSError:
        pass
    if not data or len(data) > MAX_CARD_BYTES or not looks_like_image(data):
        raise ValueError("文转图服务返回的不是有效的图片")
    return data


def store_card(card_dir: str, data: bytes) -> str:
    """把成品图片存进数据目录供按文件发送，返回文件路径；顺手清掉过期的旧图

    同步函数，调用方需放到线程里执行；写不进去时抛出 OSError。
    """
    os.makedirs(card_dir, exist_ok=True)
    now = time.time()
    with os.scandir(card_dir) as entries:
        for entry in entries:
            try:
                if entry.is_file() and now - entry.stat().st_mtime > CARD_KEEP_SECONDS:
                    os.remove(entry.path)
            except OSError:
                pass
    ext = "png" if data[:4] == b"\x89PNG" else "jpg"
    path = os.path.join(card_dir, f"{int(now)}_{uuid.uuid4().hex[:8]}.{ext}")
    with open(path, "wb") as f:
        f.write(data)
    return path


# 缩略图尺寸：卡片里最大的格子约 143×190 CSS 像素。
# 缩略图内嵌在模板里一起上传给渲染服务，尺寸和质量取在「够清晰」与「上传够快」之间
THUMB_SIZE = (228, 304)
THUMB_QUALITY = 78
# 下载原图：并发数、单张超时、单张体积上限
DOWNLOAD_CONCURRENCY = 6
DOWNLOAD_TIMEOUT = 8
MAX_IMAGE_BYTES = 12 * 1024 * 1024
# 一次渲染里准备缩略图的总时限，到点后没拿到的用占位图
THUMB_BUDGET = 12
# 某张图处理失败后，这段时间内不再重试，避免每次渲染都卡在同一张坏图上
FAIL_RETRY_SECONDS = 600

# 卡片模板目录：base.html 是所有模板共用的结构，base.css 是共用的排版；
# 每个子目录是一套模板，style.css 管外观，deco.html 放装饰图形，template.json 写名称和简介
TEMPLATES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "templates")
DEFAULT_TEMPLATE = "sweet"
# 配置里表示「每次出图随机选一套」的取值
RANDOM_TEMPLATE = "random"
_STYLE_MARK = "/*@style*/"
_DECO_MARK = "<!--@deco-->"


def _read_template_file(*parts: str) -> str:
    with open(os.path.join(TEMPLATES_DIR, *parts), "r", encoding="utf-8") as f:
        return f.read()


@lru_cache(maxsize=1)
def list_templates() -> dict[str, dict]:
    """扫描模板目录，返回 {模板名: {"title": 显示名, "desc": 简介}}，按 template.json 的 order 排序

    同步读文件且结果会缓存，首次调用请放到线程里；模板目录读不到时抛出 OSError。
    """
    found = []
    for entry in sorted(os.listdir(TEMPLATES_DIR)):
        if not os.path.isfile(os.path.join(TEMPLATES_DIR, entry, "style.css")):
            continue
        try:
            meta = json.loads(_read_template_file(entry, "template.json"))
        except (OSError, ValueError):
            meta = None
        if not isinstance(meta, dict):
            meta = {}
        order = meta.get("order")
        title = meta.get("title")
        desc = meta.get("desc")
        found.append(
            (
                order if isinstance(order, int) else 1000,
                entry,
                {
                    "title": title if isinstance(title, str) and title else entry,
                    "desc": desc if isinstance(desc, str) else "",
                },
            )
        )
    found.sort(key=lambda item: item[:2])
    return {entry: info for _, entry, info in found}


@lru_cache(maxsize=None)
def load_card_template(name: str) -> str:
    """拼出一套模板的完整 Jinja2 HTML：共用结构 + 共用排版 + 该模板的外观与装饰

    渲染服务只接受单个模板字符串，不能用 include，所以在这里拼好。
    模板名必须是 list_templates() 里有的；不认识的名字抛 ValueError，文件读不到抛 OSError。
    """
    if name not in list_templates():
        raise ValueError(f"未知的卡片模板: {name!r}")
    style = _read_template_file("base.css") + "\n" + _read_template_file(name, "style.css")
    try:
        deco = _read_template_file(name, "deco.html")
    except FileNotFoundError:
        deco = ""
    base = _read_template_file("base.html")
    if _STYLE_MARK not in base or _DECO_MARK not in base:
        raise ValueError("模板 base.html 缺少样式或装饰的占位标记")
    return base.replace(_STYLE_MARK, style).replace(_DECO_MARK, deco.strip())


def clip_text(text, limit: int) -> str:
    """把过长的文字截断并加省略号，用于标题等不能自动省略的位置"""
    text = str(text or "")
    return text if len(text) <= limit else text[: max(limit - 1, 1)] + "…"


def image_url(base_url: str, img: str) -> str:
    """拼出图片的下载地址，对路径中的特殊字符做转义"""
    return base_url + quote(img, safe="/!$&'()*+,;=:@")


def make_thumbnail(source) -> bytes | None:
    """把图片（文件路径或字节）裁成固定尺寸的 JPEG 缩略图，失败返回 None

    同步函数，含解码与缩放，调用方需放到线程里执行。
    """
    try:
        # Pillow 随 AstrBot 安装；极端情况下缺失时退回占位图，不影响文字内容
        from PIL import Image, ImageOps
    except ImportError:
        return None
    try:
        opened = Image.open(io.BytesIO(source) if isinstance(source, bytes) else source)
        with opened as im:
            # JPEG 可以在解码阶段就缩小，省内存也更快
            im.draft("RGB", (THUMB_SIZE[0] * 2, THUMB_SIZE[1] * 2))
            if getattr(im, "is_animated", False):
                im.seek(0)
            im = ImageOps.exif_transpose(im)
            if im.mode in ("RGBA", "LA", "PA") or (
                im.mode == "P" and "transparency" in im.info
            ):
                # 透明图铺白底，避免透明区域变黑
                rgba = im.convert("RGBA")
                canvas = Image.new("RGB", rgba.size, (255, 255, 255))
                canvas.paste(rgba, mask=rgba.getchannel("A"))
                im = canvas
            else:
                im = im.convert("RGB")
            # 立绘的脸通常在上半部分，裁切时偏上取景
            thumb = ImageOps.fit(
                im, THUMB_SIZE, Image.Resampling.LANCZOS, centering=(0.5, 0.15)
            )
            buf = io.BytesIO()
            thumb.save(buf, "JPEG", quality=THUMB_QUALITY, optimize=True)
            return buf.getvalue()
    except Exception:
        return None


def is_decodable_image(data: bytes) -> bool:
    """图片内容能不能正常解码，用来挡住文件头像图片、实际已经损坏的文件

    同步函数，含解码，调用方需放到线程里执行。没有 Pillow 时无从判断，当作可以。
    """
    try:
        import PIL  # noqa: F401
    except ImportError:
        return True
    return make_thumbnail(data) is not None


class ThumbnailStore:
    """把老婆图片缩成小图并缓存到数据目录，以 data URI 形式内嵌进卡片

    内嵌而不是让渲染服务自己去拉图：本地图库的图片渲染服务访问不到，
    图床原图又大又多，逐张加载容易超时；缩略图只生成一次，之后直接读缓存。
    """

    def __init__(self, cache_dir: str):
        self.cache_dir = cache_dir
        # {图片标识: 上次失败的时间}
        self._failed: dict[str, float] = {}
        # {图床里的图片标识: 版本标记}，由插件按图床的大小清单填入。图床换了图而
        # 文件名没变时，标记跟着变，旧的缩略图就不会再被用到
        self.versions: dict[str, str] = {}

    def _cache_path(self, img: str, local_path: str | None) -> str:
        """缓存文件路径；换图后自动重新生成

        本地图片把修改时间算进去，图床的图片把版本标记算进去（没有标记时只按名字）。
        """
        stamp = self.versions.get(img, "")
        if local_path:
            try:
                stamp = str(os.path.getmtime(local_path))
            except OSError:
                stamp = ""
        digest = hashlib.sha1(f"{img}|{stamp}".encode("utf-8")).hexdigest()
        return os.path.join(self.cache_dir, f"{digest}.jpg")

    def _read_cached(self, sources: dict) -> tuple[dict[str, bytes], dict[str, str]]:
        """同步读取已有缓存，返回 (命中的缩略图, 未命中的缓存路径)"""
        os.makedirs(self.cache_dir, exist_ok=True)
        hits, misses = {}, {}
        for img, (local_path, _) in sources.items():
            path = self._cache_path(img, local_path)
            try:
                with open(path, "rb") as f:
                    data = f.read()
            except OSError:
                data = b""
            if data:
                hits[img] = data
            else:
                misses[img] = path
        return hits, misses

    @staticmethod
    def _write_cache(path: str, data: bytes) -> None:
        """原子写入缓存文件，失败只影响下次是否命中缓存"""
        tmp_path = f"{path}.{os.getpid()}.tmp"
        try:
            with open(tmp_path, "wb") as f:
                f.write(data)
            os.replace(tmp_path, path)
        except OSError:
            try:
                os.remove(tmp_path)
            except OSError:
                pass

    def prune(self, sources: dict) -> int:
        """删掉不属于 sources 的缓存文件，返回删掉的数量

        sources: {图片标识: 本地文件路径或 None}，现在图片池里的全部图片。
        图床改名、删图，或本地图片被替换之后，旧缩略图不会再被读到，留着只占地方。
        同步函数，要逐个查看本地图片的修改时间，调用方需放到线程里执行。
        """
        keep = {
            os.path.basename(self._cache_path(img, local_path))
            for img, local_path in sources.items()
        }
        removed = 0
        try:
            with os.scandir(self.cache_dir) as entries:
                stale = [
                    entry.path
                    for entry in entries
                    if entry.is_file() and entry.name not in keep
                ]
        except OSError:
            # 缓存目录还没建出来，或者读不了：没有可清理的
            return 0
        for path in stale:
            try:
                os.remove(path)
                removed += 1
            except OSError:
                pass
        # 顺手丢掉早已过了重试间隔的失败记录
        now = time.monotonic()
        self._failed = {
            img: when
            for img, when in self._failed.items()
            if now - when < FAIL_RETRY_SECONDS
        }
        return removed

    async def _download(self, session, url: str) -> bytes | None:
        """下载原图，状态码不对或体积超限时返回 None"""
        async with session.get(url) as resp:
            if resp.status != 200:
                return None
            if (resp.content_length or 0) > MAX_IMAGE_BYTES:
                return None
            data = await resp.read()
        return data if 0 < len(data) <= MAX_IMAGE_BYTES else None

    async def _make(self, img, local_path, url, cache_path, session, gate):
        """生成一张缩略图并写入缓存，任何失败都返回 None"""
        try:
            async with gate:
                if local_path:
                    source = local_path
                elif url and session is not None:
                    source = await self._download(session, url)
                else:
                    source = None
                thumb = (
                    await asyncio.to_thread(make_thumbnail, source) if source else None
                )
                if thumb:
                    await asyncio.to_thread(self._write_cache, cache_path, thumb)
                return thumb
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug(f"生成缩略图失败: {img}: {exc!r}")
            return None

    async def load(self, sources: dict) -> dict[str, str]:
        """批量取得缩略图

        sources: {图片标识: (本地文件路径或 None, 下载地址或 None)}
        返回 {图片标识: data URI}；拿不到的图片不出现在结果里，由模板显示占位。
        """
        if not sources:
            return {}
        try:
            hits, misses = await asyncio.to_thread(self._read_cached, sources)
        except OSError:
            logger.error("读取缩略图缓存失败，本次不显示老婆图片", exc_info=True)
            return {}

        now = time.monotonic()
        todo = {
            img: path
            for img, path in misses.items()
            if now - self._failed.get(img, -FAIL_RETRY_SECONDS) >= FAIL_RETRY_SECONDS
        }
        if todo:
            jobs = {img: (*sources[img], path) for img, path in todo.items()}
            if any(not local_path and url for local_path, url, _ in jobs.values()):
                timeout = aiohttp.ClientTimeout(total=DOWNLOAD_TIMEOUT)
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    hits.update(await self._generate(jobs, session))
            else:
                hits.update(await self._generate(jobs, None))

        return {
            img: "data:image/jpeg;base64," + base64.b64encode(data).decode("ascii")
            for img, data in hits.items()
        }

    async def _generate(self, jobs: dict, session) -> dict[str, bytes]:
        """并发生成缺失的缩略图，整体不超过 THUMB_BUDGET 秒

        jobs: {图片标识: (本地文件路径, 下载地址, 缓存路径)}
        """
        gate = asyncio.Semaphore(DOWNLOAD_CONCURRENCY)
        tasks = {
            asyncio.ensure_future(
                self._make(img, local_path, url, cache_path, session, gate)
            ): img
            for img, (local_path, url, cache_path) in jobs.items()
        }
        made = {}
        try:
            await asyncio.wait(tasks, timeout=THUMB_BUDGET)
            now = time.monotonic()
            for task, img in tasks.items():
                if not task.done():
                    # 超时未完成的不算失败，下次渲染继续尝试
                    continue
                thumb = None if task.cancelled() or task.exception() else task.result()
                if thumb:
                    made[img] = thumb
                    self._failed.pop(img, None)
                else:
                    self._failed[img] = now
        finally:
            # 超时或本协程被取消时，收掉还没跑完的任务，调用方随后关闭连接
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        return made
