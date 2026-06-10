"""
Shift Handover Bot
------------------
Runs at shift change (5am UTC / 5pm UTC via cron).
1. Reads #ds-incidents, finds messages marked 🔴 (open) without ✅ (resolved).
2. For each open incident, finds linked incident channels and summarises recent activity.
3. Posts a structured handover digest to the configured HANDOVER_CHANNEL.

Requirements: see requirements.txt
Config:       copy .env.example → .env and fill in values
Cron:         0 5,17 * * * /path/to/venv/bin/python /path/to/handover_bot.py
"""

import os
import re
import sys
import logging
from datetime import datetime, timezone
from typing import Optional

import anthropic
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError
from dotenv import load_dotenv

# ── Config ────────────────────────────────────────────────────────────────────

load_dotenv()

SLACK_BOT_TOKEN     = os.environ["SLACK_BOT_TOKEN"]
ANTHROPIC_API_KEY   = os.environ["ANTHROPIC_API_KEY"]
INCIDENTS_CHANNEL   = os.getenv("INCIDENTS_CHANNEL", "ds-incidents")
HANDOVER_CHANNEL    = os.getenv("HANDOVER_CHANNEL", "ds-handover")

# Emoji that marks a message as an open incident (on the post itself)
OPEN_EMOJI          = os.getenv("OPEN_EMOJI", "red_circle")
# Emoji that marks a message as resolved – open incidents must NOT have this
RESOLVED_EMOJI      = os.getenv("RESOLVED_EMOJI", "white_check_mark")

# How many hours of history to pull from each incident channel for the summary
INCIDENT_CHANNEL_LOOKBACK_HOURS = int(os.getenv("INCIDENT_CHANNEL_LOOKBACK_HOURS", "12"))

# Max messages per incident channel to send to the LLM
MAX_MESSAGES_PER_CHANNEL = int(os.getenv("MAX_MESSAGES_PER_CHANNEL", "40"))

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
log = logging.getLogger(__name__)

# ── Clients ───────────────────────────────────────────────────────────────────

slack  = WebClient(token=SLACK_BOT_TOKEN)
ai     = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)

# ── Slack helpers ─────────────────────────────────────────────────────────────

def resolve_channel_id(name: str) -> str:
    """Return the channel ID for a channel name (with or without #)."""
    name = name.lstrip("#")
    cursor = None
    while True:
        resp = slack.conversations_list(
            types="public_channel,private_channel",
            limit=200,
            cursor=cursor,
        )
        for ch in resp["channels"]:
            if ch["name"] == name:
                return ch["id"]
        cursor = resp.get("response_metadata", {}).get("next_cursor")
        if not cursor:
            break
    raise ValueError(f"Channel not found: #{name}")


def get_channel_messages(channel_id: str, oldest: float, limit: int = 200) -> list[dict]:
    messages = []
    cursor = None
    while True:
        resp = slack.conversations_history(
            channel=channel_id,
            oldest=str(oldest),
            limit=min(limit - len(messages), 200),
            cursor=cursor,
        )
        messages.extend(resp.get("messages", []))
        cursor = resp.get("response_metadata", {}).get("next_cursor")
        if not cursor or len(messages) >= limit:
            break
    return messages


def get_reactions_on_message(channel_id: str, ts: str) -> list[str]:
    """Return a list of reaction names on a given message."""
    try:
        resp = slack.reactions_get(channel=channel_id, timestamp=ts)
        msg = resp.get("message", {})
        return [r["name"] for r in msg.get("reactions", [])]
    except SlackApiError as e:
        log.warning("Could not fetch reactions for %s: %s", ts, e)
        return []


def get_user_name(user_id: str, cache: dict) -> str:
    if user_id in cache:
        return cache[user_id]
    try:
        info = slack.users_info(user=user_id)
        name = info["user"].get("real_name") or info["user"].get("name", user_id)
    except SlackApiError:
        name = user_id
    cache[user_id] = name
    return name


def extract_channel_mentions(text: str) -> list[str]:
    """Return channel IDs referenced as <#CXXXXXXX|name> in message text."""
    return re.findall(r"<#(C[A-Z0-9]+)(?:\|[^>]*)?>", text)


