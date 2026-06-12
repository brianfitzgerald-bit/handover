"""
Shift Handover Bot
------------------
Two modes:

1. CRON mode (default):
   python handover_bot.py
   Runs once, posts a handover digest, exits.
   Cron: 0 5,17 * * * cd ~/handover-bot && ./venv/bin/python handover_bot.py >> ~/handover-bot/handover.log 2>&1

2. SERVER mode:
   python handover_bot.py --serve
   Runs as a persistent Socket Mode bot. Type /handover in any Slack channel to trigger a post.
   Requires SLACK_APP_TOKEN in .env (starts with xapp-)

Requirements: see requirements.txt
Config:       copy .env.example → .env and fill in values
"""

import os
import re
import sys
import logging
from datetime import datetime, timezone

from openai import OpenAI
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError
from dotenv import load_dotenv

# ── Config ────────────────────────────────────────────────────────────────────

load_dotenv()

SLACK_BOT_TOKEN     = os.environ["SLACK_BOT_TOKEN"]
LLM_HUB_API_KEY     = os.environ["LLM_HUB_API_KEY"]
LLM_HUB_BASE_URL    = os.getenv("LLM_HUB_BASE_URL", "https://llm-hub-dev.docusignhq.com/v1")
LLM_HUB_MODEL       = os.getenv("LLM_HUB_MODEL", "us.anthropic.claude-haiku-4-5-20251001-v1:0")
INCIDENTS_CHANNEL   = os.getenv("INCIDENTS_CHANNEL", "ds-incidents")
HANDOVER_CHANNEL    = os.getenv("HANDOVER_CHANNEL", "ds-handover")
RESOLVED_EMOJI      = os.getenv("RESOLVED_EMOJI", "white_check_mark")
INCIDENT_CHANNEL_LOOKBACK_HOURS = int(os.getenv("INCIDENT_CHANNEL_LOOKBACK_HOURS", "12"))
MAX_MESSAGES_PER_CHANNEL = int(os.getenv("MAX_MESSAGES_PER_CHANNEL", "40"))

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
log = logging.getLogger(__name__)

# ── Clients ───────────────────────────────────────────────────────────────────

slack = WebClient(token=SLACK_BOT_TOKEN)
ai    = OpenAI(api_key=LLM_HUB_API_KEY, base_url=LLM_HUB_BASE_URL)

# ── Slack helpers ─────────────────────────────────────────────────────────────

def resolve_channel_id(name: str, client=None) -> str:
    client = client or slack
    name = name.lstrip("#")
    cursor = None
    while True:
        resp = client.conversations_list(types="public_channel", limit=200, cursor=cursor)
        for ch in resp["channels"]:
            if ch["name"] == name:
                return ch["id"]
        cursor = resp.get("response_metadata", {}).get("next_cursor")
        if not cursor:
            break
    raise ValueError(f"Channel not found: #{name}")


def get_channel_messages(channel_id: str, oldest: float, limit: int = 200, client=None) -> list[dict]:
    """
    Fetch messages newer than `oldest` from a channel.
    Fetches in small pages and filters by timestamp to avoid Slack sandbox
    quirks with large limit+oldest combinations.
    """
    client = client or slack
    messages = []
    cursor = None
    while True:
        try:
            resp = client.conversations_history(
                channel=channel_id,
                limit=50,
                cursor=cursor,
            )
        except SlackApiError as e:
            if e.response.get("error") == "not_in_channel":
                log.warning("Bot is not in channel %s — skipping", channel_id)
            else:
                log.warning("Error fetching messages from %s: %s", channel_id, e)
            return messages

        page = resp.get("messages", [])
        for msg in page:
            if float(msg.get("ts", 0)) >= oldest:
                messages.append(msg)

        # Stop if we've hit our limit or the oldest message on this page
        # is already older than our cutoff
        cursor = resp.get("response_metadata", {}).get("next_cursor")
        oldest_on_page = float(page[-1]["ts"]) if page else 0
        if not cursor or len(messages) >= limit or oldest_on_page < oldest:
            break

    return messages


def get_reactions_on_message(channel_id: str, ts: str, client=None) -> list[str]:
    client = client or slack
    try:
        resp = client.reactions_get(channel=channel_id, timestamp=ts)
        return [r["name"] for r in resp.get("message", {}).get("reactions", [])]
    except SlackApiError as e:
        log.warning("Could not fetch reactions for %s: %s", ts, e)
        return []


def get_user_name(user_id: str, cache: dict, client=None) -> str:
    client = client or slack
    if user_id in cache:
        return cache[user_id]
    try:
        info = client.users_info(user=user_id)
        name = info["user"].get("real_name") or info["user"].get("name", user_id)
    except SlackApiError:
        name = user_id
    cache[user_id] = name
    return name


