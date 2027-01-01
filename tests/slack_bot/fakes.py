import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

import msgspec

__all__ = ("APP_TOKEN", "BOT_TOKEN", "FakeResponse", "FakeSlack", "FakeWebSocket", "Step", "dm", "envelope", "slash")

APP_TOKEN = "xapp-1-SECRET-APP-TOKEN"
BOT_TOKEN = "xoxb-SECRET-BOT-TOKEN"
TEAM = "T0TEAM"

type Step = dict[str, object] | Exception | Callable[[], Awaitable[None]] | None


@dataclass
class FakeResponse:
    status_code: int | None = 200
    content: bytes | None = b'{"ok":true}'
    headers: dict[str, str] = field(default_factory=dict)
    extension: object | None = None


@dataclass
class FakeWebSocket:
    """Plays a script of Slack messages: a dict is delivered, an exception raised, a callable awaited, None closes."""

    script: list[Step]
    log: list[tuple[str, str]]
    settle: Callable[[], Awaitable[None]]
    on_end: Callable[[], None]
    closed: bool = False

    async def next_payload(self) -> str | bytes | None:
        while self.script:
            # Let the handlers of the previous message finish, so the script reads in order
            await self.settle()
            step = self.script.pop(0)
            if step is None:
                return None
            if isinstance(step, Exception):
                raise step
            if isinstance(step, dict):
                return msgspec.json.encode(step).decode()
            await step()
        await self.settle()
        self.on_end()
        await asyncio.Event().wait()

    async def send_payload(self, buf: str | bytes) -> None:
        self.log.append(("ack", msgspec.json.decode(buf)["envelope_id"]))

    async def ping(self) -> None:
        self.log.append(("ping", ""))

    async def close(self) -> None:
        self.closed = True


@dataclass
class FakeSlack:
    """Stands in for Slack's HTTP API and hands out the scripted WebSockets, one per connection."""

    scripts: list[list[Step]]
    shutdown: asyncio.Event
    settle: Callable[[], Awaitable[None]] = field(default=lambda: asyncio.sleep(0))
    # Responses to serve first for a URL suffix, before the default success
    outcomes: dict[str, list[FakeResponse | Exception]] = field(default_factory=dict)
    log: list[tuple[str, str]] = field(default_factory=list)
    posts: list[tuple[str, dict[str, object], dict[str, str]]] = field(default_factory=list)
    sockets: list[FakeWebSocket] = field(default_factory=list)

    async def post(
        self, url: str, *, json: dict[str, object], headers: dict[str, str], timeout: float, allow_redirects: bool
    ) -> FakeResponse:
        self.posts.append((url, json, headers))
        name = url.rsplit("/", 1)[-1]
        self.log.append(("post", name))
        queued = self.outcomes.get(name)
        if queued:
            outcome = queued.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        if name == "auth.test":
            return FakeResponse(
                content=msgspec.json.encode({"ok": True, "team_id": TEAM, "team": "Acme", "user_id": "UBOT"})
            )
        if name == "apps.connections.open":
            return FakeResponse(content=b'{"ok":true,"url":"wss://wss.example/link?ticket=SECRET-TICKET"}')
        return FakeResponse()

    async def get(self, url: str, *, timeout: float, allow_redirects: bool) -> FakeResponse:
        if not self.scripts:
            self.shutdown.set()
            return FakeResponse(status_code=503)
        socket = FakeWebSocket(self.scripts.pop(0), self.log, self.settle, self.shutdown.set)
        self.sockets.append(socket)
        return FakeResponse(status_code=101, extension=socket)

    def sent(self, name: str) -> list[dict[str, object]]:
        """Return the JSON bodies posted to the URLs ending in name."""
        return [body for url, body, _ in self.posts if url.rsplit("/", 1)[-1] == name]


_ids = iter(range(1, 1_000_000))


def envelope(kind: str, payload: dict[str, object]) -> dict[str, object]:
    return {"type": kind, "envelope_id": f"env-{next(_ids)}", "payload": payload, "accepts_response_payload": False}


def dm(text: str, *, user: str = "U0ASKER", event_id: str | None = None, **event: object) -> dict[str, object]:
    """Build the envelope of a direct message sent to the app."""
    body = {"type": "message", "channel": "D0DM", "channel_type": "im", "user": user, "text": text, "ts": "1.1"}
    return envelope(
        "events_api",
        {
            "team_id": TEAM,
            "type": "event_callback",
            "event_id": event_id or f"Ev{next(_ids)}",
            "event": {**body, **event},
        },
    )


def slash(text: str, *, user: str = "U0ASKER", trigger_id: str | None = None) -> dict[str, object]:
    """Build the envelope of a /polarsen command."""
    number = next(_ids)
    return envelope(
        "slash_commands",
        {
            "team_id": TEAM,
            "team_domain": "acme",
            "user_id": user,
            "user_name": "asker",
            "channel_id": "C0GENERAL",
            "command": "/polarsen",
            "text": text,
            "response_url": f"https://hooks.slack.com/commands/{TEAM}/{number}/hook-{number}",
            "trigger_id": trigger_id or f"trigger-{number}",
        },
    )
