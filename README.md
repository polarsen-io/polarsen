# Polarsen

![banniere-100(1)](https://github.com/user-attachments/assets/6d6be6ae-7483-460d-b29d-321afde94b21)


**Polarsen** is an AI assistant that helps you find answers inside your conversations.  
Forget endless scrolling — just ask, and Polarsen retrieves the right context and responds intelligently.   

## Why Polarsen?
- Tired of digging for that link, recipe, or file?  
- Want instant summaries of group discussions?  
- Need to ask natural questions about your past messages?  

Polarsen makes your conversations searchable and useful.  


🔎 **Search smarter** — semantic search across chats  
🤖 **AI answers** — powered by Retrieval-Augmented Generation (RAG)  
💬 **Cross-platform ready** — starting with Telegram, designed for more  
🔒 **Private by design** — your data stays yours, self-hostable, source-available.

---


## Quickstart

### Configuration

Before starting the services, copy the environment template:

```bash
cp infra/template.env infra/.env
```

Then edit `infra/.env` to fill in your configuration values.

### Start the services

To start the services, simply run the following command:

```bash
./bin/start.sh
```

This will start the API, the Telegram bot, the PostgresSQL database, and the S3 (minio) service.


### Connect an AI client (MCP)

The API serves a [Model Context Protocol](https://modelcontextprotocol.io) endpoint at `http://localhost:5050/mcp`. Claude Code, Codex and other MCP clients use it to read, search and question your chats.

You need the services running and a user account, which is created when you send `/start` to the Telegram bot.

1. Find your user ID:

   ```bash
   docker compose -f infra/compose.yml exec db psql -U postgres polarsen \
     -c "SELECT id, first_name, last_name FROM general.users"
   ```

2. Create a personal API token. It is printed once, on the last line:

   ```bash
   ./bin/start.sh run --rm cli token create --user-id <USER_ID> --name my-laptop --scopes read,ask
   ```

   Add `--chat-ids 1,2` to limit the token to some chats, or `--expires-days 30` to make it expire.

3. Add the endpoint to your client:

   ```bash
   export POLARSEN_TOKEN=<YOUR_TOKEN>

   # Claude Code
   claude mcp add --transport http polarsen http://localhost:5050/mcp --header "Authorization: Bearer $POLARSEN_TOKEN"

   # Codex (reads POLARSEN_TOKEN each time it starts)
   codex mcp add polarsen --url http://localhost:5050/mcp --bearer-token-env-var POLARSEN_TOKEN
   ```

`claude mcp list` now shows `polarsen` as connected. For clients that only support stdio servers, use the [`polarsen mcp` bridge](packages/polarsen-cli/README.md#mcp-stdio-bridge).

| Tool | Token scope | What it does | AI key needed |
|---|---|---|---|
| `list_chats` | `read` | Lists your chats, with message counts and indexing progress | None |
| `get_messages` | `read` | Reads one chat page by page, around a message, or filtered by date, sender or text | None |
| `search_messages` | `read` | Finds conversations by meaning, in one chat or all of them | Mistral |
| `ask_chat` | `ask` | Answers a question about one chat | Mistral, and the provider of the chosen model |

- **AI keys:** the Mistral key is the server's `MISTRAL_API_KEY` or, if that is unset, your own. The `ask_chat` provider key is always your own, and each question is billed to it. Store your keys with [`polarsen keys set`](packages/polarsen-cli/README.md#quick-start), using a token that has the `keys` scope.
- **Search results:** each match holds at most 20 messages. When `messages_truncated` is true, clients read on from the last one with `get_messages`.
- **Rate limits:** each user can run 30 searches and ask 20 questions per minute, shared with the `/v1` API. Change them with `V1_SEARCH_RATE_LIMIT` and `V1_ASK_RATE_LIMIT`.
- **Browser clients:** requests with an `Origin` header get a `403` unless that origin is listed in `MCP_ALLOWED_ORIGINS` (comma-separated, empty by default).


### Running tests  

You can run the full test suite with:

```bash
./bin/tests.sh
```

or for faster iteration, start the services first and then run the tests with:

```bash
# Run one time to setup the services
./bin/tests.sh
# Run each time you want to run the tests
uv run pytest
```  

### Build the Docker image

To build the Docker image, you can use the following command:

```bash
docker buildx bake
```


### Generate the API models

Generate and stage `polarsen/bot/models.py` from the current checkout without starting the API.
The pre-commit hook runs the same command when you change `polarsen/api/`.

```bash
./bin/gen-api-model.sh
git diff --cached -- polarsen/bot/models.py
```

To use a running API instead, pass its schema URL with `./bin/gen-api-model.sh http://localhost:5050/openapi.json`.



