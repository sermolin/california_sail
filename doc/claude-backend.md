# Claude Code backend

Plain-language replies in the Telegram and Slack bots can be answered by the Claude Code harness (`claude -p`) instead of a web call to OpenRouter. Forecast scoring, slash commands, the Streamlit UI, and the existing MCP server are unchanged. Each deployer supplies their own Anthropic key. The application does not proxy a shared key.

The default backend is Claude Code. OpenRouter remains available and can be selected per chat.

---

## What was decided

- Use the Claude Code command-line harness. Do not use the Claude Agent SDK, and do not replace the forecast engine with a new agent stack.
- Keep OpenRouter. `AGENT_BACKEND` selects the server default. A sailor overrides that for their own chat with `/backend`.
- Do not add a backend picker to the Streamlit UI. The web app does not call either model. It is a separate Cloud Run service from the bots.
- Cover a local macOS process and the API container on Cloud Run. The UI image does not install Claude Code.
- Keep multi-turn sessions. Claude Code resumes a session id. OpenRouter still uses the in-memory message list.
- The harness may call only the eight California Sail tools. It may not run a shell, read files, or search the web. A chat message must not be able to read `.env` or secrets on the server.

---

## What a plain-language turn does

`run_agent` in `app/bot/agent.py` is still the single entry point. Telegram and Slack call it from a worker thread.

1. `get_user_backend` returns that sailor's `/backend` choice, or `AGENT_BACKEND` when they have not chosen. An unset or empty `AGENT_BACKEND` means `claude`.
2. `claude` runs `_run_claude`. `openrouter` runs the original OpenRouter tool loop, `_run_openrouter`.
3. Slash commands never enter `run_agent`. They call the tool functions directly.

For a Claude turn the process starts one `claude` subprocess:

```text
claude --bare -p "<the sailor's message>"
  --output-format json
  --permission-mode dontAsk
  --permission-prompts none
  --append-system-prompt "<the sailing system prompt>"
  --mcp-config <temp>/california-sail/mcp.json
  --settings <temp>/california-sail/settings.json
  --allowedTools mcp__california_sail__list_regions,...
  --resume <session id>    # only on a follow-up
```

The subprocess working directory is `$TMPDIR/california-sail/work`, which does not contain `.env`. The MCP config starts the existing stdio server with this process's Python:

```text
python -m app.mcp.server
```

`PYTHONPATH` is the repository root, so the same eight tools are available: `list_regions`, `list_zones`, `list_profiles`, `get_zone_forecast`, `compare_zones_in_region`, `best_sail_windows`, `get_active_warnings`, and `explain_score`.

The settings file denies `Bash`, `Read`, `Write`, `Edit`, `Glob`, `Grep`, `WebFetch`, `WebSearch`, `Task`, `NotebookEdit`, and `Skill`. It allows `mcp__california_sail__*`. `--allowedTools` lists those eight MCP tools by name.

The harness prints one JSON object. The bot sends the `result` text back to the chat and stores `session_id`. The next message from that sailor passes `--resume`. If a resumed session fails because the transcript disappeared, the bot retries that turn once without `--resume`. The timeout is 180 seconds. `sk-…` strings in a failure message are redacted before they are shown.

`/reset` clears the OpenRouter history and the Claude session id. It keeps the `/backend` choice.

---

## Choosing and checking the backend

Both bots accept the same command. On Telegram it is a normal command. On Slack it works only after `/backend` is created in the Slack app and pointed at `POST /slack/events`.

| Command | Effect |
|---|---|
| `/backend` | Check this chat. Names Claude Code or OpenRouter, says whether that path is ready, and says what the next plain-language question will do. The reply does not include key values. |
| `/backend claude` | Use Claude Code for this chat, then run the same check. |
| `/backend openrouter` | Use OpenRouter for this chat, then run the same check. |
| `/backend claude-code` | Accepted as an alias of `claude`. |

A ready Claude reply means the `claude` program was found on this server and `ANTHROPIC_API_KEY` is set. A ready OpenRouter reply names the model and means `OPENROUTER_API_KEY` is set. `Not ready` means the next plain-language question will fail on that path.

The choice is stored in the API process memory. It survives `/reset` and does not expire with the 30-minute chat idle timer. It is forgotten when Cloud Run starts a new instance, including after the service scales to zero. The next message then uses the server default again.

