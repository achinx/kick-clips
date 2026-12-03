#!/usr/bin/env python3
"""
Kick clips -> 9:16 TikTok-ready video with banner + watermark -> Discord.

Every few minutes this checks each creator in creators.json for new Kick clips.
For each new clip it:
  1. downloads the clip
  2. makes a 1080x1920 vertical video: blurred background, zoomed clip in the
     middle, that creator's KICK banner over the bottom of the clip, and the
     watermark just above the banner
  3. posts the MP4 to that creator's Discord channel (or your DMs)

creators.json maps each Kick channel name to where its clips go:
  {
    "sonnyreeves": "dm",                    <- your Discord DMs
    "dgdecor": "123456789012345678"         <- a Discord channel ID
  }

Banners: banners/<kick name>.png. If a creator has no banner yet, one is made
from overlay.png with their name on it.

Test the look on any local video without Kick or Discord:
  python kick_clips_to_discord.py --render-only some_clip.mp4 [--creator dgdecor]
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
BOT_TOKEN = os.environ.get("DISCORD_BOT_TOKEN", "").strip().strip('"').removeprefix("Bot ").strip()
USER_ID = os.environ.get("DISCORD_USER_ID", "1228112261793710161")  # chinx, for "dm"
POLL_MINUTES = float(os.environ.get("POLL_MINUTES", "3"))
# Discord upload limit for bots: 10 MB (more only on boosted servers).
MAX_UPLOAD_MB = float(os.environ.get("MAX_UPLOAD_MB", "10"))

HERE = Path(__file__).resolve().parent
CREATORS_FILE = HERE / "creators.json"
BANNER_DIR = HERE / "banners"
TEMPLATE_BANNER = HERE / "overlay.png"     # used to make a banner for creators without one
FONT = HERE / "fonts" / "Anton-Regular.ttf"
STATE_FILE = HERE / "seen_clips.json"
OUTPUT_DIR = HERE / "rendered"

W, H = 1080, 1920                          # TikTok frame
OVERLAY_WIDTH = 1080                       # banner width on screen (px): full width, edge to edge
CLIP_ZOOM = 1.25                           # zoom the clip in (sides get trimmed to fit 1080 wide)
BANNER_OVER_CLIP = True                    # banner sits over the bottom of the clip
GAP_BELOW_CLIP = 0                         # only used when BANNER_OVER_CLIP is False
WATERMARK_PNG = HERE / "watermark.png"     # optional: centred just above the banner
WATERMARK_WIDTH = 90                       # px
WATERMARK_OPACITY = 0.20                   # 20%
WATERMARK_GAP = 12                         # px between watermark and the top of the banner bar
SPLIT_TOP = 720                            # split-screen: height of the facecam section (px); footage gets the rest
FACECAM_EDGE_RATIO = 2.0                   # how sharp the facecam border must be (higher = stricter)
SMALL_SIZE = (720, 1280)                   # used when a clip must be squeezed hard to fit Discord
SMALL_BELOW_KBPS = 900                     # switch to SMALL_SIZE below this video bitrate
REQUEST_CLIPS_PER_PASS = 3                 # one-off batches send this many per 2-minute pass
SEND_RAW = True                            # also send the original clip (no banner/watermark) first
SEND_TEXT = False                          # title / clipped-by text with each video
SEND_CAPTION = False                       # separate TikTok caption message after each video
SHOW_LIVE_STATUS = True                    # 🟢/🔴 in front of each creator's channel name
BOTTOM_SAFE = 380                          # keep banner above TikTok's caption/buttons area

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
API = "https://discord.com/api/v10"

ONCE = False


def log(msg):
    print(time.strftime("[%Y-%m-%d %H:%M:%S]"), msg, flush=True)


def gh_error(title, msg):
    if os.environ.get("GITHUB_ACTIONS"):
        msg = str(msg).replace("%", "%25").replace("\r", "").replace("\n", "%0A")
        print(f"::error title={title}::{msg}", flush=True)


# ------------------------------------------------------------------ config ---
def load_creators():
    if not CREATORS_FILE.exists():
        sys.exit("creators.json not found.")
    raw = json.loads(CREATORS_FILE.read_text())
    targets = {}
    for k, v in raw.items():
        if k.startswith("_"):
            continue
        name = k.strip().lower()
        if isinstance(v, dict):                 # {"channel": "#x", "facecam": {...}, "main": {...}}
            targets[name] = str(v.get("channel", "dm")).strip()
            LAYOUTS[name] = {"facecam": v.get("facecam"), "main": v.get("main"), "hashtags": v.get("hashtags"),
                             "watermark": v.get("watermark", True)}
        else:
            targets[name] = str(v).strip()
    return targets


LAYOUTS = {}   # creator -> {"facecam": {x,y,w,h}, "main": {x,y,w,h}}  (fractions of the frame, 0-1)


# ------------------------------------------------------------- Kick lookup ---
def http_get_json(url, referer):
    """Kick's site sits behind Cloudflare, so a plain request is sometimes blocked.
    If it is, retry with curl_cffi, which looks like a real Chrome browser."""
    r = requests.get(url, headers={"User-Agent": UA, "Accept": "application/json", "Referer": referer},
                     timeout=30)
    if r.status_code == 200:
        return r.json()
    if r.status_code == 404:
        raise RuntimeError("Kick channel not found (check the spelling in creators.json)")
    try:
        from curl_cffi import requests as cffi
    except ImportError:
        raise RuntimeError(f"Kick returned HTTP {r.status_code}. Run `pip install curl_cffi`.")
    r = cffi.get(url, impersonate="chrome", timeout=30)
    r.raise_for_status()
    return r.json()


def fetch_latest_clips(channel, sort="date", period="all", want=20):
    """Newest clips first (or most viewed with sort="view"). Same (unofficial)
    endpoint kick.com's own clips page uses."""
    clips, cursor = [], None
    for _ in range(5):
        url = f"https://kick.com/api/v2/channels/{channel}/clips?sort={sort}&time={period}"
        if cursor:
            url += f"&cursor={cursor}"
        data = http_get_json(url, f"https://kick.com/{channel}/clips")
        page = data.get("clips", data if isinstance(data, list) else [])
        clips += page
        cursor = data.get("nextCursor") if isinstance(data, dict) else None
        if len(clips) >= want or not cursor or not page:
            break
    out = []
    for c in clips:
        out.append({
            "id": str(c.get("id")),
            "title": (c.get("title") or "Kick clip").strip(),
            "source": c.get("video_url") or c.get("clip_url"),
            "clipper": ((c.get("creator") or {}).get("username")) or "someone",
            "streamer": ((c.get("channel") or {}).get("username")) or channel,
            "url": f"https://kick.com/{channel}/clips/{c.get('id')}",
            "channel": channel,
            "created_at": c.get("created_at"),
            "views": c.get("view_count") if c.get("view_count") is not None else c.get("views"),
        })
    return [c for c in out if c["id"] and c["source"]]


