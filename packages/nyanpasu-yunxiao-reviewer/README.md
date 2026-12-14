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
cli_bin = "yunxiao"

[tasks.kinds."yunxiao_reviewer.review".execution]
backend = "codex"

[plugins.settings.yunxiao_reviewer]
agent_name = "Nyanpasu"
# Optional; when omitted, the plugin reads the logged-in `yunxiao` account.
# agent_login = "your-codeup-username-or-display-name"
# agent_user_id = "your-codeup-user-id"
auto_detect_agent = true
review_language = "Chinese"
poll_enabled = true
poll_interval_seconds = 600
poll_review_existing = false
poll_comments = true
dry_run = false
post_reviews = true
inline_comments = true
max_inline_comments = 20
ci_max_runs = 10
ci_log_jobs = 3
yx_llm_bin = "yx-llm"
yx_llm_timeout_seconds = 120
submit_review_opinion = false

[plugins.settings.yunxiao_reviewer.repos."your-organization/project/repo"]
repo_id = 1234567
local_path = "/path/to/repo"
git_remote = "https://codeup.aliyun.com/your-organization/project/repo.git"
base_branches = ["main"]
pipeline_ids = [123456] # Optional Flow pipelines used for CI evidence.
```

`repo_id` is the numeric Codeup repository ID. With `poll_review_existing = false`, the first poll cycle records currently open merge requests as a baseline; merge requests created later are reviewed on first observation. Set it to `true` to review existing open merge requests during that first cycle. `local_path` must be a Git checkout that can fetch the configured remote; the service creates one worktree per merge request context and resets it to the reviewed head.

## Codenip

The optional Codenip audit runs as two managed task kinds. Install the skill, point `codenip_skill` at its `SKILL.md`, and configure both kinds with explicit models:

```toml
[tasks.kinds."yunxiao_reviewer.codenip".execution]
backend = "codex"
model = "gpt-6.2-sol"
reasoning = "medium"

[tasks.kinds."yunxiao_reviewer.codenip-rule".execution]
backend = "codex"
model = "gpt-6-luna"
reasoning = "xhigh"

[plugins.settings.yunxiao_reviewer]
codenip_skill = "/absolute/path/to/skills/codenip/SKILL.md"
```

When the setting is present, the reviewer instructions ask the root reviewer to dispatch one `purpose: codenip` coordinator per reviewed diff with `inputs.review_files` and `inputs.mr_body`. The coordinator selects up to eight rules from the installed index and calls `codenip-dispatch`; each selected rule becomes one `yunxiao_reviewer.codenip-rule` worker that decides applicability and returns findings, clean, or incomplete. The root reviewer verifies the aggregate and publishes supported advice with an `[RULE_ID]` marker. A Codenip gap does not block ordinary review coverage.

## Reviewer perspectives

Codeup merge request details include `reviewers` with each reviewer's user ID, name, state, and review opinion. On the first poll the service baselines the current reviewer set. Active reviewers added later trigger a reviewer-perspective task; the requesting agent and merge request author are ignored. The prompt names the reviewer and asks the reviewer agent to examine the pinned diff from that reviewer's perspective using the supplied discussion and review opinion without speaking for them.

The plugin also registers a `MemoryPolicy` for `yunxiao_reviewer.review`. Codeup comments and reviewer verdicts are supplied as memory evidence, and the core memory runtime distills reviewer profiles for recall. `reviewer_scope` limits explicit perspective tasks to the selected reviewer. Codeup reviewer changes are detected by polling; there is no separate `review_requested` webhook event. Since Codeup exposes the current reviewer summary rather than GitHub's formal review-event history, preference evidence is based on attributed comments and the current review opinion/time. Memory recall requires `[memory] enabled = true` (the default).

## Architecture projections

The optional Projections integration compares public declarations and architecture across the merge request range with the [Projections CLI](https://github.com/githubnext/projections). Install `projections` (and Chromium/FFmpeg when animations are enabled) for the service account. See [Projections dependencies](../../DEPENDENCIES/projections.md).

```toml
[plugins.settings.yunxiao_reviewer.repos."your-organization/project/repo".projections]
definitions = "/absolute/path/to/trusted/projections"

