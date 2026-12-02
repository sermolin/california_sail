"""Natural-language agent for the California Sail Telegram and Slack bots.

Two backends share one entry point, :func:`run_agent`.  A sailor's
``/backend`` choice wins.  Otherwise ``AGENT_BACKEND`` selects the backend:

``claude`` (default)
    Claude Code harness (``claude -p``).  The deployer supplies
    ``ANTHROPIC_API_KEY`` and a ``claude`` binary.  The harness calls the
    same tools through a stdio MCP server.  Each chat user keeps a session
    id so follow-up messages resume that conversation.
``openrouter``
    OpenAI-compatible tool loop against OpenRouter.  The model calls the
    eight ``app.mcp.tools`` functions in-process.

Usage
-----
The agent is driven by :func:`run_agent`.  It is synchronous and should be
called from an async Telegram handler via ``asyncio.to_thread``.

Conversation history is kept in-memory per Telegram user ID, with a
configurable sliding-window size and idle TTL.  Call :func:`reset_history`
to clear a specific user's context (e.g. from a ``/reset`` command).

Configuration (environment variables)
--------------------------------------
AGENT_BACKEND        ``claude`` (default) or ``openrouter``
OPENROUTER_API_KEY   Required for the OpenRouter backend
OPENROUTER_MODEL     Model slug (default: anthropic/claude-haiku-4.5)
ANTHROPIC_API_KEY    Required for the Claude Code backend
CLAUDE_BIN           Optional path to the ``claude`` binary
AGENT_MAX_HISTORY    Max messages per user history window (default: 20)
AGENT_TTL_MINUTES    Idle minutes before history expires (default: 30)
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import app.mcp.tools as _tools

_log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

_OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
_DEFAULT_MODEL = "anthropic/claude-haiku-4.5"
_MAX_TOOL_ROUNDS = 8  # guard against runaway loops


def _cfg_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except (ValueError, TypeError):
        return default


# ---------------------------------------------------------------------------
# System prompt
# ---------------------------------------------------------------------------

_SYSTEM_PROMPT = """\
You are California Sail, a friendly sailing-conditions assistant for three \
regions: San Francisco Bay (sf-bay), Puget Sound / Seattle (puget-sound), \
and Sardinia (sardinia).

You have access to live forecast tools. Use them to answer the user's \
questions accurately.

Guidelines:
- Always call get_active_warnings when giving safety-sensitive advice or \
  recommending a sail plan for any region.
- Use compare_zones_in_region to rank zones when the user asks where to sail \
  in a region without specifying a zone.
- Use best_sail_windows when the user asks about timing or "when to go".
- Use explain_score when the user asks why a score is what it is.
- Be concise — Telegram messages have a 4096-character limit. Prefer brief \
  prose with the most important numbers inline.
- Never output raw JSON or Python dicts. Summarise tool results in natural \
  language.
- When mentioning sailability scores, always include the verdict \
  (GO / MAYBE / NO-GO).
- If a location or zone is outside the three supported regions, say so \
  clearly and list the available regions.
