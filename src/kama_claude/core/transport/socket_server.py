# 兼容旧导入路径，实际实现位于文档约定的 S2 模块。
import sys

import kama_claude.core.ipc.server as _implementation
from kama_claude.core.ipc.server import (
    CommandHandler,
    SocketServer,
    get_connection_writer,
)

__all__ = ['SocketServer', 'CommandHandler', 'get_connection_writer']

sys.modules[__name__] = _implementation
