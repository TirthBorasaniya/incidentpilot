"""Slack delivery: the evidence-cited diagnosis and approval card (Block Kit), the Bolt
Socket Mode action handlers that authorize approvers and resume the graph, and the
plain-text post used by the original graph."""

import logging
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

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

logger = logging.getLogger(__name__)

# ============= Constants =============

APPROVE_ACTION_ID = "approve_action"
REJECT_ACTION_ID = "reject_action"
TOP_EVIDENCE_COUNT = 3
MAX_SECTION_CHARS = 2900


# ============= Block Kit =============


def section(text: str) -> dict:
    """One-line helper building a markdown section block."""
    return {"type": "section", "text": {"type": "mrkdwn", "text": text[:MAX_SECTION_CHARS]}}


def top_evidence(state: dict) -> list[dict]:
    """
    Choose the evidence items to show: those cited by the diagnosis first, in order.

    Parameters
    ----------
    state : dict
        Incident state.

    Returns
    -------
    items_list : list[dict]
        Up to three evidence items.
    """
    item_dict = {item["evidence_id"]: item for item in state.get("evidence_list") or []}
    cited_list: list[str] = []
    for claim in (state.get("diagnosis") or {}).get("claims", []):
        for evidence_id in claim.get("evidence_ids", []):
            if evidence_id in item_dict and evidence_id not in cited_list:
                cited_list.append(evidence_id)
    remaining_list = [evidence_id for evidence_id in item_dict if evidence_id not in cited_list]
    return [
        item_dict[evidence_id] for evidence_id in (cited_list + remaining_list)[:TOP_EVIDENCE_COUNT]
    ]


def diagnosis_blocks(state: dict) -> list[dict]:
    """Header, diagnosis and evidence blocks shared by the card and the escalation post."""
    diagnosis = state.get("diagnosis") or {}
    alert_names = ", ".join(alert["alertname"] for alert in state.get("alerts") or [])
    claims_text = "\n".join(
        f"- {claim['text']} ({', '.join(claim.get('evidence_ids') or []) or 'uncited'})"
        for claim in diagnosis.get("claims", [])
    )
    evidence_text = "\n".join(
        f"- `{item['evidence_id']}` {item['summary']}" for item in top_evidence(state)
    )
    return [
        {
            "type": "header",
            "text": {"type": "plain_text", "text": f"Incident {state['incident_id'][:24]}"},
        },
        section(
            f"*Alerts:* {alert_names}\n*Diagnosis ({diagnosis.get('root_cause_category')}, "
            f"{diagnosis.get('confidence')} confidence):* {diagnosis.get('summary', '')}"
        ),
        section(f"*Claims*\n{claims_text or 'none'}"),
        section(f"*Top evidence*\n{evidence_text or 'none'}"),
    ]


def approval_blocks(state: dict, dry_run_description: str) -> list[dict]:
    """
    Build the approval card.

    Parameters
    ----------
    state : dict
        Incident state with `diagnosis`, `evidence_list` and `proposal`.
    dry_run_description : str
        Effect of the action, from the executor's dry run.

    Returns
    -------
    blocks_list : list[dict]
        Block Kit blocks with approve and reject buttons whose value is the incident id.
    """
    proposal = state["proposal"]
    return [
        *diagnosis_blocks(state),
        section(
            f"*Proposed action:* `{proposal['action']}` {proposal.get('params') or {}}\n"
            f"*Rationale:* {proposal.get('rationale', '')}\n*Dry run:* {dry_run_description}"
        ),
        {
            "type": "actions",
            "block_id": f"approval:{state['incident_id']}",
            "elements": [
                {
                    "type": "button",
                    "action_id": APPROVE_ACTION_ID,
                    "style": "primary",
                    "text": {"type": "plain_text", "text": "Approve"},
                    "value": state["incident_id"],
                },
                {
                    "type": "button",
                    "action_id": REJECT_ACTION_ID,
                    "style": "danger",
                    "text": {"type": "plain_text", "text": "Reject"},
                    "value": state["incident_id"],
                },
            ],
        },
    ]


# ============= Notifier =============


