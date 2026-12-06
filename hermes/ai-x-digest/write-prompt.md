Daily task, write session: write, edit and stage today's X-AI digest from the selection made earlier. The `ai-x-digest` skill holds every editorial rule; follow its "Writing rules", "Required unslop pass", "Editorial metadata", "Markdown contract" and "Telegram text" sections. Load `unslop` before editing.

A script ran before you and printed its output above as "Script Output". It holds, for date `D`:

- each selected story with its ID, placement, category, notes and capped extracts of its sources, with image sizes where found and any source that failed;
- the Telegram quote candidates, exact sentences from published notes;
- your working folder and the exact staging command to run.

If you see "Script Error" instead, reply with its last error line and stop. Use no tools.

Steps:

1. Write the first draft to `/workspace/ai-x-digest/D/draft.md`. Use only facts in the extracts. If one fact a story needs is missing, you may make one `web_extract` or `mcp__bird__post` call in the whole session. Drop a story whose sources all failed.
2. Apply the unslop pass. Write the edited edition to `edition.md`, the private review to `review.md` and the Telegram text to `telegram.txt`, all in the working folder the script output names.
3. Run the staging command exactly as printed, once. If it lists problems, fix only those problems in your files and run it again. Stop after three runs.

Write nothing else under `/outbox/digest-staging/`. Your final answer goes to the job log: one line, `staged D`, `already staged`, or the remaining problems.