- Available sailor profiles: school, cruiser (default), racer.
"""

# ---------------------------------------------------------------------------
# Tool schemas (OpenAI function-calling format)
# ---------------------------------------------------------------------------

TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "list_regions",
            "description": "List all available sailing regions (id, name, country, n_zones).",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_zones",
            "description": "List all sailing zones within a region.",
            "parameters": {
                "type": "object",
                "properties": {
                    "region_id": {
                        "type": "string",
                        "description": 'Region identifier, e.g. "sf-bay", "puget-sound", "sardinia".',
                    }
                },
                "required": ["region_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_profiles",
            "description": "List all available sailor profiles with scoring thresholds.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_zone_forecast",
            "description": (
                "Fetch and score the sailing forecast for a single zone. "
                "Returns current sailability, verdict, best windows, and daily summary."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "zone_id": {
                        "type": "string",
                        "description": 'Zone identifier, e.g. "city-front", "shilshole", "alghero".',
                    },
                    "profile_id": {
                        "type": "string",
                        "description": 'Sailor profile: "school", "cruiser" (default), or "racer".',
                        "default": "cruiser",
                    },
                    "days": {
                        "type": "integer",
                        "description": "Forecast horizon in days (1-7, default 3).",
                        "default": 3,
                    },
                    "summary": {
                        "type": "boolean",
                        "description": "True (default) = compact response without per-hour rows.",
                        "default": True,
                    },
                },
                "required": ["zone_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "compare_zones_in_region",
            "description": (
                "Compare all zones in a region and rank by current sailability. "
                "Use this when the user asks where to sail in a region."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "region_id": {
                        "type": "string",
                        "description": 'Region identifier, e.g. "sf-bay".',
                    },
                    "profile_id": {
                        "type": "string",
                        "description": 'Sailor profile (default "cruiser").',
                        "default": "cruiser",
                    },
                },
                "required": ["region_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "best_sail_windows",
            "description": (
                "Find the top sustained sailing windows for a zone. "
                "Use when the user asks about timing or 'when to go'."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "zone_id": {
                        "type": "string",
                        "description": "Zone identifier.",
                    },
                    "profile_id": {
                        "type": "string",
                        "description": 'Sailor profile (default "cruiser").',
                        "default": "cruiser",
                    },
                    "days": {
                        "type": "integer",
                        "description": "Forecast horizon in days (1-7, default 3).",
                        "default": 3,
                    },
                    "top_n": {
                        "type": "integer",
                        "description": "Maximum windows to return (default 3).",
                        "default": 3,
                    },
                },
                "required": ["zone_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_active_warnings",
            "description": (
                "Return active marine warnings for a region. "
                "US regions use NOAA NWS alerts; non-US regions (e.g. Sardinia) use "
                "forecast-derived warnings (WMO thresholds). "
                "Returns an empty list when conditions are clear. "
                "Always call this for SF Bay or Puget Sound before recommending a sail plan."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "region_id": {
                        "type": "string",
                        "description": 'Region identifier, e.g. "sf-bay", "puget-sound".',
                    }
                },
                "required": ["region_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "explain_score",
            "description": (
                "Explain the sailability score for a specific hour in a zone, "
                "with component breakdown and a plain-language summary."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "zone_id": {
                        "type": "string",
                        "description": "Zone identifier.",
                    },
                    "hour_offset": {
                        "type": "integer",
                        "description": "Hour index into forecast (0 = now, default 0).",
                        "default": 0,
                    },
                    "profile_id": {
                        "type": "string",
                        "description": 'Sailor profile (default "cruiser").',
                        "default": "cruiser",
                    },
                },
                "required": ["zone_id"],
            },
        },
    },
]

# ---------------------------------------------------------------------------
# Tool dispatcher — calls app.mcp.tools in-process
# ---------------------------------------------------------------------------

_TOOL_FN: dict[str, Any] = {
    "list_regions": _tools.list_regions,
    "list_zones": _tools.list_zones,
    "list_profiles": _tools.list_profiles,
    "get_zone_forecast": _tools.get_zone_forecast,
    "compare_zones_in_region": _tools.compare_zones_in_region,
    "best_sail_windows": _tools.best_sail_windows,
    "get_active_warnings": _tools.get_active_warnings,
    "explain_score": _tools.explain_score,
}


def _dispatch(name: str, arguments: str) -> str:
    """Call the named tool with JSON-decoded arguments and return a JSON string."""
    fn = _TOOL_FN.get(name)
    if fn is None:
        return json.dumps({"error": f"Unknown tool: {name}"})
    try:
        kwargs = json.loads(arguments) if arguments else {}
        result = fn(**kwargs)
        return json.dumps(result, default=str)
    except Exception as exc:
        _log.warning("Tool %s raised: %s", name, exc)
        return json.dumps({"error": str(exc)})


# ---------------------------------------------------------------------------
# Conversation history store
# ---------------------------------------------------------------------------

class ConversationStore:
    """In-memory per-user message history with sliding window and idle TTL."""

    def __init__(self, max_messages: int = 20, ttl_minutes: int = 30) -> None:
        self._max = max_messages
        self._ttl = ttl_minutes * 60  # seconds
        self._histories: dict[int, list[dict[str, Any]]] = {}
        self._last_access: dict[int, float] = {}

    def get(self, user_id: int) -> list[dict[str, Any]]:
        self._evict_expired()
        self._last_access[user_id] = time.monotonic()
        return self._histories.setdefault(user_id, [])

    def append(self, user_id: int, message: dict[str, Any]) -> None:
        history = self.get(user_id)
        history.append(message)
        # Keep only the last _max messages, always preserving the system prompt
        # which is injected separately — so the window covers user/assistant turns.
        if len(history) > self._max:
            del history[: len(history) - self._max]

    def reset(self, user_id: int) -> None:
        self._histories.pop(user_id, None)
        self._last_access.pop(user_id, None)

    def _evict_expired(self) -> None:
        now = time.monotonic()
        expired = [uid for uid, t in self._last_access.items() if now - t > self._ttl]
        for uid in expired:
            self._histories.pop(uid, None)
            self._last_access.pop(uid, None)


# Module-level store — shared across all Telegram updates in one process.
_store = ConversationStore(
    max_messages=_cfg_int("AGENT_MAX_HISTORY", 20),
    ttl_minutes=_cfg_int("AGENT_TTL_MINUTES", 30),
)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def reset_history(user_id: int) -> None:
    """Clear the conversation history for a specific Telegram or Slack user.

    The sailor's ``/backend`` choice is kept.
    """
    _store.reset(user_id)
    _claude_sessions.reset(user_id)


def normalize_backend(raw: str) -> str | None:
    """Return ``openrouter`` or ``claude``, or ``None`` when ``raw`` is neither."""
    value = raw.strip().lower()
    if value in ("claude-code", "claude_code"):
        value = "claude"
    if value in ("openrouter", "claude"):
        return value
    return None


def default_backend() -> str:
    """Backend used when a sailor has not chosen one.

    Raises
    ------
    RuntimeError
        If ``AGENT_BACKEND`` is set to something other than the two names.
    """
    raw = os.environ.get("AGENT_BACKEND", "claude").strip() or "claude"
    backend = normalize_backend(raw)
    if backend is None:
        raise RuntimeError(
            "AGENT_BACKEND must be 'openrouter' or 'claude'. "
            f"Got {raw!r}."
        )
    return backend


# Per-sailor choice from /backend. Process-local, like the conversation store.
# Idle expiry does not apply: a choice should still be there on the next message.
_user_backends: dict[int, str] = {}


def get_user_backend(user_id: int) -> str:
    """Backend that will answer this sailor. Falls back to :func:`default_backend`."""
    return _user_backends.get(user_id) or default_backend()


def set_user_backend(user_id: int, raw: str) -> str:
    """Remember this sailor's choice.

    Raises
    ------
    ValueError
        If ``raw`` is not ``openrouter`` or ``claude``.
    """
    backend = normalize_backend(raw)
    if backend is None:
        raise ValueError("Choose openrouter or claude.")
    _user_backends[user_id] = backend
    return backend


def clear_user_backend(user_id: int) -> None:
    """Forget a sailor's choice so the server default applies again."""
    _user_backends.pop(user_id, None)


