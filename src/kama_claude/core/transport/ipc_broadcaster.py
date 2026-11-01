# 兼容旧导入路径，实际实现位于文档约定的 S2 模块。
import sys

import kama_claude.core.ipc.broadcaster as _implementation
from kama_claude.core.ipc.broadcaster import (
    IpcEventBroadcaster,
)

__all__ = ['IpcEventBroadcaster']

sys.modules[__name__] = _implementation