[[plugins.settings.yunxiao_reviewer.repos."your-organization/project/repo".projections.enabled]]
id = "python-imports"
section = "architecture"
paths = ["src/**"]

[plugins.settings.yunxiao_reviewer.repos."your-organization/project/repo".projections.assets]
branch = "review-images"
```

The reviewer runs configured projections during task preparation and includes changed architecture summaries in the review input. When `assets` is configured, changed architecture diagrams are rendered and attached to the review comment through the `yx-llm`/`yunxiao` image support. `assets.branch` must be an existing Codeup branch; each image is committed under `.yunxiao/mr-images/` and referenced by Markdown. Keep the branch for the lifetime of the comments. Built-in `python-imports` and `python-calls` projections work without an external `definitions` directory; custom projections require a trusted absolute definitions directory.

## Webhook

Configure a Codeup repository webhook for merge request events:

- URL: `https://<service-host>/plugins/yunxiao-reviewer/webhook`
- Events: merge request open, update, and reopen.

When `webhook_secret` is set, the plugin accepts the secret from `X-Codeup-Token` or a `?token=` query parameter and makes the webhook route public. Without a secret, the route uses the service's normal bearer authentication.

## Polling

Polling is enabled by default. The first cycle records the current head of each open merge request without reviewing it. Later head changes are submitted once. Set `poll_review_existing = true` to review open merge requests on the first cycle. Polling and webhooks share the head-based dedupe key, so the same head is reviewed once.

## CLI and yx-llm

The reviewer uses the `yunxiao` CLI for all Codeup/Flow access. Install and authenticate it for the service account:

```bash
yunxiao auth login
```

For LLM-oriented MR context and review publication, install [`yx-llm`](https://github.com/gouzil/yunxiao-llm) and set `yx_llm_bin`. When available, `yx-llm mr view` supplies the review context and `yx-llm mr comment` / `mr review-comment` / `mr review` publish the result. If `yx-llm` is missing or fails, the plugin falls back to `yunxiao api` for context and comments. Set `submit_review_opinion = true` to submit `PASS` (no findings) or `NOT_PASS` (findings) through `yx-llm mr review`.

## Workspace cleanup

When a merge request is merged or closed, the reviewer submits a `TaskAction.CLEANUP` task for the same context. The core service archives the session, removes the worktree, and closes the context. Polling detects a previously observed merge request disappearing from the open list; `Merge Request Hook` close/merge deliveries also trigger cleanup.

## Mentions and review commands

By default the reviewer asks `yunxiao auth status --json user` for the service account's username and user ID, so `@your-account` is recognized without extra config. Set `agent_login` / `agent_user_id` explicitly to override it, or set `auto_detect_agent = false` to require explicit values. `agent_name` is only the reviewer persona used in prompts; it is not the Codeup account name.

A new or edited MR comment that mentions the agent or contains a standalone `/review` triggers a review. The service reads Codeup `Note Hook` deliveries and also polls comments when `poll_comments = true`. Comments authored by the configured agent are ignored.

The final message is posted as a reply in the triggering thread when the task came from a comment; otherwise it is a global comment. Inline findings are published separately. Use `yunxiao auth status --json` to find the service account's user ID.

## Comments, inline findings, and Flow CI

The reviewer reads existing global and inline comments and includes them in the turn input, so it can avoid duplicating known findings. When `inline_comments = true`, the agent writes verified findings to `.nyanpasu-review.json` in the worktree; the service posts each entry as an inline comment and the final message as the global summary. `max_inline_comments` bounds publication.

Configured `pipeline_ids` add Flow CI evidence: the latest matching run status, failing jobs, and bounded job logs are included in the prompt. A CI status change for an already-reviewed head submits a `ci_changed` follow-up review. `ci_max_runs` bounds run matching and `ci_log_jobs` bounds log reads.

`post_reviews = true` enables publication. `dry_run = true` disables all writes. The plugin never resolves or deletes discussions.
