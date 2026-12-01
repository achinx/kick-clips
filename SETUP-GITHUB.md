# Run it free on GitHub (all from your phone)

GitHub runs the script every 5 minutes. Each new Kick clip arrives in your Discord DMs as a 9:16 video.

## 1. Create the repo
1. Sign up at github.com, or log in.
2. Tap **+** → **New repository**. Name it e.g. `kick-clips`. Pick **Public**, because GitHub's free running time is unlimited only for public repos. Your bot token stays hidden either way.
3. Tap **Create repository**.

## 2. Upload the files
1. In the Files app, tap `kick-clipper.zip` to unzip it.
2. On the repo page, tap **Add file** → **Upload files**. If you don't see it, use Safari's **aA** menu → **Request Desktop Website**.
3. Upload these 4 files: `kick_clips_to_discord.py`, `requirements.txt`, `overlay.png`, `README.md` → **Commit changes**.

## 3. Add the workflow (the schedule)
1. **Add file** → **Create new file**.
2. For the name, type exactly: `.github/workflows/clips.yml` (the slashes create the folders).
3. Paste in the contents of `clips.yml` from the zip → **Commit changes**.

## 4. Add your bot token (kept secret)
**Settings** → **Secrets and variables** → **Actions** → **New repository secret**
- Name: `DISCORD_BOT_TOKEN`
- Secret: your bot token → **Add secret**

## 5. Test it
**Actions** tab → **Kick clips to Discord** → **Run workflow**.
After about a minute you should get a DM with the newest clip. After that it runs every 5 minutes by itself.

## Good to know
- A green tick means the run worked. A red ✗ means something failed: tap it to see why (for example, Kick blocked the request or the token is wrong).
- GitHub sometimes runs late at busy times, so a clip can take 5–15 minutes to arrive.
- GitHub pauses schedules in repos with no activity for 60 days. Each new clip counts as activity, so this only happens if no clips are made for 2 months. If it does, GitHub emails you and one tap re-enables it.
