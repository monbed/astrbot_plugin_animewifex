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

    def use_t2i(self, flag):
        self.t2i = flag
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


class Event:
    """一条群消息。at 里的人会像 aiocqhttp 那样把「@昵称(QQ号)」拼进 message_str"""

    def __init__(self, text, uid="1001", nick="小明", gid="555", at=(), bot=None):
        chain = [At(qq, f"用户{qq}") for qq in at]
        suffix = "".join(f" @用户{qq}({qq})" for qq in at)
        self.message_str = text + suffix
        self.message_obj = types.SimpleNamespace(
            group_id=gid, message=[*chain, Plain(text)]
        )
        self.uid = uid
        self.nick = nick
        self.bot = bot or Bot()
        self.is_at_or_wake_command = False
        self.sent = []
        self.send_error = None

    def get_sender_id(self):
        return self.uid

    def get_sender_name(self):
        return self.nick

    def get_self_id(self):
        return "10000"

    def get_group_id(self):
        return self.message_obj.group_id

    def plain_result(self, text):
        return Result([Plain(text)])

    def chain_result(self, chain):
        return Result(list(chain))

    async def send(self, result):
        if self.send_error:
            raise self.send_error
        self.sent.append(result)


class Config(dict):
    """插件配置：AstrBotConfig 本身就是 dict"""

    def save_config(self):
        pass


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