def _program_found(path: str) -> bool:
    candidate = Path(path)
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return True
    return shutil.which(path) is not None


def backend_readiness(backend: str) -> tuple[bool, str]:
    """Whether this process can run ``backend``, plus a secret-free explanation."""
    if backend == "claude":
        explicit = os.environ.get("CLAUDE_BIN", "").strip()
        if explicit:
            found = _program_found(explicit)
        else:
            found = shutil.which("claude") is not None
        program = (
            "Claude Code program found"
            if found
            else "Claude Code program not found"
        )
        key_set = bool(os.environ.get("ANTHROPIC_API_KEY", "").strip())
        key = "ANTHROPIC_API_KEY is set" if key_set else "ANTHROPIC_API_KEY is missing"
        return found and key_set, f"{program}. {key}."

    model = os.environ.get("OPENROUTER_MODEL", _DEFAULT_MODEL).strip() or _DEFAULT_MODEL
    key_set = bool(os.environ.get("OPENROUTER_API_KEY", "").strip())
    key = "OPENROUTER_API_KEY is set" if key_set else "OPENROUTER_API_KEY is missing"
    return key_set, f"Model {model}. {key}."


def describe_active_backend(user_id: int) -> str:
    """Say which technology will answer this sailor's next plain-language turn."""
    chosen = _user_backends.get(user_id)
    backend = chosen or default_backend()
    source = "your choice for this chat" if chosen else "the server default"
    ready, detail = backend_readiness(backend)
    label = "Claude Code" if backend == "claude" else "OpenRouter"
    state = "Ready" if ready else "Not ready"
    if backend == "claude":
        route = "The next plain-language question runs the Claude Code program on this server."
    else:
        route = "The next plain-language question calls OpenRouter on this server."
    return (
        f"This chat uses {label} ({source}).\n"
        f"{state}: {detail}\n"
        f"{route}\n"
        "Change it with /backend openrouter or /backend claude."
    )


