# Security policy

reel-digest gives an AI agent content from strangers, and many people run it on a home
server, so security reports are very welcome.

## Reporting a vulnerability

Please report privately through GitHub: on this repository, go to **Security > Report a
vulnerability** (a private security advisory). Don't open a public issue or pull request
for a vulnerability.

Include what you found, how to reproduce it, and what an attacker could do with it. You
should get a first reply within a week.

## In scope

- Ways for reel content (speech, captions, on-screen text) to make the agent read or write
  outside its allowed paths, use tools it shouldn't have, or leak notes or secrets.
- Ways for someone not on the Telegram allowlist to make the bot act.
- Secrets reaching logs, error messages, notes or the image.
- Gaps in the container or firewall setup described in [docs/security.md](docs/security.md).

## Out of scope

- Misleading content in notes. A reel can say false things; the notes flag claims they
  couldn't check, and you should read action items before acting on them.
- Problems that need someone who already controls your Telegram account or your server.
- Vulnerabilities in dependencies with no reel-digest-specific impact: report those
  upstream.

## Supported versions

Only the latest commit on `main` is supported. Update with `git pull` and a rebuild.