def fetch_is_live(channel):
    data = http_get_json(f"https://kick.com/api/v2/channels/{channel}", f"https://kick.com/{channel}")
    ls = data.get("livestream")
    return bool(ls) and bool(ls.get("is_live", True))


# ----------------------------------------------------------------- banners ---
def banner_for(channel):
    """banners/<channel>.png if you've added one, otherwise a copy of overlay.png
    with KICK.COM/<CHANNEL> written on it."""
    for ext in ("png", "PNG"):
        p = BANNER_DIR / f"{channel}.{ext}"
        if p.exists():
            return p
    auto = Path(tempfile.gettempdir()) / f"kick_banner_{channel}.png"
    if not auto.exists():
        from PIL import Image, ImageDraw, ImageFont
        im = Image.open(TEMPLATE_BANNER).convert("RGBA")
        d = ImageDraw.Draw(im)
        d.rectangle((520, 50, 1060, 90), fill=(0, 0, 0, 255))   # cover the old URL
        text = f"KICK.COM/{channel.upper()}"
        size = 40
        while True:
            f = ImageFont.truetype(str(FONT), size)
            l, t, r, b = d.textbbox((0, 0), "H", font=f)
            if b - t <= 25 or size <= 10:
                break
            size -= 1
        while d.textlength(text, font=f) > 670 and size > 10:
            size -= 1
            f = ImageFont.truetype(str(FONT), size)
        tw = d.textlength(text, font=f)
        x = min(max(706 - tw / 2, 380), 1050 - tw)
        l, t, r, b = d.textbbox((0, 0), "H", font=f)
        d.text((x, 69 - (t + b) / 2), text, font=f, fill=(255, 255, 255, 255))
        im.save(auto)
    return auto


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
    ua = ["-user_agent", UA] if source.startswith("http") else []
    run(["ffmpeg", "-y", "-loglevel", "error", *ua,
         "-i", source, "-c", "copy", "-bsf:a", "aac_adtstoasc", str(dest)])