def extract_channel_names(text: str) -> list[str]:
    """Return bare #channel-name mentions from message text."""
    return re.findall(r"#([a-z0-9_-]+)", text)

# ── Core logic ────────────────────────────────────────────────────────────────

def find_open_incidents(incidents_channel_id: str) -> list[dict]:
    """
    Return messages from #ds-incidents that have OPEN_EMOJI but not RESOLVED_EMOJI.
    Looks back 7 days so long-running incidents are included.
    """
    from time import time
    oldest = time() - 7 * 24 * 3600
    messages = get_channel_messages(incidents_channel_id, oldest)

    open_incidents = []
    for msg in messages:
        # Skip bot messages / sub-messages
        if msg.get("subtype") in ("bot_message", "channel_join", "channel_leave"):
            continue
        if not msg.get("text", "").strip():
            continue

        reactions = get_reactions_on_message(incidents_channel_id, msg["ts"])
        has_open     = OPEN_EMOJI     in reactions
        has_resolved = RESOLVED_EMOJI in reactions

        if has_open and not has_resolved:
            open_incidents.append(msg)

    log.info("Found %d open incident(s)", len(open_incidents))
    return open_incidents


def summarise_incident_channel(channel_id: str, channel_name: str, incident_title: str) -> str:
    """Fetch recent messages from an incident channel and ask Claude for a summary + next steps."""
    from time import time
    oldest = time() - INCIDENT_CHANNEL_LOOKBACK_HOURS * 3600
    messages = get_channel_messages(channel_id, oldest, limit=MAX_MESSAGES_PER_CHANNEL)

    if not messages:
        return "_No recent activity in this channel._"

    user_cache: dict = {}
    transcript_lines = []
    for m in sorted(messages, key=lambda x: float(x["ts"])):
        if m.get("subtype"):
            continue
        user = get_user_name(m.get("user", "unknown"), user_cache)
        ts   = datetime.fromtimestamp(float(m["ts"]), tz=timezone.utc).strftime("%H:%M UTC")
        text = m.get("text", "").replace("\n", " ").strip()
        if text:
            transcript_lines.append(f"[{ts}] {user}: {text}")

    if not transcript_lines:
        return "_No human messages in this channel recently._"

    transcript = "\n".join(transcript_lines[-MAX_MESSAGES_PER_CHANNEL:])

    prompt = f"""You are an on-call incident management assistant.
Below is the recent activity from the Slack incident channel #{channel_name} for the incident: "{incident_title}".

Produce a concise handover note with two sections:
1. **Current Status** – what is happening, what has been tried, current state (2-4 bullet points max).
2. **Next Steps** – what the incoming shift should do or watch for (2-3 bullet points max).

Be specific and technical. Avoid waffle. Use past tense for completed actions.

---
{transcript}
---"""

    message = ai.messages.create(
        model="claude-haiku-4-5-20251001",
        max_tokens=400,
        messages=[{"role": "user", "content": prompt}],
    )
    return message.content[0].text.strip()


