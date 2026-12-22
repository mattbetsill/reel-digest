# reel-digest

A self-hosted agent for the posts you save. You share an Instagram reel or carousel, a
YouTube video or a TikTok to your Telegram bot. reel-digest downloads it, transcribes it, and has Claude write a note: what the reel says, which
claims hold up, and what you could do with it, given your own projects. Each note is filed
into a category of a git-backed "context repo", and the category summaries keep a ranked
action list. Message the bot a question ("what was that reel last week about a coding
tool?") and it answers from your notes.

It also keeps your own project ideas. Send `/idea` with a thought, or talk an idea through
in several messages and voice notes, and it keeps one page per idea: pitch, features,
decisions, open questions, and every word you said. Reels that would help an idea are
linked to it, both when you file a reel and when the idea changes. See
[docs/ideas.md](docs/ideas.md).

Your notes are plain Markdown in a git repo you own. Open them in any editor or Obsidian,
sync them to a private remote, or point other AI tools at them.

## How it works

1. **Ingest.** yt-dlp downloads the video (or you send the file). ffmpeg extracts the audio
   and a handful of frames. The transcript comes from the video's own captions when it has
   them; otherwise the audio is transcribed with Whisper, through Groq's free tier by default.
   Photo posts and carousels (Instagram and TikTok) are saved as images, every slide.
2. **File.** A Claude agent (built on the
   [Claude Agent SDK](https://code.claude.com/docs/en/agent-sdk/overview)) reads the
   transcript, caption, frames and your `profile.md`. It picks or creates a category,
   writes the note, checks the reel's claims with web search, updates the category
   summary and action list, and links the reel to any of your ideas it helps.
3. **Commit.** reel-digest, not the agent, commits every change to the context repo, so
   `/undo` can revert any filing.
4. **Ask.** Questions go to a read-only agent that answers from your notes and cites them.

A queue keeps jobs durable across restarts, and the agent runs inside a locked-down tool
guard, container and firewall. See [Security in brief](#security-in-brief).

## What you need

- A machine that can run containers: Linux for always-on use, or macOS/Windows to try it out.
- A Telegram bot token: message [@BotFather](https://t.me/BotFather) and send `/newbot`.
- An Anthropic API key (`ANTHROPIC_API_KEY`), created in the
  [Claude Console](https://console.anthropic.com). It is billed per use to your API
  account. See [Costs and limits](#costs-and-limits).
- A transcription key. The default is the [Groq](https://console.groq.com) free tier.
  `TRANSCRIBE_PROVIDER=local` runs Whisper on your machine instead.

## Quick start (compose)

```sh
git clone https://github.com/mattbetsill/reel-digest.git && cd reel-digest
cp .env.example .env && chmod 600 .env
```

Fill in `.env`. Values go without quotes, and comments go on their own lines.

1. Set `ANTHROPIC_API_KEY`, `TELEGRAM_BOT_TOKEN`, `TRANSCRIBE_API_KEY` and `TZ`.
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

Send your bot a link to a reel, a YouTube video (Shorts included) or a TikTok. Anything you send within the next minute is a hint for that
reel, for example "book rec" or "for the homelab". Any other message is a question about
your notes. Send `/help` to see everything it can do.

**Make it yours.** On first run, reel-digest creates the context repo with an example
`profile.md` and `categories.yaml`. Replace `profile.md` with your own projects and
goals: the action items are only as good as this file.

For an always-on Linux host, run it as a dedicated user with rootless Podman, Quadlet and
the firewall rules: see **[docs/deploy.md](docs/deploy.md)**. To sync your notes to a
private git repo you can clone anywhere, see [docs/notes-remote.md](docs/notes-remote.md).

## Bot commands

| | |
|---|---|
| Instagram, YouTube or TikTok link, or a video file | File it. Text sent with it or within 60 s is a hint. |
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

## Your notes

```
context/
  profile.md              your projects and goals (you edit this; the agent only reads it)
  categories.yaml         optional seed categories and extra fields per category
  index.md                categories with descriptions and counts
  log.md                  one line per filed reel, newest first
  reels.base              a filterable table of all notes, for Obsidian
  <category>/
    <category>.md         what's been collected, plus a ranked action list
    <slug>.md             one note per reel
  ideas/
    _index.md             your ideas with status and pitch
    <slug>.md             one page per idea
  inbox/                  reels that couldn't be analysed
```

Each note has frontmatter (title, URL, source, creator, dates, tags, verdict) and sections for the
idea, key points, claims checked with sources, actions, links to your ideas, and the full
transcript. You can edit notes by hand: reel-digest commits outside edits as `manual: …`
before its next change.

**Obsidian.** Open the folder (or a clone of its remote) as a vault. Notes link to each
other, so the graph shows how categories, notes and ideas connect, and `reels.base` lists
every note by category, source or verdict. The table is yours to change or delete.

**Upgrading from v0.1.0.** On its first start, reel-digest renames existing notes to this
layout (no dates in file names, `_summary.md` becomes `<category>.md`) and updates every
link, in one commit. If any link would break, it leaves the notes as they were and logs
why. `/undo` can't revert filings from before that commit.

## Configuration

Everything is set in `.env` (or the env file Quadlet reads) and validated at startup;
`reel-digest config` shows the effective values, with secrets shown only as set or unset.
`.env.example` has the same list with comments.

| Variable | Default | What it does |
|---|---|---|
| **Claude** | | |
| `ANTHROPIC_API_KEY` | (required) | Your Anthropic API key |
| `FILE_MODEL` | `sonnet` | Model for filing reels and saving ideas (alias, not a dated ID) |
| `ASK_MODEL` | `sonnet` | Model for answering questions |
| `FILE_MAX_TURNS` | `60` | Turn limit per filing; if hit, a minimal note goes to `inbox/` |
| `FILE_TIMEOUT_S` | `900` | Time limit per filing |
| **Telegram** | | |
| `TELEGRAM_BOT_TOKEN` | (required) | From @BotFather |
| `ALLOWED_TELEGRAM_USER_IDS` | (required) | Comma-separated numeric user IDs; everyone else is ignored |
| **Transcription** | | |
| `TRANSCRIBE_PROVIDER` | `groq` | `groq`, `openai` (any OpenAI-compatible endpoint) or `local` |
| `TRANSCRIBE_API_KEY` | | Key for `groq` or `openai` |
| `TRANSCRIBE_BASE_URL` | Groq's endpoint | Endpoint for `openai` |
| `TRANSCRIBE_MODEL` | `whisper-large-v3` | Model name at the provider |
| `TRANSCRIBE_MAX_REQUESTS_PER_MIN` | `20` | Limits matching Groq's free tier. Past one, reels are filed from caption and frames only |
| `TRANSCRIBE_MAX_REQUESTS_PER_DAY` | `2000` | |
| `TRANSCRIBE_MAX_AUDIO_S_PER_HOUR` | `7200` | |
| `TRANSCRIBE_MAX_AUDIO_S_PER_DAY` | `28800` | |
| `TRANSCRIBE_MAX_FILE_MB` | `25` | Larger audio is filed without a transcript |
| `LOCAL_WHISPER_MODEL` | `small` | For `local`: faster-whisper model (install with `uv sync --extra local`) |
| `LOCAL_WHISPER_DEVICE` | `auto` | `auto`, `cpu` or `cuda` |
| `LOCAL_WHISPER_COMPUTE_TYPE` | `int8` | faster-whisper compute type |
| **Paths** (the container sets these; leave them unset there) | | |
| `CONTEXT_DIR` | `$XDG_DATA_HOME/reel-digest/context` | The notes repo. Keep it outside the code repo |
| `JOBS_DIR` | `$XDG_CACHE_HOME/reel-digest/jobs` | Per-reel working folders |
| `STATE_DIR` | `$XDG_STATE_HOME/reel-digest` | Queue database and the agent's empty config folder |
| **Notes repo** | | |
| `CONTEXT_GIT_NAME` | `reel-digest` | Commit author name |
| `CONTEXT_GIT_EMAIL` | `reel-digest@localhost` | Commit author email |
| `CONTEXT_GIT_REMOTE` | | Optional private remote to push to and pull from ([docs/notes-remote.md](docs/notes-remote.md)) |
| `CONTEXT_GIT_BRANCH` | `main` | Branch on the remote |
| `CONTEXT_GIT_SSH_KEY` | | Deploy key for an SSH remote |
| **Ingest** | | |
| `YTDLP_COOKIES_FILE` | | Cookies for videos that need a login. Use a throwaway account |
| `MAX_DURATION_S` | `600` | Longer videos are refused |
| `MAX_FRAMES` | `12` | Frames given to the agent per video. Carousel slides are always all read |
| **Behaviour** | | |
| `HINT_WINDOW_S` | `60` | How long after a reel a message counts as its hint |
| `IDEA_WINDOW_S` | `120` | How long idea mode waits after your last message |
| `REPLY_MAX_ACTIONS` | `3` | Action items in a filing reply; `0` turns them off |
| `DAILY_REEL_CAP` | `40` | Reels filed per day; the rest wait for tomorrow |
| `TZ` | `UTC` | Your timezone, for filed dates and "last week" in questions |
| `CONTAINER_DNS` | `1.1.1.1` | Compose only: the container's DNS server |

## Costs and limits

- **Claude.** Billed per token to your API account. Each filed reel is one agent run
  (reading the transcript and frames, a few web searches, and writing several files);
  each question and each idea message is a shorter one. The log line for every filing
  shows its cost (`cost_usd=…`), so check your first few. To keep spending bounded, set a
  monthly limit in the Claude Console and lower `DAILY_REEL_CAP`. Choosing a smaller model
  in `FILE_MODEL` or `ASK_MODEL` costs less, at some loss of quality.
- **Transcription.** Groq's free tier covers personal use comfortably, and the defaults
  above keep reel-digest under its limits. If a limit is reached, reels are still filed,
  from the caption and frames only (`transcript: none: …` in the note).
  `TRANSCRIBE_PROVIDER=local` costs nothing but CPU time.
- **Usage limits.** If Claude reports a rate or usage limit, the queue pauses until the
  limit resets, tells you in Telegram, and carries on by itself. Nothing is lost; `/status`
  shows when it will resume.
- **Machine.** Compose caps the container at 2 GB of RAM. Notes take a few KB each; job
  folders (video, audio, frames) are deleted after filing.

## Security in brief

reel-digest feeds strangers' content (speech, captions, on-screen text) to an agent that
can read, write and search, so it assumes prompt injection will eventually succeed and
limits what a hijacked agent could do:

- **Tool guard:** the filing agent can read only the notes repo and the current job, write
  only inside the notes repo (never `profile.md`, `categories.yaml` or `.git/`), and has no
  shell or web fetch. The question agent is read-only with no web access.
- **Container:** non-root, no capabilities, read-only root filesystem, and only the three
  data folders mounted. No home directory, SSH keys or container socket.
- **Firewall:** the container can reach the public internet only, not your LAN, router,
  Tailscale or cloud metadata. `verify-isolation.sh` checks it.
- **Secrets:** in a mode-600 env file, never in the image or git, and redacted from logs.
- **Allowlist:** the bot ignores everyone except the Telegram user IDs you list.

Details, and what this doesn't protect against, are in [docs/security.md](docs/security.md).

## Troubleshooting

**`Conflict: terminated by other getUpdates request`.** Two copies of the bot are polling
the same token, for example one on a laptop and one on a server. Stop one. Use
`reel-digest ask` or `reel-digest file` for local testing; they don't touch Telegram.

**The bot doesn't reply.** Check the logs. `ignored message from user id …` means that ID
isn't in `ALLOWED_TELEGRAM_USER_IDS`; send `/whoami` from the account you want, or run
`bot --setup` again.

**Downloads fail** ("empty media response", "login required", "Sign in to confirm you're
not a bot"). The platforms change often; one retry often works. If it keeps failing, update yt-dlp: rebuild with
`docker compose build --build-arg UPGRADE_YTDLP=1 && docker compose up -d`, or pull the
latest reel-digest, whose lock file is kept current. Videos that need a login need
`YTDLP_COOKIES_FILE` from a throwaway account. TikTok blocks some networks altogether; send
the video file instead. Live streams aren't supported.

**Startup errors about `.env` values.** Docker and Podman read env files literally: no
quotes around values, and no comments after a value on the same line
(`KEY=value  # note` makes the comment part of the value).

**"Claude usage limit reached".** The queue is paused until the limit resets and resumes
by itself. If you hit this often, lower `DAILY_REEL_CAP` or raise the limit in the
Console.

**A reel landed in `inbox/`.** The agent couldn't finish it (too long, no speech and no
useful frames, or a time or turn limit). Send the link again with a hint, or raise
`FILE_TIMEOUT_S` / `FILE_MAX_TURNS`.

**`verify-isolation.sh` says the LAN is reachable.** The firewall isn't loaded, or you're on
Docker Desktop, whose VM bypasses host rules. See [docs/deploy.md](docs/deploy.md#firewall-with-docker).

**Notes don't reach the remote.** See the troubleshooting section of
[docs/notes-remote.md](docs/notes-remote.md). Pushing is best-effort and never blocks filing.

## Without a container (development)

Needs Python 3.11+, [uv](https://docs.astral.sh/uv/), git, and `ffmpeg`/`ffprobe` on
`PATH`.

```sh
uv sync
uv run reel-digest config --check ingest claude telegram
uv run reel-digest ingest "https://www.instagram.com/reel/<shortcode>/"   # job folder only
uv run reel-digest file "https://www.instagram.com/reel/<shortcode>/"     # ingest + file
uv run reel-digest ask "what have I saved about security?"
uv run reel-digest idea "an app that ..."
uv run reel-digest bot
```

To update yt-dlp when downloads start failing, run
`uv lock --upgrade-package yt-dlp && uv sync`.

### Tests and lint

```sh
uv run ruff check . && uv run ruff format --check .
uv run pytest
```

The tests use fakes for Claude, Telegram and the network, so they run offline and cost
nothing. See [CONTRIBUTING.md](CONTRIBUTING.md) before opening a pull request.

## License and use

MIT, see [LICENSE](LICENSE).

**For personal use only.** Downloading content may conflict with the platforms' terms; you
are responsible for how you use this tool. It never re-publishes downloaded media.
