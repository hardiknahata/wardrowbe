# Updating Wardrowbe

## How this repository is organised

| Branch | What it is |
|---|---|
| `main` | Exact copy of the original project. Never commit here. |
| `my-version` | What runs on my Mac: the latest release I have taken, plus my own files. |
| one per contribution | Starts from the original project, so personal files never end up in a pull request. |

- Keep the `wardrowbe` folder on `my-version`. The backup schedule and the version pin live there and would vanish on another branch.
- Leave GitHub Actions off on the fork. The original project's workflows would try to publish releases from it.

## Take a new release

1. See the newest releases, then read what changed at https://github.com/Anyesh/wardrowbe/releases.

```bash
cd "$HOME/Library/Mobile Documents/com~apple~CloudDocs/Documents/Projects/wardrowbe"
git fetch upstream main --tags && git tag --list 'wardrowbe-v*' --sort=-v:refname | head -3
```

2. Put the version you want in the first line, then paste all of it. It backs up first and stops at the first problem.

```bash
V=1.17.0
export PATH="$PATH:/Applications/Docker.app/Contents/Resources/bin"
cd "$HOME/Library/Mobile Documents/com~apple~CloudDocs/Documents/Projects/wardrowbe" &&
/opt/homebrew/Caskroom/miniforge/base/envs/py312/bin/python -B personal/backup.py run &&
git push origin upstream/main:main &&
git merge --no-edit "wardrowbe-v$V" &&
sed -i '' -E "s/(backend|frontend)-[0-9.]+$/\1-$V/" docker-compose.override.yml &&
docker compose pull -q backend frontend &&
docker compose up -d --wait &&
docker compose exec -T backend alembic upgrade head &&
git commit -m "Update to $V" docker-compose.override.yml
```

3. Open http://localhost:3000 and check your wardrobe, then test the backup script and publish the branch.

```bash
/opt/homebrew/Caskroom/miniforge/base/envs/py312/bin/python -B -m pytest -q -p no:cacheprovider personal && git push
```

## If an update goes wrong

- **It stopped at the merge**: run `git merge --abort`. The app is still on the old version.
- **The app is broken afterwards**: don't run step 2 again, because it would replace today's good backup. Go back instead:
  1. Put the old version number back in both lines of `docker-compose.override.yml`.
  2. Run `docker compose down -v`. **This permanently deletes the app's current data**, which the backup replaces.
  3. Follow step 2 of [RECOVERY.md](RECOVERY.md), using the backup from the day of the update. A later one won't work with the old version.

## Contribute a change to the original project

```bash
cd "$HOME/Library/Mobile Documents/com~apple~CloudDocs/Documents/Projects/wardrowbe"
git fetch upstream main && git worktree add ../wardrowbe-my-change -b my-change upstream/main
```

Work in the new `wardrowbe-my-change` folder, run `git push -u origin my-change` there, then open a pull request to `Anyesh/wardrowbe`. Afterwards, remove the folder with `git worktree remove ../wardrowbe-my-change`.

The app on this Mac runs the original project's published images. A code change of mine reaches it only once a release includes it, or once I build my own images, which is not set up.
