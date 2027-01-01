import asyncio
import logging
import socket
from contextlib import nullcontext

import msgspec
import niquests
import pytest

from polarsen.slack_bot import app as app_module, slack as slack_module
from polarsen.slack_bot.app import SlackApp
from polarsen.slack_bot.data import ApiResponse, PolarsenApi, SlackUser
from polarsen.slack_bot.slack import Envelope, SlackClient, SlackError, SlackRateLimit, SlackSocket
from tests.slack_bot.fakes import APP_TOKEN, BOT_TOKEN, FakeResponse, FakeSlack, Step, dm, slash

_HOOK = "https://hooks.slack.com/commands/T0TEAM/1/hook-secret"


@pytest.fixture
def no_wait(monkeypatch):
    """Record the delays the client and the app would have waited instead of sleeping."""
    delays: list[float] = []

    async def _sleep(delay: float) -> None:
        delays.append(delay)

    async def _wait_or_stop(shutdown_event: asyncio.Event, delay: float) -> bool:
        delays.append(delay)
        return shutdown_event.is_set()

    monkeypatch.setattr(slack_module.asyncio, "sleep", _sleep)
    monkeypatch.setattr(app_module, "_wait_or_stop", _wait_or_stop)
    return delays


def _rate_limited(retry_after: str | None) -> FakeResponse:
    return FakeResponse(429, b"", {"Retry-After": retry_after} if retry_after is not None else {})


@pytest.mark.parametrize(
    "call,outcomes,expectation,expected_delays,expected_posts",
    [
        pytest.param("post_message", [], nullcontext(), [], 1, id="ok"),
        pytest.param("post_message", [_rate_limited("3")], nullcontext(), [3], 2, id="429-short-wait-then-retry"),
        pytest.param("respond", [_rate_limited("2")], nullcontext(), [2], 2, id="429-on-response-url"),
        pytest.param("post_message", [_rate_limited(None)], nullcontext(), [1], 2, id="429-without-retry-after"),
        pytest.param(
            "post_message",
            [_rate_limited("600")],
            pytest.raises(SlackRateLimit, check=lambda exc: exc.retry_after == 600),
            [],
            1,
            id="429-long-wait-raised",
        ),
        pytest.param(
            "post_message",
            [_rate_limited("1"), _rate_limited("1")],
            pytest.raises(SlackRateLimit),
            [1],
            2,
            id="429-twice-raised",
        ),
        pytest.param(
            "post_message",
            [FakeResponse(200, b'{"ok":false,"error":"channel_not_found"}')],
            pytest.raises(SlackError, match="channel_not_found"),
            [],
            1,
            id="slack-error",
        ),
        pytest.param(
            "post_message",
            [niquests.ConnectionError(f"failed for Bearer {BOT_TOKEN}")],
            pytest.raises(SlackError, match=r"^Slack chat.postMessage request failed \(ConnectionError\)$"),
            [],
            1,
            id="transport-error-hides-details",
        ),
        pytest.param(
            "respond-elsewhere",
            [],
            pytest.raises(SlackError, match="not a Slack hook"),
            [],
            0,
            id="response-url-must-be-slack",
        ),
    ],
)
def test_client_calls(loop, no_wait, call, outcomes, expectation, expected_delays, expected_posts):
    slack = FakeSlack([], asyncio.Event(), outcomes={"chat.postMessage": list(outcomes), "hook-secret": list(outcomes)})
    client = SlackClient(APP_TOKEN, BOT_TOKEN, session=slack)
    calls = {
        "post_message": lambda: client.post_message("D0DM", "hello"),
        "respond": lambda: client.respond(_HOOK, "hello"),
        "respond-elsewhere": lambda: client.respond("https://hooks.slack.com.evil.example/x", "hello"),
    }
    with expectation:
        loop.run_until_complete(calls[call]())
    assert no_wait == expected_delays and len(slack.posts) == expected_posts
    for url, body, headers in slack.posts:
        if call == "respond":
            # No token leaves for a response_url, and the answer stays visible to the caller only
            assert "Authorization" not in headers and body["response_type"] == "ephemeral"
        else:
            assert headers["Authorization"] == f"Bearer {BOT_TOKEN}"


class _NoApi:
    """An internal API that must not be reached."""

    def __init__(self) -> None:
        self.calls = 0

    async def __call__(self, *_: object) -> ApiResponse:
        self.calls += 1
        return ApiResponse(status_code=404, content=b'{"error_code":"user_not_found"}')


