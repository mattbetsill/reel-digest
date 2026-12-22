# Contributing to reel-digest

Thanks for helping. reel-digest is a small, self-hosted tool, so the bar is: keep it simple,
keep it safe to run on someone's home server, and keep it working for people who aren't
developers.

## Set up

You need Python 3.11+, [uv](https://docs.astral.sh/uv/), git, and `ffmpeg`/`ffprobe` on
`PATH`.

```sh
git clone https://github.com/mattbetsill/reel-digest.git && cd reel-digest
uv sync
uv run pytest
```

The tests use fakes for Claude, Telegram, yt-dlp and transcription. They need no keys, no
network and no money, and they must stay that way.

Before you push:

```sh
uv run ruff format . && uv run ruff check . && uv run pytest
```

CI runs the same checks on Python 3.11 and 3.13, lints the shell scripts, checks the
nftables syntax, and builds the image.

## Pull requests

- **One behaviour change per pull request,** with a test that fails without it.
- **Say how you tested it.** For changes to prompts or agent behaviour, unit tests aren't
  enough: run a real filing (`uv run reel-digest file <url> --keep-job`) against a scratch
  notes repo and describe the result.
- **Update the docs** when you change behaviour, commands or configuration: the README's
  tables, `.env.example`, and `docs/`.
- **Every new setting** goes in `config.py` (validated at startup), `.env.example` and the
  README's configuration table. Nothing may depend on one person's machine, network or
  accounts: no hard-coded paths, hosts or IDs.
- **No personal data in fixtures.** Use made-up reels, creators and IDs.

## How the code is organised

Everything lives in `src/reel_digest/`:

| Module | What it does |
|---|---|
| `bot.py` | Thin Telegram adapter: allowlist, handlers, buttons, `--setup` mode |
| `service.py` | Platform-neutral logic: hint windows, idea mode, commands, replies. Imports nothing from Telegram, so other chat platforms can reuse it |
| `jobs.py` | Durable SQLite queue and the single worker thread; daily cap; pauses on usage limits |
| `ingest.py`, `media.py`, `links.py` | Download with yt-dlp, extract audio and frames with ffmpeg, parse Instagram, YouTube and TikTok links |
| `posts.py` | Photo posts and carousels: finding and saving the slides |
| `transcribe.py`, `usage.py` | Whisper providers (OpenAI-compatible or local) and their rate limits |
| `file.py` | The filing agent: tool lists, the tool guard (`tool_refusal`, `guard_hook`), result schema, and `file_job` |
| `ask.py` | The read-only question agent |
| `ideas.py`, `idea_agent.py` | Idea pages, the verbatim log, the index, and the idea agent |
| `repo.py` | The notes repo: bootstrap, path guards, commits, `/undo`, sync with a remote |
| `vault.py` | The notes' layout: unique names, tags in use, the Obsidian dashboard, and the upgrade from older layouts |
| `config.py` | Every setting, validation, and secret redaction |
| `cli.py` | The `reel-digest` command |
| `prompts/*.md` | The agents' only instructions |

## Security-sensitive areas

reel-digest hands strangers' content to an AI agent, so some changes need extra care. Read
[docs/security.md](docs/security.md) first if you touch any of these:

- **The tool guard** (`tool_refusal`, `guard_hook`, `idea_refusal`) and the tool lists.
  Any change needs a test, including against the injection fixture in
  `tests/fixtures/job_injection`.
- **What the agent can read or write**, and which tools it gets. Adding a tool such as a
  shell or web fetch is a design change: open an issue first.
- **Secrets:** they must never reach logs, error messages, notes or the image.
- **The container and firewall** (`Containerfile`, `compose.yaml`, `deploy/`,
  `scripts/verify-isolation.sh`).

Found a vulnerability? Don't open an issue; see [SECURITY.md](SECURITY.md).

## Design rules worth knowing

- The service, not the agent, runs git. A failed filing discards the agent's changes.
- The agent loads no host settings, memory, plugins or `CLAUDE.md`: its prompts in
  `prompts/` are its only instructions.
- User-facing text (bot replies, docs, errors) is plain and short, and says what to do next.
