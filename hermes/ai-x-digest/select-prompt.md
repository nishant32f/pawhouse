Daily task, select session: choose the stories for today's X-AI digest. The `ai-x-digest` skill holds every editorial rule; follow its "Selection rules" and "selection.json" sections.

A script ran before you and printed its output above as "Script Output". It holds:

- the candidate list for date `D`, grouped by category, one candidate per line: `id | date | engagement | author | URL | text`;
- the source status, naming any source that failed;
- the stories of the last seven published editions, for the novelty check;
- the exact path to write, `/outbox/digest-staging/work/D/selection.json` (or `test-D` in test mode);
- the exact check command for that file.

If you see "Script Error" instead, reply with its last error line and stop. Use no tools.

Steps:

1. Read the candidates and the recent stories. Choose the lead, supporting stories, briefs and the verification, review and security items. Combine candidates about one event into one story.
2. If fewer than ten items qualify, you may make one extra `mcp__bird__search` call (count at most 10) or one `web_search` call to find missing items. Make no other tool call to research. The next script fetches the selected sources; do not open them now.
3. Assign each story its persistent ID and write `selection.json` with `write_file` to the path the script output names. On a no-news day write `{"date": "D", "noNews": true, "reason": "..."}`.
4. Run the check command with `terminal`. If it lists problems, fix only those, rewrite the file and run it again. Run it at most three times.

Write no other file. Your final answer goes to the job log: one line, `selected N stories`, `no news: reason`, or `selection refused:` with the check's last problems.