def test_socket_reconnects_acknowledges_and_ignores(loop, no_wait, caplog):
    """The app survives refused, idle, refreshed and dropped connections, and only answers people's DMs."""
    caplog.set_level(logging.DEBUG, logger="polarsen")
    shutdown = asyncio.Event()
    ignored: list[dict[str, object]] = [
        dm("posted by a bot", bot_id="B1"),
        dm("posted by another app", app_id="A9"),
        dm("the app's own answer", user="UBOT"),
        dm("edited", subtype="message_changed"),
        dm("mention in a channel <@UBOT>", channel="C0GENERAL", channel_type="channel"),
        dm("   "),
        dm("", subtype="file_share"),
        dm("nothing to reply under", ts=None),
        {
            "type": "events_api",
            "envelope_id": "env-mention",
            "payload": {
                "team_id": "T0TEAM",
                "event_id": "EvM",
                "event": {"type": "app_mention", "channel": "C0GENERAL", "user": "U0ASKER", "text": "<@UBOT> hi"},
            },
        },
        {"type": "interactive", "envelope_id": "env-interactive", "payload": {"type": "block_actions"}},
        {"type": "events_api", "envelope_id": "env-broken", "payload": "not an object"},
    ]
    scripts: list[list[Step]] = [
        [
            {"type": "hello"},
            niquests.ReadTimeout("Read timed out."),
            *ignored,
            {"type": "disconnect", "reason": "refresh_requested"},
        ],
        [{"type": "hello"}, OSError("connection reset")],
        [{"type": "hello"}, None],
        [{"type": "hello"}],
    ]
    slack = FakeSlack(
        scripts,
        shutdown,
        outcomes={"apps.connections.open": [niquests.ConnectionError("down"), _rate_limited("120")]},
    )
    api = _NoApi()
    app = SlackApp(SlackClient(APP_TOKEN, BOT_TOKEN, session=slack), PolarsenApi(api))
    slack.settle = app.drain
    loop.run_until_complete(asyncio.wait_for(app.run(shutdown), timeout=10))

    # Two refused attempts, then one connection per script, each closed before the next
    assert len(slack.sockets) == 4 and all(socket.closed for socket in slack.sockets)
    assert no_wait[:2] == [1.0, 120.0]
    assert ("ping", "") in slack.log
    # Everything Slack delivered was acknowledged, and nothing was answered or even looked up
    acked = [value for kind, value in slack.log if kind == "ack"]
    assert acked == [step["envelope_id"] for step in ignored]
    assert api.calls == 0 and slack.sent("chat.postMessage") == []
    for secret in (APP_TOKEN, BOT_TOKEN, "SECRET-TICKET", "mention in a channel"):
        assert secret not in caplog.text


def test_duplicate_deliveries_are_answered_once(loop, no_wait):
    shutdown = asyncio.Event()
    question = dm("hello?", event_id="Ev-same")
    retry = {**dm("hello?", event_id="Ev-same"), "retry_attempt": 1, "retry_reason": "timeout"}
    command = slash("chats", trigger_id="trigger-same")
    slack = FakeSlack(
        [[{"type": "hello"}, question, retry, command, {**command, "envelope_id": "env-again"}, None], [retry]],
        shutdown,
    )
    api = _NoApi()
    app = SlackApp(SlackClient(APP_TOKEN, BOT_TOKEN, session=slack), PolarsenApi(api))
    slack.settle = app.drain
    loop.run_until_complete(asyncio.wait_for(app.run(shutdown), timeout=10))

    # Five deliveries acknowledged, two handled: each asks who the user is, then for a link code
    assert len([kind for kind, _ in slack.log if kind == "ack"]) == 5
    assert api.calls == 4
    assert [body["thread_ts"] for body in slack.sent("chat.postMessage")] == ["1.1"]
    assert len([url for url, _, _ in slack.posts if "/commands/" in url]) == 1
    # The acknowledgement leaves before the answer is prepared
    assert slack.log.index(("ack", str(question["envelope_id"]))) < slack.log.index(("post", "chat.postMessage"))


@pytest.mark.parametrize(
    "event,thread_ts",
    [
        pytest.param({"ts": "5.1"}, "5.1", id="question-opens-a-thread"),
        pytest.param({"ts": "5.2", "thread_ts": "5.1"}, "5.1", id="follow-up-stays-in-its-thread"),
        pytest.param(
            {"ts": "5.3", "thread_ts": "5.1", "subtype": "thread_broadcast"}, "5.1", id="follow-up-also-sent-to-the-dm"
        ),
    ],
)
def test_dm_is_answered_in_its_thread(loop, event, thread_ts):
    """Every part of a long answer goes under the question, never loose in the conversation."""
    slack = FakeSlack([], asyncio.Event())

    async def _answer(*_: object) -> ApiResponse:
        return ApiResponse(status_code=200, content=msgspec.json.encode({"response": "word " * 1_000}))

    app = SlackApp(SlackClient(APP_TOKEN, BOT_TOKEN, session=slack), PolarsenApi(_answer))

    async def _deliver() -> None:
        app._dispatch(msgspec.json.decode(msgspec.json.encode(dm("hello?", **event)), type=Envelope))
        await app.drain()

    loop.run_until_complete(_deliver())
    sent = slack.sent("chat.postMessage")
    assert len(sent) == 2 and {body["thread_ts"] for body in sent} == {thread_ts}