def apply_backend_command(user_id: int, argument: str) -> str:
    """Reply text for ``/backend`` with an optional choice."""
    argument = argument.strip()
    if not argument:
        return describe_active_backend(user_id)
    try:
        set_user_backend(user_id, argument)
    except ValueError:
        return "Usage: /backend openrouter  or  /backend claude"
    return describe_active_backend(user_id)


def run_agent(user_id: int, user_text: str) -> str:
    """Answer one user turn with that sailor's backend."""
    if get_user_backend(user_id) == "claude":
        return _run_claude(user_id, user_text)
    return _run_openrouter(user_id, user_text)


def _run_openrouter(user_id: int, user_text: str) -> str:
    """Run the OpenRouter tool-calling loop for one user turn.

    Appends the user message to the per-user history, calls OpenRouter with
    all 8 tool schemas, executes any tool calls in-process, and returns the
    final assistant reply as a plain string (not MarkdownV2-escaped — the
    LLM is instructed to write plain Telegram-friendly prose).

    Raises
    ------
    RuntimeError
        If OPENROUTER_API_KEY is not set.
    """
    api_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError(
            "OPENROUTER_API_KEY is not set. "
            "Add it to your .env file to enable natural-language conversations."
        )

    model = os.environ.get("OPENROUTER_MODEL", _DEFAULT_MODEL).strip() or _DEFAULT_MODEL

    # Lazy import so the openai package is only required when the agent is used.
    from openai import OpenAI  # noqa: PLC0415

    client = OpenAI(api_key=api_key, base_url=_OPENROUTER_BASE_URL)

    # Append user turn to history
    _store.append(user_id, {"role": "user", "content": user_text})

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": _SYSTEM_PROMPT},
        *_store.get(user_id),
    ]

    # Agentic loop — iterate until the model returns a plain text response or
    # we hit the guard limit.
    for round_num in range(_MAX_TOOL_ROUNDS):
        _log.debug("Agent round %d for user %d, model=%s", round_num, user_id, model)

        response = client.chat.completions.create(
            model=model,
            messages=messages,
            tools=TOOL_SCHEMAS,
            tool_choice="auto",
        )

        choice = response.choices[0]
        assistant_msg = choice.message

        # Add the assistant's (possibly partial) message to the working list.
        messages.append(assistant_msg.model_dump(exclude_none=True))

        if not assistant_msg.tool_calls:
            # Final text reply — persist to history and return.
            reply = (assistant_msg.content or "").strip()
            _store.append(user_id, {"role": "assistant", "content": reply})
            return reply

        # Execute each tool call and append results.
        for tc in assistant_msg.tool_calls:
            tool_result = _dispatch(tc.function.name, tc.function.arguments)
            _log.debug("Tool %s → %s…", tc.function.name, tool_result[:120])
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "content": tool_result,
                }
            )

    # Safety fallback — should not normally be reached.
    _log.warning("Agent hit max tool rounds (%d) for user %d", _MAX_TOOL_ROUNDS, user_id)
    return (
        "I ran into an issue fetching all the data I needed. "
        "Please try again or use a slash command like /compare sf-bay."
    )


