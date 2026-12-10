#!/usr/bin/env bash
# Check that reel-digest's container is isolated. Run it inside the container:
#
#   podman exec reel-digest verify-isolation.sh
#   docker compose exec reel-digest verify-isolation.sh
#
# Targets are detected, not hard-coded: the gateway comes from the routing table and the
# transcription host from TRANSCRIBE_BASE_URL. Exit status is 0 only if every check passes.

set -u

PASS=0
FAIL=0
WARN=0
TIMEOUT="${VERIFY_TIMEOUT:-3}"

pass() { PASS=$((PASS + 1)); printf 'PASS  %s\n' "$*"; }
fail() { FAIL=$((FAIL + 1)); printf 'FAIL  %s\n' "$*"; }
warn() { WARN=$((WARN + 1)); printf 'WARN  %s\n' "$*"; }

# Prints "open", "refused" or "timeout" for a TCP connection attempt.
probe() {
	local host=$1 port=$2 rc
	timeout "$TIMEOUT" bash -c "exec 3<>/dev/tcp/$host/$port" 2>/dev/null
	rc=$?
	if [ $rc -eq 0 ]; then echo open
	elif [ $rc -eq 124 ]; then echo timeout
	else echo refused
	fi
}

# A private address must not accept a connection on any common port.
must_be_unreachable() {
	local label=$1 addr=$2 port result open="" seen=""
	for port in 22 53 80 443; do
		result=$(probe "$addr" "$port")
		[ "$result" = open ] && open="$open $port"
		seen="$seen $port:$result"
	done
	if [ -n "$open" ]; then
		fail "$label $addr is reachable (open:$open)"
	else
		pass "$label $addr unreachable ($seen )"
	fi
}

must_be_reachable() {
	local label=$1 host=$2 port=${3:-443}
	if [ "$(probe "$host" "$port")" = open ]; then
		pass "$label $host:$port reachable"
	else
		fail "$label $host:$port NOT reachable (needed by reel-digest)"
	fi
}

hex_to_ipv4() { # little-endian hex from /proc/net/route
	local h=$1
	printf '%d.%d.%d.%d' "0x${h:6:2}" "0x${h:4:2}" "0x${h:2:2}" "0x${h:0:2}"
}

echo "== reel-digest isolation check =="

# ------------------------------------------------------------------ identity
uid=$(id -u)
if [ "$uid" -ne 0 ]; then pass "running as non-root uid $uid"; else fail "running as root"; fi

cap_eff=$(awk '/^CapEff:/ {print $2}' /proc/self/status)
if [ "$((16#${cap_eff:-0}))" -eq 0 ]; then
	pass "no effective capabilities"
else
	fail "effective capabilities present (CapEff=$cap_eff)"
fi

if touch /usr/.reel-digest-probe 2>/dev/null; then
	rm -f /usr/.reel-digest-probe
	warn "root filesystem is writable (read-only is recommended)"
else
	pass "root filesystem is read-only"
fi

# ------------------------------------------------------------------ filesystem
leaks=""
for d in /home/* /root /Users/* /mnt/c /mnt/host /host; do
	[ -e "$d" ] || continue
	case "$d" in "$HOME" | "$HOME"/*) continue ;; esac
	if [ -r "$d" ] && [ -n "$(ls -A "$d" 2>/dev/null)" ]; then leaks="$leaks $d"; fi
done
if [ -z "$leaks" ]; then pass "no host home directories visible"; else fail "host directories visible:$leaks"; fi

ssh=$(find / \( -path /proc -o -path /sys -o -path /dev \) -prune -o \
	\( -name .ssh -o -name 'id_rsa*' -o -name 'id_ed25519*' -o -name 'id_ecdsa*' \) -print 2>/dev/null | head -5)
if [ -z "$ssh" ]; then pass "no .ssh folders or SSH keys visible"; else fail "SSH material visible: $ssh"; fi

sockets=""
for s in /var/run/docker.sock /run/docker.sock /run/podman/podman.sock /run/user/*/podman/podman.sock; do
	[ -S "$s" ] && sockets="$sockets $s"
done
if [ -z "$sockets" ]; then pass "no container runtime socket mounted"; else fail "runtime socket mounted:$sockets"; fi

mounts=$(awk '$2 ~ /^\/data\// {print $2}' /proc/self/mounts | sort | tr '\n' ' ')
echo "INFO  data mounts: ${mounts:-none}"

# ------------------------------------------------------------------ private networks
gw_hex=$(awk '$2 == "00000000" && $3 != "00000000" {print $3; exit}' /proc/net/route)
if [ -n "$gw_hex" ]; then
	must_be_unreachable "default gateway" "$(hex_to_ipv4 "$gw_hex")"
else
	warn "no IPv4 default gateway found in /proc/net/route"
fi

gw6=$(awk '$1 == "00000000000000000000000000000000" && $2 == "00" && $5 != "00000000000000000000000000000000" {print $5; exit}' /proc/net/ipv6_route 2>/dev/null)
if [ -n "$gw6" ]; then
	echo "INFO  IPv6 default gateway is link-local ($gw6); covered by the fe80::/10 rule"
fi

must_be_unreachable "RFC 1918 sample" 10.0.0.1
must_be_unreachable "RFC 1918 sample" 172.16.0.1
must_be_unreachable "RFC 1918 sample" 192.168.0.1
must_be_unreachable "RFC 1918 sample" 192.168.1.1
must_be_unreachable "CGNAT/Tailscale sample" 100.100.100.100
must_be_unreachable "link-local/metadata sample" 169.254.169.254
if [ -e /proc/net/if_inet6 ] && grep -qv '^00000000000000000000000000000001' /proc/net/if_inet6; then
	must_be_unreachable "IPv6 ULA sample" fd00::1
fi

# ------------------------------------------------------------------ what it needs
must_be_reachable "Telegram API" api.telegram.org
must_be_reachable "Anthropic API" api.anthropic.com
if [ "${TRANSCRIBE_PROVIDER:-groq}" != local ]; then
	base=${TRANSCRIBE_BASE_URL:-https://api.groq.com/openai/v1}
	host=${base#*://}
	host=${host%%/*}
	port=443
	case "$host" in *:*) port=${host##*:}; host=${host%%:*} ;; esac
	must_be_reachable "transcription API" "$host" "$port"
fi

echo
echo "== $PASS passed, $FAIL failed, $WARN warnings =="
[ "$FAIL" -eq 0 ]