def crop_px(region, sw, sh):
    """{x,y,w,h} as fractions of the frame -> ffmpeg crop=w:h:x:y in pixels."""
    x, y = float(region["x"]), float(region["y"])
    w, h = float(region["w"]), float(region["h"])
    cw, ch = int(sw * w) // 2 * 2, int(sh * h) // 2 * 2
    return f"crop={cw}:{ch}:{int(sw * x)}:{int(sh * y)}"


def facecam_present(src, region, duration, samples=6):
    """True if the clip shows a facecam box at `region` (fractions of the frame).
    A facecam overlay has a hard edge: pixels just inside its border look very
    different from pixels just outside. In a plain full-screen shot they don't.
    Checks a few frames and needs most of them to agree."""
    import numpy as np
    from PIL import Image
    x0, y0 = float(region["x"]), float(region["y"])
    x1, y1 = x0 + float(region["w"]), y0 + float(region["h"])
    hits = checked = 0
    with tempfile.TemporaryDirectory() as tmp:
        for i in range(samples):
            t = duration * (i + 0.5) / samples
            png = Path(tmp) / f"f{i}.png"
            try:
                run(["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{t:.2f}", "-i", str(src),
                     "-frames:v", "1", "-vf", "scale=640:-2", str(png)])
                a = np.asarray(Image.open(png).convert("RGB"), dtype=np.float32)
            except Exception:
                continue
            h, w, _ = a.shape
            L, R, T, B = int(x0 * w), int(x1 * w), int(y0 * h), int(y1 * h)
            edge, base = [], []
            o, far, slack = 2, 6, 8           # px: across the border / gap / position tolerance

            def best(get):                    # strongest border within +-slack px of where it should be
                return max(get(d) for d in range(-slack, slack + 1))

            def usual(get):                   # typical change between nearby lines, inside and outside
                return float(np.median([get(sign * (far + slack + 4 * k))
                                        for sign in (1, -1) for k in range(5)]))

            def col_diff(x, rows):
                x = min(max(x, o), w - o - 1)
                return np.abs(a[rows, x + o] - a[rows, x - o]).mean()

            def row_diff(y, cols):
                y = min(max(y, o), h - o - 1)
                return np.abs(a[y + o, cols] - a[y - o, cols]).mean()

            rows, cols = slice(T, B), slice(L, R)
            if L > far + slack:       # left side of the box
                edge.append(best(lambda d: col_diff(L + d, rows)))
                base.append(usual(lambda d: col_diff(L + d, rows)))
            if R < w - far - slack:   # right side
                edge.append(best(lambda d: col_diff(R + d, rows)))
                base.append(usual(lambda d: col_diff(R + d, rows)))
            if T > far + slack:       # top
                edge.append(best(lambda d: row_diff(T + d, cols)))
                base.append(usual(lambda d: row_diff(T + d, cols)))
            if B < h - far - slack:   # bottom
                edge.append(best(lambda d: row_diff(B + d, cols)))
                base.append(usual(lambda d: row_diff(B + d, cols)))
            if not edge:
                continue
            checked += 1
            if np.mean(edge) > FACECAM_EDGE_RATIO * np.mean(base) + 6:
                hits += 1
    return checked > 0 and hits >= max(2, round(checked * 0.6))


