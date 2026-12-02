---
description: Export the Slack channels and canvases listed in config.toml or approved to markdown in your data folder (DIS-1, COL-2). Read-only.
argument-hint: "[test | full]"
allowed-tools: mcp__claude_ai_Slack__slack_search_channels mcp__claude_ai_Slack__slack_read_channel mcp__claude_ai_Slack__slack_read_thread mcp__claude_ai_Slack__slack_read_canvas mcp__claude_ai_Slack__slack_search_public_and_private Bash(uv run diffdata discover slack *)
disallowed-tools: Write Edit NotebookEdit
hooks:
  PreToolUse:
    - matcher: "mcp__claude_ai_Slack__.*"
      hooks:
        - type: command
          command: uv
          args: ["run", "--directory", "${CLAUDE_PROJECT_DIR}", "diffdata", "discover", "slack", "check"]
          onFailure: block
  PostToolUse:
    - matcher: "mcp__claude_ai_Slack__slack_(read_(channel|thread|canvas)|search_public_and_private)"
      hooks:
        - type: command
          command: uv
          args: ["run", "--directory", "${CLAUDE_PROJECT_DIR}", "diffdata", "discover", "slack", "save"]
          onFailure: block
  Stop:
    - hooks:
        - type: command
          command: uv
          args: ["run", "--directory", "${CLAUDE_PROJECT_DIR}", "diffdata", "discover", "slack", "finished"]
          timeout: 30
---

Export the Slack channels and canvases listed in `config.toml`, and the canvases the user approved, to markdown in the user's data folder.

How it works: you read Slack through the Slack connector. Each channel is read only from where the last complete export left off, and a message search finds new replies in older threads. Before each read or search, a hook checks that the run names the channel or canvas, and stops the call if it doesn't, or if the check itself can't run. It also stops Slack reads this export never makes, such as `slack_read_file`, which would download an attachment. After each `slack_read_channel`, `slack_read_thread` or `slack_read_canvas` call, a hook saves the result to the data folder, unchanged. After a files search, it saves only the sizes of the listed canvases, and after a message search, only the threads it found replies in. Then `diffdata` builds the export from what was saved.

After each read or search, the hook adds a note that starts "diffdata saved this result" or "diffdata saved this search". It gives the number of messages or files, the next page's cursor, and the threads to read: for a channel read, the posts that have replies, and for a message search, the threads with new replies. For a canvas, it gives the text's length. **Use the note to decide your next call.** A big result may show you only a preview that doesn't reach the cursor or every thread. The note covers the whole result, so don't open the saved file to look.

## Rules

- **Read-only.** Only read and search Slack. Never send, post, react, upload or edit anything, in Slack or anywhere else.
- **Don't copy results anywhere.** The hook saves them. Don't retype tool results into files, commands or your reply.
- **Report counts only.** Never repeat message or canvas text, file names, names, emails, channel or canvas IDs, or links from the results. They're private, and this session's output may be shared.
- **Stop on a hook error or a missing note.** The only exception is a canvas read that fails with one of the exact error codes in step 8. If a hook stops a read with a `diffdata:` message, or a tool result comes back with a `diffdata:` error or with no "diffdata saved this" note, stop. Run `uv run diffdata discover slack abort` and tell the user what happened, quoting the error if there was one, with any shape it shows exactly as it is. Under the export (step 1), then end your last message with exactly this line, as its own paragraph after a blank line, and nothing after it: `Type /exit to go back to diffdata export.` After a stop, never use step 11's lines and never say the review opens: it doesn't, since nothing was built.

Arguments: $ARGUMENTS

If the arguments say `test`, this is a **test run**: add `--test` to `begin` in step 2, use only the first channel, read one page of 5 messages in step 3, skip steps 4 and 5, search only the first page in step 6, and read only the first canvas in step 8. Since it skips pages, the search and the threads, a test run leaves each channel's start point where it was.

If the arguments say `full`, this is a **full run**: add `--full` to `begin` in step 2. It then starts every channel from the start, and `canvases-due` lists every canvas. Use it to pick up edits to older posts, which an incremental run doesn't see.

## Steps

1. **Channels.** Run `uv run diffdata discover slack channels`. It prints the opted-in channels from `config.toml`, one per line after the line that names `config.toml`. If its first line is `Under diffdata export.`, this run is **under the export**: the user's `diffdata export` started this Claude Code. That only changes what you say at the end (steps 9 to 11). Every rule, check and step stays the same. Each line is a channel name (lowercase) or a channel ID (a capital C or G, then capitals and digits). Don't open `config.toml` yourself. If the command fails, stop and show its message: it says where `config.toml` belongs.
2. **Open a run.** For each name, find its channel ID with `slack_search_channels`, with `keywords` set to the name and `channel_types` set to `public_channel,private_channel`. Use only a result whose name matches exactly; if there isn't one, stop and say which name wasn't found. An ID needs no search: pass it as it is, with no name. The first read of that channel shows its name, and the hook records it. Then run, with a `<name>=<ID>` for each name and a bare `<ID>` for each ID:
   ```
   uv run diffdata discover slack begin <name>=<ID> <ID> ...
   ```
   If it fails, stop and show its message. It says how many canvases the run reads, listed in `config.toml` or approved, and where each channel starts: `from the start`, or `from "<time>"` with a time in quotes.
