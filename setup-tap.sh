#!/bin/sh
# Create a host-only link for one Canonical guest. Never adopt an existing link.
set -eu
if [ "$(id -u)" != 0 ] || [ "$#" != 1 ]; then
    echo 'Usage: sudo sh setup-tap.sh PROVIDER_USER' >&2
    exit 1
fi
uid=$(id -u -- "$1")
tap=magic-tap0
if ip link show dev "$tap" >/dev/null 2>&1; then
    echo "$tap already exists. Inspect it before configuring another slot." >&2
    exit 1
fi
routes=$(ip -4 route show table all root 172.16.0.0/30)
covering=$(ip -4 route show table all match 172.16.0.0/30)
while IFS= read -r route; do
    case "$route" in
        ''|default\ *) ;;
        *) routes=$route ;;
    esac
done <<EOF
$covering
EOF
if [ -n "$routes" ]; then
    echo '172.16.0.0/30 is already in use. Configure a separate TAP network manually.' >&2
    exit 1
fi
ip tuntap add dev "$tap" mode tap user "$uid"
trap 'ip tuntap del dev "$tap" mode tap' EXIT
ip addr add 172.16.0.1/30 dev "$tap"
ip link set dev "$tap" up
trap - EXIT
