# Deploying reel-digest

There are two ways to run it:

- **Quadlet with rootless Podman** (recommended for an always-on Linux machine). It runs as
  a dedicated unprivileged user, starts at boot, and logs to the journal.
- **Compose** (Docker or Podman). This is the quickest to try, and works on macOS and
  Windows too.

Both use the same image, and the same isolation applies. [security.md](security.md)
explains why each layer exists.

---

## Quadlet on a Linux host

You need Podman 4.9 or later (`podman --version`), nftables, git, and sudo for the one-time
setup. Ubuntu 24.04, Debian 13 and Fedora 39+ all qualify. The examples use `reel-digest`
as the service user's name; any name works.

Ubuntu 22.04 and the distributions based on it ship Podman 3.4, which is too old for
Quadlet. On those, use [Compose with Docker](#compose-docker-or-podman) and the Docker firewall rules below,
or upgrade the host first.

### 1. Create the service user

```sh
sudo useradd --create-home --shell /bin/bash reel-digest
sudo loginctl enable-linger reel-digest     # keep its services running with nobody logged in
```

Don't add it to `sudo`, `docker` or any admin group. Make your own home directory
unreadable to it, so that SSH keys and other files are out of reach even outside the
container:

```sh
chmod 700 "$HOME"
```

### 2. Build the image as that user

Open a shell as the service user. Use `machinectl`, because `systemctl --user` needs a
real login session, which `sudo -u` doesn't create. On Debian and Ubuntu, install
`systemd-container` first if `machinectl` is missing.

```sh
sudo machinectl shell reel-digest@
```

Everything from here to step 5 runs in that shell.

```sh
git clone https://github.com/mattbetsill/reel-digest.git ~/reel-digest-src
cd ~/reel-digest-src
podman build -t localhost/reel-digest:latest .
```

### 3. Configure

```sh
mkdir -p ~/.config/reel-digest ~/reel-digest/context ~/reel-digest/jobs ~/reel-digest/state
cp .env.example ~/.config/reel-digest/env
chmod 600 ~/.config/reel-digest/env
nano ~/.config/reel-digest/env
```

Fill in at least these, all described in the file:

- `ANTHROPIC_API_KEY`
- `TELEGRAM_BOT_TOKEN`
- `ALLOWED_TELEGRAM_USER_IDS`
- `TRANSCRIBE_API_KEY`
- `TZ`

Write each value without quotes: Podman reads them literally. Leave `CONTEXT_DIR`,
`JOBS_DIR` and `STATE_DIR` unset; the container sets them.

To find your Telegram user ID before the allowlist is filled in, run the bot once in setup
mode, then send it any message:

```sh
podman run --rm -it --env-file ~/.config/reel-digest/env localhost/reel-digest:latest bot --setup
```

**Moving an existing notes repo** from another machine: copy the whole folder, including
`.git`, into `~/reel-digest/context`. For example, from the old machine:

```sh
rsync -a ~/.local/share/reel-digest/context/ reel-digest@NEWHOST:reel-digest/context/
```

Without one, the first run creates a fresh repo with example `profile.md` and
`categories.yaml`. Edit `profile.md`: the better it describes your projects, the better
the action items.

### 4. Install and start the service

```sh
mkdir -p ~/.config/containers/systemd
cp deploy/reel-digest.container ~/.config/containers/systemd/
systemctl --user daemon-reload
systemctl --user start reel-digest
journalctl --user -u reel-digest -f
```

You should see `bot @yourbot running; 1 allowed user(s)`. Quadlet units start at boot
through their `[Install]` section, so `systemctl enable` isn't needed and doesn't work on
them.

Only one copy of the bot may poll a given token. Stop any other copy first, for example
one you ran on a laptop for testing. Otherwise the logs show `Conflict: terminated by
other getUpdates request`.

If your Podman is too old for Quadlet, use `deploy/reel-digest.service` instead and follow
the comments at the top of that file.

### 5. Firewall

From your normal admin account (not the service user), substitute the service user's ID
and install the rules:

```sh
id -u reel-digest                     # e.g. 1001
sudo mkdir -p /etc/nftables.d
sed "s/^define REEL_UID = .*/define REEL_UID = $(id -u reel-digest)/" \
    deploy/nftables-reel-digest.nft | sudo tee /etc/nftables.d/reel-digest.nft >/dev/null
sudo nft -c -f /etc/nftables.d/reel-digest.nft     # syntax check
sudo install -m 644 deploy/reel-digest-firewall.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now reel-digest-firewall
sudo nft list table inet reel_digest
```

The service user can't reach private addresses, including a DNS server on your router.
The container uses a public resolver, so it doesn't need one. For the service user's own
commands, such as `podman build`, the rules allow systemd-resolved's stub at 127.0.0.53,
which Ubuntu, Mint and Fedora use by default. If `podman build` can't resolve names as
that user, check `/etc/resolv.conf`. If it points at a LAN address, switch the host to
systemd-resolved. Or build the image as another user, export it with
`podman save -o /tmp/reel-digest.tar localhost/reel-digest:latest`, and import it as the
service user with `podman load -i /tmp/reel-digest.tar`.

This adds its own table and leaves ufw, firewalld and Docker rules alone. Don't
`include` it from a stock `/etc/nftables.conf`: on Debian-family systems that file starts
with `flush ruleset`, which would wipe the other rules.

### 6. Verify

```sh
sudo machinectl shell reel-digest@ /usr/bin/podman exec reel-digest verify-isolation.sh
```

Every line should say PASS. A FAIL for "default gateway" or a private address means the
firewall isn't loaded, or `REEL_UID` is wrong. Then send the bot a reel.

### Day-to-day

Run these as the service user.

| Task | Command |
|---|---|
| Logs | `journalctl --user -u reel-digest -f` |
| Restart | `systemctl --user restart reel-digest` |
| Status, inside Telegram | `/status` |
| Update reel-digest | `cd ~/reel-digest-src && git pull && podman build -t localhost/reel-digest:latest . && systemctl --user restart reel-digest` |
| Update only yt-dlp (when Instagram downloads start failing) | `podman build --build-arg UPGRADE_YTDLP=1 -t localhost/reel-digest:latest . && systemctl --user restart reel-digest` |
| Back up your notes | `~/reel-digest/context` is a git repo: clone, copy, or push it anywhere |

Your notes are plain Markdown in `~/reel-digest/context`. You can edit them by hand;
reel-digest commits outside edits as `manual: …` before its next change. Don't edit
`profile.md` or `categories.yaml` through the bot; edit them directly.

---

## Compose (Docker or Podman)

```sh
cp .env.example .env && chmod 600 .env     # fill it in
docker compose up -d --build               # or: podman compose up -d --build
docker compose logs -f
docker compose exec reel-digest verify-isolation.sh
```

Data lives in three named volumes (`reel-digest_context`, `_jobs`, `_state`). To work with
your notes on the host, copy them out:

```sh
docker compose cp reel-digest:/data/context ./my-notes
```

**Keeping data in host folders (Linux with Docker).**
`deploy/compose.override.example.yaml` swaps the volumes for `./data/...` folders, and
runs the container as your user ID so that the notes belong to you. The comments at the
top of that file have the steps. Compose picks it up automatically once it's copied to
`compose.override.yaml`.

**Updating.** Pull and rebuild; your data stays in the volumes or host folders:

```sh
git pull && docker compose up -d --build && docker compose logs --tail 20
```

When Instagram downloads start failing between releases, rebuild with the newest yt-dlp:
`docker compose build --build-arg UPGRADE_YTDLP=1 && docker compose up -d`.

**Running on an always-on Docker host.** The container uses `restart: unless-stopped`, so
it comes back after a crash and whenever Docker starts at boot (`systemctl is-enabled
docker` should say `enabled`). `docker compose stop` stops it until you start it again.

### Firewall with Docker

`compose.yaml` names its bridge `br-reel-digest`, and the `forward` and `input` chains in
`deploy/nftables-reel-digest.nft` match that name. Load the file as in step 5; `REEL_UID`
doesn't matter for Docker.

If you'd rather use iptables and Docker's `DOCKER-USER` chain:

```sh
for net in 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 100.64.0.0/10 169.254.0.0/16; do
  sudo iptables -I DOCKER-USER -i br-reel-digest -d "$net" -j DROP
done
sudo iptables -I INPUT -i br-reel-digest -j DROP           # the Docker host itself
sudo ip6tables -I DOCKER-USER -i br-reel-digest -d fc00::/7 -j DROP
sudo ip6tables -I INPUT -i br-reel-digest -j DROP
```

To keep these rules across reboots, use your distribution's iptables-persistent or
netfilter-persistent package.

Docker Desktop (macOS, Windows) runs containers in a VM that these rules can't reach.
It's fine for trying reel-digest out, but `verify-isolation.sh` will report the LAN as
reachable there. Use a Linux host for an always-on deployment.
