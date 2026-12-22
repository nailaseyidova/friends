# friends

Claude Code and OpenAI Codex as two agents that check each other, on the subscriptions you
already pay for. No API keys, no third-party server, no Node: the bridge is stdlib Python.

Inside Claude Code you get:

| | |
|---|---|
| `ask_codex` | Codex answers a question in a read-only sandbox (second opinion, independent check) |
| `ask_codex_write` | Codex edits files inside the project folder, when you ask for it |
| `codex_review` | Codex's built-in code review of uncommitted changes, a branch or a commit |
| `/friends:ask <question>` | ask Codex and have Claude compare the two answers |
| `/friends:review [--base B \| --commit SHA] [focus]` | Codex reviews, Claude checks each finding |
| `/friends:debate <question>` | both answer independently, critique each other, Claude synthesises |
| `/friends:doctor` | checks Python, both CLIs and a live round trip |
| `/friends:setup-codex` | optional: lets Codex call Claude too (`ask_claude`, `ask_claude_write`) |

Claude only calls Codex when you ask for it ("ask Codex ...", "what does Codex think ...").

## Requirements

- Claude Code 2.1.248 or newer (for `--restricted`), signed in. Tested with 2.1.284.
- Codex CLI, signed in with your ChatGPT account (`npm i -g @openai/codex` then `codex login`,
  or the Codex desktop app, whose bundled `codex` is usually found automatically). It must support
  `codex exec --json --ignore-user-config --ignore-rules`.
- Python 3.11 or newer.

Tested on Windows 11 with the prerelease codex-cli 0.179.0-alpha.5.1. macOS and Linux are supported
in the code but have not been tested yet.

## Install

In Claude Code:

```
/plugin marketplace add nailaseyidova/friends
/plugin install friends@friends
```

Restart Claude Code, then run `/friends:doctor`.

The plugin starts its MCP server with `python3`. If that is not a real Python 3.11+ on your
machine (on Windows `python3` is often a Microsoft Store stub), set the environment variable
`FRIENDS_PYTHON` to the full path of a Python 3.11+ executable and restart Claude Code, for example
`C:\Users\you\AppData\Local\Programs\Python\Python313\python.exe` or `/opt/homebrew/bin/python3`.
`FRIENDS_CODEX` and `FRIENDS_CLAUDE` take the full path of the two CLIs if they are not found.
`CODEX_HOME` is respected.

## Two-way (optional)

`/friends:setup-codex` makes Codex able to call Claude. It first shows the exact text it
would add (never the rest of your config, which may hold tokens) and changes nothing until you agree. Then it adds a marked `[mcp_servers.friends_claude]` block to
`$CODEX_HOME/config.toml` (default `~/.codex`) and a marked section to `AGENTS.md` next to it,
backing up each file first, and keeps a copy of the bridge in `$CODEX_HOME/friends-runtime`. If any step fails, every file is put back. Codex asks
you before every `ask_claude_write` call. After a plugin update, run `/friends:setup-codex` again;
`/friends:doctor` tells you when the copy is stale. To undo it, run this
with a Python 3.11+ interpreter, before uninstalling the plugin.

PowerShell:

```powershell
$codexDir = if ($env:CODEX_HOME) { $env:CODEX_HOME } else { "$HOME\.codex" }
python "$codexDir\friends-runtime\friends.py" remove-codex
```

macOS, Linux or Git Bash:

```bash
python3 "${CODEX_HOME:-$HOME/.codex}/friends-runtime/friends.py" remove-codex
```

## Command line

The same features work from a shell. With the plugin installed the script lives in Claude Code's
plugin cache; from a clone of this repository it is `plugins/friends/lib/friends.py`. Prompts are
read from stdin when you leave them out, which keeps them out of the process list:

```
echo "Is the discounting in model.py consistent?" | python plugins/friends/lib/friends.py codex -C /path/to/project
python plugins/friends/lib/friends.py review --base main
echo "Is 20k Monte Carlo samples enough here?" | python plugins/friends/lib/friends.py debate -o debate.md
```

## What the other agent can and cannot do

- **Codex** runs with `--ignore-user-config --ignore-rules`, so your own Codex config (extra
  writable folders, network grants, MCP servers, rules, profiles) is not loaded; only your default
  model, reasoning effort and Windows sandbox type are carried over. Read tools use the `read-only`
  sandbox. Write tools use `workspace-write` limited to the project folder, with network off, no
  extra writable roots, and approvals set to never, so anything that needs more access is refused.
- **Codex can read outside the project folder.** Its sandbox limits what it can change, not what it
  can read: it may open any file your user account can read, and what it reads goes to OpenAI.
- **Claude** runs with `--restricted --safe-mode --strict-mcp-config`: no hooks, plugins, MCP
  servers, CLAUDE.md or settings files, and file tools confined to the project folder for reading and
  writing. Read tools get Read/Glob/Grep; write tools add Edit/Write. No shell or web.
- Settings enforced by an administrator (managed settings) still apply to both.
- The project folder (`cwd`) must be an absolute, existing directory. For the write tools it cannot
  be your home folder, anything above it, or a drive root. Friends does not check that it is the project you have open. Writes to the
  same folder run one at a time.
- Through the plugin, a Codex thread can be continued only if it was started since Claude Code
  launched, from the same folder. On the command line, `--resume` accepts any session id you give it.
- Cancelling a call stops the other agent's processes. Closing Claude Code marks every running and
  queued call as cancelled before stopping any, so a queued edit never starts. Edits made before you
  cancel stay in place.
- At most 4 calls run at once and 16 can wait. The time limit (9 minutes by default, 30 at most)
  covers waiting, sending the prompt and running. Replies are capped at 2 MB.
- Calls cannot loop: every friends command refuses to run inside a call made by friends.
- Data: whatever goes into a prompt, and whatever files the other agent reads, is sent to that
  provider under your account and counts against your plan. Child processes inherit your
  environment, so if `OPENAI_API_KEY`, `CODEX_API_KEY` or `ANTHROPIC_API_KEY` is set, the CLIs may
  bill that key instead of your subscription. Error replies include the last 1,500 characters of
  the CLI's error output.

## Tests

`python -m unittest discover tests` runs the regression tests. They use no quota and never touch
your real Codex config.

## Credit

Inspired by [noblehacks/frenemy](https://github.com/noblehacks/frenemy) (MIT License,
Copyright (c) 2026 Zakariya Syed), rewritten in stdlib Python.

## Author

Created by Naila Seyidova, PhD student at the University of Oklahoma. This is a personal project,
not an official University of Oklahoma product.

## License

MIT