@pytest.mark.parametrize(
    "question,refused",
    [
        pytest.param("sk-proj-abcdefghijklmnopqrstuvwxyz", True, id="key-alone"),
        pytest.param("why does sk-proj-abcdefghijklmnopqrstuvwxyz fail?", True, id="key-in-a-sentence"),
        pytest.param("use OPENAI_API_KEY=sk-abcdefghijklmnopqrst", True, id="key-after-equals"),
        pytest.param("is xoxb-1234567890-abcdef valid?", True, id="slack-bot-token"),
        pytest.param("is xapp-1-A0-1234567890 valid?", True, id="slack-app-token"),
        pytest.param(f"my token is pls_{'a1B2' * 8}, ok?", True, id="polarsen-token"),
        pytest.param(f"Bearerpls_{'a1B2' * 8}", True, id="polarsen-token-glued-to-a-word"),
        pytest.param(f"Bearersk-{'a1B2' * 12}", True, id="old-openai-key-glued-to-a-word"),
        pytest.param(f"Bearersk-proj-{'a1B2' * 12}", True, id="openai-key-glued-to-a-word"),
        pytest.param(f"Bearersk-svcacct-{'a1B2' * 12}", True, id="openai-service-key-glued-to-a-word"),
        pytest.param(f"Bearersk-ant-{'a1B2' * 12}", True, id="anthropic-key-glued-to-a-word"),
        pytest.param("summarize task-proj-migration-checklist", False, id="hyphenated-task-of-a-project"),
        pytest.param("who does the task-management-of-the-team?", False, id="hyphenated-task"),
        pytest.param("read the risk-assessment-for-2026-plan", False, id="hyphenated-risk"),
        pytest.param("what is the pls_ prefix for?", False, id="bare-prefix"),
    ],
)
def test_question_holding_a_credential_is_not_asked(loop, question, refused):
    asked: list[object] = []

    async def _answer(*args: object) -> ApiResponse:
        asked.append(args)
        return ApiResponse(status_code=200, content=b'{"response":"fine"}')

    app = SlackApp(SlackClient(APP_TOKEN, BOT_TOKEN), PolarsenApi(_answer))
    text = loop.run_until_complete(app._ask(SlackUser("T0TEAM", "U0ASKER", None), question))
    assert ("looks like an API key" in text, len(asked)) == (refused, 0 if refused else 1)


def test_full_app_leaves_requests_for_slack_to_redeliver(loop, no_wait, monkeypatch, caplog):
    monkeypatch.setattr(app_module, "_MAX_TASKS", 1)
    caplog.set_level(logging.DEBUG, logger="polarsen")
    gate = asyncio.Event()

    async def _answer(*_: object) -> ApiResponse:
        await gate.wait()
        return ApiResponse(status_code=200, content=b'{"response":"fine"}')

    async def _release() -> None:
        gate.set()
        await app.drain()

    first, deferred, later = dm("first"), dm("private deferred"), dm("later")
    command = slash("ask private command")
    other: dict[str, object] = {"type": "interactive", "envelope_id": "env-other", "payload": {}}
    shutdown = asyncio.Event()
    slack = FakeSlack([[{"type": "hello"}, first, deferred, command, other, _release, later, None]], shutdown)
    app = SlackApp(SlackClient(APP_TOKEN, BOT_TOKEN, session=slack), PolarsenApi(_answer))
    loop.run_until_complete(asyncio.wait_for(app.run(shutdown), timeout=10))

    acked = [value for kind, value in slack.log if kind == "ack"]
    assert acked == [first["envelope_id"], other["envelope_id"], later["envelope_id"]]
    assert len(slack.sent("chat.postMessage")) == 2
    assert "Too many pending requests" in caplog.text and "private" not in caplog.text


