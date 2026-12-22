---
description: Ask OpenAI Codex a question (read-only) and compare its answer with yours
argument-hint: <question>
---

The user is asking for Codex. Ask Codex this, using the `ask_codex` tool from the friends plugin with `cwd` set to the current project's absolute path:

$ARGUMENTS

Then report Codex's answer to the user, attributed to Codex, and say plainly where you agree, where you disagree and why. Verify any disputed fact yourself before reporting it.