class SlackNotifier:
    """Posts incident messages through a Slack Web API client (or a test double)."""

    def __init__(self, client: Any, channel: str, oncall_group_id: str = ""):
        """
        Bind the notifier to a channel.

        Parameters
        ----------
        client : slack_sdk.WebClient
            Client exposing `chat_postMessage` and `chat_update`.
        channel : str
            Incident channel; the only channel the agent posts to.
        oncall_group_id : str
            Slack user group mentioned on escalation.
        """
        self.client = client
        self.channel = channel
        self.oncall_group_id = oncall_group_id

    def post(
        self, text: str, blocks: list[dict] | None = None, thread_ts: str | None = None
    ) -> str | None:
        """Post a message and return its timestamp."""
        response = self.client.chat_postMessage(
            channel=self.channel, text=text[:MAX_SECTION_CHARS], blocks=blocks, thread_ts=thread_ts
        )
        return response.get("ts") if hasattr(response, "get") else None

    def post_approval_card(self, state: dict, dry_run_description: str) -> str | None:
        """Post the diagnosis with approve and reject buttons; returns the thread timestamp."""
        proposal = state["proposal"]
        return self.post(
            f"Approval needed for {proposal['action']} on incident {state['incident_id']}",
            blocks=approval_blocks(state, dry_run_description),
        )

    def mark_decided(self, channel: str, ts: str, state_text: str) -> None:
        """Replace the buttons of a decided card with the decision."""
        self.client.chat_update(
            channel=channel, ts=ts, text=state_text, blocks=[section(state_text)]
        )

    def post_report(self, state: dict) -> None:
        """
        Post the closing update: in the card's thread when there is one, otherwise as a new
        diagnosis message. Escalations mention the on-call group.

        Parameters
        ----------
        state : dict
            Final incident state.
        """
        thread_ts = state.get("slack_thread_ts")
        proposal = state.get("proposal") or {}
        lines_list = [f"*Status:* {state.get('status')}"]
        if proposal.get("action") == "escalate":
            mention = f"<!subteam^{self.oncall_group_id}> " if self.oncall_group_id else ""
            lines_list.append(f"{mention}Escalated: {proposal.get('rationale', '')}")
        execution = state.get("execution") or {}
        if execution:
            reason = f" ({execution['error']})" if execution.get("error") else ""
            lines_list.append(
                f"*Execution:* {execution.get('action')} ok={execution.get('ok')}{reason}"
            )
        verification = state.get("verification") or {}
        if verification:
            lines_list.append(
                f"*Verification:* recovered={verification.get('recovered')} "
                f"after {verification.get('polls')} polls"
            )
        if state.get("postmortem_path"):
            lines_list.append(f"*Postmortem:* `{state['postmortem_path']}`")
        text = "\n".join(lines_list)
        if thread_ts is None:
            self.post(text, blocks=[*diagnosis_blocks(state), section(text)])
        else:
            self.post(text, thread_ts=thread_ts)


# ============= Bolt handlers =============


def handle_decision(
    body: dict,
    decision: str,
    approver_ids: frozenset[str],
    resume: Callable[[str, str, str, str], Any],
    client: Any,
    run_async: Callable[[Callable[[], Any]], None] | None = None,
) -> str:
    """
    Authorize the clicking user and resume the graph. Called after `ack()`.

    Parameters
    ----------
    body : dict
        Slack action payload.
    decision : str
        `approve` or `reject`.
    approver_ids : frozenset[str]
        Users allowed to decide.
    resume : Callable
        `resume(incident_id, decision, user_id, ts)`, the same path the harness uses.
    client : Any
        Slack client, for the ephemeral refusal and the card update.
    run_async : Callable | None
        Runs the resume off the request thread; a daemon thread when None.

    Returns
    -------
    outcome : str
        `unauthorized` or `resumed`.
    """
    user_id = body["user"]["id"]
    incident_id = body["actions"][0]["value"]
    channel_id = (body.get("channel") or {}).get("id")
    message_ts = (body.get("message") or {}).get("ts")
    if user_id not in approver_ids:
        client.chat_postEphemeral(
            channel=channel_id,
            user=user_id,
            text="You are not an authorized approver for remediation.",
        )
        logger.warning(
            "unauthorized approval attempt", extra={"incident_id": incident_id, "user": user_id}
        )
        return "unauthorized"

    decided_at = datetime.now(UTC).isoformat()
    if channel_id and message_ts:
        client.chat_update(
            channel=channel_id,
            ts=message_ts,
            text=f"{decision} by <@{user_id}> at {decided_at}",
            blocks=[section(f"Decision: *{decision}* by <@{user_id}> at {decided_at}")],
        )
    runner = run_async or (lambda job: threading.Thread(target=job, daemon=True).start())
    runner(lambda: resume(incident_id, decision, user_id, decided_at))
    return "resumed"


def build_slack_app(bot_token: str, approver_ids: frozenset[str], resume: Callable) -> Any:
    """
    Build the Bolt app with the approve and reject handlers; each acks first.

    Parameters
    ----------
    bot_token : str
        Bot token.
    approver_ids : frozenset[str]
        Authorized approvers.
    resume : Callable
        Resume function shared with the harness endpoint.

    Returns
    -------
    app : slack_bolt.App
        Bolt app, served with `SocketModeHandler(app, SLACK_APP_TOKEN)`.
    """
    from slack_bolt import App

    app = App(token=bot_token)

    @app.action(APPROVE_ACTION_ID)
    def on_approve(ack, body, client):
        ack()
        handle_decision(body, "approve", approver_ids, resume, client)

    @app.action(REJECT_ACTION_ID)
    def on_reject(ack, body, client):
        ack()
        handle_decision(body, "reject", approver_ids, resume, client)

    return app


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
