from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class ProtocolModel(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class JsonRpcRequest(ProtocolModel):
    jsonrpc: Literal["2.0"] = "2.0"
    id: str
    method: str
    params: dict[str, Any] = Field(default_factory=dict)


class EventPushParams(ProtocolModel):
    event: dict[str, Any]


class EventPushEnvelope(ProtocolModel):
    jsonrpc: Literal["2.0"] = "2.0"
    method: Literal["event.push"] = "event.push"
    params: EventPushParams


class JsonRpcSuccess(ProtocolModel):
    jsonrpc: Literal["2.0"] = "2.0"
    id: str
    result: Any


class JsonRpcErrorObject(ProtocolModel):
    code: int
    message: str
    data: Any = None


class JsonRpcError(ProtocolModel):
    jsonrpc: Literal["2.0"] = "2.0"
    id: str | None = None
    error: JsonRpcErrorObject


PARSE_ERROR = -32700  # 解析错误
INVALID_REQUEST = -32600  # 请求格式错误
METHOD_NOT_FOUND = -32601  # 方法不存在
INVALID_PARAMS = -32602  # 参数错误
INTERNAL_ERROR = -32603  # 服务器内部错误
RUN_ALREADY_ACTIVE = -32000  # 已有任务正在执行


class IpcError(RuntimeError):
    # 保存可通过 JSON-RPC 返回的稳定错误码与消息
    def __init__(self, code: int, message: str) -> None:
        super().__init__(f"[{code}] {message}")
        self.code = code
        self.message = message

    @classmethod
    # 从服务端错误对象构造异常，供待响应 Future 传回命令调用者
    def from_response(cls, error: dict[str, Any]) -> IpcError:
        return cls(error.get("code", INTERNAL_ERROR), error.get("message", "unknown"))


class HandlerError(Exception):
    # 保存业务错误的结构化信息，供 SocketServer 转换为 JSON-RPC 错误
    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.data = data


# 构造一个 JSON-RPC 错误响应对象
def make_error(id: str | None, code: int, message: str, data: Any = None) -> JsonRpcError:
    return JsonRpcError(id=id, error=JsonRpcErrorObject(code=code, message=message, data=data))
