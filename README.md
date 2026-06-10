# Shift Handover Bot

Posts an AI-generated shift handover digest to Slack at **5:00 AM UTC** and **5:00 PM UTC**.

- Reads `#ds-incidents` and finds open incidents (🔴 reaction, no ✅)
- Follows links to related incident channels and summarises recent activity
- Posts a structured digest with current status + next steps to your handover channel

---

## 1. Create the Slack App

1. Go to [api.slack.com/apps](https://api.slack.com/apps) → **Create New App** → **From scratch**
2. Name it something like `Handover Bot`, pick your workspace
3. In **OAuth & Permissions → Scopes → Bot Token Scopes**, add:

| Scope | Purpose |
|---|---|
| `channels:history` | Read messages from public channels |
| `channels:read` | List channels to resolve names → IDs |
| `chat:write` | Post the handover digest |
| `reactions:read` | Check 🔴 / ✅ on incident messages |
| `users:read` | Resolve user IDs to names in summaries |

4. Click **Install to Workspace** at the top of **OAuth & Permissions**
5. Copy the **Bot User OAuth Token** (starts with `xoxb-`)

6. Invite the bot to both channels in Slack:
   ```
   /invite @Handover Bot
   ```
   Do this in `#ds-incidents` and `#ds-handover` (or whatever you named them).

---

## 2. Get an Anthropic API Key

1. Log in at [console.anthropic.com](https://console.anthropic.com)
2. Go to **API Keys** → **Create Key**
3. Copy the key (starts with `sk-ant-`)

---

## 3. Set Up the Bot

```bash
# Clone or copy the files to your server
cd /opt/handover-bot    # or wherever you want it

# Create a virtual environment
python3 -m venv venv
source venv/bin/activate

# Install dependencies
pip install -r requirements.txt

# Configure
cp .env.example .env
nano .env    # fill in your tokens and channel names
```

---

## 4. Test It

```bash
source venv/bin/activate
python handover_bot.py
```

Check your `#ds-handover` channel — you should see a post.

---

## 5. Schedule with Cron

```bash
crontab -e
```

Add:
```cron
# Handover bot — 5am and 5pm UTC
0 5,17 * * * /opt/handover-bot/venv/bin/python /opt/handover-bot/handover_bot.py >> /var/log/handover-bot.log 2>&1
```

---

## How Incident Detection Works

The bot looks back **7 days** in `#ds-incidents` for messages that:
- Have a 🔴 (`:red_circle:`) reaction — meaning the incident is active
- Do **not** have a ✅ (`:white_check_mark:`) reaction — meaning it hasn't been resolved

**To mark an incident open:** React to the post with 🔴  
**To resolve it:** React with ✅ (the 🔴 can stay — the bot ignores it once ✅ is present)

If an incident post contains a `#channel-name` mention (e.g. `#inc-2024-db-outage`), the bot will pull the last 12 hours of messages from that channel and generate the AI summary. Without a linked channel, it'll note this in the digest.

---

## Tuning

All settings live in `.env`:

| Variable | Default | Description |
|---|---|---|
| `INCIDENTS_CHANNEL` | `ds-incidents` | Source channel for incidents |
| `HANDOVER_CHANNEL` | `ds-handover` | Where the digest is posted |
| `OPEN_EMOJI` | `red_circle` | Emoji that marks an incident open |
| `RESOLVED_EMOJI` | `white_check_mark` | Emoji that marks an incident resolved |
| `INCIDENT_CHANNEL_LOOKBACK_HOURS` | `12` | Hours of history to summarise |
| `MAX_MESSAGES_PER_CHANNEL` | `40` | Message cap fed to the AI |
