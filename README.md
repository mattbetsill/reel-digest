# reel-digest

A self-hosted agent for Instagram reels. You share a reel to your Telegram bot. reel-digest
downloads it, transcribes it, and has Claude write a note: what the reel says, which
claims hold up, and what you could do with it, given your own projects. Each note is filed
into a category of a git-backed "context repo", and the category summaries keep a ranked
action list. Message the bot a question ("what was that reel last week about a coding
tool?") and it answers from your notes.

It also keeps your own project ideas. Send `/idea` with a thought, or talk an idea through
in several messages and voice notes, and it keeps one page per idea: pitch, features,
decisions, open questions, and every word you said. Reels that would help an idea are
linked to it, both when you file a reel and when the idea changes. See
[docs/ideas.md](docs/ideas.md).

> **Status:** early development. The full README, docs and release come in a later phase.

## What you need

- A machine that can run containers: Linux for always-on use, or macOS/Windows to try it out.
- A Telegram bot token: message [@BotFather](https://t.me/BotFather) and send `/newbot`.
- A Claude credential. Either:
  - `CLAUDE_CODE_OAUTH_TOKEN`, from `claude setup-token`. It uses your Claude plan, and
    usage counts against that plan's limits. Check Anthropic's current terms for using a
    subscription with the Agent SDK.
  - `ANTHROPIC_API_KEY`, billed per use to your API account.

  Set only one; reel-digest refuses to start with both.
- A transcription key. The default is the [Groq](https://console.groq.com) free tier.
  `TRANSCRIBE_PROVIDER=local` runs Whisper on your machine instead.

## Quick start (compose)

```sh
git clone https://github.com/OWNER/reel-digest.git && cd reel-digest
cp .env.example .env && chmod 600 .env
```

Fill in `.env`. Values go without quotes, and comments go on their own lines.

1. Set the Claude credential, `TELEGRAM_BOT_TOKEN`, `TRANSCRIBE_API_KEY` and `TZ`.
2. Find your Telegram user ID: run the command below, send your bot any message, then
   press Ctrl+C.

   ```sh
   docker compose run --rm reel-digest bot --setup
   ```
3. Put that ID in `ALLOWED_TELEGRAM_USER_IDS`.

Then start it:

```sh
docker compose up -d --build                         # Podman: podman compose ...
docker compose logs -f                               # wait for "bot @yourbot running"
docker compose exec reel-digest verify-isolation.sh
```

Send your bot a reel link. Anything you send within the next minute is a hint for that
reel, for example "book rec" or "for the homelab". Any other message is a question about
your notes.

**Make it yours.** On first run, reel-digest creates the context repo with an example
`profile.md` and `categories.yaml`. Replace `profile.md` with your own projects and
goals: the action items are only as good as this file.

For an always-on Linux host, run it as a dedicated user with rootless Podman, Quadlet and
the firewall rules: see **[docs/deploy.md](docs/deploy.md)**. To sync your notes to a
private git repo you can clone anywhere, see [docs/notes-remote.md](docs/notes-remote.md).
To find out why each layer exists, see [docs/security.md](docs/security.md).

## Bot commands

| | |
|---|---|
| reel link or video file | File it. Text sent with it or within 60 s is a hint. |
| any other text | A question about your notes and ideas. Follow-ups work for 30 minutes. |
| `/idea <text>` | Add to the idea it's about, or start a new one. `/idea name: text` picks the idea |
| `/idea` | Idea mode: text and voice notes until you go quiet (2 min) are saved as one |
| voice note | Buttons: save it as an idea, or ask it as a question |
| `/ideas [name]` | All ideas, or one in detail |
| `/idea status <name> <status>` | raw, exploring, building, shelved or done |
| `/recent [n]` | Last filed reels |
| `/categories` | Categories with counts |
| `/summary <category>` | That category's action list |
| `/move <shortcode> <category>` | Recategorise a note |
| `/undo` | Revert the last filing, move or idea change |
| `/status` | Queue, usage, and the last error |
| `/help [reels\|ideas\|notes]` | What the bot can do |
| `/whoami` | Your numeric Telegram user ID |

## Without a container (development)

Needs Python 3.11+, [uv](https://docs.astral.sh/uv/), git, and `ffmpeg`/`ffprobe` on
`PATH`.

```sh
uv sync
uv run reel-digest config --check ingest claude telegram
uv run reel-digest ingest "https://www.instagram.com/reel/<shortcode>/"   # job folder only
uv run reel-digest file "https://www.instagram.com/reel/<shortcode>/"     # ingest + file
uv run reel-digest ask "what have I saved about security?"
uv run reel-digest bot
```

To update yt-dlp when Instagram downloads start failing, run
`uv lock --upgrade-package yt-dlp && uv sync`. In the container, rebuild with
`--build-arg UPGRADE_YTDLP=1`.

### Tests and lint

```sh
uv run ruff check . && uv run ruff format --check .
uv run pytest
```

**For personal use only.** Downloading content may conflict with Instagram's terms; you
are responsible for how you use this tool. It never re-publishes downloaded media.
