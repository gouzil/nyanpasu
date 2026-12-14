from __future__ import annotations

import json
import subprocess
from typing import Any

import pytest

from nyanpasu_yunxiao.cli import YunxiaoCli
from nyanpasu_yunxiao.errors import YunxiaoApiError, YunxiaoCliError
from nyanpasu_yunxiao.models import YunxiaoIntegrationConfig, YunxiaoRepoSettings
from nyanpasu_yunxiao.yx_llm import YxLlm


def config() -> YunxiaoIntegrationConfig:
    return YunxiaoIntegrationConfig(
        endpoint="https://openapi-rdc.aliyuncs.com",
        organization="org-1",
        cli_bin="yunxiao",
        cli_timeout_seconds=30,
    )


def test_cli_api_builds_command_and_parses_json(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    def fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured["args"] = args
        captured["kwargs"] = kwargs
        return subprocess.CompletedProcess(args, 0, json.dumps({"ok": True}), "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    result = YunxiaoCli(config()).api(
        "POST",
        "/oapi/v1/example",
        params={"page": 1, "empty": None},
        json_body={"name": "demo"},
    )

    assert result == {"ok": True}
    assert captured["args"][:4] == ["yunxiao", "api", "POST", "/oapi/v1/example?page=1"]
    assert captured["args"][-2:] == ["--body", '{"name":"demo"}']
    assert "--endpoint" in captured["args"]
    assert "openapi-rdc.aliyuncs.com" in captured["args"]
    assert captured["kwargs"]["timeout"] == 30


def test_cli_api_parses_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args,
            1,
            "",
            "X Yunxiao API request failed\n  - HTTP status: 404\n  - Code: NotFound\n  - Message: missing\n",
        )

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(YunxiaoApiError) as excinfo:
        YunxiaoCli(config()).api("GET", "/oapi/v1/example")

    assert excinfo.value.status == 404
    assert excinfo.value.code == "NotFound"
    assert excinfo.value.message == "missing"


def test_yx_llm_commands(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, '{"version": 1}' if "--json" in args else "ok", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    repo = YunxiaoRepoSettings(repo="org/proj/repo", repo_id=42, local_path="/tmp")
    yx = YxLlm(config(), bin="yx-llm", timeout=90)

    assert yx.snapshot(repo, 7) == {"version": 1}
    yx.comment(repo, 7, "summary")
    yx.review_comment(
        repo,
        7,
        path="src/app.py",
        line=9,
        patchset="head-ps",
        from_patchset="base-ps",
        to_patchset="head-ps",
        body="fix",
    )
    yx.review(repo, 7, opinion="NOT_PASS", body="needs work")

    assert calls[0] == ["yx-llm", "mr", "snapshot", "7", "--repo", "org/proj/repo", "--json"]
    assert calls[1][-2:] == ["--body", "summary"]
    assert "--patchset" in calls[2] and "head-ps" in calls[2]
    assert calls[2][-2:] == ["--resolved", "false"]
    assert calls[3][-4:] == ["--opinion", "NOT_PASS", "--body", "needs work"]


def test_yx_llm_comment_images(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, "ok", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    repo = YunxiaoRepoSettings(repo="org/proj/repo", repo_id=42, local_path="/tmp")
    YxLlm(config(), bin="yx-llm").comment(
        repo, 7, "architecture", images=["/tmp/arch.png"], image_branch="review-images"
    )

    assert calls[0][-6:] == [
        "--body",
        "architecture",
        "--image-branch",
        "review-images",
        "--image",
        "/tmp/arch.png",
    ]


def test_yx_llm_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, 1, "", "boom")

    monkeypatch.setattr(subprocess, "run", fake_run)
    repo = YunxiaoRepoSettings(repo="org/proj/repo", repo_id=42, local_path="/tmp")
    with pytest.raises(YunxiaoCliError):
        YxLlm(config()).view(repo, 7)
