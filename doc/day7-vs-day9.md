# Day 7 and Day 9 agent paths

How a plain-language sailing question is answered on Day 7, and what Day 9 changed. Slash commands and the Streamlit UI are the same on both days: they call `app.mcp.tools` directly and never enter `run_agent`.

Day 6 (`app/bot/agent.py`) added the OpenRouter tool loop. Day 7 reused that loop for Slack and widened `get_active_warnings` so a sail plan in any region, including Sardinia, asks for marine warnings. Day 9 made Claude Code the default backend and kept the OpenRouter loop as `_run_openrouter`.

The eight tools are `list_regions`, `list_zones`, `list_profiles`, `get_zone_forecast`, `compare_zones_in_region`, `best_sail_windows`, `get_active_warnings`, and `explain_score`. All eight are offered on every turn. The model decides how many to call, which ones, and whether to call any. The app runs exactly the calls the model names.

---

## What a turn does

| Step | Day 7 | Day 9 |
|---|---|---|
| 1. A message arrives | Telegram or Slack receives it. | Same handlers in `app/bot/telegram.py` and `app/bot/slack.py`. |
| 2. Slash commands | `/forecast`, `/compare`, `/warnings`, and the rest call `app.mcp.tools` directly. | Unchanged. They still never enter `run_agent`. |
| 3. Free text enters the agent | The handler calls `run_agent(user_id, text)` on a worker thread. | Same call. `run_agent` then reads that chat's backend. |
| 4. Which model answers | OpenRouter. The key is `OPENROUTER_API_KEY`, and the model is `OPENROUTER_MODEL`. Day 7's default slug was `anthropic/claude-3-haiku`. | Default is Claude Code, using `ANTHROPIC_API_KEY` and the `claude` binary. The command has no `--model` flag, so Claude Code uses its own default. Neither Opus nor Sonnet is named. `/backend openrouter` selects the OpenRouter path, whose default is now `anthropic/claude-haiku-4.5`. |
| 5. The turn is remembered | The user text is appended to `ConversationStore`: an in-memory list per user, last 20 messages, dropped after 30 idle minutes. | Claude Code keeps the transcript. The bot stores only a `session_id` in `SessionIdStore`, with the same 30-minute idle timer. The OpenRouter path still uses `ConversationStore`. |
| 6. The prompt is assembled | The bot sends the system prompt plus the stored message list. | The bot passes the same system prompt as `--append-system-prompt`. A follow-up passes `--resume <session id>` instead of resending the list. |
| 7. The eight tools are offered | The HTTP request to `https://openrouter.ai/api/v1` includes `tools=TOOL_SCHEMAS` and `tool_choice="auto"`. Each schema is a name, a description, and an argument schema. | The bot writes `mcp.json` and starts `claude -p` with `--mcp-config` and `--allowedTools`. Claude Code starts `python -m app.mcp.server`, which registers the same eight names. |
| 8. A tool runs | The model returns `tool_calls`. `_dispatch` looks up the name and calls `app.mcp.tools` inside the bot process, then sends the JSON back. | Claude Code sends the call over stdin to the MCP server. The server's `@server.tool()` wrapper calls the same `app.mcp.tools` function. The bot does not see that round. |
| 9. The loop repeats | `_run_openrouter` repeats steps 7 and 8 until the model returns plain text, or until 8 rounds (`_MAX_TOOL_ROUNDS`). | Claude Code repeats its own loop inside the `claude` process. This repository does not contain that loop. The bot waits up to 180 seconds for one JSON object on stdout. |
| 10. The reply returns | The assistant text is stored in `ConversationStore` and posted to the chat. | The bot reads `result`, stores `session_id`, and posts the text. A failure has `sk-…` redacted. If `--resume` fails, that turn is retried once as a new session. |
| 11. The next message | The stored list is sent again. `/reset` clears it. A process restart clears it. | The next turn passes `--resume`. `/reset` clears the session id and the OpenRouter history, and leaves the `/backend` choice. A new Cloud Run instance forgets both. |

---

## Who decides

The model decides which tool to call at every turn. It sees the sailor's message, the system prompt, and the eight tool descriptions. The system prompt tells it to call `get_active_warnings` before recommending a sail plan, `compare_zones_in_region` when the sailor asks where to sail, `best_sail_windows` for timing, and `explain_score` when they ask why a score is what it is. Those are instructions, not code that forces the calls.

The app fixes the menu. A question can produce several calls, the same tool more than once, or no tool call. The app then executes the names the model returned.

On Day 7 the model returns `tool_calls` and the bot runs them. On Day 9 the model still only names the tool and the arguments. Claude Code sends that request to the MCP server, and the server runs the Python.

