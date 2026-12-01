# Kick clips → TikTok-ready → Discord

Every few minutes this checks kick.com/sonnyreeves for new clips. Each new clip becomes a 1080×1920 video, with the KICK banner under the clip and a blurred background, and gets posted to your Discord channel.

## 1. Set up where clips go

### Option A: your DMs (bot)
1. Go to https://discord.com/developers/applications → **New Application** (call it e.g. "Clip Bot").
2. Open **Bot** → **Reset Token** → copy the token. Keep it secret: anyone with the token controls the bot.
3. Open **OAuth2** → **URL Generator** → tick `bot`, then **Send Messages** and **Attach Files** → open the link and add the bot to any server you're in. A private server with just you in it is fine. The bot has to share a server with you before it can DM you.
4. Get your user ID: Discord Settings → Advanced → turn on **Developer Mode**, then right-click (or long-press) your name → **Copy User ID**.
5. Make sure DMs from members of that server are allowed: server name → Privacy Settings → Direct Messages on.

Your user ID (1228112261793710161) is already filled in, so you only need to set `DISCORD_BOT_TOKEN` in step 4.

### Option B: a server channel (webhook)
Server Settings → Integrations → Webhooks → New Webhook → pick the channel → **Copy Webhook URL**.
Keep it private: anyone who has it can post in that channel.

## 2. Install (once)
- Python 3.10+ (https://python.org)
- ffmpeg (https://ffmpeg.org). On Windows: `winget install ffmpeg`. On Mac: `brew install ffmpeg`. On Linux: `sudo apt install ffmpeg`
- In this folder: `pip install -r requirements.txt`

## 3. Test the look (no Kick or Discord needed)
```
python kick_clips_to_discord.py --render-only any_video.mp4
```
The result is saved in `rendered/`.

## 4. Run it
Windows (PowerShell), for DMs:
```
$env:DISCORD_BOT_TOKEN="your-bot-token"
python kick_clips_to_discord.py --backfill 1
```
Mac/Linux, for DMs:
```
export DISCORD_BOT_TOKEN="your-bot-token"
python3 kick_clips_to_discord.py --backfill 1
```
For a channel instead, set `DISCORD_WEBHOOK_URL` and leave the two above unset.
On the first run, the clips that already exist are marked as seen, so your channel doesn't get flooded. `--backfill 1` sends the newest one right away as a test. After that, every new clip gets sent.

Leave it running on a PC that stays on, a Raspberry Pi, or a cheap VPS (Hetzner, DigitalOcean, etc.).
To run it from cron or Task Scheduler instead, use `--once` every few minutes.

## Settings (optional environment variables)
| Variable | Default | |
|---|---|---|
| `KICK_CHANNEL` | sonnyreeves | channel to watch |
| `POLL_MINUTES` | 3 | how often to check |
| `MAX_UPLOAD_MB` | 10 | Upload limit. Keep at 10 for DMs. For a boosted server channel: 50 at level 2, 100 at level 3 |
| `OVERLAY_PNG` | overlay.png | swap in a different banner |

Banner size and position are set at the top of the script (`OVERLAY_WIDTH`, `GAP_BELOW_CLIP`, `BOTTOM_SAFE`).

## Good to know
- The script reads Kick's clips through the same unofficial endpoint the website uses. If Kick changes it, the script logs "Check failed" until it's updated.
- `seen_clips.json` tracks which clips have been sent. Delete it to start fresh.
- Finished videos are also kept in `rendered/`.

## Multiple creators
`creators.json` lists each Kick channel and where its clips go:
```json
{
  "sonnyreeves": "dm",
  "dgdecor": "123456789012345678"
}
```
- `"dm"` sends the clips to your Discord DMs. A number is a Discord channel ID (long-press the channel → Copy Channel ID, with Developer Mode on).
- The bot needs **View Channel**, **Send Messages** and **Attach Files** in each channel.
- Banners go in `banners/<kick name>.png`. A creator with no banner gets an automatic one made from `overlay.png` with their name on it.
- A newly added creator starts with just their newest clip, so the channel doesn't get flooded with old ones.