# ---------------------------------------------------------------------------
# Claude Code harness
# ---------------------------------------------------------------------------

_MCP_SERVER = "california_sail"
_CLAUDE_TIMEOUT_SECONDS = 180
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,128}$")
_SECRET_RE = re.compile(r"sk-[A-Za-z0-9_\-]{8,}")

# Built-in harness tools a sailing chat must not receive.  The bot's working
# directory still contains .env; denying these keeps a user message from
# reading or executing anything on the host.
_DENIED_TOOLS = (
    "Bash",
    "Read",
    "Write",
    "Edit",
    "Glob",
    "Grep",
    "WebFetch",
    "WebSearch",
    "Task",
    "NotebookEdit",
    "Skill",
)


class SessionIdStore:
    """In-memory map of chat user → Claude Code session id, with idle TTL."""

    def __init__(self, ttl_minutes: int = 30) -> None:
        self._ttl = ttl_minutes * 60
        self._ids: dict[int, str] = {}
        self._last_access: dict[int, float] = {}

    def get(self, user_id: int) -> str | None:
        self._evict_expired()
        session_id = self._ids.get(user_id)
        if session_id is not None:
            self._last_access[user_id] = time.monotonic()
        return session_id

    def set(self, user_id: int, session_id: str) -> None:
        self._ids[user_id] = session_id
        self._last_access[user_id] = time.monotonic()

    def reset(self, user_id: int) -> None:
        self._ids.pop(user_id, None)
        self._last_access.pop(user_id, None)

    def _evict_expired(self) -> None:
        now = time.monotonic()
        expired = [uid for uid, seen in self._last_access.items() if now - seen > self._ttl]
        for uid in expired:
            self._ids.pop(uid, None)
            self._last_access.pop(uid, None)


_claude_sessions = SessionIdStore(ttl_minutes=_cfg_int("AGENT_TTL_MINUTES", 30))


def _repo_root() -> Path:
    """Directory that contains the ``app`` package."""
    return Path(__file__).resolve().parents[2]


def _redact(text: str) -> str:
    return _SECRET_RE.sub("sk-…", text)


def _claude_binary() -> str:
    explicit = os.environ.get("CLAUDE_BIN", "").strip()
    if explicit:
        return explicit
    found = shutil.which("claude")
    if not found:
        raise RuntimeError(
            "Claude Code is not installed. Install it with "
            "https://claude.ai/install.sh, or set AGENT_BACKEND=openrouter."
        )
    return found


