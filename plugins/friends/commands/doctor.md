---
description: Check that the friends plugin can reach Python, Claude Code and Codex (runs a tiny live call through each)
disable-model-invocation: true
---

Run this with the Bash tool and show the user the output:

```
"${FRIENDS_PYTHON:-python3}" "${CLAUDE_PLUGIN_ROOT}/lib/friends.py" doctor --live
```

If `python3` is not found or is not a real Python 3.11+ (common on Windows, where `python3` can be a Microsoft Store stub), find a working interpreter with `python --version` or `py -3 -c "import sys; print(sys.executable)"`, rerun the command with its full path, and tell the user to set the environment variable `FRIENDS_PYTHON` to that full path (an executable path, not a command like `py -3`) and restart Claude Code, so the plugin's MCP server starts too.

For each line marked XX, explain the fix in one sentence: install or sign in to the Codex CLI (`codex login`), install Python 3.11+, set `FRIENDS_CODEX` / `FRIENDS_CLAUDE` to the CLI's full path, or rerun `/friends:setup-codex` if the Codex-side copy is stale.