---

## Where the loop lives

Day 7's loop is the `for` loop in `_run_openrouter` (`app/bot/agent.py`). Each pass is one call to OpenRouter. Tool calls inside the pass are executed by `_dispatch` in the same file.

Day 9 selects a different loop by starting the `claude` program instead of calling `_run_openrouter`. `_claude_command` builds an argument list, and `_run_claude_once` runs it with `subprocess.run`. There is no shell. `-p` means one prompt, run until a final answer, then exit. `--permission-mode dontAsk` lets the program call the allowed tools without stopping for approval. The child process runs on the same machine as the bot: the Mac running `python -m app.bot.telegram`, or the `california-sail-api` Cloud Run container. Its working directory is `$TMPDIR/california-sail/work`.

---

## Session

Day 7 does not keep a durable session. `ConversationStore` is a dict in the bot process. Restarting the process clears every conversation. Nothing is written to a database or a file.

Day 9's Claude path stores a session id in process memory. The transcript stays with Claude Code on that machine. The id uses the same 30-minute idle window (`AGENT_TTL_MINUTES`). The `/backend` choice is also in process memory. It survives `/reset` and does not expire with that idle timer. A new Cloud Run instance forgets the choice and the session id.

---

## Limits added on Day 9

The Claude subprocess may call only the eight California Sail tools. The settings file denies `Bash`, `Read`, `Write`, `Edit`, `Glob`, `Grep`, `WebFetch`, `WebSearch`, `Task`, `NotebookEdit`, and `Skill`. The scratch working directory does not contain `.env`. Failure text redacts `sk-…` before it is shown. The API image installs the `claude` binary, reads `ANTHROPIC_API_KEY` from Secret Manager, and runs one harness at a time.

`/backend openrouter` still uses the Day 7 loop. Details of the harness command, deploy flags, and environment variables are in [Claude Code backend](claude-backend.md).

---

## FAQ

### What is "agentic" about the Day 7 drop?

The agentic piece of Day 7 is the Slack path into the tool-calling loop that Day 6 already had. Direct messages and @-mentions go to `run_agent`. Slash commands and the Streamlit UI call the same functions directly and never ask a model to choose them. Day 7 only widened that loop so `get_active_warnings` covers every region, not just the US.

A free-text message is appended to a short in-memory history for that user and sent to a model through OpenRouter, with the eight tools. The model picks which tools to call. The app runs them in-process and feeds the JSON back. That repeats for up to eight rounds, until the model writes a plain-language reply with the score and a GO, MAYBE, or NO-GO verdict. Underneath, the app scores live forecasts for zones in San Francisco Bay, Puget Sound, and Sardinia against a school, cruiser, or racer profile. US warnings come from NOAA. Sardinia warnings are derived from the forecast using WMO thresholds.

### What does "with eight tools" mean? How are the tools provided to the model?

"Eight tools" means eight named functions the model is allowed to request: `list_regions`, `list_zones`, `list_profiles`, `get_zone_forecast`, `compare_zones_in_region`, `best_sail_windows`, `get_active_warnings`, and `explain_score`.

The model never receives the Python. Each request to OpenRouter includes `tools=TOOL_SCHEMAS` and `tool_choice="auto"`. `TOOL_SCHEMAS` is a JSON catalog in OpenAI function-calling format: for each tool, a name, a one-line description of when to use it, and a JSON Schema of the arguments. `tool_choice="auto"` tells the model it may answer in text or name one or more of those tools.

### The model does not call the tool; the app does. Is that correct?

Yes. The model only chooses the tool and fills in the arguments. The app runs the Python and sends the result back.

The model's reply is a `tool_calls` list: a name such as `get_zone_forecast` and a JSON argument string such as `{"zone_id": "city-front"}`. `_dispatch` looks that name up in `_TOOL_FN`, calls `app.mcp.tools.get_zone_forecast` inside the bot process, and appends the returned JSON as a `role: "tool"` message. The next request to the model includes that result, and the model writes the reply from it.

### Which file implements this 8-step loop?

`app/bot/agent.py`. The loop is `_run_openrouter`, and it stops after `_MAX_TOOL_ROUNDS`, which is 8. `run_agent` calls `_run_openrouter` for the OpenRouter backend. Each pass of that loop is one model call. The tool calls inside the pass are executed by `_dispatch` in the same file. The number 8 is a safety cap, not an eight-step method.

### Is this model/tool loop a state-of-the-art way to build an agent today?

The model-requests, app-executes loop is still the standard way to give a model tools. It is the core of current agent systems, and on its own it is a small agent, not a state-of-the-art one.

