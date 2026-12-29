## Summary

Briefly describe what changed and why.

Closes #

## Change Scope

- [ ] docs
- [ ] MCP server
- [ ] LabTalk
- [ ] Windows Bridge

## Verification Checklist

- [ ] `uv run --locked ruff check src tests` & `uv run --locked ruff format --check src tests`
- [ ] `uv run --locked mypy --strict src tests`
- [ ] `uv run --locked pytest -o addopts='' -q -ra` (keep tests lean; avoid redundant tests)
- [ ] Live Windows Origin 2026/2027 tested (if touching `src/origin_mcp/bridge/` or `src/origin_mcp/labtalk.py`)
- [ ] No secrets, tokens, or local personal paths in diff
