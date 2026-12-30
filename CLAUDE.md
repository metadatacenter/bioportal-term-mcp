# For Claude (or any new contributor)

Start with these, in order:

1. **[README.md](./README.md)** — what this project is, how to install and run it, the
   four-tool inventory and current status.
2. **[DESIGN.md](./DESIGN.md)** — the architectural principles. Read this *before* adding
   tools, or you'll be tempted to put intelligence in the server that belongs in the
   orchestrating LLM.
3. **[CEDAR MCP Servers Roadmap](https://github.com/metadatacenter/cedar-development/blob/develop/ops/MCP-ROADMAP.md)** — what is left to do, here and across the
   four servers.
4. **[MCP Servers Runbook](https://github.com/metadatacenter/cedar-development/blob/develop/ops/MCP-RUNBOOK.md#shared-conventions)** — the conventions all four servers
   share: descriptions as documentation, secrets, standard output and errors.

After those, the code is self-explanatory. Patterns to mirror:

- Each tool: input validation via `_require_nonblank`, HTTP via `_bioportal_get`,
  Pydantic `BaseModel` for output, descriptive docstring (the LLM reads it).
- Tool docstrings and Pydantic Field descriptions must stay domain-agnostic. Do not
  reference downstream consumers — see DESIGN.md Principle 1.
- Each tool ships with: a happy-path mocked test, parametrized validation tests,
  error-path mocked tests, and at least one replay test that serves a recorded BioPortal
  answer. `tests/record_bioportal_answers.py` records those answers. Add each new replay
  test's tool call to its `RECORDED_CALLS` and re-record.
- See `get_class` for the canonical pattern across all of these.