Every major API still works this way. The model returns a tool name and arguments, the host runs the function, and the result goes back on the next turn. California Sail's OpenRouter path is that pattern: one model, eight read-only tools, `tool_choice="auto"`, and a cap of eight rounds.

What counts as a state-of-the-art agent system in 2026 is the machinery around that loop. Tools are exposed through a protocol such as MCP instead of a hand-written schema list. The agent keeps a durable session, compacts its own history, and can spawn subagents. Tool calls run under permission checks and often in a sandbox. A harness plans, checks the result, and retries. Runs are traced and evaluated as trajectories. The Day 9 Claude Code backend in this same repo is that shape: a `claude -p` subprocess, tools served over MCP, a resumed session, and a locked-down working directory.

For this bot, the plain loop is the right design. A Slack question needs a few forecast lookups and a short answer. A multi-agent harness would not make that answer better.

### Does Day 7 keep a durable session?

No. Day 7 keeps the conversation only in memory, inside the bot process.

`ConversationStore` in `app/bot/agent.py` holds a dict of messages per user id. It keeps the last 20 messages and drops a user after 30 idle minutes. Both numbers come from `AGENT_MAX_HISTORY` and `AGENT_TTL_MINUTES`. Telegram and Slack share that one store. Restarting the process clears every conversation, and nothing is written to a database or a file.

### How does the Day 9 drop operate?

Day 9 answers a free-text Telegram or Slack message by starting one Claude Code process and waiting for it to finish. `run_agent` is still the only entry. It reads that chat's `/backend` choice, or `AGENT_BACKEND` when the sailor has not chosen, and an empty setting means Claude. Slash commands and the Streamlit UI never enter this path.

For a Claude turn the bot runs `claude -p` with the sailor's message, the sailing system prompt, and `--output-format json`. The tool loop now runs inside that process, not in `_run_openrouter`. Claude Code is given the same eight tools over MCP: the config starts `python -m app.mcp.server` on stdio, and `--allowedTools` names only those eight tools. When Claude decides it needs a forecast or a warning, its harness calls that server, the server runs the Python function, and the result goes back to Claude. The bot does not see those intermediate calls. It waits up to 180 seconds, then reads the JSON `result` and sends that text to the chat.

The subprocess working directory is `$TMPDIR/california-sail/work`, so the chat cannot see `.env`. The settings file denies Bash, Read, Write, Edit, Glob, Grep, WebFetch, WebSearch, Task, NotebookEdit, and Skill. A failure message has any `sk-…` string redacted before it is shown.

Follow-up messages resume a session. Claude Code returns a `session_id`, and the bot stores that id in memory for the same 30-minute idle window. The next turn passes `--resume`. The transcript itself stays with Claude Code on that machine. If the resume fails because the transcript is gone, the bot retries the turn once as a new session. `/reset` drops the session id and leaves the `/backend` choice. A new Cloud Run instance forgets both.

`/backend openrouter` still uses the Day 7 loop in `_run_openrouter`. The API container installs the `claude` binary, runs one harness at a time, and reads `ANTHROPIC_API_KEY` from Secret Manager.

### What does "Claude Code is given the same eight tools over MCP" mean?

Claude Code can request the same eight Python functions, and a second process in this repo runs them. The connection between the two is the Model Context Protocol.

On a Claude turn the bot writes a small config and passes it as `--mcp-config`. That config tells Claude Code to start `python -m app.mcp.server` and talk to it over stdin and stdout. The server registers the eight functions with `@server.tool()`. Each one calls the matching function in `app.mcp.tools`. `--allowedTools` lists only those eight, under names like `mcp__california_sail__get_zone_forecast`.

Claude Code asks that server which tools exist. The server answers with each function's name, docstring, and arguments. When Claude chooses one, Claude Code sends the name and arguments to the server, the server runs the Python, and it writes the result back. Claude Code then continues its own loop. The bot process waits for the final reply.

### What does "runs claude -p" mean? Where does the bot execute this command?

`claude -p` starts the Claude Code program for one prompt and then exits. `-p` is print mode: the next argument is the sailor's message, and the program writes the answer to stdout instead of opening an interactive session.

The bot builds that command as an argument list in `_claude_command` and starts it with `subprocess.run` in `_run_claude_once`. There is no shell. The child process runs on the same machine as the bot, with its working directory set to `$TMPDIR/california-sail/work`.

