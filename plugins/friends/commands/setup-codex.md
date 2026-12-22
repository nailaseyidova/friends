---
description: Optional - let Codex call Claude too (edits ~/.codex/config.toml and ~/.codex/AGENTS.md)
disable-model-invocation: true
---

This makes the bridge two-way: Codex gets `ask_claude` and `ask_claude_write` through an MCP server named `friends_claude`. It changes files in the user's Codex home (`$CODEX_HOME`, default `~/.codex`) and copies the bridge to `friends-runtime` inside it, so start with a dry run, using the Bash tool:

```
"${FRIENDS_PYTHON:-python3}" "${CLAUDE_PLUGIN_ROOT}/lib/friends.py" setup-codex --dry-run
```

Do not open or print the config files themselves: they can hold tokens. Show the user the dry-run output and ask whether to go ahead. Only on a clear yes, run the same command without `--dry-run`, then tell them to restart Codex. Each edited file is backed up next to itself first. To undo: the same command with `remove-codex` instead of `setup-codex`. After a plugin update, rerun this command so the Codex-side copy stays current.

If `python3` is not a working Python 3.11+, use the interpreter from `FRIENDS_PYTHON` or `python` instead. Do not run anything else.
