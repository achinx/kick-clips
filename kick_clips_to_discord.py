#!/usr/bin/env python3
"""
Kick clips -> 9:16 TikTok-ready video with overlay -> Discord.

Every few minutes this checks kick.com/sonnyreeves for new clips. For each new one it:
  1. downloads the clip
  2. makes a 1080x1920 vertical video: blurred, zoomed copy of the clip
     behind, the full clip in the middle, the KICK banner underneath
  3. posts the MP4 to your Discord channel through a webhook

Setup:
  pip install requests curl_cffi
  install ffmpeg (https://ffmpeg.org) so `ffmpeg` and `ffprobe` work in a terminal
  set DISCORD_WEBHOOK_URL (see README.md), then:  python kick_clips_to_discord.py

Test the look on any local video without Kick or Discord:
  python kick_clips_to_discord.py --render-only some_clip.mp4
"""

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import requests

# ---------------------------------------------------------------- settings ---
CHANNEL = os.environ.get("KICK_CHANNEL", "sonnyreeves")
WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "")
# To get clips in your DMs instead of a channel, set these two (see README.md):
BOT_TOKEN = os.environ.get("DISCORD_BOT_TOKEN", "").strip().strip('"').removeprefix("Bot ").strip()
USER_ID = os.environ.get("DISCORD_USER_ID", "1228112261793710161")  # chinx
POLL_MINUTES = float(os.environ.get("POLL_MINUTES", "3"))
# Discord upload limit: 10 MB on an unboosted server, 50 MB at boost level 2, 100 MB at level 3.
MAX_UPLOAD_MB = float(os.environ.get("MAX_UPLOAD_MB", "10"))

HERE = Path(__file__).resolve().parent
OVERLAY_PNG = Path(os.environ.get("OVERLAY_PNG", HERE / "overlay.png"))
STATE_FILE = HERE / "seen_clips.json"
OUTPUT_DIR = HERE / "rendered"           # finished videos are kept here as well

W, H = 1080, 1920                          # TikTok frame
OVERLAY_WIDTH = 1080                       # banner width on screen (px): full width, edge to edge
CLIP_ZOOM = 1.25                           # zoom the clip in a little (sides get trimmed to fit 1080 wide)
BANNER_OVER_CLIP = True                    # banner sits over the bottom of the clip (its bottom edge = clip's bottom edge)
GAP_BELOW_CLIP = 0                         # only used when BANNER_OVER_CLIP is False
WATERMARK_PNG = HERE / "watermark.png"     # optional: centred just above the banner
WATERMARK_WIDTH = 120                      # px
WATERMARK_OPACITY = 0.20                   # 20%
WATERMARK_GAP = 12                         # px between watermark and the top of the banner bar
BOTTOM_SAFE = 380                          # keep banner above TikTok's caption/buttons area

BROWSER_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"),
    "Accept": "application/json",
    "Referer": f"https://kick.com/{CHANNEL}/clips",
}


ONCE = False


def log(msg):
    print(time.strftime("[%Y-%m-%d %H:%M:%S]"), msg, flush=True)


# ------------------------------------------------------------- Kick lookup ---
def http_get_json(url):
    """Kick's site sits behind Cloudflare, so a plain request is sometimes blocked.
    If it is, retry with curl_cffi, which looks like a real Chrome browser."""
    r = requests.get(url, headers=BROWSER_HEADERS, timeout=30)
    if r.status_code == 200:
        return r.json()
    try:
        from curl_cffi import requests as cffi
    except ImportError:
        raise RuntimeError(f"Kick returned HTTP {r.status_code}. "
                           "Run `pip install curl_cffi` so the script can get past Cloudflare.")
    r = cffi.get(url, impersonate="chrome", timeout=30)
    r.raise_for_status()
    return r.json()


def fetch_latest_clips():
    """Newest clips first. This is the same (unofficial) endpoint kick.com's own
    clips page uses, so it could change without notice."""
    data = http_get_json(f"https://kick.com/api/v2/channels/{CHANNEL}/clips?sort=date&time=all")
    clips = data.get("clips", data if isinstance(data, list) else [])
    out = []
    for c in clips:
        out.append({
            "id": str(c.get("id")),
            "title": (c.get("title") or "Kick clip").strip(),
            "source": c.get("video_url") or c.get("clip_url"),
            "clipper": ((c.get("creator") or {}).get("username")) or "someone",
            "url": f"https://kick.com/{CHANNEL}/clips/{c.get('id')}",
            "duration": c.get("duration"),
        })
    return [c for c in out if c["id"] and c["source"]]


# ------------------------------------------------------------------ ffmpeg ---
def run(cmd):
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError(f"{cmd[0]} failed:\n{p.stderr[-2000:]}")
    return p.stdout


def probe(path):
    out = run(["ffprobe", "-v", "error", "-show_entries",
               "stream=codec_type,width,height:format=duration", "-of", "json", str(path)])
    info = json.loads(out)
    v = next(s for s in info["streams"] if s["codec_type"] == "video")
    has_audio = any(s["codec_type"] == "audio" for s in info["streams"])
    return int(v["width"]), int(v["height"]), float(info["format"]["duration"]), has_audio