A free-text message reaches that call from `app/bot/telegram.py` or `app/bot/slack.py`. Each handler calls `run_agent` on a worker thread, `run_agent` calls `_run_claude`, and `_run_claude` calls `_run_claude_once`. Locally that is the Mac running `python -m app.bot.telegram`. On Cloud Run it is the `california-sail-api` container, which has the `claude` binary installed in the image. The bot reads the JSON from stdout and sends the `result` text back to the chat.

### How does each Day 7 step map to Day 9?

Day 9 keeps the same entry and the same eight functions. On the default path, the model loop moves into a `claude -p` subprocess and reaches those functions through MCP. `/backend openrouter` still runs the Day 7 loop as `_run_openrouter`. The step-by-step map is the table in [What a turn does](#what-a-turn-does).

### Which model is called? Opus? Sonnet?

Neither Opus nor Sonnet is named. The Day 9 default path does not choose a model at all.

`_claude_command` starts `claude -p` with the prompt, the system prompt, the MCP config, and the allowed tools. There is no `--model` flag, and the settings file only sets permissions. Claude Code uses whatever model that installed binary treats as its default.

The OpenRouter path does name one. `_run_openrouter` sends `anthropic/claude-haiku-4.5` unless `OPENROUTER_MODEL` overrides it. That is Haiku, not Opus or Sonnet. Day 7's OpenRouter default was `anthropic/claude-3-haiku`.

### What does "Claude Code repeats its own loop" mean? How is that loop created or selected?

The loop is inside the `claude` program. This repository does not contain it, and the bot does not set how many times it repeats.

Day 9 selects that loop by starting the program instead of calling `_run_openrouter`. `_run_claude` builds one command and `subprocess.run` waits until the process exits. `-p` tells Claude Code to take that one message, run until it has a final answer, and print the answer. `--mcp-config` and `--allowedTools` tell it which eight tools it may use. `dontAsk` tells it to call those tools without stopping for approval. From there the program calls its model. When the model asks for a tool, the program sends that call to `python -m app.mcp.server`, reads the result, and calls the model again. It stops when the model returns text, then the process prints one JSON object and exits. The bot reads `result` and `session_id` from that object.

### Are all eight tools always called? If not, who decides how many, and which ones?

No. All eight are offered on every turn. The model decides how many to call, which ones, and whether to call any.

The app only fixes the menu. On the OpenRouter path that menu is `TOOL_SCHEMAS` with `tool_choice="auto"`. On the Claude Code path it is the eight names in `--allowedTools`. Both mean the model may call one of those tools, several of them, the same one more than once, or none.

The choice comes from the sailor's message plus the instructions sitting next to the menu. The system prompt tells the model to call `get_active_warnings` before recommending a sail plan, `compare_zones_in_region` when the sailor asks where to sail, `best_sail_windows` for timing, and `explain_score` when they ask why a score is what it is. Each tool's description says the same thing in shorter form. Those are instructions to the model, not code that forces the calls.

A question like "where should I sail on the Bay this afternoon?" will usually produce a few calls, often warnings plus a zone comparison. "What does GO mean?" can be answered with no tool call at all. The app then runs exactly the calls the model names, and only those.

### So the model decides which tool to call at every turn?

Yes. On every turn the model looks at the message, the system prompt, and the eight tool descriptions, then decides which tools to call and with what arguments. The app runs those calls and sends the results back.

### Besides MCP versus calling tools directly, what else changed from Day 7 to Day 9?

The bot no longer runs the loop. On Day 7, `_run_openrouter` calls the model, reads each `tool_calls` reply, runs the tool, and repeats for at most eight rounds. On Day 9 the bot starts `claude -p` once and waits up to 180 seconds for a single JSON result. The rounds happen inside that program, and the bot never sees them.

The model is no longer named. Day 7 sends a chosen model to OpenRouter. The Day 9 command has no `--model` flag, so Claude Code uses its own default. OpenRouter remains available: `run_agent` checks the chat's `/backend` choice, and an unset `AGENT_BACKEND` means Claude.

The bot stores a session id instead of the transcript. Day 7 keeps the last 20 messages in `ConversationStore` and sends them on the next turn. Day 9 stores only the `session_id` Claude Code returns and passes `--resume` next time. The transcript stays with Claude Code. If resuming fails, that turn is tried once more as a new session. `/reset` clears the id and leaves the `/backend` choice.

The subprocess is locked down. Its working directory is `$TMPDIR/california-sail/work`, so it cannot see `.env`. Bash, file, and web tools are denied, and tool calls proceed without an approval prompt. Failure text has `sk-…` redacted before it reaches the chat. The API image installs the `claude` binary, and the Cloud Run service runs one of those processes at a time with the Anthropic key mounted from Secret Manager.
