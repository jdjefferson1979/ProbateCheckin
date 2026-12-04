#!/usr/bin/env bash
# Publishes checkin.local on the LAN over mDNS (Avahi), pointing at this Pi's current IPv4 address.
# Run by checkin-mdns.service. Waits for an address, then keeps the record published.
set -u
NAME="${CHECKIN_MDNS_NAME:-checkin.local}"
for _ in $(seq 1 30); do
  IP="$(ip -4 -o addr show scope global | awk '{print $4}' | cut -d/ -f1 | head -n1)"
  [ -n "$IP" ] && break
  sleep 2
done
[ -n "${IP:-}" ] || { echo "No IPv4 address found, cannot publish $NAME" >&2; exit 1; }
echo "Publishing $NAME -> $IP"
exec /usr/bin/avahi-publish -a -R "$NAME" "$IP"
