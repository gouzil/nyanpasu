# nyanpasu-yunxiao-reviewer

Yunxiao Codeup merge request review plugin for Nyanpasu.

The plugin accepts Codeup merge request webhooks, polls configured repositories, prepares a review task against the merge request head, and publishes the agent's final message as one global merge request comment. The Nyanpasu core runtime only receives generic `AgentTask` objects.

## Config

```toml
[plugins]
enabled = ["yunxiao_reviewer"]

[integrations.yunxiao]
endpoint = "openapi-rdc.aliyuncs.com"
organization = "your-organization-id"
token_env = "YUNXIAO_TOKEN"

[backends.codex.process]
pass_env = ["YUNXIAO_TOKEN"]

[tasks.kinds."yunxiao_reviewer.review".execution]
backend = "codex"

[plugins.settings.yunxiao_reviewer]
agent_name = "Nyanpasu"
review_language = "Chinese"
poll_enabled = true
poll_interval_seconds = 600
poll_review_existing = false
dry_run = false
post_reviews = true

[plugins.settings.yunxiao_reviewer.repos."your-organization/project/repo"]
repo_id = 1234567
local_path = "/path/to/repo"
git_remote = "https://codeup.aliyun.com/your-organization/project/repo.git"
base_branches = ["main"]
```

`repo_id` is the numeric Codeup repository ID. `local_path` must be a Git checkout that can fetch the configured remote; the service creates one worktree per merge request context and resets it to the reviewed head.

## Webhook

Configure a Codeup repository webhook for merge request events:

- URL: `https://<service-host>/plugins/yunxiao-reviewer/webhook`
- Events: merge request open, update, and reopen.

When `webhook_secret` is set, the plugin accepts the secret from `X-Codeup-Token` or a `?token=` query parameter and makes the webhook route public. Without a secret, the route uses the service's normal bearer authentication.

## Polling

Polling is enabled by default. The first cycle records the current head of each open merge request without reviewing it. Later head changes are submitted once. Set `poll_review_existing = true` to review open merge requests on the first cycle. Polling and webhooks share the head-based dedupe key, so the same head is reviewed once.

## Publication

`post_reviews = true` posts the agent's final message as a global comment. `dry_run = true` disables publication and logs only the review size. The plugin never posts inline comments or resolves discussions yet.
