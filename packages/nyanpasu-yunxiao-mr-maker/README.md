# nyanpasu-yunxiao-mr-maker

Yunxiao Codeup merge request creation plugin for Nyanpasu.

It accepts a task request, prepares a branch workspace, and asks the selected backend to implement the change, commit, and push the required branch. The post-process hook creates the Codeup merge request through the OpenAPI, records the result, and optionally follows up on later merge request activity.

## Config

```toml
[plugins]
enabled = ["yunxiao_mr_maker"]

[integrations.yunxiao]
endpoint = "openapi-rdc.aliyuncs.com"
organization = "your-organization-id"
cli_bin = "yunxiao"

[tasks.kinds."yunxiao_mr_maker.create".execution]
backend = "codex"

[plugins.settings.yunxiao_mr_maker]
branch_prefix = "nyanpasu"
default_base_branch = "main"
dry_run = false
draft = false
follow_up_enabled = true
follow_up_interval_seconds = 600

[plugins.settings.yunxiao_mr_maker.repos."your-organization/project/repo"]
repo_id = 1234567
local_path = "/path/to/repo"
git_remote = "https://codeup.aliyun.com/your-organization/project/repo.git"
base_branches = ["main"]
pipeline_ids = [123456] # Optional Flow pipelines used for follow-up CI evidence.
```

The service account needs an authenticated `yunxiao` CLI; all Codeup access goes through `yunxiao api`. The agent needs Git push access to `git_remote`. `dry_run = true` asks the agent to commit locally without pushing or creating a merge request.

## API

```http
POST /plugins/yunxiao-mr-maker/tasks
```

```json
{
   "repo": "your-organization/project/repo",
   "task": "Implement the requested change and update tests.",
   "base_branch": "main",
   "title": "Implement requested change"
}
```

`GET /plugins/yunxiao-mr-maker/tasks/<task_id>` returns the recorded status: `published`, `no_changes`, `dry_run`, or `failed`, plus the merge request URL when available.

The agent ends with `MR_READY: <branch>` after pushing. The service then creates the merge request; the agent must not create it itself. `NO_MR: <reason>` and `DRY_RUN: <summary>` are also accepted.

## Follow-up

When `follow_up_enabled = true`, the plugin records the merge requests it created and polls them every `follow_up_interval_seconds`. When a managed merge request is closed or merged, it submits a `TaskAction.CLEANUP` task for the same context, so the core service removes the branch worktree. New activity submits a `yunxiao_mr_maker.followup` task on the same context and branch workspace. Follow-up work pushes to the existing branch and never opens another merge request. The poller uses merge request state, head, comment counts, Flow CI status, and update time as its digest. Follow-up prompts include the current unresolved comments and Flow CI status/logs when `pipeline_ids` are configured.
