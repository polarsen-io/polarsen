import os

from polarsen.env import get_internal_api_token

__all__ = ("API_URI", "api_headers", "get_slack_tokens")

API_URI = os.getenv("API_URI", "http://localhost:5050")


def api_headers() -> dict[str, str]:
    """Return headers for internal API requests, including the shared bearer token."""
    return {"Authorization": f"Bearer {get_internal_api_token()}"}


def get_slack_tokens() -> tuple[str, str]:
    """Return the app-level and bot tokens, or raise when one is missing or of the wrong kind."""
    app_token = os.getenv("SLACK_APP_TOKEN", "").strip()
    bot_token = os.getenv("SLACK_BOT_TOKEN", "").strip()
    if not app_token or not bot_token:
        raise RuntimeError(
            "SLACK_APP_TOKEN and SLACK_BOT_TOKEN must be set to run the Slack app (see 'Ask from Slack' in the README)"
        )
    if not app_token.startswith("xapp-"):
        raise RuntimeError("SLACK_APP_TOKEN must be an app-level token (xapp-...) with the connections:write scope")
    if not bot_token.startswith("xoxb-"):
        raise RuntimeError("SLACK_BOT_TOKEN must be the Bot User OAuth Token (xoxb-...)")
    return app_token, bot_token