def render_vertical(src, dest, banner, max_mb=MAX_UPLOAD_MB, layout=None):
    from PIL import Image
    sw, sh, duration, has_audio = probe(src)
    split = False
    if layout and layout.get("facecam"):
        split = facecam_present(src, layout["facecam"], duration)
        log(f"  facecam {'found: split-screen layout' if split else 'not on screen: normal layout'}")

    if split:
        # Facecam on top, banner under it, gameplay/screen filling the bottom.
        fy, fh = 0, SPLIT_TOP
    else:
        scale = min(W / sw, H / sh) * CLIP_ZOOM
        zw, zh = int(sw * scale) // 2 * 2, int(sh * scale) // 2 * 2   # zoomed size
        fw, fh = min(zw, W), min(zh, H)                                 # visible size after trimming
        fy = (H - fh) // 2

    ov_img = Image.open(banner).convert("RGBA")
    ow, oh_src = ov_img.size
    oh = round(oh_src * OVERLAY_WIDTH / ow)
    # Where the solid bar starts (anything above it, like the KICK tab, sits over the clip).
    alpha = ov_img.split()[3]
    bar_top_src = next((y for y in range(oh_src)
                        if sum(alpha.getpixel((x, y)) > 128 for x in range(0, ow, 4)) > ow // 4 * 0.9), 0)
    bar_top = round(bar_top_src * OVERLAY_WIDTH / ow)
    oy = fy + fh - oh if (BANNER_OVER_CLIP or split) else fy + fh - bar_top + GAP_BELOW_CLIP
    if not split:
        oy = min(oy, H - BOTTOM_SAFE - oh)

    use_wm = WATERMARK_PNG.exists() and (layout or {}).get("watermark", True) is not False
    if use_wm:
        wmw, wmh_src = Image.open(WATERMARK_PNG).size
        wy = oy + bar_top - WATERMARK_GAP - round(wmh_src * WATERMARK_WIDTH / wmw)

    if split:
        bottom = H - SPLIT_TOP
        main_crop = crop_px(layout["main"], sw, sh) + "," if layout.get("main") else ""
        filters = (
            f"[0:v]split[a][b];"
            f"[a]{crop_px(layout['facecam'], sw, sh)},"
            f"scale={W}:{SPLIT_TOP}:force_original_aspect_ratio=increase,crop={W}:{SPLIT_TOP},setsar=1[top];"
            f"[b]{main_crop}scale={W}:{bottom}:force_original_aspect_ratio=increase,crop={W}:{bottom},setsar=1[bot];"
            f"[top][bot]vstack[base];"
            f"[1:v]scale={OVERLAY_WIDTH}:-1[ov];"
            f"[base][ov]overlay=(W-w)/2:{oy}"
        )
    else:
        filters = (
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
    def finish(size):
        scale = f",scale={size[0]}:{size[1]}:flags=lanczos" if size != (W, H) else ""
        return filters + scale + ",format=yuv420p,fps=30[v]"

    def encode(extra, size=(W, H), audio_kbps=128):
        cmd = ["ffmpeg", "-y", "-loglevel", "error", "-i", str(src), "-loop", "1", "-i", str(banner),
               *(["-loop", "1", "-i", str(WATERMARK_PNG)] if use_wm else []),
               "-filter_complex", finish(size), "-map", "[v]"]
        if has_audio:
            cmd += ["-map", "0:a:0", "-c:a", "aac", "-b:a", f"{audio_kbps}k"]
        cmd += ["-c:v", "libx264", "-preset", "veryfast", *extra,
                "-t", f"{duration:.3f}", "-movflags", "+faststart", str(dest)]
        run(cmd)

    encode(["-crf", "21", "-maxrate", "8M", "-bufsize", "16M"])

    limit = max_mb * 1024 * 1024 * 0.95
    if dest.stat().st_size > limit:
        # Too big for Discord. When the bitrate has to drop a lot, 720x1280 with
        # enough data looks much sharper than 1080x1920 starved of data.
        audio = 96 if has_audio else 0
        kbps = max(int(limit * 8 / duration / 1000) - audio, 250)
        size = SMALL_SIZE if kbps < SMALL_BELOW_KBPS else (W, H)
        log(f"  {dest.stat().st_size/1e6:.1f} MB is over the limit, re-encoding at {kbps} kbps, "
            f"{size[0]}x{size[1]}")
        for attempt in range(3):
            # two-pass-like accuracy without the time cost: slower preset, tight rate control
            encode(["-preset", "medium", "-b:v", f"{kbps}k", "-maxrate", f"{int(kbps * 1.2)}k",
                    "-bufsize", f"{kbps * 2}k", "-tune", "film"], size=size, audio_kbps=audio or 96)
            if dest.stat().st_size <= max_mb * 1024 * 1024:
                break
            kbps = int(kbps * 0.85)
            log(f"  still {dest.stat().st_size/1e6:.1f} MB, trying {kbps} kbps")
    return dest


# ----------------------------------------------------------------- Discord ---
_dm_channel_id = None


def auth():
    return {"Authorization": f"Bot {BOT_TOKEN}"}


def explain_discord_error(r, where):
    if r.status_code == 401:
        hint = ("That isn't a bot token: it should have two dots in it." if BOT_TOKEN.count(".") != 2
                else "Reset the token on the Bot page and update the DISCORD_BOT_TOKEN secret.")
        return f"Bot token rejected (HTTP 401). {hint}"
    if r.status_code in (403, 404) and where != "dm":
        return (f"The bot can't post in channel {where} (HTTP {r.status_code}). Check the channel ID is right "
                "and the bot's role can View Channel, Send Messages and Attach Files there.")
    if where == "dm":
        return (f"Couldn't DM you (HTTP {r.status_code}). Check the bot is in a server you're in "
                "and DMs from that server's members are allowed.")
    return f"Discord error HTTP {r.status_code}: {r.text[:300]}"


_name_cache = None
LIVE_EMOJI, OFFLINE_EMOJI = "🟢", "🔴"


def base_name(name):
    """'🟢sonny-reeves' / '🔴sonny-reeves' / 'sonny-reeves' -> 'sonny-reeves'."""
    n = name.lstrip("#").strip().lower()
    while n and (n[0] in LIVE_EMOJI + OFFLINE_EMOJI + "・|-_ " or n[0] == "\ufe0f"):
        n = n[1:]
    return n


def find_channel_by_name(name):
    """'#dg-decor' -> (channel ID, current name), searching every server the bot is in.
    The live/offline emoji in front of a name is ignored."""
    global _name_cache
    if _name_cache is None:
        _name_cache = {}
        r = requests.get(f"{API}/users/@me/guilds", headers=auth(), timeout=30)
        if not r.ok:
            raise RuntimeError(explain_discord_error(r, "guilds"))
        for g in r.json():
            rc = requests.get(f"{API}/guilds/{g['id']}/channels", headers=auth(), timeout=30)
            if rc.ok:
                for ch in rc.json():
                    if ch.get("type") in (0, 5):          # text / announcement channels
                        _name_cache.setdefault(base_name(ch["name"]), [ch["id"], ch["name"]])
    key = base_name(name)
    if key not in _name_cache:
        raise RuntimeError(f"No channel called #{key} in any server the bot is in. "
                           f"Channels it can see: {', '.join(sorted(_name_cache)) or 'none'}")
    return _name_cache[key]


def set_live_emoji(target, live):
    """Rename '#sonny-reeves' to '🟢sonny-reeves' (live) or '🔴sonny-reeves' (offline).
    Only renames when the status changed (Discord allows 2 renames per 10 min per channel)."""
    entry = find_channel_by_name(target)
    ch_id, current = entry
    wanted = (LIVE_EMOJI if live else OFFLINE_EMOJI) + base_name(target)
    if current == wanted:
        return False
    r = requests.patch(f"{API}/channels/{ch_id}", headers=auth(), json={"name": wanted}, timeout=30)
    if r.status_code == 429:
        log(f"  Discord rate limit on renaming #{current}, will try again next run")
        return False
    if r.status_code == 403:
        raise RuntimeError(f"The bot isn't allowed to rename #{current}. Give the ChinxClips role "
                           "'Manage Channels' (or re-invite it with the new link in README.md).")
    if not r.ok:
        raise RuntimeError(explain_discord_error(r, ch_id))
    entry[1] = r.json().get("name", wanted)
    return True


def channel_for(target):
    """'dm' -> your DM channel, '#name' -> channel found by name, otherwise a channel ID."""
    global _dm_channel_id
    if target.startswith("#"):
        return find_channel_by_name(target)[0]
    if target.lower() != "dm":
        return target
    if _dm_channel_id is None:
        r = requests.post(f"{API}/users/@me/channels", headers=auth(),
                          json={"recipient_id": USER_ID}, timeout=30)
        if r.status_code != 200:
            raise RuntimeError(explain_discord_error(r, "dm"))
        _dm_channel_id = r.json()["id"]
    return _dm_channel_id


# ------------------------------------------------------------ TikTok text ---
GENERIC_HOOKS = [
    "{name} couldn't believe this 😳",
    "Chat went CRAZY after {name} did this 😭",
    "{name} wasn't ready for this 💀",
    "Nobody expected {name} to say this 😂",
    "{name} lost it over this 😭",
    "This {name} moment is UNREAL 😳",
    "Wait for it… {name} 💀",
    "{name} did NOT see this coming 😱",
]
DEFAULT_TAGS = ["kick", "kickstreamer", "kickclips", "streamer", "fyp", "foryou", "viral", "uk"]


def looks_like_junk(title):
    """Viewer clip titles are often 'hhh', 'clipppppp', 'w naz'. Those make bad hooks."""
    t = "".join(ch for ch in title.lower() if ch.isalpha() or ch == " ").strip()
    letters = t.replace(" ", "")
    words = [w for w in t.split() if len(w) >= 3]
    return (len(letters) < 8 or len(words) < 2 or len(set(letters)) < len(letters) * 0.35
            or t in {"clip", "kick clip", "untitled"})


def tiktok_caption(clip):
    name = clip.get("streamer") or clip["channel"]
    title = " ".join(clip["title"].split())
    if looks_like_junk(title):
        # Same clip always gets the same hook, different clips get different ones.
        import zlib
        hook = GENERIC_HOOKS[zlib.crc32(clip["id"].encode()) % len(GENERIC_HOOKS)].format(name=name)
    else:
        hook = title[0].upper() + title[1:]
        if name.lower() not in hook.lower().replace(" ", ""):
            hook = f"{name}: {hook}"
        if not any(ord(ch) > 0x2000 for ch in hook):        # no emoji yet
            hook += " 😳"
    tags = [clip["channel"].lower()] + [t for t in DEFAULT_TAGS if t != clip["channel"].lower()]
    extra = LAYOUTS.get(clip["channel"], {}).get("hashtags") or []
    tags = list(dict.fromkeys([t.lstrip("#").lower() for t in extra] + tags))
    return f"{hook}\n\nFollow {name} on kick.com/{clip['channel']} 🔴\n\n" + " ".join("#" + t for t in tags)


def post_to_discord(video_path, clip, target):
    """Sends just the video: no text, no caption message."""
    url = f"{API}/channels/{channel_for(target)}/messages"
    payload = {"content": clip.get("heading", "").strip() if SEND_TEXT else "",
               "allowed_mentions": {"parse": []}}
    if SEND_TEXT:
        payload["content"] += (f"\n🎬 **{clip['title']}**  ({clip['channel']})\n"
                               f"Clipped by **{clip['clipper']}**  •  <{clip['url']}>")
    with open(video_path, "rb") as f:
        r = requests.post(url, headers=auth(), data={"payload_json": json.dumps(payload)},
                          files={"files[0]": (video_path.name, f, "video/mp4")}, timeout=300)
    if r.status_code == 413:  # still too large: at least send the link
        r = requests.post(url, headers=auth(), timeout=60,
                          json={"content": f"⚠️ Clip too large to upload: <{clip['url']}>",
                                "allowed_mentions": {"parse": []}})
    if not r.ok:
        raise RuntimeError(explain_discord_error(r, target))
    if SEND_CAPTION:
        try:
            requests.post(url, headers=auth(), timeout=30,
                          json={"content": tiktok_caption(clip), "allowed_mentions": {"parse": []}})
        except Exception as e:
            log(f"  couldn't send the caption message: {e}")


# -------------------------------------------------------------------- main ---
BASELINE = {}   # {"before": ISO time}: for creators with no saved list, clips older than this count as sent


def load_seen():
    if not STATE_FILE.exists():
        return {}
    data = json.loads(STATE_FILE.read_text())
    if isinstance(data, list):                  # old single-creator format
        return {"sonnyreeves": set(data)}
    BASELINE.update(data.get("_baseline", {}))
    return {k: set(v) for k, v in data.items() if not k.startswith("_")}


def persist():
    """On GitHub: commit + push the sent-clips list (and request progress) straight
    away, so a run that's cut short never resends anything."""
    if not os.environ.get("GITHUB_ACTIONS"):
        return
    try:
        subprocess.run(["git", "add", "-A", "--", str(STATE_FILE)], check=True, capture_output=True)
        if REQUESTS_FILE.exists():
            subprocess.run(["git", "add", "--", str(REQUESTS_FILE)], capture_output=True)
        else:
            subprocess.run(["git", "rm", "-q", "--cached", "--ignore-unmatch", str(REQUESTS_FILE)],
                           capture_output=True)
        if subprocess.run(["git", "diff", "--cached", "--quiet"]).returncode == 0:
            return
        subprocess.run(["git", "commit", "-q", "-m", "Update sent clips"], check=True, capture_output=True)
        for _ in range(3):
            if (subprocess.run(["git", "pull", "-q", "--rebase"], capture_output=True).returncode == 0 and
                    subprocess.run(["git", "push", "-q"], capture_output=True).returncode == 0):
                return
            time.sleep(3)
        log("  couldn't save progress to GitHub this time (will retry after the next clip)")
    except Exception as e:
        log(f"  couldn't save progress to GitHub: {e}")


def save_seen(seen):
    out = {k: sorted(v) for k, v in sorted(seen.items())}
    if BASELINE:
        out["_baseline"] = BASELINE
    STATE_FILE.write_text(json.dumps(out, indent=1))
    persist()


def fit_raw(src, dest, max_mb=MAX_UPLOAD_MB):
    """The original clip, untouched if it fits Discord; otherwise shrunk to fit
    (same shape, lower resolution only when it has to squeeze hard)."""
    limit = max_mb * 1024 * 1024 * 0.95
    run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(src), "-c", "copy",
         "-movflags", "+faststart", str(dest)])
    if dest.stat().st_size <= limit:
        return dest
    sw, sh, duration, has_audio = probe(src)
    audio = 96 if has_audio else 0
    kbps = max(int(limit * 8 / duration / 1000) - audio, 250)
    height = sh if kbps >= 2500 else (720 if kbps >= 700 else 480)
    height = min(height, sh)
    log(f"  raw clip {dest.stat().st_size/1e6:.1f} MB is over the limit, re-encoding at {kbps} kbps, {height}p")
    for _ in range(3):
        cmd = ["ffmpeg", "-y", "-loglevel", "error", "-i", str(src),
               "-vf", f"scale=-2:{height}:flags=lanczos,format=yuv420p", "-c:v", "libx264", "-preset", "medium",
               "-b:v", f"{kbps}k", "-maxrate", f"{int(kbps * 1.2)}k", "-bufsize", f"{kbps * 2}k"]
        cmd += ["-c:a", "aac", "-b:a", f"{audio}k"] if has_audio else ["-an"]
        run(cmd + ["-movflags", "+faststart", str(dest)])
        if dest.stat().st_size <= max_mb * 1024 * 1024:
            break
        kbps = int(kbps * 0.85)
    return dest


def process(clip, target):
    OUTPUT_DIR.mkdir(exist_ok=True)
    safe = "".join(ch if ch.isalnum() else "_" for ch in clip["title"])[:40].strip("_") or "clip"
    base = f"{clip['channel']}_{safe}_{clip['id'][-8:]}"
    final = OUTPUT_DIR / f"{base}.mp4"
    original = OUTPUT_DIR / f"{base}_raw.mp4"
    with tempfile.TemporaryDirectory() as tmp:
        raw = Path(tmp) / "raw.mp4"
        log("  downloading")
        download(clip["source"], raw)
        if SEND_RAW:
            fit_raw(raw, original)
        log("  rendering 9:16")
        render_vertical(raw, final, banner_for(clip["channel"]), layout=LAYOUTS.get(clip["channel"]))
    if SEND_RAW:   # 1) the original clip, no banner or watermark
        log(f"  posting raw clip ({original.stat().st_size/1e6:.1f} MB)")
        post_to_discord(original, clip, target)
    log(f"  posting edited clip ({final.stat().st_size/1e6:.1f} MB)")   # 2) the TikTok-ready version
    post_to_discord(final, clip, target)


def check_creator(channel, target, seen, backfill):
    """Returns the number of clips that failed."""
    failures = 0
    clips = fetch_latest_clips(channel)
    if channel not in seen:
        baseline = BASELINE.get(channel) or BASELINE.get("before")
        if baseline and clips and all(c.get("created_at") for c in clips):
            # Treat everything made before the baseline time as already sent.
            from datetime import datetime
            cutoff = datetime.fromisoformat(baseline.replace("Z", "+00:00"))
            seen[channel] = {c["id"] for c in clips
                             if datetime.fromisoformat(c["created_at"].replace("Z", "+00:00")) < cutoff}
            log(f"[{channel}] synced: {len(seen[channel])} clips before {baseline} marked as sent")
        else:
            # New creator: don't flood the channel with every old clip.
            seen[channel] = {c["id"] for c in clips[backfill:]}
            log(f"[{channel}] new creator: {len(clips)} existing clips, sending the newest {min(backfill, len(clips))}")
        save_seen(seen)
    for clip in reversed(clips):          # oldest new clip first
        if clip["id"] in seen[channel]:
            continue
        log(f"[{channel}] new clip: {clip['title']!r} by {clip['clipper']}")
        try:
            process(clip, target)
            seen[channel].add(clip["id"])
            save_seen(seen)
        except Exception as e:
            failures += 1
            log(f"  failed, will retry next check: {e}")
            gh_error(f"{channel}: clip {clip['id']} failed", e)
    return failures


def check_all(creators, seen, backfill):
    failures = 0
    for channel, target in creators.items():      # live emojis first: quick, and never held up
        if SHOW_LIVE_STATUS and target.startswith("#"):
            try:
                live = fetch_is_live(channel)
                if set_live_emoji(target, live):
                    log(f"[{channel}] is now {'LIVE' if live else 'offline'}: channel renamed")
            except Exception as e:
                failures += 1
                log(f"[{channel}] live status update failed: {e}")
                gh_error(f"{channel}: live status failed", e)
    for channel, target in creators.items():      # then everyone's new clips
        try:
            failures += check_creator(channel, target, seen, backfill)
        except Exception as e:
            failures += 1
            log(f"[{channel}] check failed: {e}")
            gh_error(f"{channel}: check failed", e)
    return failures


REQUESTS_FILE = HERE / "requests.json"


def run_requests(creators, seen):
    """One-off jobs left in requests.json, e.g.
    [{"type": "top", "channel": "j2hundred", "days": 7, "limit": 20}]
    Each is done once, then the file is deleted."""
    if not REQUESTS_FILE.exists():
        return 0
    from datetime import datetime, timedelta, timezone
    jobs = json.loads(REQUESTS_FILE.read_text())
    failures = 0
    budget = REQUEST_CLIPS_PER_PASS             # the rest waits for the next pass, so new clips aren't held up

    def save_jobs():
        remaining = [j for j in jobs if not j.get("finished")]
        if remaining:
            REQUESTS_FILE.write_text(json.dumps(jobs, indent=1))
        elif REQUESTS_FILE.exists():
            REQUESTS_FILE.unlink()
        persist()

    for job in jobs:
        if job.get("finished"):
            continue
        if job.get("type") != "top":
            job["finished"] = True
            continue
        ch = job["channel"].lower()
        limit, days = int(job.get("limit", 20)), int(job.get("days", 7))
        target = job.get("to") or creators.get(ch, "dm")
        period = {1: "day", 7: "week", 30: "month"}.get(days, "all")
        log(f"[{ch}] request: top {limit} clips from the last {days} days -> {target}")
        try:
            if job.get("clips"):                # list already picked on an earlier pass
                raise StopIteration
            clips = fetch_latest_clips(ch, sort="view", period=period, want=limit * 2)
            cutoff = datetime.now(timezone.utc) - timedelta(days=days)
            def recent(c):
                try:
                    return datetime.fromisoformat(c["created_at"].replace("Z", "+00:00")) >= cutoff
                except Exception:
                    return True
            clips = [c for c in clips if recent(c)]
            clips.sort(key=lambda c: -(c.get("views") or 0))
            clips = clips[:limit]
            job["clips"] = clips                # fix the list now, so later passes send the same ranking
            job["done"] = []
            save_jobs()
        except StopIteration:
            clips = job["clips"]
        except Exception as e:
            failures += 1
            log(f"  couldn't get the clips: {e}")
            gh_error(f"{ch}: top clips request failed", e)
            continue
        log(f"  {len(clips)} clips, {len(job.get('done', []))} already sent")
        for rank, clip in enumerate(clips, 1):
            if clip["id"] in job.get("done", []):
                continue
            if budget <= 0:
                return failures                 # carry on next pass
            budget -= 1
            views = f"{clip['views']:,} views" if clip.get("views") is not None else "views unknown"
            clip["heading"] = f"🏆 **#{rank} of {len(clips)}** most viewed this week  •  {views}\n"
            try:
                process(clip, target)
                seen.setdefault(ch, set()).add(clip["id"])
                job.setdefault("done", []).append(clip["id"])
                save_seen(seen)
                save_jobs()
            except Exception as e:
                failures += 1
                log(f"  #{rank} failed: {e}")
                gh_error(f"{ch}: top clip #{rank} failed", e)
                job.setdefault("done", []).append(clip["id"])   # don't get stuck on a broken clip
                save_jobs()
        job["finished"] = True
        save_jobs()
    return failures


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--render-only", metavar="VIDEO", help="just render a local video to rendered/ and exit")
    ap.add_argument("--creator", default=None, help="with --render-only: whose banner to use")
    ap.add_argument("--once", action="store_true", help="check once and exit (used on GitHub)")
    ap.add_argument("--backfill", type=int, default=0, help="for a newly added creator, also send the newest N clips")
    args = ap.parse_args()

    creators = load_creators()

    if args.render_only:
        OUTPUT_DIR.mkdir(exist_ok=True)
        who = (args.creator or next(iter(creators))).lower()
        out = OUTPUT_DIR / (Path(args.render_only).stem + f"_{who}_vertical.mp4")
        render_vertical(Path(args.render_only), out, banner_for(who), layout=LAYOUTS.get(who))
        print(f"Saved {out} ({out.stat().st_size/1e6:.1f} MB)")
        return

    if not BOT_TOKEN:
        sys.exit("Set DISCORD_BOT_TOKEN first (see README.md).")

    log(f"Watching {', '.join(creators)}")
    seen = load_seen()
    while True:
        failures = check_all(creators, seen, args.backfill)
        failures += run_requests(creators, seen)
        if args.once:
            sys.exit(1 if failures else 0)   # red cross on GitHub if anything failed
        time.sleep(POLL_MINUTES * 60)


if __name__ == "__main__":
    main()
