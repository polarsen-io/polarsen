# polarsen-cli

Standalone CLI and stdio MCP bridge for the Polarsen `/v1` API.

## Install

Requires Python 3.15.3 or later and [uv](https://docs.astral.sh/uv/):

```bash
uv tool install "polarsen-cli @ git+https://github.com/polarsen-io/polarsen#subdirectory=packages/polarsen-cli"
```

This installs the same command under two names, `polarsen` and `polarsen-cli`.

## Quick start

```bash
# Authenticate with a personal API token (pls_...)
polarsen login --base-url https://api.polarsen.io --token-stdin <<< "$POLARSEN_TOKEN"

# Upload a Telegram JSON export and inspect chats
polarsen upload ./result.json
# Upload a Slack export ZIP, one chat per chosen channel ('*' for all)
polarsen upload ./slack-export.zip --chat-type slack --chat general --chat support
polarsen upload "./WhatsApp Chat - Family.zip" --chat-type whatsapp
polarsen chats list
polarsen messages 42 --limit 20
polarsen search "deployment checklist"
polarsen ask 42 "What did we decide about migrations?"

# Manage BYOK keys and personal API tokens
polarsen keys list
polarsen keys set openai --api-key-stdin <<< "$OPENAI_API_KEY"
polarsen tokens list
polarsen tokens create "claude-read-only" --scopes read --chat-ids 42 --expires-in-days 30

# Link your Slack user to your account with the code the Polarsen Slack app gave you (asks for confirmation)
polarsen link <CODE>
# See which chat accounts can ask about your chats, and remove one
polarsen links list
polarsen links remove slack <workspace_id> <account_id>
```

## MCP stdio bridge

`polarsen mcp` connects MCP clients that only support stdio servers, such as Claude Desktop, to the API's `/mcp` endpoint. Clients that support HTTP servers, such as Claude Code and Codex, can [connect directly](../../README.md#connect-an-ai-client-mcp); that section also lists the tools and their limits.

Run `polarsen login` first, or set `POLARSEN_TOKEN` and `POLARSEN_BASE_URL` in the client's `env`. Then add the server to the client's configuration:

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