The deployed Telegram bot that Cloud Run answers is `@california_sailing_agent_bot`.

---

## Files that changed

| File | Change |
|---|---|
| `app/bot/agent.py` | Backend dispatch, `/backend` status text, and the Claude Code subprocess. The OpenRouter loop stayed, under `_run_openrouter`. Its default model is `anthropic/claude-haiku-4.5`. |
| `app/bot/telegram.py` | `/backend` handler, registered before the unknown-command handler. `/start` mentions the command. |
| `app/bot/slack.py` | The same `/backend` command for Slack. |
| `Dockerfile.api` | Installs the Claude Code Linux binary at image build with `https://claude.ai/install.sh`, puts `/root/.local/bin` on `PATH`, and sets `DISABLE_AUTOUPDATER=1`. The image does not contain an API key. |
| `scripts/deploy.sh` | API service is 2 GiB memory, 1 CPU, concurrency 1, at most 5 instances. It mounts `ANTHROPIC_API_KEY` when that secret exists. It sets `AGENT_BACKEND=claude` unless the shell overrides it. |
| `.env.example` | Documents `AGENT_BACKEND`, `ANTHROPIC_API_KEY`, and `CLAUDE_BIN`. |
| `tests/test_bot_agent.py` | Offline tests for the harness command, session resume, `/reset`, an unknown backend name, and `/backend`. |

`Dockerfile.ui` and the Streamlit sidebar were not changed.

---

## Configuration

| Variable | Role |
|---|---|
| `AGENT_BACKEND` | `claude` (default) or `openrouter`. Any other value makes a plain-language reply fail with an error that names the variable. |
| `ANTHROPIC_API_KEY` | Required for Claude Code. Create it in the Anthropic console for the application that is being deployed. |
| `CLAUDE_BIN` | Optional path to the `claude` program. When unset, the process looks up `claude` on `PATH`. |
| `OPENROUTER_API_KEY` | Required only when a chat uses OpenRouter. |
| `OPENROUTER_MODEL` | OpenRouter model slug. Default `anthropic/claude-haiku-4.5`. |
| `AGENT_MAX_HISTORY` | OpenRouter history window. Default 20 messages. |
| `AGENT_TTL_MINUTES` | Idle time before OpenRouter history and a Claude session id expire. Default 30. |

Local values go in `.env`. On Cloud Run, `ANTHROPIC_API_KEY` is a Secret Manager secret. The Cloud Run service account needs `roles/secretmanager.secretAccessor` on that secret. `AGENT_BACKEND` is a normal environment variable, not a secret.

---

## Run it locally

Install the harness once on the Mac, then point the local bot at your own key:

```bash
curl -fsSL https://claude.ai/install.sh | bash
```

In `.env`:

```text
AGENT_BACKEND=claude
ANTHROPIC_API_KEY=<your key>
```

Restart the local poller after changing `.env`:

```bash
source .venv/bin/activate
python -m app.bot.telegram
```

The API image installs `claude` itself. A Mac checkout does not, until the command above has been run. `CLAUDE_BIN` can point at the binary when it is not on `PATH`.

---

## Deploy the API

From a machine that is already authenticated to project `sermolin-2026`:

```bash
./scripts/deploy.sh api
```

That builds `Dockerfile.api`, pushes it to Artifact Registry, and deploys `california-sail-api` in `us-west1`. To deploy OpenRouter as the server default instead:

```bash
AGENT_BACKEND=openrouter ./scripts/deploy.sh api
```

The live service is already set to Claude Code (`AGENT_BACKEND=claude` on revision `california-sail-api-00010-s9z` and later). The API container is sized for one harness process at a time: 2 GiB memory and concurrency 1. A cold start after scale-to-zero loads the binary again, so the first question can be slow.

---

## Limits

- One API instance remembers `/backend` choices only in its own memory. Two instances can disagree until each sailor sends `/backend` again.
- Slack ignores `/backend` until that slash command exists in the Slack app.
- The UI service cannot switch the bots.
- Claude Code is downloaded at image build and stays under Anthropic's terms. It is not vendored in this repository.
- A successful sailing answer does not itself name the technology. Send `/backend` to see which one the next question will use.
