# agent-box

IM → Router → Agent pipeline. Chat via WeChat/QQ, route messages to project-specific Claude Code sessions.

## Architecture

```
WeChat ─┐                                       ┌─→ WeixinChannel.send_reply()
        ├─→ IncomingMessage ─→ Router ─→ Agent ─┤
QQ Bot ─┘     (channel field)  (LLM+tools)      └─→ QQChannel.send_reply()
AgentHub relay ─┘                                   RelayChannel.send_reply()
   (WS: deliver/stream/turn/ack)                       │
                                    │                  ├─ ClaudeCodeAgent
                                    │                  │  └─ ClaudeSDKClient
                                    │                  └─ ACPAgent
                                    │                     └─ ACP-compatible CLI
                                    ▼
                          SessionManager
                          .router/projects.json
                          .router/current_project
```

## Key Design Decisions

- **Single user** — no auth, one router, one set of projects
- **Multi-channel** — multiple channels (WeChat + QQ + TUI) can run simultaneously; replies are routed to the originating channel via `OutgoingMessage.channel`
- **Concurrent agents** — each `handle_message` runs in its own anyio task; different projects execute concurrently, while a per-project lock serializes turns sent to one persistent agent process
- **Provider-neutral agents** — `BaseAgent.run()` streams `OutgoingMessage`; the typed registry selects the backend without exposing provider protocols to `App` or channels
- **ACP driver** — `ACPAgent` owns subprocess lifecycle, ACP initialize/new/load/prompt calls, streaming event normalization, tool permissions, stale-session fallback, and shutdown. Provider wrappers only define launch policy.
- **Session persistence** — session IDs are stored per project. Claude Code resumes from `~/.claude/projects/<sanitized-cwd>/`; ACP providers attempt `session/load` and create a fresh session if the provider rejects stale history.
- **Router** — direct Anthropic SDK call with three tools (`create_project`, `switch_project`, `list_projects`). If no tool is invoked, the message is forwarded to the currently pinned project. The pinned project is persisted to `.router/current_project`. No slash-command shortcuts — natural language only.
- **Project identity** — projects are identified by `name` (no slug). The project folder is `<workspace>/<name>`.
- **Default project** — `_default` is always created and used when nothing else is pinned.
- **Channel abstraction** — `BaseChannel` ABC; weixin adapter wraps the sync `weixin_sdk` via `anyio.to_thread`
- **Relay channel** — `RelayChannel` is an outbound WebSocket *client* of the AgentHub relay (`--relay`). The relay owns IM transports/routing/queues; agent-box only answers `deliver` frames, streams replies, then sends `turn` + `ack`. `thread_key` becomes `conversation_id`, so each relay thread gets its own `(project, conversation)` agent. `--relay` and legacy `--wecom` are mutually exclusive. See `docs/relay_channel_design.md`.
- **End-of-turn marker** — `App._dispatch_loop` sends an `OutgoingMessage` with `data={"_turn_end": True, "error": …}` after every inbound turn; `BaseChannel.send_loop` routes it to the optional `turn_finished()` hook (only relay uses it).
- **File handling** — both channels download incoming media attachments and inject local paths into `IncomingMessage.text`. Outgoing files are sent via `OutgoingMessage.data = {"file_path": "..."}`. QQ uses chunked upload (up to 100MB), WeChat uses `MediaClient.send_file()` (AES + CDN).
- **Agent → channel file bridge** — agent uses `[SEND_FILE:/path]` markers (injected via system prompt) to signal file delivery. Agent layer parses markers and generates `OutgoingMessage(data={"file_path": path})`.
- **Tool progress feedback** — tool calls (Bash, Read, Edit, etc.) are shown as brief one-line status messages on IM channels. File paths are shortened by stripping project/workspace prefixes. Bursts are throttled by `AGENT_TOOL_PROGRESS_INTERVAL` so a turn with many tool calls cannot exhaust a channel's per-conversation send quota.
- **Outbound backpressure** — every channel has its own unbounded outbound queue and a serial `send_loop` with a per-send timeout and per-conversation pacing (`min_send_interval`). A slow, disconnected, or rate-limited channel therefore stalls only its own queue; it never blocks the shared router, other channels, or agent turns. WeCom sends are retried on errcode 846607 and QQ falls back from an expired passive `msg_id` to a proactive push.
- **Stale-reply suppression** — an unbounded queue plus 2.1s WeCom pacing means a burst (e.g. scheduled proactive replies) can take minutes to drain. `send_loop` drops messages from an older inbound turn once a newer one arrives (epoch stamping in `App.handle_message`, with a short grace for the previous turn's tail), drops anything queued longer than `OUTBOUND_MAX_AGE`, and merges consecutive queued tool-progress lines into one message. Without this, a user's fresh question is answered by a reply queued minutes earlier.

## Project Structure

```
src/agent_box/
├── main.py              # App: wires channels → router → agents
├── config.py            # pydantic-settings from .env
├── models.py            # IncomingMessage, OutgoingMessage, ProjectInfo
├── session_manager.py   # SessionManager: projects.json + current_project files
├── weixin_sdk/          # WeChat personal account SDK (vendored)
├── channels/
│   ├── base.py          # BaseChannel ABC
│   ├── weixin.py        # WeixinChannel (long-poll)
│   ├── qq.py            # QQChannel (WebSocket gateway, image send/recv)
│   ├── wecom.py         # WecomChannel (WebSocket long connection, legacy)
│   ├── relay.py         # RelayChannel (AgentHub relay agent WebSocket client)
│   ├── odoo.py          # OdooChannel (Odoo Discuss/Live Chat, API-key JSON-RPC + poll)
│   └── tui.py           # TuiChannel (terminal REPL)
├── router/
│   ├── base.py          # BaseRouter ABC, RouteResult
│   └── router.py        # Router: anthropic SDK + create_project/switch_project tools
└── agents/
    ├── base.py          # BaseAgent provider-neutral contract
    ├── delivery.py      # Shared [SEND_FILE:path] bridge
    ├── acp.py           # Generic persistent ACP driver
    └── claude_code.py   # ClaudeCodeAgent (ClaudeSDKClient)
```

## Message Flow

1. Channels emit `IncomingMessage` (with `channel` field) to shared inbound stream
2. `App._dispatch_loop` picks up each message, spawns `handle_message` task
3. `Router.route()` makes one anthropic API call exposing three tools (`create_project`, `switch_project`, `list_projects`). If the model calls a tool, the router runs it and returns a `RouteResult(reply=...)`. Otherwise it returns `RouteResult(project=<pinned>)`.
4. If `RouteResult.reply` is set, `App` sends it back directly. Otherwise it resolves `project` → cached `BaseAgent`, acquires that project's lock, and streams `agent.run(prompt, user_id, channel)`.
5. `ClaudeCodeAgent` uses `ClaudeSDKClient`; ACP backends delegate to the generic ACP driver, which keeps their CLI process and session alive per project.
6. Each `OutgoingMessage` carries `channel` field → `_route_outbound()` dispatches to correct channel.

## Environment Variables

- `WEIXIN_ACCOUNT_ID` — weixin_sdk account id (from login)
- `QQBOT_APP_ID` — QQ Bot application ID
- `QQBOT_CLIENT_SECRET` — QQ Bot client secret
- `RELAY_URL`, `RELAY_AGENT_ID`, `RELAY_AGENT_TOKEN` — AgentHub relay agent WebSocket credentials (`--relay`)
- `RELAY_HEARTBEAT_SECONDS` — relay ping interval (default 20)
- `WECOM_BOTS` — JSON array of WeCom bots (each: `name`/`bot_id`/`secret` + optional `ws_url`/`scene`/`plug_version`/timing fields; see `sample.env`)
- `WECOM_BOT_ID` / `WECOM_SECRET` — legacy single-bot credentials (fallback when `WECOM_BOTS` is empty; wrapped as `name="default"`)
- `GLM_API_KEY` — ZhipuAI (GLM) API key for voice-to-text (fallback). QQ voice messages prefer the platform-provided `asr_refer_text`; this key is used only when that field is absent.
- `GLM_ASR_MODEL` — GLM ASR model id (default: `glm-asr-2512`)
- `ODOO_URL`, `ODOO_DB`, `ODOO_LOGIN`, `ODOO_API_KEY` — Odoo instance + account credentials for the Odoo Discuss/Live Chat channel (see `docs/odoo_channel_design.md`). The credential is an API key used for JSON-RPC only; API keys cannot create a web session.
- `ODOO_CHANNEL_ID` — id of the `discuss.channel` (Discuss chat/channel or Live Chat session) to bridge
- `PROJECTS_DIR` — where project folders live (default: `data/projects`)
- `ROUTER_MODEL` — model override for router (optional)
- `MULTI_PROJECT_ENABLED` — set to `false` to disable multi-project management: the router skips both the quick commands (`newproject`/`switchto`/…) and the LLM project-command classification, and every message goes to the `_default` project (default: `true`)
- `AGENT_PERMISSION_MODE` — Claude Code permission mode (default: `bypassPermissions`)
- `AGENT_TOOL_PROGRESS` — set to `false` to stop emitting one-line tool-call progress messages (`🔧`/`📖`/`✏️` …) to channels (default: `true`)
- `AGENT_TOOL_PROGRESS_INTERVAL` — minimum seconds between two tool-progress messages in a conversation (default: `5.0`; bursts are dropped to stay inside channel rate limits)
- `OUTBOUND_MAX_AGE` — drop an outbound message that waited longer than this many seconds in a channel's send queue (default: `30.0`; `0` disables age-based dropping)
- `OUTBOUND_MERGE_PROGRESS` — merge consecutive queued tool-progress messages into one send (default: `true`)
- `OUTBOUND_MERGE_MAX_CHARS` — flush a merged progress message at this length (default: `2000`)
- `ANTHROPIC_API_KEY` — required by Claude Code SDK and the project-management Router
- `AGENTS` — enabled backend JSON array (default `["claude_code"]`)
- `DEFAULT_AGENT` — backend assigned to new projects (default `claude_code`)
- `ACP_STARTUP_TIMEOUT` / `ACP_SHUTDOWN_TIMEOUT` — ACP process lifecycle timeouts

## Usage

```bash
# Terminal REPL mode (like Claude Code)
uv run agent-box --tui

# WeChat channel mode (default)
uv run agent-box

# QQ Bot channel mode
uv run agent-box --qq

# AgentHub relay channel mode (replaces --wecom)
uv run agent-box --relay

# Odoo Discuss/Live Chat channel mode
uv run agent-box --odoo

# Run both WeChat and QQ simultaneously
uv run agent-box --qq --weixin
```

## Docker

```bash
docker build -t agent-box .
docker run -v weixin-state:/root/.openclaw-weixin-python \
           -v projects:/app/data \
           -v claude-sessions:/root/.claude \
           --env-file .env \
           agent-box
```

## Adding a New Channel

1. Create `src/agent_box/channels/my_channel.py` extending `BaseChannel`
2. Implement `start()` (emit `IncomingMessage`) and `send_reply()` (send `OutgoingMessage`)
3. Wire it in `main.py` alongside `WeixinChannel`

## Adding a New Agent Backend

For an ACP-compatible CLI:
1. Create a thin wrapper in `src/agent_box/agents/` that subclasses `ACPAgent`
2. Supply an `ACPProvider` descriptor with executable argv and optional model flag
3. Register an `AgentDefinition` in `agents/__init__.py`; add a model lister only when the provider supports it
4. Keep JSON-RPC, event translation, permissions, and process lifecycle in `ACPAgent`

For a non-ACP backend, extend `BaseAgent`, implement the async `run()` iterator and `close()`, then register it in the same typed registry.

## Pull Request Guidelines

When creating a PR to fix an issue, include `Closes #<issue_number>` in the PR description to automatically close the issue when the PR is merged:

```markdown
## Summary

Fix the reported bug.

## Test Plan

- [x] Tests pass

Closes #123
```

This is especially important when the PR title doesn't explicitly mention the issue number.
