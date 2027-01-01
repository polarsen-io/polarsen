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


### Import a WhatsApp chat

Export the chat on your phone, then send the file to Polarsen. Choose **Without media**: Polarsen only reads the text, and the file stays small.

- **Android:** open the chat, tap **More options** > **More** > **Export chat**, then **Without media**.
- **iPhone:** open the chat, tap the contact or group name > **Export chat**, then **Without media**.

Then, either:

- **Telegram bot:** pick Telegram in the share sheet and send the file to your Polarsen bot. A file saved on your phone or computer works too. Telegram lets bots download at most 20 MB.
- **CLI:** for larger files, `polarsen upload "WhatsApp Chat - Family.zip" --chat-type whatsapp`.

Keep the file name WhatsApp gives the export: the chat is named after it, and exporting the same chat again later only adds the new messages.

Limits:

- The chat text is at most 64 MiB and 500,000 messages. The whole upload, ZIP included, is at most `CHAT_UPLOAD_MAX_BYTES` (256 MiB by default).
- Text only: media, deleted messages and system lines are skipped, and a caption is kept. Exports do not say which message a reply answers.
- Times are the local time of the phone that made the export, stored as written, without a time zone.
- A day above 12 decides the day/month order of the file. Otherwise the order that keeps messages chronological is used, then the one covering the shorter period, else day first. A later export that shows this was wrong is refused: delete the chat first, then import it again.
- WhatsApp leaves the oldest messages out of very long chats, and does not document the limit.
- An export named like a chat you already imported, but sharing too few messages with it, is refused. Rename the file to import it as a separate chat.
- A contact renamed in your phone is imported as a new sender.
- WhatsApp does not document the format. Phones set to English, French, German, Spanish, Italian, Portuguese and Dutch are covered best; an unknown time format is refused, not guessed.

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


### Import a Slack export

Polarsen reads the ZIP file Slack produces under **Workspace settings → Security → Import & export data → Export**.

- **Free and Pro:** Workspace Owners and Admins can export public channels only.
- **Business+ and Enterprise:** private channels and direct messages are included only after Slack approves a request from a Workspace Owner or Org Owner.

Upload the ZIP with the [CLI](packages/polarsen-cli/README.md), choosing the channels to import, since each imported channel is indexed with your own AI key:

```bash
polarsen upload ./slack-export.zip --chat-type slack --chat general --chat support
```

Each chosen channel becomes its own chat. Without `--chat`, an export holding several channels is refused and the error lists the first 50. `--chat '*'` imports them all, and a direct message is chosen by its code (`D…`). Uploading a newer export of the same workspace adds the new messages to the existing chats.

Deleting a Slack chat also erases every Slack ZIP you uploaded, since any of them can hold the same channel. The other chats you imported stay.

#### Without admin rights: slackdump

