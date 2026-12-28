#!/bin/sh
# Watchdog for pure-protocol JD login web service and /jdlogin reverse proxy mount.
# Designed to run via Qinglong scheduled cron (every 2 minutes) or container boot.

ROOT=/ql/data/jd_login_web
WLOG="$ROOT/watchdog.log"
SLOG="$ROOT/server.log"

# Prevent overlapping concurrent runs (cron + manual / overlapping ticks)
if command -v flock >/dev/null 2>&1; then
  exec 9>/tmp/jdlogin_watchdog.lock
  flock -n 9 2>/dev/null || exit 0
fi

trim_log() {
  f="$1"
  if [ -f "$f" ]; then
    sz=$(wc -c < "$f" 2>/dev/null || echo 0)
    if [ "$sz" -gt 2097152 ] 2>/dev/null; then
      tail -c 524288 "$f" > "$f.tmp" 2>/dev/null && mv "$f.tmp" "$f"
    fi
  fi
}

trim_log "$WLOG"
trim_log "$SLOG"

# 1. Keep Python service alive on 127.0.0.1:18992
healthy=0
code=$(curl -s -m 4 -o /dev/null -w '%{http_code}' http://127.0.0.1:18992/api/ping 2>/dev/null)
if [ "$code" = "200" ]; then
  healthy=1
fi

if [ "$healthy" -eq 0 ]; then
  # kill any stale server processes that are not answering /api/ping
  for p in $(pgrep -f "jdlogin_server.py" 2>/dev/null); do
    # avoid killing self (watchdog.sh command line contains no jdlogin_server.py except inside this script)
    if [ "$p" != "$$" ]; then
      kill -9 "$p" 2>/dev/null
    fi
  done
  sleep 1
  cd "$ROOT" || exit 1
  (
    unset http_proxy https_proxy HTTP_PROXY HTTPS_PROXY all_proxy ALL_PROXY
    export PYTHONUNBUFFERED=1
    nohup setsid python3 "$ROOT/jdlogin_server.py" >> "$SLOG" 2>&1 < /dev/null &
  )
  sleep 3
  echo "$(date -u +%FT%TZ) started jdlogin_server.py (was unhealthy, http=$code)" >> "$WLOG"
fi

# 2. Ensure /jdlogin reverse proxy mount exists in Qinglong express.js
python3 "$ROOT/apply_proxy_patch.py" >> "$WLOG" 2>&1
rc=$?
if [ "$rc" -eq 10 ]; then
  echo "$(date -u +%FT%TZ) express.js changed -> pm2 restart qinglong" >> "$WLOG"
  pm2 restart qinglong >> "$WLOG" 2>&1
  sleep 3
fi

exit 0