3. **Read each channel.** Call `slack_read_channel` with the channel ID, `response_format: "detailed"` and `limit: 100`. If `begin` gave the channel a time, also set `oldest` to that time, as a string; if it said `from the start`, leave `oldest` out. While the note gives a next cursor, call it again with the same values and that `cursor`. This returns top-level posts only.
4. **Search for late replies.** Skip this for a channel that `begin` said to read from the start. Otherwise call `slack_search_public_and_private` with exactly these: `content_types: "messages"`, `filters: "in:<#ID>"` (the channel ID in place of `ID`), `after` set to the same time as `oldest`, as a string, `channel_types: "public_channel,private_channel"`, `natural_language_query: ""`, `response_format: "detailed"`, `include_bots: true`, `include_context: false`, `sort: "timestamp"` and `limit: 20`. While the note gives a next cursor, call it again with the same values and that `cursor`.
5. **Read each thread once.** For every thread the notes list, from the channel reads and the searches, call `slack_read_thread` with the channel ID, that `ts` as `message_ts`, `response_format: "detailed"` and `limit: 1000`, following any cursor the same way. A thread listed twice is read once.
6. **Search for canvas sizes.** Skip this step and the next two if `begin` said 0 canvases. For each channel ID, call `slack_search_public_and_private` with exactly these: `content_types: "files"`, `filters: "in:<#ID>"` (the channel ID in place of `ID`), `channel_types: "public_channel,private_channel"`, `natural_language_query: ""`, `response_format: "detailed"`, `include_context: false` and `limit: 20`. While the note gives a next cursor, call it again with the same values and that `cursor`. Don't search Slack any other way: the check before each search would stop the export.
7. **Which canvases to read.** Run `uv run diffdata discover slack canvases-due`. It ends with the canvas IDs to read, or says there are none. If it fails, stop and show its message.
8. **Read each canvas it lists.** For each canvas ID that `canvases-due` printed, call `slack_read_canvas` with that ID as `canvas_id`. Read only those. Don't read a canvas's comment threads, even if the result lists them: they come in a later step (COL-3), and the check before each read would stop the export. A canvas is often too big to show you, and the result then says it was saved to a file and asks you to read that file: **don't**. The hook has already saved it, and the note covers it. Don't summarize or quote a canvas.

   **If Slack refused the canvas or couldn't find it, record it and carry on.** This applies only when the `slack_read_canvas` call itself failed, with no result and no "diffdata saved this" note, and its error ends with exactly one of these codes, as in `execution_failed: access_denied`:
   - `access_denied`: run `uv run diffdata discover slack canvas-unreadable <canvas ID> refused`
   - `not_found`, `canvas_not_found`, `file_not_found` or `file_deleted`: run `uv run diffdata discover slack canvas-unreadable <canvas ID> missing`

   Give the command only the canvas ID and that one word, never any of the error's text, and don't quote the error. If the command succeeds, go on to the next canvas. If it fails, stop as the rule says. **Only these exact codes are skipped. Any other error still stops the export, as it does now**: any other code (such as a rate limit, a sign-in or token error, or a timeout), an error with no code, with other words after the code, or in a shape you don't expect, a `diffdata:` message from a hook, or a result that came back. If you aren't sure, stop.
9. **Build.** Run `uv run diffdata discover slack build` and show the user its output, which is counts only. It says whether each channel's start point moved forward. If one didn't, that's safe: the next run reads the same stretch again. Under the export, after a **successful run** only, keep your last message short instead of showing all of the output. A run is successful only if nothing stopped it, no command, read or search failed (a canvas read recorded under step 8 doesn't count as a failure), and the build says `Closed export run` and doesn't say `No results were saved during this run`. After a stop or an error, or if you aren't sure, give the full report. The short message has:
   - One line with the build's counts of channels, messages read and day files written, and of canvases if it gives any.
   - **Every warning and anything the user must do**, each on its own line: copy every other line of the build's output word for word, and say any warning from earlier steps, as counts only. The line with `couldn't be read: Slack refused access` is a warning: always copy it whole, with the command it ends with. That command is for after the export, so step 11's "no commands" doesn't apply to it. Leave out only these routine lines: the counts of channels and canvases you just gave, the `Reference log:` counts, `This run saved reads for` if it saved them all, the start-point line if every channel moved, and `Closed export run`. For canvases or Google files waiting for review, follow step 10 instead of copying the line. If you aren't sure whether a line is routine, include it.
10. **Waiting for review.** If the build says canvases or Google files are waiting for review, always tell the user how many. Under the export, then say that they decide in the review, which opens by itself after they leave Claude Code, and give no commands to run. Otherwise, tell them they decide in their own terminal: open PowerShell or Terminal in this repo's folder and run `uv run diffdata consent review`. **Never run it yourself.** It only works in a terminal a person types in, and refuses anywhere else, and this repo's settings stop your shell tools from running it. Never open the reference log, `references.md` or the approvals file, and never list the items or guess what they are.
11. **Last words.** Run by hand, end here. Under the export, give the user no commands to run, and end your last message with exactly this line, as its own paragraph after a blank line, and nothing after it (diffdata export may close Claude Code by itself once it sees it): after a test run, `Type /exit to go back to diffdata export. It asks whether to export now.`; after any other run, `Type /exit to go back to diffdata export. The review opens by itself.`
