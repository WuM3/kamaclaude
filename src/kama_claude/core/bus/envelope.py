# 兼容旧导入路径，实际实现位于文档约定的 S2 模块。
import sys

import kama_claude.core.ipc.protocol as _implementation
from kama_claude.core.ipc.protocol import (
    INTERNAL_ERROR,
    INVALID_PARAMS,
    INVALID_REQUEST,
    METHOD_NOT_FOUND,
    PARSE_ERROR,
    EventPushEnvelope,
    HandlerError,
    JsonRpcError,
    JsonRpcErrorObject,
    JsonRpcRequest,
    JsonRpcSuccess,
    make_error,
)

__all__ = [
    "JsonRpcRequest",
    "JsonRpcSuccess",
    "JsonRpcErrorObject",
    "JsonRpcError",
    "EventPushEnvelope",
    "HandlerError",
    "PARSE_ERROR",
    "INVALID_REQUEST",
    "METHOD_NOT_FOUND",
    "INVALID_PARAMS",
    "INTERNAL_ERROR",
    "make_error",
]

sys.modules[__name__] = _implementation
