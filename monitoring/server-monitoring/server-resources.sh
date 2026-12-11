#!/bin/bash
# Server health alert: mails when load, disk or RAM go over the limits,
# with enough context to see what caused it, and a short mail when it recovers.
# Run from root's crontab every 5 minutes, off the full minute so it doesn't
# sample the burst of cron jobs that start at :00:
#   2-59/5 * * * * /bin/bash /root/monitor.sh
#
# Alerts go to $ALERT_EMAIL, or to root by default (forward root in /etc/aliases).
# A lasting problem sends at most one mail per COOLDOWN seconds.
# DRY_RUN=1 prints the mail instead of sending it (and doesn't touch state files).

ALERT_EMAIL="${ALERT_EMAIL:-root}"

# Define limits
MAX_LOAD="${MAX_LOAD:-$(nproc)}"   # 5-minute load average; defaults to the CPU count
MAX_DISK="${MAX_DISK:-80}"
MAX_RAM="${MAX_RAM:-80}"
COOLDOWN="${COOLDOWN:-3600}"
DASHBOARD_URL="${DASHBOARD_URL:-}"  # optional link added to every mail
DRY_RUN="${DRY_RUN:-0}"

STAMP=/var/tmp/monitor-last-alert    # time of the last alert mail
ACTIVE=/var/tmp/monitor-alert-active # exists while a problem is ongoing

host=$(hostname -s)
cpus=$(nproc)

# Get current system values
read -r load1 load5 load15 _ < /proc/loadavg
disk=$(df / | tail -1 | awk '{print $5}' | tr -d '%')
ram=$(free | awk '/Mem/ {printf("%.0f"), $3/$2 * 100}')

send_mail() {  # $1 = subject, body on stdin
  if [ "$DRY_RUN" = 1 ]; then
    echo "Subject: $1"
    echo
    cat
  else
    mail -s "$1" "$ALERT_EMAIL"
  fi
}

# Check conditions
reasons=()
disk_high=0 ram_high=0
if awk -v a="$load5" -v b="$MAX_LOAD" 'BEGIN { exit !(a > b) }'; then
  reasons+=("load $load5 (5m avg, $cpus CPUs)")
fi
if [ "$disk" -gt "$MAX_DISK" ]; then
  disk_high=1
  reasons+=("disk $disk%")
fi
if [ "$ram" -gt "$MAX_RAM" ]; then
  ram_high=1
  reasons+=("RAM $ram%")
fi

summary="Load: $load1 / $load5 / $load15 (1m / 5m / 15m, $cpus CPUs)
Disk: $disk% (limit $MAX_DISK%)
RAM:  $ram% (limit $MAX_RAM%)
Up:   $(uptime -p)"

# Recovered: send one short mail and clear the state
if [ ${#reasons[@]} -eq 0 ]; then
  if [ -e "$ACTIVE" ]; then
    {
      echo "$host is back within limits (problem started $(date -d "@$(stat -c %Y "$ACTIVE")" '+%F %T %Z'))."
      echo
      echo "$summary"
      [ -n "$DASHBOARD_URL" ] && printf '\nDashboard: %s\n' "$DASHBOARD_URL"
    } | send_mail "$host: recovered"
    [ "$DRY_RUN" = 1 ] || rm -f "$ACTIVE"
  fi
  exit 0
fi

# Cooldown: skip if an alert was sent recently
now=$(date +%s)
last=$(cat "$STAMP" 2>/dev/null || echo 0)
(( now - last < COOLDOWN )) && [ "$DRY_RUN" != 1 ] && exit 0

subject="$host: ${reasons[0]}"
for r in "${reasons[@]:1}"; do subject+="; $r"; done

{
  echo "$summary"
  [ -n "$DASHBOARD_URL" ] && printf '\nDashboard: %s\n' "$DASHBOARD_URL"

  # top's second sample covers the last second, so %CPU is current, not a lifetime average.
  # Its header shows the CPU split: high "wa" = waiting on disk, high "st" = another VM on the host.
  echo
  echo "== top (1 s sample) =="
  top -b -n 2 -d 1 -w 160 -o %CPU | awk '/^top -/ { n++ } n == 2' | sed -n '1,5p;7,17p'

  stuck=$(ps -eo state=,pid=,etime=,args= | awk '$1 ~ /^D/' | cut -c1-160)
  if [ -n "$stuck" ]; then
    echo
    echo "== Waiting on disk (D state) =="
    echo "$stuck"
  fi

  echo
  echo "== Started by cron and systemd in the last 10 minutes (first run, count) =="
  # Repeats are folded into one line, so jobs that run every minute don't bury the rest.
  {
    journalctl -q --since "-10min" -t CRON -o short-iso | grep ' CMD ' | sed 's/ CRON\[[0-9]*\]: / /'
    journalctl -q --since "-10min" _PID=1 -o short-iso | grep ' Starting ' | sed 's/ systemd\[1\]: Starting / systemd: /; s/ - .*//'
  } | sort | awk '{
      t = substr($1, 12, 8); $1 = ""; $2 = ""; k = substr($0, 3)
      if (!(k in c)) { first[k] = t; order[++n] = k }
      c[k]++
    }
    END { for (i = 1; i <= n; i++) printf "%s %3dx  %s\n", first[order[i]], c[order[i]], order[i] }' | cut -c1-200

  if [ "$ram_high" = 1 ]; then
    echo
    echo "== Memory =="
    free -h
    echo
    echo "== Top 10 by memory =="
    ps -eo pid,user,%mem,rss,etime,comm --sort=-rss | head -11
  fi

  if [ "$disk_high" = 1 ]; then
    echo
    echo "== Largest directories on / =="
    timeout 60 du -xh --max-depth=2 / 2>/dev/null | sort -rh | head -15
  fi
} | send_mail "$subject"

if [ "$DRY_RUN" != 1 ]; then
  echo "$now" > "$STAMP"
  [ -e "$ACTIVE" ] || touch "$ACTIVE"
fi
