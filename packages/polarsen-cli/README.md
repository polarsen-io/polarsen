# polarsen-cli

Standalone CLI and stdio MCP bridge for the Polarsen `/v1` API.

## Quick start

```bash
# Authenticate with a personal API token (pls_...)
polarsen login --base-url https://api.polarsen.io --token-stdin <<< "$POLARSEN_TOKEN"

# Upload a Telegram JSON export and inspect chats
polarsen upload ./result.json
polarsen chats list
polarsen messages 42 --limit 20
polarsen search "deployment checklist"
polarsen ask 42 "What did we decide about migrations?"

# Manage BYOK keys and personal API tokens
polarsen keys list
polarsen keys set openai --api-key-stdin <<< "$OPENAI_API_KEY"
polarsen tokens list
polarsen tokens create "claude-read-only" --scopes read --chat-ids 42 --expires-in-days 30
```

## MCP stdio bridge

Point any stdio MCP client (Claude Desktop, Claude Code, Codex) at `polarsen mcp` (forwards newline-delimited JSON-RPC over stdio to `POST /mcp` using your stored token or `POLARSEN_TOKEN`):

```json
{
  "mcpServers": {
    "polarsen": {
      "command": "polarsen-cli",
      "args": ["mcp"]
    }
  }
}
```
