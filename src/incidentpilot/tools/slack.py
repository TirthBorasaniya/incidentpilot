"""Slack delivery: the plain-text post used by the original graph."""

from langchain_core.tools import tool
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

from incidentpilot.common.settings import get_settings, secret_value
from incidentpilot.tools.context import current_tool_context
from incidentpilot.tools.validation import (
    MAX_SLACK_MESSAGE_CHARS,
    ToolInputError,
    validate_text,
)

# ============= Legacy tool =============


@tool
def post_slack(message: str) -> str:
    """
    Post a formatted diagnosis message to the configured Slack channel.

    Parameters
    ----------
    message : str
        The full diagnosis and recommended action text.

    Returns
    -------
    result : str
        Confirmation string or error message.
    """
    context = current_tool_context()
    settings = get_settings()
    slack_channel = settings.slack_channel

    try:
        message = validate_text(message, MAX_SLACK_MESSAGE_CHARS, "message")
    except ToolInputError as error:
        context.record("post_slack", {"message": message}, {"rejected": str(error)})
        return f"Rejected post_slack call: {error}"

    if context.slack_sink is not None:
        context.slack_sink({"channel": slack_channel, "text": message})
        context.record("post_slack", {"channel": slack_channel, "message": message}, {})
        return f"Posted diagnosis to {slack_channel}."

    try:
        client = WebClient(token=secret_value(settings.slack_bot_token))
        client.chat_postMessage(channel=slack_channel, text=message)
    except SlackApiError as error:
        context.record("post_slack", {"channel": slack_channel}, {"error": str(error)})
        return f"Failed to post to Slack: {error}"

    context.record("post_slack", {"channel": slack_channel, "message": message}, {})
    return f"Posted diagnosis to {slack_channel}."
