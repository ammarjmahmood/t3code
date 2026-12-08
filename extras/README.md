# Custom T3 Code Stack (`ammarjmahmood/t3code`)

This fork tracks `pingdotgg/t3code` `main` (including upstream Antigravity MCP wait, mobile cached-thread sync, and streaming fixes) and adds:

## Core Patches
1. **Cursor & Antigravity Immediate Streaming Fix** ([assistantStreaming.ts](../apps/server/src/orchestration-v2/assistantStreaming.ts))
   - Fixes paragraph-mode starvation where fast continuous chunks (50–150 ms from Antigravity ACP and Cursor SDK) repeatedly reset `dueAt = now + idleFlushMs`, hiding the reply until the entire turn finished.
   - Caps maximum hold duration with `heldSince + maxHoldMs` (`1200ms` default, configurable via `T3CODE_STREAMING_MAX_HOLD_MS`, or `T3CODE_LIVE_STREAMING=1` for instant token delivery).
2. **Native Antigravity & Cursor/Grok Chat Mirroring** ([NativeChatMirror.ts](../apps/server/src/provider/NativeChatMirror.ts) + [mirror.py](native-chat-mirror/mirror.py))
   - Automatically mirrors T3 Code Antigravity ACP conversations into `~/.gemini/antigravity/` (WAL-safe SQLite Online Backup API + `brain/` artifacts + `conversation_summaries.db` upsert with `app_data_dir='antigravity'`).
   - Mirrors T3 Code Cursor/Grok SDK transcripts from `~/.cursor/projects/*/agent-transcripts/` into `~/.grok/agent-host-daemon/projects/` and maintains `sessions/<id>/meta.json` for T3-originated sessions.
   - Triggered automatically after every Antigravity/Cursor run in T3 (`T3CODE_NATIVE_CHAT_MIRROR=0` to disable) and also runnable as a background `systemd --user` service.

## Bundled Integrations (`extras/`)
- **`extras/t3-bridge/`** — Streamable HTTP MCP (`/mcp`) + REST API + Web Form bridge for **Meta Muse**, **Hark Pro**, iOS Shortcuts, and webhooks (exposes `t3_list_projects`, `t3_list_threads`, `t3_search_chats`, `t3_read_thread`, `t3_send_message`, `t3_start_thread`).
- **`extras/openkeylet-gateway/`** — Sandboxed Docker Streamable HTTP MCP gateway (`items_search` + URL-locked `http_send`) for remote cloud agents + helper script (`add-key.sh`) without exposing SSH keys or local shell tools.
- **`extras/freebuff-acp/`** — Local ACP adapter wrapping the Freebuff CLI so Freebuff runs natively inside T3 Code as an `acpRegistry` provider.
- **`extras/install-stack.sh`** — One-command Linux installer to wire up `t3-bridge`, `t3-native-mirror`, and `freebuff-acp` as user services.

## Quick Install
```bash
bash extras/install-stack.sh
```
