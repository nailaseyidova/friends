---
name: codex-second-opinion
description: Use when the user explicitly asks for OpenAI Codex through the friends plugin - "ask Codex", "Codex's second opinion", "what does Codex think", "have Codex review this", "let Codex make the change". Covers the ask_codex, ask_codex_write and codex_review tools. Do not call Codex unprompted.
---

# Working with Codex (friends)

The plugin's `codex` MCP server gives you three tools. They run OpenAI Codex headlessly on the user's own ChatGPT sign-in. Each call is one-shot and blocking; the reply ends with a Codex session id you can pass back as `session_id` to continue the same thread (same `cwd`, and only threads started since Claude Code launched).

Only call Codex when the user asked for it in this conversation. Each call sends the prompt and any files Codex reads to OpenAI under the user's account and uses their Codex quota. If you think a second opinion would help but the user did not ask, suggest it in one line instead of calling.

- `ask_codex` (read-only sandbox; Codex can read files outside `cwd` too): questions, second opinions, independent checks. Always pass `cwd` as the absolute project path. Ask for a specific deliverable and name the files Codex should read instead of pasting them.
- `ask_codex_write` (workspace-write sandbox limited to `cwd`, no network): only when the user explicitly wants Codex to make the edits. Review its diff afterwards and tell the user what changed.
- `codex_review`: Codex's built-in code review of a git repo; uncommitted changes by default, or a `base` branch or a `commit` (not both).

How to report what Codex said:

- Attribute Codex's output as Codex's. Say where you agree, where you disagree and why. Do not present its text as your own conclusion.
- If you and Codex disagree on a fact, verify it yourself (read the file, run the check) before reporting.
- Keep the user's private details out of prompts unless the task needs them.

If a call fails with "codex CLI not found" or a sign-in error, ask the user to run `/friends:doctor`.
