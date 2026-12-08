"""测试用的替身：不安装 AstrBot 也能导入插件

只模拟插件用到的那一小部分接口，够把指令跑通、看到回复内容即可；
真实的收发消息、文转图服务、协议端行为这里验证不了，仍然要在 AstrBot 里实测。
"""

import importlib
import importlib.util
import logging
import os
import sys
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PACKAGE = "astrbot_plugin_animewifex"
# 文转图替身返回的图片内容：只有文件头是真的
FAKE_JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 64


class Plain:
    def __init__(self, text):
        self.text = text

    def __repr__(self):
        return f"Plain({self.text!r})"


class At:
    def __init__(self, qq, name=""):
        self.qq = qq
        self.name = name

    def __repr__(self):
        return f"At({self.qq})"


class Image:
    def __init__(self, kind, value):
        self.kind = kind
        self.value = value

    @classmethod
    def fromFileSystem(cls, path):
        return cls("file", path)

    @classmethod
    def fromURL(cls, url):
        return cls("url", url)

    @classmethod
    def fromBytes(cls, data):
        return cls("bytes", data)

    def __repr__(self):
        value = self.value if self.kind == "url" else "…"
        return f"Image({self.kind}:{value})"


class Result:
    """event.plain_result / chain_result 的返回值"""

    def __init__(self, chain):
        self.chain = chain
        self.t2i = None
        # 插件有没有声明这条回复是否按 Markdown 发送（None=没有声明）
        self.markdown = None

    def use_t2i(self, flag):
        self.t2i = flag
        return self

    def use_markdown(self, flag=True):
        self.markdown = flag
        return self

    @property
    def text(self):
        """消息链里的文字，@ 写成 [@QQ号]，图片写成 [图片]"""
        parts = []
        for comp in self.chain:
            if isinstance(comp, Plain):
                parts.append(comp.text)
            elif isinstance(comp, At):
                parts.append(f"[@{comp.qq}]")
            else:
                parts.append("[图片]")
        return "".join(parts)


class Bot:
    def __init__(self, can_mute=True):
        self.can_mute = can_mute
        self.bans = []

    async def set_group_ban(self, group_id, user_id, duration):
        if not self.can_mute:
            raise RuntimeError("not admin")
        self.bans.append((group_id, user_id, duration))


class QQOfficialClient:
    """qq-botpy 的 Client 的替身：只有禁言用到的两个接口

    群里的禁言没有封装好的方法，走 api._http.request(route, json=...)；
    频道里的禁言是 api.mute_member(...)。can_mute=False 时两个都失败（机器人不是管理员）；
    timeout=True 仿造请求超时：qq-botpy 这时不抛异常，只返回 None。
    频道的禁言成功时平台回 204、没有内容，qq-botpy 给出的同样是 None。
    """

    def __init__(self, can_mute=True, timeout=False):
        self.can_mute = can_mute
        self.timeout = timeout
        self.requests = []
        self.muted = []
        self.api = types.SimpleNamespace(
            _http=types.SimpleNamespace(request=self._request),
            mute_member=self._mute_member,
        )

    async def _request(self, route, json=None):
        if not self.can_mute:
            raise RuntimeError("forbidden")
        if self.timeout:
            return None
        self.requests.append((route, json))
        return {}

    async def _mute_member(self, guild_id, user_id, mute_end_timestamp=None, mute_seconds=None):
        if not self.can_mute:
            raise RuntimeError("forbidden")
        if not self.timeout:
            self.muted.append((guild_id, user_id, mute_seconds))
        return None


