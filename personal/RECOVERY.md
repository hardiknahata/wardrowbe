# Recovering Wardrowbe on a new Mac

Everything you need is in iCloud Drive:

| What | Folder in iCloud Drive | Also on GitHub? |
|---|---|---|
| App folder, including the backup script and this guide | `Documents/Projects/wardrowbe` | Yes, on the `my-version` branch |
| Your settings and keys | `.env` inside that folder | No, never |
| Daily backups, newest 14 | `Wardrowbe Backups` | No, never |

You lose only what changed after the last backup.

Step 2 was rehearsed on 2026-12-25 in a separate copy on the old Mac. Steps 1 and 3 have not been tried on a new Mac.

## 1. Prepare the Mac

1. Sign in to your Apple account and turn on iCloud Drive.
2. In Finder, right-click `wardrowbe` and `Wardrowbe Backups` and choose **Download Now**. Wait for them to finish.
3. Install Docker Desktop from docker.com and open it. In Settings → General, tick **Start Docker Desktop when you sign in to your computer**.
4. Install Homebrew from brew.sh, then Python for the backup script:

```bash
brew install --cask miniforge
/opt/homebrew/Caskroom/miniforge/base/bin/conda create -y -n py312 python=3.12
```

## 2. Restore the app

Paste this into Terminal. It restores the newest backup.

```bash
export PATH="$PATH:/Applications/Docker.app/Contents/Resources/bin"
ICLOUD="$HOME/Library/Mobile Documents/com~apple~CloudDocs"
cd "$ICLOUD/Documents/Projects/wardrowbe" &&
docker compose create &&
docker compose up -d --wait postgres &&
/opt/homebrew/Caskroom/miniforge/base/envs/py312/bin/python personal/backup.py restore "$(ls "$ICLOUD/Wardrowbe Backups"/wardrowbe-*.tar | tail -1)" &&
docker compose up -d --wait &&
docker compose exec -T backend alembic upgrade head
```

Look for a line like `OK wardrowbe-2026-12-25.tar: 1 items, 3 photo files`. Then open http://localhost:3000 and sign in with the **same email as before**, because each email has its own wardrobe.

## 3. Turn daily backups back on

If your Mac username is no longer `hardiknahata`, correct the paths in the `.plist` file first.

```bash
mkdir -p ~/Library/LaunchAgents
cp "$HOME/Library/Mobile Documents/com~apple~CloudDocs/Documents/Projects/wardrowbe/personal/com.hardiknahata.wardrowbe-backup.plist" ~/Library/LaunchAgents/
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.hardiknahata.wardrowbe-backup.plist
launchctl kickstart gui/$(id -u)/com.hardiknahata.wardrowbe-backup
```

Allow the pop-up asking for access to iCloud Drive. A new file for today should appear in `Wardrowbe Backups`, unless there already is one.

## If something goes wrong

- **"The app's database is not empty"**: this install already has data, and nothing was changed. To replace that data with a backup, run `docker compose down -v` in the app folder, then repeat step 2. **This permanently deletes the wardrobe currently in the app.**
- **`.env` is missing**: copy `.env.example` to `.env`. Create a new OpenAI key for `AI_API_KEY`, and set `AI_BASE_URL=https://api.openai.com/v1`, `AI_VISION_MODEL=gpt-6-luna`, `AI_TEXT_MODEL=gpt-6-luna`, `AI_REASONING_EFFORT=none`. Set new random values for `SECRET_KEY`, `NEXTAUTH_SECRET` and `POSTGRES_PASSWORD` (`openssl rand -hex 32`). New values only sign you out.
- **The app folder is missing**: run `git clone -b my-version https://github.com/hardiknahata/wardrowbe.git` in `Documents/Projects`, then recreate `.env` as above.