def _write_claude_config() -> tuple[Path, Path, Path]:
    """Write the MCP config and the permission file the harness should use.

    The MCP server is this process's Python, so a venv on macOS and the
    image Python on Linux both see the installed packages.  Claude's own
    working directory is a scratch folder that does not contain ``.env``.
    """
    support = Path(tempfile.gettempdir()) / "california-sail"
    support.mkdir(parents=True, exist_ok=True)
    work = support / "work"
    work.mkdir(parents=True, exist_ok=True)

    mcp_path = support / "mcp.json"
    mcp_path.write_text(
        json.dumps(
            {
                "mcpServers": {
                    _MCP_SERVER: {
                        "command": sys.executable,
                        "args": ["-m", "app.mcp.server"],
                        "env": {"PYTHONPATH": str(_repo_root())},
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    settings_path = support / "settings.json"
    settings_path.write_text(
        json.dumps(
            {
                "permissions": {
                    "deny": list(_DENIED_TOOLS),
                    "allow": [f"mcp__{_MCP_SERVER}__*"],
                }
            }
        ),
        encoding="utf-8",
    )
    return mcp_path, settings_path, work


def _claude_command(user_text: str, session_id: str | None) -> list[str]:
    mcp_path, settings_path, _work = _write_claude_config()
    allowed = ",".join(f"mcp__{_MCP_SERVER}__{name}" for name in _TOOL_FN)
    command = [
        _claude_binary(),
        "--bare",
        "-p",
        user_text,
        "--output-format",
        "json",
        "--permission-mode",
        "dontAsk",
        "--permission-prompts",
        "none",
        "--append-system-prompt",
        _SYSTEM_PROMPT,
        "--mcp-config",
        str(mcp_path),
        "--settings",
        str(settings_path),
        "--allowedTools",
        allowed,
    ]
    if session_id and _SESSION_ID_RE.fullmatch(session_id):
        command.extend(["--resume", session_id])
    return command


def _parse_claude_stdout(stdout: str) -> dict[str, Any]:
    text = stdout.strip()
    if not text:
        raise RuntimeError("Claude Code returned an empty response.")
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        parsed = None
        for line in reversed(text.splitlines()):
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                parsed = json.loads(line)
                break
            except json.JSONDecodeError:
                continue
    if not isinstance(parsed, dict):
        raise RuntimeError("Claude Code returned a response that was not JSON.")
    return parsed


def _run_claude_once(command: list[str]) -> dict[str, Any]:
    _mcp_path, _settings_path, work = _write_claude_config()
    env = os.environ.copy()
    env["DISABLE_AUTOUPDATER"] = "1"
    env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] = "1"
    try:
        completed = subprocess.run(
            command,
            cwd=work,
            env=env,
            capture_output=True,
            text=True,
            timeout=_CLAUDE_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("Claude Code took too long to answer.") from exc

    if completed.returncode != 0:
        detail = _redact((completed.stderr or completed.stdout or "").strip())
        detail = detail[-500:] if detail else f"exit {completed.returncode}"
        raise RuntimeError(f"Claude Code failed: {detail}")
    return _parse_claude_stdout(completed.stdout)


def _run_claude(user_id: int, user_text: str) -> str:
    """Run one Claude Code turn and remember the session id for this user.

    Raises
    ------
    RuntimeError
        If the key or the ``claude`` binary is missing, or the harness fails.
    """
    api_key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError(
            "ANTHROPIC_API_KEY is not set. "
            "Add it to your environment, or set AGENT_BACKEND=openrouter."
        )

    session_id = _claude_sessions.get(user_id)
    try:
        payload = _run_claude_once(_claude_command(user_text, session_id))
    except RuntimeError:
        if not session_id:
            raise
        # The on-disk transcript can disappear when the process restarts.
        _claude_sessions.reset(user_id)
        payload = _run_claude_once(_claude_command(user_text, None))

    if payload.get("is_error"):
        message = str(payload.get("result") or "Claude Code failed.")
        raise RuntimeError(_redact(message))

    new_session = str(payload.get("session_id") or "")
    if _SESSION_ID_RE.fullmatch(new_session):
        _claude_sessions.set(user_id, new_session)

    reply = str(payload.get("result") or "").strip()
    if not reply:
        return (
            "I couldn't put together a reply. "
            "Please try again or use a slash command like /compare sf-bay."
        )
    return reply