def test_drain_drops_answers_past_the_deadline(loop, monkeypatch, caplog):
    monkeypatch.setattr(app_module, "_DRAIN_TIMEOUT", 0.01)
    # One slot, so the second answer is cancelled before it ever started
    monkeypatch.setattr(app_module, "_MAX_CONCURRENT", 1)

    async def _stuck(*_: object) -> ApiResponse:
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    app = SlackApp(SlackClient(APP_TOKEN, BOT_TOKEN, session=FakeSlack([], asyncio.Event())), PolarsenApi(_stuck))

    async def _run() -> None:
        for message in (dm("one", event_id="Ev-one"), dm("two"), dm("one", event_id="Ev-one")):
            app._dispatch(msgspec.json.decode(msgspec.json.encode(message), type=Envelope))
        assert len(asyncio.all_tasks()) == 1 + 2  # this one and an answer per question
        await asyncio.wait_for(app.drain(), timeout=5)

    loop.run_until_complete(_run())
    assert not app._tasks and "Dropped 2 unfinished" in caplog.text


def test_long_answer_is_remembered_after_shorter_ones(loop, monkeypatch):
    """Requests that came and went while an answer was prepared do not make its retry a new question."""
    monkeypatch.setattr(app_module, "_MAX_SEEN", 1)
    gate = asyncio.Event()
    asked: list[object] = []

    async def _answer(*args: object) -> ApiResponse:
        asked.append(args)
        await gate.wait()
        return ApiResponse(status_code=200, content=b'{"response":"fine"}')

    app = SlackApp(SlackClient(APP_TOKEN, BOT_TOKEN, session=FakeSlack([], asyncio.Event())), PolarsenApi(_answer))

    async def _deliver(message: dict[str, object]) -> None:
        app._dispatch(msgspec.json.decode(msgspec.json.encode(message), type=Envelope))
        await asyncio.sleep(0.01)

    async def _run() -> None:
        long = dm("long", event_id="Ev-long")
        for message in (long, dm("ignored", bot_id="B1"), dm("ignored", bot_id="B1"), long):
            await _deliver(message)
        gate.set()
        await app.drain()
        await _deliver(long)

    loop.run_until_complete(_run())
    assert len(asked) == 1


def test_connection_opened_while_cancelled_is_closed(loop, monkeypatch):
    """A connection that opens in the very step that cancels the app has no reader left to close it."""
    slack = FakeSlack([[]], asyncio.Event())
    client = SlackClient(APP_TOKEN, BOT_TOKEN, session=slack)
    opened = client.open_socket

    async def _run() -> None:
        running = asyncio.create_task(SlackApp(client, PolarsenApi(_NoApi())).run(asyncio.Event()))

        async def _open() -> SlackSocket:
            socket = await opened()
            loop.call_soon(running.cancel)
            return socket

        monkeypatch.setattr(client, "open_socket", _open)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(running, timeout=5)

    loop.run_until_complete(_run())
    assert [socket.closed for socket in slack.sockets] == [True]


def test_shutdown_wins_over_a_busy_socket(loop):
    """Messages that keep coming do not delay shutdown; what is not acknowledged is delivered again later."""
    shutdown = asyncio.Event()

    async def _stop() -> None:
        shutdown.set()

    slack = FakeSlack([[{"type": "hello"}, _stop, *(dm("late") for _ in range(50))]], shutdown)
    app = SlackApp(SlackClient(APP_TOKEN, BOT_TOKEN, session=slack), PolarsenApi(_NoApi()))
    loop.run_until_complete(asyncio.wait_for(app.run(shutdown), timeout=5))
    assert [kind for kind, _ in slack.log].count("ack") <= 1


def test_shutdown_interrupts_a_reconnection(loop, monkeypatch):
    shutdown = asyncio.Event()
    slack = FakeSlack([], shutdown)

    async def _hang(*_: object, **__: object) -> None:
        shutdown.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(slack, "get", _hang)
    app = SlackApp(SlackClient(APP_TOKEN, BOT_TOKEN, session=slack))
    loop.run_until_complete(asyncio.wait_for(app.run(shutdown), timeout=5))


def test_slack_session_gives_up_on_a_silent_peer(loop):
    """Sent data left unacknowledged fails the connection, on every scheme the Slack client uses."""
    user_timeout = getattr(socket, "TCP_USER_TIMEOUT", None)
    if user_timeout is None:
        pytest.skip("TCP_USER_TIMEOUT is Linux only")

    async def _options() -> list[object]:
        async with slack_module.new_session(15.0) as session:
            adapters = [
                session.get_adapter(url)
                for url in ("https://slack.com/api/auth.test", "wss://wss-primary.slack.com/link")
            ]
            return [getattr(adapter, "poolmanager").connection_pool_kw["socket_options"] for adapter in adapters]

    for options in loop.run_until_complete(_options()):
        assert (socket.IPPROTO_TCP, user_timeout, 30_000) in options