def build_handover_message(
    open_incidents: list[dict],
    incidents_channel_id: str,
    all_channel_ids: dict[str, str],  # name → id
) -> list[dict]:
    """Build Slack Block Kit blocks for the handover digest."""
    now_utc = datetime.now(timezone.utc)
    shift   = "🌅 Morning" if now_utc.hour < 12 else "🌆 Evening"

    blocks: list[dict] = [
        {
            "type": "header",
            "text": {
                "type": "plain_text",
                "text": f"{shift} Shift Handover — {now_utc.strftime('%a %d %b %Y, %H:%M UTC')}",
                "emoji": True,
            },
        },
        {"type": "divider"},
    ]

    if not open_incidents:
        blocks.append({
            "type": "section",
            "text": {"type": "mrkdwn", "text": "✅ *No open incidents.* Clean handover!"},
        })
        blocks.append({"type": "divider"})
        blocks.append(_footer_block())
        return blocks

    blocks.append({
        "type": "section",
        "text": {
            "type": "mrkdwn",
            "text": f"*{len(open_incidents)} open incident(s) require attention:*",
        },
    })

    user_cache: dict = {}

    for idx, inc in enumerate(open_incidents, start=1):
        title    = inc.get("text", "").split("\n")[0][:120]
        reporter = get_user_name(inc.get("user", "unknown"), user_cache)
        inc_ts   = datetime.fromtimestamp(float(inc["ts"]), tz=timezone.utc)
        age_h    = (now_utc - inc_ts).total_seconds() / 3600
        age_str  = f"{age_h:.1f}h ago" if age_h < 24 else f"{age_h/24:.1f}d ago"
        slack_link = f"https://slack.com/archives/{incidents_channel_id}/p{inc['ts'].replace('.', '')}"

        # Find any incident channels linked from this message
        linked_channel_ids  = extract_channel_mentions(inc.get("text", ""))
        linked_channel_names = extract_channel_names(inc.get("text", ""))

        # Resolve bare names to IDs
        for ch_name in linked_channel_names:
            if ch_name in all_channel_ids:
                cid = all_channel_ids[ch_name]
                if cid not in linked_channel_ids:
                    linked_channel_ids.append(cid)

        blocks.append({"type": "divider"})
        blocks.append({
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": (
                    f"*{idx}. {title}*\n"
                    f"Reported by {reporter} • {age_str} • <{slack_link}|View in #ds-incidents>"
                ),
            },
        })

        if linked_channel_ids:
            # Summarise the first linked incident channel
            target_id = linked_channel_ids[0]
            # Find channel name from our map
            target_name = next(
                (n for n, i in all_channel_ids.items() if i == target_id),
                target_id,
            )
            log.info("Summarising channel #%s for incident: %s", target_name, title[:60])
            summary = summarise_incident_channel(target_id, target_name, title)
            blocks.append({
                "type": "section",
                "text": {"type": "mrkdwn", "text": summary},
            })
        else:
            blocks.append({
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": "_No linked incident channel found — see the original message for details._",
                },
            })

    blocks.append({"type": "divider"})
    blocks.append(_footer_block())
    return blocks


def _footer_block() -> dict:
    return {
        "type": "context",
        "elements": [
            {
                "type": "mrkdwn",
                "text": (
                    "🤖 Posted automatically by the handover bot. "
                    "React with :red_circle: to mark an incident open, "
                    ":white_check_mark: to mark it resolved."
                ),
            }
        ],
    }


# ── Channel map helper ────────────────────────────────────────────────────────

def build_channel_map() -> dict[str, str]:
    """Return {channel_name: channel_id} for all public channels."""
    channel_map: dict[str, str] = {}
    cursor = None
    while True:
        resp = slack.conversations_list(
            types="public_channel",
            limit=200,
            cursor=cursor,
        )
        for ch in resp["channels"]:
            channel_map[ch["name"]] = ch["id"]
        cursor = resp.get("response_metadata", {}).get("next_cursor")
        if not cursor:
            break
    return channel_map


# ── Entry point ───────────────────────────────────────────────────────────────

def main() -> None:
    log.info("Handover bot starting — %s UTC", datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M"))

    try:
        incidents_id  = resolve_channel_id(INCIDENTS_CHANNEL)
        handover_id   = resolve_channel_id(HANDOVER_CHANNEL)
    except ValueError as e:
        log.error(str(e))
        sys.exit(1)

    log.info("Building channel map…")
    channel_map = build_channel_map()

    log.info("Scanning #%s for open incidents…", INCIDENTS_CHANNEL)
    open_incidents = find_open_incidents(incidents_id)

    log.info("Building handover message…")
    blocks = build_handover_message(open_incidents, incidents_id, channel_map)

    log.info("Posting to #%s…", HANDOVER_CHANNEL)
    try:
        slack.chat_postMessage(
            channel=handover_id,
            text=f"Shift handover — {len(open_incidents)} open incident(s)",  # fallback text
            blocks=blocks,
        )
        log.info("✅ Handover posted successfully.")
    except SlackApiError as e:
        log.error("Failed to post: %s", e)
        sys.exit(1)


if __name__ == "__main__":
    main()
