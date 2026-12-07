# Session template (paste this to start every prompt)

```text
You are working in this GitHub repository on a new branch named prompt-NN-short-name (create it).

1. Read docs/MASTER_CONTEXT.md.
2. Read docs/prompts/PROMPT_NN.md and every file it lists under "Files to read first". Do not read other guide files unless needed.
3. DO NOT WRITE CODE YET. First reply with a plan of at most 40 lines: files you will create or change, tables, endpoints, tests, and any assumption or question. Wait for my OK.
4. After my OK, build it in small commits. Run the tests and linters. If you cannot run something in this environment (database, docker, redis), say exactly what you could not run.
5. At the end give me: (a) the RAW output of the test, lint and type-check commands, not a summary, (b) the list of things you did NOT finish, (c) assumptions added to docs/DECISIONS.md, (d) an update to docs/CHANGELOG.md.
6. Push the branch and open a pull request. Never push to main.
```

Replace NN with the prompt number. For big prompts, add: "Do only BUILD items 1 to 4 in this session."
