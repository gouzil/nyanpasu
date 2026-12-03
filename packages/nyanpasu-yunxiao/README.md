# nyanpasu-yunxiao

Shared Yunxiao Codeup support for Nyanpasu plugins.

This package is intentionally not part of the Nyanpasu core runtime. It contains the OpenAPI client, merge request models, repository settings, instruction document resolution, and workspace references used by Yunxiao-facing plugins.

All Yunxiao access goes through the `yunxiao` CLI. Install it and log in once for the service account:

```bash
yunxiao auth login
yunxiao auth status
```

Shared settings live in the generic core table:

```toml
[integrations.yunxiao]
endpoint = "openapi-rdc.aliyuncs.com"
organization = "your-organization-id"
cli_bin = "yunxiao"
```

The service does not read or store the PAT. `token` and `token_env` remain accepted for compatibility but are not used by the CLI transport.

Repositories are identified by their Codeup path (`<organization>/<project>/<repo>`) and numeric repository ID. The client uses the repository ID for OpenAPI calls and the path for context keys and memory audiences. Optional `pipeline_ids` bind a repository to Flow pipelines used for CI evidence.

The CLI-backed client covers the merge request operations the plugins need: reading an open merge request, listing open merge requests, reading patch sets and the changed file tree, creating a merge request, listing comments, posting global and inline comments, and reading Flow pipeline runs and job logs. Every call is executed as `yunxiao api ...`; there is no direct HTTP runtime path. It does not wrap pipelines, work items, or webhook administration.
