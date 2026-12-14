from __future__ import annotations

import json
import os
import subprocess
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from nyanpasu_yunxiao.errors import YunxiaoCliError

if TYPE_CHECKING:
    from nyanpasu_yunxiao.models import YunxiaoIntegrationConfig, YunxiaoRepoSettings


class YxLlm:
    """Thin wrapper around the `yx-llm` CLI (the Codeup analogue of `gh-llm`)."""

    def __init__(self, config: YunxiaoIntegrationConfig, *, bin: str = "yx-llm", timeout: float = 120) -> None:
        self.config = config
        self.bin = bin
        self.timeout = timeout

    def view(self, repo: YunxiaoRepoSettings, iid: int) -> str:
        return self.run(["mr", "view", str(iid), "--repo", repo.repo])

    def snapshot(self, repo: YunxiaoRepoSettings, iid: int) -> dict[str, Any]:
        output = self.run(["mr", "snapshot", str(iid), "--repo", repo.repo, "--json"])
        try:
            data = json.loads(output)
        except json.JSONDecodeError as exc:
            raise YunxiaoCliError(f"yx-llm snapshot returned non-JSON output: {output[:500]}") from exc
        if not isinstance(data, dict):
            raise YunxiaoCliError("yx-llm snapshot response must be a JSON object")
        return data

    def comments(self, repo: YunxiaoRepoSettings, iid: int) -> str:
        return self.run(["mr", "comments", str(iid), "--repo", repo.repo])

    def checks(self, repo: YunxiaoRepoSettings, iid: int) -> str:
        return self.run(["mr", "checks", str(iid), "--repo", repo.repo])

    def diff_start(self, repo: YunxiaoRepoSettings, iid: int, *, path: str | None = None) -> str:
        args = ["mr", "diff-start", str(iid), "--repo", repo.repo]
        if path:
            args.extend(["--path", path])
        return self.run(args)

    def comment(
        self,
        repo: YunxiaoRepoSettings,
        iid: int,
        body: str,
        *,
        reply_to: str | None = None,
        images: list[str] | None = None,
        image_branch: str | None = None,
    ) -> str:
        if images and not image_branch:
            raise YunxiaoCliError("image_branch is required when uploading comment images")
        args = ["mr", "comment", str(iid), "--repo", repo.repo, "--body", body]
        if reply_to:
            args.extend(["--reply-to", reply_to])
        if image_branch:
            args.extend(["--image-branch", image_branch])
        for image in images or []:
            args.extend(["--image", image])
        return self.run(args)

    def review_comment(
        self,
        repo: YunxiaoRepoSettings,
        iid: int,
        *,
        path: str,
        line: int,
        patchset: str,
        from_patchset: str,
        to_patchset: str,
        body: str,
        resolved: bool = False,
        images: list[str] | None = None,
        image_branch: str | None = None,
    ) -> str:
        if images and not image_branch:
            raise YunxiaoCliError("image_branch is required when uploading comment images")
        args = [
            "mr",
            "review-comment",
            str(iid),
            "--repo",
            repo.repo,
            "--path",
            path,
            "--line",
            str(line),
            "--patchset",
            patchset,
            "--from-patchset",
            from_patchset,
            "--to-patchset",
            to_patchset,
            "--body",
            body,
            "--resolved",
            "true" if resolved else "false",
        ]
        if image_branch:
            args.extend(["--image-branch", image_branch])
        for image in images or []:
            args.extend(["--image", image])
        return self.run(args)

    def review(self, repo: YunxiaoRepoSettings, iid: int, *, opinion: str, body: str | None = None) -> str:
        if opinion not in {"PASS", "NOT_PASS"}:
            raise ValueError("yx-llm review opinion must be PASS or NOT_PASS")
        args = ["mr", "review", str(iid), "--repo", repo.repo, "--opinion", opinion]
        if body:
            args.extend(["--body", body])
        return self.run(args)

    def run(self, args: list[str]) -> str:
        endpoint = urlparse(
            self.config.endpoint if "://" in self.config.endpoint else f"https://{self.config.endpoint}"
        ).netloc
        env = os.environ | {
            "YUNXIAO_ENDPOINT": endpoint or self.config.endpoint,
            "YUNXIAO_ORGANIZATION": self.config.organization,
        }
        try:
            proc = subprocess.run(
                [self.bin, *args],
                text=True,
                capture_output=True,
                check=False,
                timeout=self.timeout,
                env=env,
            )
        except FileNotFoundError as exc:
            raise YunxiaoCliError(f"{self.bin} was not found on PATH") from exc
        except subprocess.TimeoutExpired as exc:
            raise YunxiaoCliError(f"{self.bin} {' '.join(args)} timed out") from exc
        if proc.returncode != 0:
            message = (proc.stderr or proc.stdout).strip() or "yx-llm failed"
            raise YunxiaoCliError(message[:1000])
        return proc.stdout.strip()
