import pytest

from polarsen.telemetry.sentry import scrub_event

ASK_URL = "http://api:5050/chats/1/ask?api_key=sk-secret&question=hello"


@pytest.mark.parametrize(
    "event,expected",
    [
        pytest.param(
            {"request": {"url": ASK_URL, "query_string": "api_key=sk-secret", "data": {"api_keys": {"x": "k"}}}},
            {"request": {"url": "http://api:5050/chats/1/ask"}},
            id="request",
        ),
        pytest.param(
            {"breadcrumbs": {"values": [{"data": {"url": ASK_URL, "http.query": "api_key=sk-secret"}}]}},
            {"breadcrumbs": {"values": [{"data": {"url": "http://api:5050/chats/1/ask"}}]}},
            id="http-breadcrumb",
        ),
        pytest.param(
            {
                "breadcrumbs": {
                    "values": [
                        {
                            "message": "Retrying after error: /bot123456:SECRET_TOKEN/getUpdates",
                            "data": {"url": "https://api.telegram.org/file/bot123456:SECRET_TOKEN/a.json"},
                        }
                    ]
                }
            },
            {
                "breadcrumbs": {
                    "values": [
                        {
                            "message": "Retrying after error: /bot<redacted>/getUpdates",
                            "data": {"url": "https://api.telegram.org/file/bot<redacted>/a.json"},
                        }
                    ]
                }
            },
            id="telegram-token-breadcrumb",
        ),
        pytest.param(
            {
                "message": "Bearer pls_abcdefghijklmnopqrstuvwxyz123456",
                "logentry": {"formatted": "tok=pls_abcdefghijklmnopqrstuvwxyz123456"},
                "exception": {"values": [{"value": "bad pls_abcdefghijklmnopqrstuvwxyz123456"}]},
                "breadcrumbs": {"values": [{"message": "Auth failed for pls_abcdefghijklmnopqrstuvwxyz123456"}]},
            },
            {
                "message": "Bearer pls_<redacted>",
                "logentry": {"formatted": "tok=pls_<redacted>"},
                "exception": {"values": [{"value": "bad pls_<redacted>"}]},
                "breadcrumbs": {"values": [{"message": "Auth failed for pls_<redacted>"}]},
            },
            id="pat-scrubbing",
        ),
        pytest.param(
            {
                "message": "Bearer xoxb-12345-67890-AbCdEfGhIj and xapp-1-A0B1-123-abcdef0123",
                "exception": {"values": [{"value": "refresh xoxe.xoxp-1-Mi0xLTEyMzQ1 or xoxe-1-AbCdEfGh failed"}]},
                "breadcrumbs": {
                    "values": [
                        {
                            "message": "POST https://hooks.slack.com/commands/T0TEAM/123/SeCrEtHoOk failed",
                            "data": {"url": "https://hooks.slack.com/commands/T0TEAM/123/SeCrEtHoOk?x=1"},
                        },
                        {"data": {"url": "https://slack.com/api/chat.postMessage"}},
                    ]
                },
            },
            {
                "message": "Bearer xoxb-<redacted> and xapp-<redacted>",
                "exception": {"values": [{"value": "refresh xoxe.xoxp-<redacted> or xoxe-<redacted> failed"}]},
                "breadcrumbs": {
                    "values": [
                        {
                            "message": "POST https://hooks.slack.com/<redacted> failed",
                            "data": {"url": "https://hooks.slack.com/<redacted>"},
                        },
                        {"data": {"url": "https://slack.com/api/chat.postMessage"}},
                    ]
                },
            },
            id="slack-tokens-and-hooks",
        ),
        pytest.param({"message": "boom"}, {"message": "boom"}, id="no-request"),
    ],
)
def test_scrub_event(event, expected):
    assert scrub_event(event, {}) == expected
