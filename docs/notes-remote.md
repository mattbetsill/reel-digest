# Syncing your notes to a private git remote

Your notes are a git repo on the machine that runs reel-digest. With
`CONTEXT_GIT_REMOTE` set, reel-digest keeps a copy in sync with a remote, such as a
private GitHub repo. That copy is somewhere you can:

- clone the notes onto any machine, or browse them on GitHub;
- point Claude Code or a claude.ai Project at all of them;
- keep a backup if the server dies.

## How it behaves

- **After every commit** (a filing, `/move`, `/undo`, or your outside edits), reel-digest
  pushes to the remote's `main` branch (`CONTEXT_GIT_BRANCH`).
- **Before every change, and before answering a question,** it pulls first:
  - If only the remote changed, it fast-forwards.
  - If both sides changed, it replays its own commits on top of yours (a rebase).
  - If the same lines changed on both sides, it keeps its local copy, and `/status`
    shows `Notes sync: FAILING`. Resolve it by hand: see the section on conflicts below.
- **Sync never blocks filing.** If the remote is unreachable, reel-digest files locally,
  shows the error in `/status`, and catches up on the next successful push.

Edit `profile.md` and `categories.yaml` wherever you like and push; reel-digest picks the
changes up before the next filing. Don't edit notes while the same reel is being
re-filed, or you may hit a conflict.

## Setup with GitHub and a deploy key

A deploy key is an SSH key that unlocks one repository only. If it ever leaked, nothing
else in your account is exposed.

1. **Create an empty private repo** on GitHub, for example `reel-notes`. Add no README,
   so the first push doesn't conflict.
2. **Create the key on the machine that runs reel-digest,** next to `compose.yaml`, so
   the private half never leaves it:

   ```sh
   mkdir -p secrets && chmod 700 secrets
   ssh-keygen -t ed25519 -N "" -C "reel-digest notes" -f secrets/notes_deploy_key
   cat secrets/notes_deploy_key.pub
   ```

   With the default image user (10001), the container must be able to read the key:
   `sudo chown 10001:10001 secrets/notes_deploy_key`. With the host-folder override, which
   runs as your user, your own ownership is right.
3. **Add the public key to the repo:** **Settings → Deploy keys → Add deploy key**, paste
   the `.pub` line, and tick **Allow write access**.
4. **Mount the key and configure the remote.** In `compose.override.yaml`, uncomment the
   `secrets:` lines from `deploy/compose.override.example.yaml`. Then add to `.env`:

   ```
   CONTEXT_GIT_REMOTE=git@github.com:OWNER/reel-notes.git
   CONTEXT_GIT_SSH_KEY=/run/secrets/notes_deploy_key
   ```
5. **Restart:** `docker compose up -d --build`. On start, reel-digest pushes the whole
   history. Check that `/status` says `Notes sync: ok`, then look at the repo on GitHub.

The first connection records GitHub's host key in `STATE_DIR/known_hosts`
(trust-on-first-use). To pin it instead, put the lines from
[GitHub's published SSH keys](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/githubs-ssh-key-fingerprints)
in that file before starting.

**Other hosts.** Any git remote works, such as GitLab, Gitea, or a bare repo on another
machine. An HTTPS remote with a token in the URL works too, and the token is redacted
from logs, but a deploy key is safer.

**Quadlet/Podman.** Mount the key with
`Volume=%h/.config/reel-digest/notes_deploy_key:/run/secrets/notes_deploy_key:ro,Z` and
set the same two variables in the env file.

## Resolving a conflict

When `/status` shows a sync failure about a rebase:

1. Stop the bot (`docker compose stop`) so that it doesn't change the repo while you work.
2. On the server, as the owner of the notes folder, use the deploy key:

   ```sh
   export GIT_SSH_COMMAND="ssh -i $PWD/secrets/notes_deploy_key -o IdentitiesOnly=yes"
   git -C data/context pull --rebase origin main
   ```

3. Fix each conflicting file, then `git -C data/context add <file>` and
   `git -C data/context rebase --continue`.
4. Push with `git -C data/context push origin HEAD:main`.
5. Start the bot again (`docker compose start`). `/status` shows `Notes sync: ok` after
   the next push.
