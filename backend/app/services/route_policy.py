"""兼容垫片（v2.5.48）：实现已下沉 core.http_routing（无逆向依赖基础层），
connectors/emby 与 emby_server/router 直接用 core 版；存量 import 本模块
仍可用，状态注册表与 core 版同一份（re-export 同一模块对象）。"""
from ..core.http_routing import *  # noqa: F401,F403
from ..core import http_routing as _impl
import sys as _sys
_sys.modules[__name__] = _impl