def download(source, dest):
    # Works for both .mp4 links and .m3u8 (HLS) playlists.
    ua = ["-user_agent", BROWSER_HEADERS["User-Agent"]] if source.startswith("http") else []
    run(["ffmpeg", "-y", "-loglevel", "error", *ua,
         "-i", source, "-c", "copy", "-bsf:a", "aac_adtstoasc", str(dest)])


def render_vertical(src, dest, max_mb=MAX_UPLOAD_MB):
    sw, sh, duration, has_audio = probe(src)

    # Fit the clip inside the frame (16:9 -> 1080x608), centred.
    scale = min(W / sw, H / sh) * CLIP_ZOOM
    zw, zh = int(sw * scale) // 2 * 2, int(sh * scale) // 2 * 2   # zoomed size
    fw, fh = min(zw, W), min(zh, H)                                 # visible size after trimming
    fy = (H - fh) // 2

    # Banner directly under the clip, kept clear of TikTok's bottom UI.
    from PIL import Image
    ov_img = Image.open(OVERLAY_PNG).convert("RGBA")
    ow, oh_src = ov_img.size
    oh = round(oh_src * OVERLAY_WIDTH / ow)
    # Find where the solid bar starts (the KICK tab above it can sit over the clip).
    alpha = ov_img.split()[3]
    bar_top_src = next((y for y in range(oh_src)
                        if sum(alpha.getpixel((x, y)) > 128 for x in range(0, ow, 4)) > ow // 4 * 0.9), 0)
    bar_top = round(bar_top_src * OVERLAY_WIDTH / ow)
    if BANNER_OVER_CLIP:
        oy = fy + fh - oh
    else:
        oy = fy + fh - bar_top + GAP_BELOW_CLIP
    oy = min(oy, H - BOTTOM_SAFE - oh)

    use_wm = WATERMARK_PNG.exists()
    if use_wm:
        wmw, wmh_src = Image.open(WATERMARK_PNG).size
        wmh = round(wmh_src * WATERMARK_WIDTH / wmw)
        wy = oy + bar_top - WATERMARK_GAP - wmh

    filters = (
        # background: zoom to fill, blur (done small for speed), darken slightly
        f"[0:v]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},"
        f"scale={W//4}:{H//4},boxblur=12:3,scale={W}:{H},eq=brightness=-0.08:saturation=1.1[bg];"
        f"[0:v]scale={zw}:{zh},crop={fw}:{fh}[fg];"
        f"[1:v]scale={OVERLAY_WIDTH}:-1[ov];"
        f"[bg][fg]overlay=(W-w)/2:{fy}[base];"
        f"[base][ov]overlay=(W-w)/2:{oy}"
    )
    if use_wm:
        filters += (f"[b2];[2:v]scale={WATERMARK_WIDTH}:-1,format=rgba,"
                    f"colorchannelmixer=aa={WATERMARK_OPACITY}[wm];"
                    f"[b2][wm]overlay=(W-w)/2:{wy}")
    filters += ",format=yuv420p,fps=30[v]"

    def encode(extra):
        cmd = ["ffmpeg", "-y", "-loglevel", "error", "-i", str(src), "-loop", "1", "-i", str(OVERLAY_PNG),
               *(["-loop", "1", "-i", str(WATERMARK_PNG)] if use_wm else []),
               "-filter_complex", filters, "-map", "[v]"]
        if has_audio:
            cmd += ["-map", "0:a:0", "-c:a", "aac", "-b:a", "128k"]
        cmd += ["-c:v", "libx264", "-preset", "veryfast", *extra,
                "-t", f"{duration:.3f}", "-movflags", "+faststart", str(dest)]
        run(cmd)

    encode(["-crf", "21", "-maxrate", "8M", "-bufsize", "16M"])

    # Too big for Discord? Re-encode at a bitrate that fits.
    limit = max_mb * 1024 * 1024 * 0.95
    if dest.stat().st_size > limit:
        kbps = int(limit * 8 / duration / 1000) - (128 if has_audio else 0)
        kbps = max(kbps, 300)
        log(f"  {dest.stat().st_size/1e6:.1f} MB is over the limit, re-encoding at {kbps} kbps")
        encode(["-b:v", f"{kbps}k", "-maxrate", f"{kbps}k", "-bufsize", f"{kbps*2}k"])
    return dest


# ----------------------------------------------------------------- Discord ---
_dm_channel_id = None


def discord_target():
    """Returns (url, headers). If a bot token + user ID are set, the video goes to
    your DMs; otherwise it goes to the webhook channel."""
    global _dm_channel_id
    if BOT_TOKEN and USER_ID:
        headers = {"Authorization": f"Bot {BOT_TOKEN}"}
        if _dm_channel_id is None:
            r = requests.post("https://discord.com/api/v10/users/@me/channels",
                              headers=headers, json={"recipient_id": USER_ID}, timeout=30)
            if r.status_code == 401:
                hint = ("That isn't a bot token: it should have two dots in it. You may have copied the "
                        "Public Key, Application ID or Client Secret instead.") if BOT_TOKEN.count(".") != 2 \
                    else "Discord rejected the token. Reset it on the Bot page and update the secret."
                raise RuntimeError(f"Bot token rejected (HTTP 401). {hint} Token length: {len(BOT_TOKEN)} characters.")
            if r.status_code != 200:
                raise RuntimeError(f"Couldn't open a DM with user {USER_ID} (HTTP {r.status_code}): {r.text[:300]}\n"
                                   "Check the bot is in a server you're in and your DMs from server members are on.")
            _dm_channel_id = r.json()["id"]
        return f"https://discord.com/api/v10/channels/{_dm_channel_id}/messages", headers
    return WEBHOOK_URL, {}


def post_to_discord(video_path, clip):
    caption = (f"🎬 **{clip['title']}**\n"
               f"Clipped by **{clip['clipper']}**  •  <{clip['url']}>\n"
               f"Ready for TikTok (1080×1920)")
    payload = {"content": caption, "allowed_mentions": {"parse": []}}
    url, headers = discord_target()
    with open(video_path, "rb") as f:
        r = requests.post(url, headers=headers, data={"payload_json": json.dumps(payload)},
                          files={"files[0]": (video_path.name, f, "video/mp4")}, timeout=300)
    if r.status_code == 413:  # still too large: at least send the link
        payload["content"] += "\n⚠️ Video was too large to upload."
        r = requests.post(url, headers=headers, json=payload, timeout=60)
    r.raise_for_status()


# -------------------------------------------------------------------- main ---
def load_seen():
    return set(json.loads(STATE_FILE.read_text())) if STATE_FILE.exists() else None


def save_seen(seen):
    STATE_FILE.write_text(json.dumps(sorted(seen)))


def process(clip):
    OUTPUT_DIR.mkdir(exist_ok=True)
    safe = "".join(ch if ch.isalnum() else "_" for ch in clip["title"])[:40].strip("_") or "clip"
    final = OUTPUT_DIR / f"{safe}_{clip['id'][-8:]}.mp4"
    with tempfile.TemporaryDirectory() as tmp:
        raw = Path(tmp) / "raw.mp4"
        log(f"  downloading")
        download(clip["source"], raw)
        log(f"  rendering 9:16")
        render_vertical(raw, final)
    log(f"  posting to Discord ({final.stat().st_size/1e6:.1f} MB)")
    post_to_discord(final, clip)


def check_once(seen, backfill):
    failures = 0
    clips = fetch_latest_clips()
    if seen is None:
        # First run: don't flood Discord with every old clip.
        seen = {c["id"] for c in clips[backfill:]}
        log(f"First run: {len(clips)} existing clips found, sending the newest {min(backfill, len(clips))}.")
        save_seen(seen)
    for clip in reversed(clips):          # oldest new clip first
        if clip["id"] in seen:
            continue
        log(f"New clip: {clip['title']!r} by {clip['clipper']}")
        try:
            process(clip)
            seen.add(clip["id"])
            save_seen(seen)
        except Exception as e:
            failures += 1
            log(f"  failed, will retry next check: {e}")
            if os.environ.get("GITHUB_ACTIONS"):
                msg = str(e).replace("%", "%25").replace("\r", "").replace("\n", "%0A")
                print(f"::error title=Clip {clip['id']} failed::{msg}", flush=True)
    if failures and ONCE:
        sys.exit(1)   # red cross on GitHub so failures are visible
    return seen


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--render-only", metavar="VIDEO", help="just render a local video to rendered/ and exit")
    ap.add_argument("--once", action="store_true", help="check once and exit (for cron / Task Scheduler)")
    ap.add_argument("--backfill", type=int, default=0, help="on first run, also send the newest N existing clips")
    args = ap.parse_args()
    global ONCE
    ONCE = args.once

    if not OVERLAY_PNG.exists():
        sys.exit(f"Overlay not found: {OVERLAY_PNG}")

    if args.render_only:
        OUTPUT_DIR.mkdir(exist_ok=True)
        out = OUTPUT_DIR / (Path(args.render_only).stem + "_vertical.mp4")
        render_vertical(Path(args.render_only), out)
        print(f"Saved {out} ({out.stat().st_size/1e6:.1f} MB)")
        return

    if not (WEBHOOK_URL or (BOT_TOKEN and USER_ID)):
        sys.exit("Set DISCORD_BOT_TOKEN and DISCORD_USER_ID (for DMs) or DISCORD_WEBHOOK_URL first (see README.md).")

    log(f"Watching kick.com/{CHANNEL} for new clips every {POLL_MINUTES:g} min")
    seen = load_seen()
    while True:
        try:
            seen = check_once(seen, args.backfill)
        except Exception as e:
            log(f"Check failed: {e}")
            if args.once:
                sys.exit(1)   # shows as a failed run on GitHub
        if args.once:
            break
        time.sleep(POLL_MINUTES * 60)


if __name__ == "__main__":
    main()
