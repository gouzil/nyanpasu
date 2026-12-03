# nyanpasu-yunxiao

Shared Yunxiao Codeup support for Nyanpasu plugins.

This package is intentionally not part of the Nyanpasu core runtime. It contains the OpenAPI client, merge request models, repository settings, instruction document resolution, and workspace references used by Yunxiao-facing plugins.

Shared credentials live in the generic core table:

```toml
[integrations.yunxiao]
endpoint = "openapi-rdc.aliyuncs.com"
organization = "your-organization-id"
token_env = "YUNXIAO_TOKEN"
```

`token` is also accepted for controlled environments. `token_env` is preferred because it keeps the secret out of TOML.

Repositories are identified by their Codeup path (`<organization>/<project>/<repo>`) and numeric repository ID. The client uses the repository ID for OpenAPI calls and the path for context keys and memory audiences. Optional `pipeline_ids` bind a repository to Flow pipelines used for CI evidence.

The client covers the merge request operations the plugins need: reading an open merge request, listing open merge requests, reading patch sets and the changed file tree, creating a merge request, listing comments, posting global and inline comments, and reading Flow pipeline runs and job logs. It does not wrap pipelines, work items, or webhook administration.
