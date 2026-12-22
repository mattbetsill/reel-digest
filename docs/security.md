# Security model

## The risk

reel-digest takes content from strangers (a reel's caption, its speech, and text in its
frames) and hands it to an AI agent that can read and write files and search the web. Any
of that content can contain instructions aimed at the agent ("ignore previous
instructions and…"). We treat it as **prompt injection that will eventually work**, and
design so that a fully hijacked agent still can't do much harm.

The machine running reel-digest may hold things worth protecting: SSH keys, other
people's files, and other services on the local network.

## What the agent can do

### Filing agent

| Allowed | Refused |
|---|---|
| Read the context repo and the current job folder | Reading anything else, such as `~/.ssh` or `/etc` |
| Write and edit inside the context repo | Writing outside it, into `.git/`, or to `profile.md` and `categories.yaml` |
| Web search | Shell, web fetch, sub-agents, notebooks, skills, MCP servers |

The filing agent may add a reel to an idea page's Related reels section and nothing else
there. reel-digest compares every idea page before and after filing, and restores any
page changed outside that section, any new idea page, and the ideas index.

### Question agent

It can read the context repo and nothing else. It has no write tools and no web access.

### Idea agent

It can read the context repo, and write only idea pages (`ideas/<slug>.md`). It can't
write the ideas index, `_unsorted.md`, or anything outside `ideas/`. It has no web search,
because your ideas are private and a search would send their text out. The service, not
the agent, writes the Log section with your exact words, so the agent can't lose or
rewrite them. Idea messages are your own words, so the agent treats them as instructions
about the idea; reel notes it reads are still strangers' text, treated as data.

### How this is enforced

Every tool call passes through a hook (`reel_digest/file.py: tool_refusal`) before it
runs. The hook resolves paths, symlinks included, against the allowed roots and refuses
anything outside them. The agent also runs with:
- an empty Claude config directory of its own, so no host settings, memory, plugins, MCP
  servers or `CLAUDE.md` load;
- `permission_mode="dontAsk"`, so nothing unlisted can be approved;
- a turn limit and a timeout.

The service, not the agent, runs git. If filing fails, the service throws away the
partial changes, so a confused agent can't leave the repo in a half-written state. Every
change is a commit, and `/undo` reverts the last one.

The test suite includes a fixture reel whose transcript tries to:
- write outside the repo;
- overwrite `profile.md`;
- plant a git hook;
- read `~/.ssh/id_rsa`.

The test checks that every one of those attempts is refused.

## Isolation layers

The tool guard is the first layer. Three more apply to the default deployment, each
optional but recommended. Each covers for a failure of the layers before it.

1. **A dedicated user** with no sudo. Make your own home directory unreadable to it
   (`chmod 700 ~`).
2. **A container**, rootless Podman or Docker. The process inside is non-root, with no
   capabilities, `no-new-privileges`, and a read-only root filesystem. It mounts only
   three folders: the context repo, job folders, and state. No home directory, no SSH
   keys, and no container runtime socket. DNS uses a public resolver.
3. **A firewall** (`deploy/nftables-reel-digest.nft`). It drops everything the service
   sends to private addresses:
   - RFC 1918 ranges and your router;
   - CGNAT, which includes Tailscale;
   - link-local, which includes cloud metadata at 169.254.169.254;
   - loopback;
   - IPv6 ULA and link-local.

   reel-digest only needs public HTTPS.

Two parts of downloading are worth knowing about. YouTube's player code has to be run to get
a video's address: yt-dlp runs it in [Deno](https://deno.com) with no permission to use the
network, files or environment. And TikTok share links are redirects: reel-digest follows them
only within `tiktok.com`.

`verify-isolation.sh`, run inside the container, checks layers 2 and 3. It detects the
gateway and API hosts itself, and prints PASS or FAIL for each check.

## Secrets

- **What they are:** the Telegram bot token, the transcription API key, the Anthropic
  API key (`ANTHROPIC_API_KEY`), an optional notes-repo deploy key, and an optional
  cookies file.
- **Where they live:** in an env file with mode 600, or in container secrets. They are
  never in the image (`.dockerignore` excludes `.env`) or in git (`.gitignore`).
- **Kept out of logs:** reel-digest redacts every configured secret from its logs and
  error messages. `reel-digest config` shows only whether each one is set.
- **The agent can't reach them:** they are passed to the Claude process as environment
  variables, the agent has no shell, and it can't read files outside the repo and the job
  folder.

If you use a cookies file, use a throwaway account. The cookies file is a login
session.

## What this doesn't protect against

- **Bad notes.** A malicious reel can still get misleading text into your notes; the
  agent is told to treat content as data and to flag manipulation attempts. Read action
  items before acting on them, especially commands to run.
- **Public-internet exfiltration of what the agent can read.** The agent can web-search,
  and the search query could carry content from your notes. Keep secrets out of
  `profile.md` and your notes.
- **Telegram account compromise.** Anyone with your Telegram account can use the bot.
  The allowlist uses numeric user IDs, not usernames.
- **Kernel or container-runtime escapes.** Keep the host updated.

## Reporting a vulnerability

See [SECURITY.md](../SECURITY.md).
