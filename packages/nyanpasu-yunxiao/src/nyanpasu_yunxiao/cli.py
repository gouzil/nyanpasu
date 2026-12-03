from __future__ import annotations

import json
import re
import subprocess
from typing import TYPE_CHECKING
from urllib.parse import urlencode, urlparse

from nyanpasu_yunxiao.errors import YunxiaoApiError, YunxiaoCliError

if TYPE_CHECKING:
    from collections.abc import Mapping
    from typing import Any

    from nyanpasu_yunxiao.models import YunxiaoIntegrationConfig

HTTP_STATUS_RE = re.compile(r"HTTP status:\s*(\d+)")
ERROR_CODE_RE = re.compile(r"Code:\s*(\S+)")
ERROR_MESSAGE_RE = re.compile(r"Message:\s*(.+)")


class YunxiaoCli:
    """Thin wrapper around `yunxiao api` for all Codeup and Flow operations."""

    def __init__(self, config: YunxiaoIntegrationConfig) -> None:
        self.config = config
        self.bin = config.cli_bin
        self.endpoint = _endpoint_host(config.endpoint)
        self.organization = config.organization

    def api(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json_body: Any | None = None,
    ) -> Any:
        full_path = _path_with_query(path, params)
        args = [
            self.bin,
            "api",
            method,
            full_path,
            "--plain",
            "--endpoint",
            self.endpoint,
            "--organization",
            self.organization,
        ]
        if json_body is not None:
            args.extend(["--body", json.dumps(json_body, ensure_ascii=False, separators=(",", ":"))])
        output = self._run(args, method=method, path=full_path)
        if not output:
            return None
        try:
            return json.loads(output)
        except json.JSONDecodeError as exc:
            raise YunxiaoCliError(f"yunxiao api {method} {full_path} returned non-JSON output: {output[:500]}") from exc

    def auth_user(self) -> dict[str, str]:
        """Return the CLI account's user id, username, and display name."""
        args = [
            self.bin,
            "auth",
            "status",
            "--json",
            "user",
            "--plain",
            "--endpoint",
            self.endpoint,
            "--organization",
            self.organization,
        ]
        output = self._run(args, method="GET", path="auth status")
        try:
            data = json.loads(output)
        except json.JSONDecodeError as exc:
            raise YunxiaoCliError(f"yunxiao auth status returned non-JSON output: {output[:500]}") from exc
        user = data.get("user") if isinstance(data, dict) else None
        if not isinstance(user, dict):
            raise YunxiaoCliError("yunxiao auth status did not return a user")
        return {key: str(value) for key, value in user.items() if value is not None}

    def _run(self, args: list[str], *, method: str, path: str) -> str:
        try:
            proc = subprocess.run(
                args,
                text=True,
                capture_output=True,
                check=False,
                timeout=self.config.cli_timeout_seconds,
            )
        except FileNotFoundError as exc:
            raise YunxiaoCliError(f"{self.bin} was not found on PATH") from exc
        except subprocess.TimeoutExpired as exc:
            raise YunxiaoCliError(f"{self.bin} {method} {path} timed out") from exc
        if proc.returncode != 0:
            raise _api_error(method, path, proc.stderr or proc.stdout)
        return proc.stdout.strip()


def _endpoint_host(endpoint: str) -> str:
    parsed = urlparse(endpoint if "://" in endpoint else f"https://{endpoint}")
    return parsed.netloc or parsed.path


def _path_with_query(path: str, params: Mapping[str, Any] | None) -> str:
    if not params:
        return path
    query = urlencode({key: value for key, value in params.items() if value is not None})
    if not query:
        return path
    separator = "&" if "?" in path else "?"
    return f"{path}{separator}{query}"


def _api_error(method: str, path: str, text: str) -> YunxiaoApiError:
    status_match = HTTP_STATUS_RE.search(text)
    code_match = ERROR_CODE_RE.search(text)
    message_match = ERROR_MESSAGE_RE.search(text)
    status = int(status_match.group(1)) if status_match else 0
    code = code_match.group(1) if code_match else "CliError"
    message = message_match.group(1).strip() if message_match else text.strip()[:500]
    return YunxiaoApiError(method, path, status, code, message or "yunxiao CLI failed")
