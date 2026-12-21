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
            {"breadcrumbs": {"values": [{"message": "Auth failed for pls_abcdefghijklmnopqrstuvwxyz123456"}]}},
            {"breadcrumbs": {"values": [{"message": "Auth failed for pls_<redacted>"}]}},
            id="pat-breadcrumb",
        ),
        pytest.param({"message": "boom"}, {"message": "boom"}, id="no-request"),
    ],
)
def test_scrub_event(event, expected):
    assert scrub_event(event, {}) == expected