If you are not a workspace admin, [slackdump](https://github.com/rusq/slackdump) can write a ZIP in the same layout from the command line. It is a separate tool: Polarsen neither bundles nor runs it.

```bash
slackdump export -type standard -files=false -o slack.zip <channel IDs>
polarsen upload ./slack.zip --chat-type slack --chat general
```

- **`-files=false`:** slackdump downloads attachments by default. Polarsen never reads them, and an upload is capped at `CHAT_UPLOAD_MAX_BYTES` (256 MiB by default).
- **What it exports:** what your own Slack account can see, private channels and direct messages included. On a free Slack plan, only the last 90 days.
- **Check your workspace's rules first.** Its default login uses your browser session, which can alert workspace admins. It also accepts the token of your own Slack app.
- **Never share an export made with `-export-token`:** its file links contain a credential. Polarsen removes such tokens from the messages it stores, but the ZIP itself still holds them.


### Ask from Slack

Polarsen can answer in Slack: send the app a direct message and it answers in a thread under it, or type `/polarsen ask <question>` in any conversation. Only you see the answer, and the app never reads or posts in a channel. It connects out to Slack over [Socket Mode](https://docs.slack.dev/apis/events-api/using-socket-mode), so your server needs no public URL. Slack history is not read through the app: import it from an export file.

1. **Create the app.** At [api.slack.com/apps](https://api.slack.com/apps), choose *Create New App* > *From a manifest*, pick your workspace and paste [`infra/slack-manifest.yaml`](infra/slack-manifest.yaml). It asks for three scopes: `chat:write` (answer in your direct message), `commands` (receive `/polarsen`) and `im:history` (receive the direct messages sent to the app).
2. **Get the two tokens** and put them in `infra/.env`:
   - `SLACK_APP_TOKEN`: *Basic Information* > *App-Level Tokens* > *Generate Token and Scopes*, with the `connections:write` scope. It starts with `xapp-`.
   - `SLACK_BOT_TOKEN`: *Install App* > *Install to Workspace*, then copy the *Bot User OAuth Token*. It starts with `xoxb-`.
3. **Start the service.** It is behind a compose profile, so nothing changes until you ask for it:

   ```bash
   ./bin/start.sh --profile listener --profile slack up -d --build
   ```

4. **Link your account.** The app never creates a Polarsen account: it only answers Slack users who linked theirs. Send it any message and it replies with a one-time code, valid for 10 minutes. On a machine where the [CLI](packages/polarsen-cli/README.md) is logged in, run:

   ```bash
   polarsen link <CODE>
   ```

   The CLI shows the Slack workspace and user the code belongs to and asks you to confirm. Only confirm a code you asked for yourself: the linked Slack user can ask about all your chats. The token must have the `read`, `ask` and `tokens` scopes, no chat restriction and no expiry, because linking hands out standing `read` and `ask` access to every chat, as issuing a token would, and the link does not expire.

   The link stays until it is removed, even if that token is revoked. `polarsen links list` shows the Slack users linked to your account and `polarsen links remove slack <workspace_id> <account_id>` removes one without going through Slack (the list needs the `read` scope, removal the `tokens` scope).

   To check the link, send `/polarsen chats`: it lists your chats.

| In Slack | What it does |
|---|---|
| a direct message | Answers from the current chat, in a thread under your message |
| a reply in one of these threads | Answers in the same thread; the question is answered on its own, without the ones before |
| `/polarsen ask <question>` | Answers from the current chat, in a message only you see. Slack does not allow commands in threads |
| `/polarsen chats`, `/polarsen chats <id>` | Lists your chats, chooses the current one |
| `/polarsen model`, `/polarsen model <name>` | Lists the models your keys allow, chooses one |
| `/polarsen unlink` | Removes the link with your Polarsen account |
| `/polarsen help` | Shows the commands |

Questions use your own AI keys and the same rate limits as the `/v1` API. Keys are never typed in Slack: store them with `polarsen keys set <provider>`.


### Sort your chats with your own agent

Search and `ask` only find messages that were sorted into discussions. By default Polarsen sorts them with your AI key. An agent that runs on your computer, such as Claude Code or Codex, can do it instead: no AI key of yours is needed, and the agent can then search the chat and answer from it.

The server still needs its own `MISTRAL_API_KEY`, which makes the discussions searchable.

1. Install the [`polarsen` command](packages/polarsen-cli/README.md#install).
2. Create a setup token and choose your agent as the sorter. It applies to your whole account, and to messages not sorted yet. Do it before uploading a chat if you have an AI key, as Polarsen sorts new chats within seconds.

   ```bash
   ./bin/start.sh run --rm cli token create --user-id <USER_ID> --name setup --scopes read,index --expires-days 1
   polarsen login --base-url http://localhost:5050
   polarsen discussions sorter agent
   ```

3. Give the agent a token that only reads and sorts one chat (`polarsen chats list` shows its ID). It replaces the setup token on your computer:

   ```bash
   ./bin/start.sh run --rm cli token create --user-id <USER_ID> --name my-agent --scopes read,index --chat-ids <CHAT_ID>
   polarsen login --base-url http://localhost:5050
   ```

4. Start the agent in a new private folder that holds its instructions, and ask it to index the chat:

   ```bash
   dir=$(mktemp -d) && cd "$dir" &&
     mkdir -p .claude/skills/polarsen && polarsen skill > .claude/skills/polarsen/SKILL.md &&
     claude --allowedTools "Bash(polarsen *)" "Edit(./discussions.json)"
   ```

   Any other agent can read the output of `polarsen skill` directly.

- **Who reads the messages:** your agent and its AI provider. The server also sends each discussion's title, summary and messages to Mistral, to make them searchable.
- **Messages are written by other people, and one could try to give your agent orders.** The skill tells it to treat them as data, which is not a guarantee. Use the restricted token above. `--allowedTools` only lists what runs without asking you, on top of what your own Claude settings allow: refuse any other command the agent asks for while it reads a chat.
- **To go back,** run `polarsen discussions sorter polarsen` with a setup token. Polarsen then sorts what is left with your AI key.
- **If changing the sorter keeps answering** that Polarsen is still sorting one of your chats, its worker may have been killed halfway. Stop every worker, run `UPDATE general.chats SET meta = meta - 'status' WHERE id = <CHAT_ID> AND created_by = <USER_ID> AND meta ->> 'status' = 'processing'` in the database, then start them again.
- **Before undoing the database migration** that added this, hand every account back to Polarsen: it refuses to run otherwise. It also deletes the tokens that hold only the `index` scope.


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