class Event:
    """一条群消息，各平台适配器给出的样子不同，按 platform 仿造

    aiocqhttp（默认）: at 里是 QQ 号，message_str 里拼着「@昵称(QQ号)」，event.bot 是协议端
    qq_official(_webhook): at 里是成员 ID，At(qq=成员ID)，message_str 里留着 <@成员ID>；
                      markup=True 仿造旧版适配器：不解析 @ 别人，只在文字里留标记。
                      event.bot 是 qq-botpy 的客户端；guild 不为空表示这是频道里的消息
                      （原始消息带频道 ID），否则是群消息（原始消息带群 ID）
    别的平台名按 aiocqhttp 的样子仿造，只是 get_platform_name() 不同。
    text 是去掉唤醒前缀和 @机器人 之后的文字；at_first=True 时 @ 写在文字前面。
    """

    SELF_IDS = {"qq_official": "BOT0PENID", "qq_official_webhook": "BOT0PENID"}

    def __init__(
        self,
        text,
        uid="1001",
        nick="小明",
        gid="555",
        at=(),
        bot=None,
        platform="aiocqhttp",
        at_first=False,
        markup=False,
        guild="",
    ):
        self.platform = platform
        self.self_id = self.SELF_IDS.get(platform, "10000")
        raw = None
        if platform.startswith("qq_official"):
            # 机器人自己总是被 @ 到的；它的标记已经被适配器从文字里去掉
            chain = [At(self.self_id, "")] + ([] if markup else [At(qq, "") for qq in at])
            marks = [f"<@{qq}>" for qq in at]
            self.bot = bot or QQOfficialClient()
            raw = (
                types.SimpleNamespace(guild_id=guild, channel_id=gid)
                if guild
                else types.SimpleNamespace(group_openid=gid)
            )
        else:
            chain = [At(qq, f"用户{qq}") for qq in at]
            marks = [f"@用户{qq}({qq})" for qq in at]
            self.bot = bot or Bot()
        parts = [*marks, text] if at_first else [text, *marks]
        self.message_str = " ".join(part for part in parts if part)
        self.message_obj = types.SimpleNamespace(
            group_id=gid, message=[*chain, Plain(text)], raw_message=raw
        )
        self.uid = uid
        self.nick = nick
        self.is_at_or_wake_command = False
        self.sent = []
        self.send_error = None
        # 插件有没有调用 stop_event()：调用后这条消息不再交给后面的插件和 LLM
        self.stopped = False

    def stop_event(self):
        self.stopped = True

    def get_platform_name(self):
        return self.platform

    def get_sender_id(self):
        return self.uid

    def get_sender_name(self):
        return self.nick

    def get_self_id(self):
        return self.self_id

    def plain_result(self, text):
        return Result([Plain(text)])

    def chain_result(self, chain):
        return Result(list(chain))

    async def send(self, result):
        if self.send_error:
            raise self.send_error
        self.sent.append(result)