def extract_channel_mentions(text: str) -> list[str]:
    return re.findall(r"<#(C[A-Z0-9]+)(?:\|[^>]*)?>", text)


def extract_channel_names(text: str) -> list[str]:
    return re.findall(r"#([a-z0-9_-]+)", text)

# ── Core logic ────────────────────────────────────────────────────────────────

def find_open_incidents(incidents_channel_id: str, client=None) -> list[dict]:
    """
    Return deduplicated open incidents from #ds-incidents.
    Aegis posts multiple messages per incident (main post + follow-ups like
    'Created incident tracking ticket...'). We group messages from the same
    bot within 5 minutes, keep the first as the representative, and merge
    all text so channel links in follow-ups are still detected.
    """
    from time import time
    # Look back to midnight UTC today so we only show today's incidents
    now = datetime.now(timezone.utc)
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    oldest = midnight.timestamp()
    messages = get_channel_messages(incidents_channel_id, oldest, client=client)
    log.info("Raw messages in #%s: %d", INCIDENTS_CHANNEL, len(messages))

    # Filter to real incident messages only (skip metadata follow-ups from Aegis)
    incidents = []
    for msg in messages:
        if msg.get("subtype") in ("channel_join", "channel_leave"):
            continue
        text = msg.get("text", "").strip()
        if not text:
            continue
        if text.startswith("Created incident tracking ticket"):
            continue
        incidents.append(dict(msg))

    open_incidents = []
    for msg in incidents:
        reactions = get_reactions_on_message(incidents_channel_id, msg["ts"], client=client)
        if RESOLVED_EMOJI not in reactions:
            open_incidents.append(msg)

    # Sort by most recent first, cap at 10
    open_incidents.sort(key=lambda m: float(m["ts"]), reverse=True)
    open_incidents = open_incidents[:10]
    log.info("Found %d open incident(s) (showing most recent 10)", len(open_incidents))
    return open_incidents


def summarise_incident_channel(channel_id: str, channel_name: str, incident_title: str, client=None) -> str:
    from time import time
    oldest = time() - INCIDENT_CHANNEL_LOOKBACK_HOURS * 3600
    messages = get_channel_messages(channel_id, oldest, limit=MAX_MESSAGES_PER_CHANNEL, client=client)

    if not messages:
        return "_Bot is not in this channel or no recent activity — invite @IC_Handover to get AI summaries._"

    user_cache: dict = {}
    transcript_lines = []
    for m in sorted(messages, key=lambda x: float(x["ts"])):
        if m.get("subtype"):
            continue
        user = get_user_name(m.get("user", "unknown"), user_cache, client=client)
        ts   = datetime.fromtimestamp(float(m["ts"]), tz=timezone.utc).strftime("%H:%M UTC")
        text = m.get("text", "").replace("\n", " ").strip()
        if text:
            transcript_lines.append(f"[{ts}] {user}: {text}")

    if not transcript_lines:
        return "_No human messages in this channel recently._"

    transcript = "\n".join(transcript_lines[-MAX_MESSAGES_PER_CHANNEL:])
    prompt = f"""You are an on-call incident management assistant.
Below is the recent activity from the Slack incident channel #{channel_name} for the incident: "{incident_title}".

Produce a concise handover note with two sections using Slack mrkdwn formatting (not markdown):
- Use *Current Status* and *Next Steps* as section headers (single asterisks, no #)
- Use • for bullet points (not - or *)
- Use *bold* for emphasis (single asterisks)
- Keep it to 2-4 bullets per section

Be specific and technical. Avoid waffle. Use past tense for completed actions.

---
{transcript}
---"""

    try:
        response = ai.chat.completions.create(
            model=LLM_HUB_MODEL,
            max_tokens=400,
            messages=[{"role": "user", "content": prompt}],
        )
        choices = response.choices if response.choices else []
        if not choices:
            log.warning("LLM returned no choices. Full response: %s", response)
            return "_AI summary unavailable — no response from LLM hub._"
        content = choices[0].message.content
        if not content:
            log.warning("LLM content empty. Full choice: %s", choices[0])
            return "_AI summary unavailable — empty response from LLM hub._"
        return content.strip()
    except Exception as e:
        log.warning("AI summary failed: %s", e)
        return "_AI summary unavailable — check LLM_HUB_API_KEY in .env._"


