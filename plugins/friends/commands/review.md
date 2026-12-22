---
description: Have OpenAI Codex review the code changes in this repo
argument-hint: "[--base <branch> | --commit <sha>] [focus]"
---

Run the friends plugin's `codex_review` tool on the current git repository (`cwd` = its absolute path).

Arguments: $ARGUMENTS

- If the arguments contain `--base <branch>`, pass `base`. If they contain `--commit <sha>`, pass `commit`. Never both. Otherwise review uncommitted changes (the default).
- Any remaining text is the review focus: pass it as `prompt`. Tell the user that with a focus, Codex gets the scope as a git diff command in the prompt rather than through its built-in scope flag.

Then list Codex's findings, most severe first, attributed to Codex. For each one, check the code yourself and say whether you confirm it, disagree, or cannot tell. Do not change any files unless the user asks.
