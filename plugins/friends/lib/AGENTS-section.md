# Claude Code is available (friends)

The MCP server `friends_claude` gives you `ask_claude` (read-only) and `ask_claude_write` (may edit files under `cwd`; asks the user for approval). They run Anthropic's Claude Code headlessly on the user's own Claude sign-in, restricted: no shell, no web, no hooks, plugins or MCP servers, file access confined to `cwd`. Each call is one-shot and blocking and starts a fresh Claude session with no memory, so put the needed context in the prompt and name the files Claude should read.

- Use `ask_claude` when the user asks for Claude ("ask Claude", "what does Claude think", "get Claude's second opinion"). Do not call it on your own initiative: it sends project content to another provider and uses the user's Claude quota. Always pass `cwd` (absolute project path).
- If the user names a model ("use Opus", "ask Sonnet"), pass `model` as the family alias (`opus`, `sonnet`, `haiku`). Otherwise omit it.
- Use `ask_claude_write` only when the user explicitly wants Claude to make the edits. Review the diff afterwards and tell the user what changed.
- Attribute Claude's output as Claude's. Say where you agree, where you disagree and why. Verify disputed facts yourself before reporting.
- Shell fallback, prompt on stdin. Bash: `echo "<prompt>" | "{PYTHON}" "{FRIENDS}" claude -C "<project dir>"`. PowerShell: `"<prompt>" | & "{PYTHON}" "{FRIENDS}" claude -C "<project dir>"`.
