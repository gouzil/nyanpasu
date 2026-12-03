from __future__ import annotations


class YunxiaoApiError(RuntimeError):
    def __init__(self, method: str, path: str, status: int, code: str, message: str) -> None:
        self.method = method
        self.path = path
        self.status = status
        self.code = code
        self.message = message
        super().__init__(f"{method} {path} failed with {status} {code}: {message}")


class YunxiaoCliError(RuntimeError):
    """The yunxiao CLI could not run or returned an unparseable response."""