def build_handover_message(
    open_incidents: list[dict],
    incidents_channel_id: str,
    all_channel_ids: dict[str, str],
    client=None,
) -> list[dict]:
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
        raw_title = inc.get("text", "").split("\n")[0][:120]
        # Strip Slack markdown (*bold*, _italic_) from the title
        title = re.sub(r"[*_]", "", raw_title).strip()
        reporter = get_user_name(inc.get("user", "unknown"), user_cache, client=client)
        inc_ts   = datetime.fromtimestamp(float(inc["ts"]), tz=timezone.utc)
        age_h    = (now_utc - inc_ts).total_seconds() / 3600
        age_str  = f"{age_h:.1f}h ago" if age_h < 24 else f"{age_h/24:.1f}d ago"
        slack_link = f"https://slack.com/archives/{incidents_channel_id}/p{inc['ts'].replace('.', '')}"

        text = inc.get("text", "")
        linked_channel_ids = extract_channel_mentions(text)

        # Match by DIRCA ticket number — e.g. DIRCA-3246 → #dirca-3246-*
        dirca_tickets = re.findall(r"DIRCA-(\d+)", text, re.IGNORECASE)
        for ticket_num in dirca_tickets:
            prefix = f"dirca-{ticket_num}-"
            for ch_name, ch_id in all_channel_ids.items():
                if ch_name.startswith(prefix) and ch_id not in linked_channel_ids:
                    linked_channel_ids.append(ch_id)
                    break

        # Fall back to bare #channel-name mentions
        if not linked_channel_ids:
            for ch_name in extract_channel_names(text):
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
            target_id   = linked_channel_ids[0]
            target_name = next((n for n, i in all_channel_ids.items() if i == target_id), target_id)
            log.info("Summarising channel #%s for incident: %s", target_name, title[:60])
            summary = summarise_incident_channel(target_id, target_name, title, client=client)
            blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": summary}})
        else:
            blocks.append({
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": "_No linked incident channel found — see the original message for details._",
                },
            })

    return blocks


def build_channel_map(client=None) -> dict[str, str]:
    client = client or slack
    channel_map: dict[str, str] = {}
    cursor = None
    while True:
        resp = client.conversations_list(types="public_channel", limit=200, cursor=cursor)
        for ch in resp["channels"]:
            channel_map[ch["name"]] = ch["id"]
        cursor = resp.get("response_metadata", {}).get("next_cursor")
        if not cursor:
            break
    return channel_map

# ── Main run logic ────────────────────────────────────────────────────────────

def run_handover(respond=None, slack_client=None) -> None:
    """Core logic — shared between cron and slash command modes."""
    global slack
    client = slack_client or slack

    log.info("Handover bot starting — %s UTC", datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M"))

    try:
        incidents_id = resolve_channel_id(INCIDENTS_CHANNEL, client)
        handover_id  = resolve_channel_id(HANDOVER_CHANNEL, client)
    except ValueError as e:
        log.error(str(e))
        if respond:
            respond(f"❌ Error: {e}")
        return

    log.info("Building channel map…")
    channel_map = build_channel_map(client)

    log.info("Scanning #%s for open incidents…", INCIDENTS_CHANNEL)
    open_incidents = find_open_incidents(incidents_id, client)

    log.info("Building handover message…")
    blocks = build_handover_message(open_incidents, incidents_id, channel_map, client)

    log.info("Posting to #%s…", HANDOVER_CHANNEL)
    try:
        client.chat_postMessage(
            channel=handover_id,
            text=f"Shift handover — {len(open_incidents)} open incident(s)",
            blocks=blocks,
            unfurl_links=False,
            unfurl_media=False,
        )
        log.info("✅ Handover posted successfully.")
        if respond:
            respond(f"✅ Handover posted to <#{handover_id}> — {len(open_incidents)} open incident(s).")
    except SlackApiError as e:
        log.error("Failed to post: %s", e)
        if respond:
            respond(f"❌ Failed to post: {e}")

# ── Entry points ──────────────────────────────────────────────────────────────

def run_server() -> None:
    """Socket Mode server — listens for /handover slash command."""
    from slack_bolt import App
    from slack_bolt.adapter.socket_mode import SocketModeHandler

    SLACK_APP_TOKEN = os.environ.get("SLACK_APP_TOKEN")
    if not SLACK_APP_TOKEN:
        log.error("SLACK_APP_TOKEN is required for server mode. Add it to .env")
        sys.exit(1)

    app = App(token=SLACK_BOT_TOKEN)

    @app.command("/handover")
    def handle_handover(ack, respond, command, client):
        ack()
        user = command.get("user_name", "someone")
        log.info("/handover triggered by @%s", user)
        respond("⏳ Generating handover digest, one moment…")
        run_handover(respond=respond, slack_client=client)

    log.info("Starting Socket Mode server — listening for /handover…")
    SocketModeHandler(app, SLACK_APP_TOKEN).start()


if __name__ == "__main__":
    if "--serve" in sys.argv:
        run_server()
    else:
        run_handover()