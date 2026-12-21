"""将操作事件交给应用的标准日志处理器."""

from __future__ import annotations

import logging
from asyncio import CancelledError
from uuid import uuid4

_SENSITIVE = frozenset({"url", "headers", "path", "token", "authorization", "cookie", "password", "body"})


def operation_id() -> str:
    """生成一次操作或物理请求的关联标识.

    Returns:
        不包含 URL、路径、时间或本机身份的标识。
    """
    return uuid4().hex


def emit(
    component: str,
    level: int,
    event: str,
    *,
    operation_id: str,
    stage: str,
    **fields: object,
) -> None:
    """转交结构化事件。监听者失败不会替换业务异常或改变操作结果.

    Args:
        component: 组件名，也是 riotmanifest 下的日志器后缀。
        level: 标准 logging 级别。
        event: 稳定事件名称。
        operation_id: 逻辑操作的关联标识。
        stage: 当前操作阶段。
        **fields: 数值、标识及已脱敏的可选字段。
    """
    logger = logging.getLogger(f"riotmanifest.{component}")
    if not logger.isEnabledFor(level):
        return
    extra = {"component": component, "operation_id": operation_id, "stage": stage, "event": event}
    for key, value in fields.items():
        if key.lower() in _SENSITIVE or isinstance(value, (bytes, bytearray, memoryview)):
            continue
        if isinstance(value, BaseException):
            value = type(value).__name__
        extra[key] = value
    try:
        logger.log(level, event, extra=extra)
    except (Exception, CancelledError):
        # 应用可以安装任意 Filter / Handler。不能让其异常覆盖原始错误或递归写日志。
        return
