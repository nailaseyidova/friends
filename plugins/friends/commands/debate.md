---
description: Claude and Codex answer a question independently, critique each other, then you give a synthesis
argument-hint: <question>
---

Run a two-agent debate on this question:

$ARGUMENTS

1. **Your answer first.** Write your own answer before you see Codex's, so the two stay independent. Investigate the project as needed.
2. **Codex's answer.** Call `ask_codex` with the question alone (not your answer) and `cwd` set to the project's absolute path. Keep the session id from the reply.
3. **Cross-critique.** Call `ask_codex` again with that `session_id`, giving it your answer and asking it to say where you are wrong, where you are right and it was wrong, and its final position. Separately, write your own critique of Codex's answer, checking any disputed facts in the files yourself.
4. **Synthesis.** Give the user: what both agree on, what is still disputed and why, the recommended answer, and anything a human should verify.

Show the user both round-one answers (shortened if long) and both critiques, each clearly labelled as Claude's or Codex's, before the synthesis.
