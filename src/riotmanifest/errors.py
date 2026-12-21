"""两个宿主共用的错误码与 Python 操作上下文."""

from __future__ import annotations

from typing import Any


class ManifestError(Exception):
    """读取、校验或写入失败。即使没有日志，调用方也可以按字段处理."""

    def __init__(
        self,
        code: str,
        stage: str,
        *,
        retryable: bool = False,
        **context: Any,
    ) -> None:
        """记录稳定标识和已脱敏的上下文.

        Args:
            code: 失败类型，如 hash_mismatch。
            stage: 失败阶段，如 verify。
            retryable: 可否更换数据源后重试。
            **context: 操作、清单、请求及分片标识，或预期值与实际值。
        """
        self.code = code
        self.stage = stage
        self.retryable = retryable
        self.context = context
        self.expected = context.get("expected")
        self.actual = context.get("actual")
        self.manifest_id = context.get("manifest_id")
        self.chunk_id = context.get("chunk_id")
        self.bundle_id = context.get("bundle_id")
        self.file_index = context.get("file_index")
        self.operation_id = context.get("operation_id")
        self.request_id = context.get("request_id")
        # 默认异常文本不拼接外部 URL、系统错误消息或文件路径。
        detail = ""
        if self.expected is not None or self.actual is not None:
            detail = f" (expected={self.expected}, actual={self.actual})"
        super().__init__(f"{stage}/{code}{detail}")

    def with_context(self, **fields: Any) -> ManifestError:
        """复制失败并补充本次调用的信息，保持共享请求中其他等待者的上下文独立.

        Args:
            **fields: 新增或替换的上下文。

        Returns:
            拥有独立 traceback 的异常。
        """
        return ManifestError(self.code, self.stage, retryable=self.retryable, **(self.context | fields))
