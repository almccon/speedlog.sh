#!/bin/bash
# speedlog-linux.sh — Linux variant of speedlog.sh
# Records the same CSV columns as speedlog.sh; outputs are compatible with plotscript.
#
# Linux (tested on Mint). Run from user crontab (crontab -e) — no root needed
# since `iw` works without it on most distros. Requires: librespeed-cli, jq, iw, ip.
#
# librespeed-cli: download binary from https://github.com/librespeed/speedtest-cli/releases
# jq:             apt install jq
# iw:             apt install iw  (usually pre-installed)
#
# Note: noise floor is not logged on Linux (iw survey dump is unreliable
# without root and varies by driver); that column will always be empty.

LOG="$HOME/Dropbox/speedlog/$(hostname -s).csv"

mkdir -p "$(dirname "$LOG")"
if [ ! -s "$LOG" ]; then
  echo "timestamp,link,iface,ssid,bssid,rssi_dbm,noise_dbm,channel,tx_rate_mbps,ping_ms,jitter_ms,packet_loss_pct,down_mbps,up_mbps,server,isp,result_url" > "$LOG"
fi

TS=$(date +%Y-%m-%dT%H:%M:%S%z)

# Which interface carries the default IPv4 route?
IFACE=$(ip -4 route show default | awk '/default/{print $5; exit}')

SSID= BSSID= RSSI= NOISE= CHAN= TXRATE=
if [ -z "$IFACE" ]; then
  LINK=none
elif [ -e "/sys/class/net/$IFACE/phy80211" ]; then
  LINK=wifi
  LINKINFO=$(iw dev "$IFACE" link 2>/dev/null)
  DEVINFO=$(iw dev "$IFACE" info 2>/dev/null)
  SSID=$(echo "$DEVINFO"   | awk '/^\tssid/{sub(/^\tssid[[:space:]]+/,""); print; exit}')
  BSSID=$(echo "$LINKINFO" | awk '/Connected to/{print $3}')
  RSSI=$(echo "$LINKINFO"  | awk '/signal:/{print $2}')
  CHAN=$(echo "$DEVINFO"   | awk '/channel/{
    ch=$2; freq=$3; gsub(/[^0-9]/,"",freq); w=$6
    printf "%s%s/%s", (freq+0>4000?"5g":"2g"), ch, w; exit}')
  TXRATE=$(echo "$LINKINFO"| awk '/tx bitrate:/{print $3}')
else
  LINK=wired
fi

# Run the test. Failures are logged too: drop-outs are useful evidence.
if [ "$LINK" = none ]; then
  RES=',,,,,"FAILED",,'
else
  TMPFILE=$(mktemp)
  R=$(librespeed-cli --json --share 2>"$TMPFILE")
  EXIT=$?
  rm -f "$TMPFILE"
  if [ $EXIT -eq 0 ]; then
    RES=$(echo "$R" | jq -r '[
        .[0].ping, .[0].jitter, "",
        (.[0].download * 100 | round / 100),
        (.[0].upload   * 100 | round / 100),
        .[0].server.name, "", .[0].share
      ] | @csv')
  else
    RES=',,,,,"FAILED",,'
  fi
fi

ROW=$(printf '%s,%s,%s,"%s",%s,%s,%s,"%s",%s,%s\n' \
  "$TS" "$LINK" "$IFACE" "$SSID" "$BSSID" "$RSSI" "$NOISE" "$CHAN" "$TXRATE" "$RES")
for i in 1 2 3 4 5; do
  echo "$ROW" >> "$LOG" && break
  sleep 2
done