class Config(dict):
    """插件配置：AstrBotConfig 本身就是 dict

    saved 是保存过的次数；save_error 不为空时保存会抛出它，用来模拟配置文件写不进去。
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.saved = 0
        self.save_error = None

    def save_config(self, replace_config=None):
        if self.save_error:
            raise self.save_error
        self.saved += 1


class Context:
    def __init__(self, timezone="Asia/Shanghai"):
        self._config = {"timezone": timezone}
        # 插件注册的 WebUI 接口 {路由: (处理函数, 方法)}
        self.web_apis = {}

    def get_config(self, umo=None):
        return self._config

    def register_web_api(self, route, view_handler, methods, desc):
        self.web_apis[route] = (view_handler, methods)


class OldContext:
    """没有插件页面功能的旧版 AstrBot 的上下文"""

    def __init__(self, timezone="Asia/Shanghai"):
        self._config = {"timezone": timezone}

    def get_config(self, umo=None):
        return self._config


class WebResponse:
    """astrbot.api.web.json_response / error_response 的返回值"""

    def __init__(self, data, status_code):
        self.data = data
        self.status_code = status_code


def json_response(data=None, *, status_code=200, headers=None):
    return WebResponse({} if data is None else data, status_code)


def error_response(message, *, status_code=400, data=None, headers=None):
    return WebResponse({"status": "error", "message": message, "data": data}, status_code)


class WebQuery(dict):
    """request.query：值都是字符串，get 可以带类型转换"""

    def get(self, key, default=None, type=None):
        if key not in self:
            return default
        value = str(self[key])
        if type is None:
            return value
        try:
            return type(value)
        except (TypeError, ValueError):
            return default


class WebUpload:
    """上传的文件（astrbot.api.web.PluginUploadFile 的替身）"""

    def __init__(self, filename, data: bytes):
        self.filename = filename
        self.content_type = "application/octet-stream"
        self._data = data
        self._pos = 0

    async def seek(self, offset):
        self._pos = offset

    async def read(self, size=-1):
        end = len(self._data) if size < 0 else self._pos + size
        chunk = self._data[self._pos : end]
        self._pos += len(chunk)
        return chunk


class WebRequest:
    """astrbot.api.web.request 的替身：测试先填 query / body / upload，再调用接口"""

    def __init__(self):
        self.username = "tester"
        self.query = WebQuery()
        self.body = {}
        # 上传接口收到的文件；None 表示请求里没有带文件
        self.upload = None

    async def json(self, default=None):
        return default if self.body is None else self.body

    async def files(self):
        return WebQuery() if self.upload is None else {"file": self.upload}


class Star:
    def __init__(self, context, config=None):
        self.context = context
        # 测试可以改写：每次渲染收到的 (模板, 数据, 参数)，以及要不要让渲染失败
        self.rendered = []
        self.render_error = None

    async def html_render(self, tmpl, data, return_url=True, options=None):
        if self.render_error:
            raise self.render_error
        self.rendered.append((tmpl, data, options))
        path = os.path.join(StarTools.data_dir, f"t2i_{len(self.rendered)}.jpg")
        with open(path, "wb") as f:
            f.write(FAKE_JPEG)
        return path


class StarTools:
    data_dir = ""

    @classmethod
    def get_data_dir(cls, name=None):
        return cls.data_dir


def _passthrough(*_args, **_kwargs):
    def wrap(func):
        return func

    return wrap


class _NoNetwork:
    """aiohttp 的替身：测试不联网，任何请求都当作失败"""

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def get(self, *args, **kwargs):
        raise OSError("tests do not use the network")


def install():
    """把替身装进 sys.modules；已经装过或环境里有真的 AstrBot 时不重复装"""
    if "astrbot" in sys.modules:
        return

    def module(name, **attrs):
        mod = types.ModuleType(name)
        mod.__dict__.update(attrs)
        sys.modules[name] = mod
        return mod

    logger = logging.getLogger("astrbot-test")
    logger.addHandler(logging.NullHandler())
    logger.propagate = False

    event_filter = module(
        "astrbot.api.event.filter",
        EventMessageType=types.SimpleNamespace(GROUP_MESSAGE="group"),
        event_message_type=_passthrough,
    )
    module("astrbot")
    module("astrbot.api", logger=logger, AstrBotConfig=Config)
    module("astrbot.api.star", Star=Star, Context=Context, StarTools=StarTools)
    event = module("astrbot.api.event", filter=event_filter, AstrMessageEvent=Event)
    event.__path__ = []
    module("astrbot.api.message_components", At=At, Plain=Plain, Image=Image)
    module(
        "astrbot.api.web",
        json_response=json_response,
        error_response=error_response,
        request=WebRequest(),
    )
    if importlib.util.find_spec("aiohttp") is None:
        module(
            "aiohttp",
            ClientTimeout=lambda **kwargs: None,
            ClientSession=_NoNetwork,
        )


def load_plugin(root=ROOT, package=PACKAGE):
    """把插件目录当作一个包导入，返回其中的 main 模块

    插件内部用的是相对导入，不能直接 import main。
    """
    install()
    if package not in sys.modules:
        spec = importlib.util.spec_from_file_location(
            package,
            os.path.join(root, "__init__.py"),
            submodule_search_locations=[root],
        )
        pkg = importlib.util.module_from_spec(spec)
        sys.modules[package] = pkg
    return importlib.import_module(f"{package}.main")
