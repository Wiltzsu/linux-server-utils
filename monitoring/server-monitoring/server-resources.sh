#!/bin/bash
# Server health alert: mails when load, disk or RAM go over the limits,
# with enough context to see what caused it, and a short mail when it recovers.
# Run from root's crontab every 5 minutes, off the full minute so it doesn't
# sample the burst of cron jobs that start at :00:
#   2-59/5 * * * * /bin/bash /path/to/server-resources.sh
#
# Alerts go to $ALERT_EMAIL, or to root by default (forward root in /etc/aliases).
# The mail has a plain-text and an HTML part (sent with sendmail).
# A lasting problem sends at most one mail per COOLDOWN seconds.
# DRY_RUN=1 prints the plain-text mail, DRY_RUN=html prints the HTML part.
# Neither sends anything or touches the state files.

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

# --- Mail helpers -----------------------------------------------------------

esc() {  # HTML-escape stdin
  sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'
}

# $1 = subject, $2 = plain text, $3 = HTML
send_mail() {
  case "$DRY_RUN" in
    html) printf '%s\n' "$3"; return ;;
    0) ;;
    *) printf 'Subject: %s\n\n%s\n' "$1" "$2"; return ;;
  esac
  local boundary="=_server-resources_$(date +%s%N)"
  {
    printf 'To: %s\n' "$ALERT_EMAIL"
    printf 'Subject: %s\n' "$1"
    printf 'Date: %s\n' "$(date -R)"
    printf 'MIME-Version: 1.0\n'
    printf 'Content-Type: multipart/alternative; boundary="%s"\n\n' "$boundary"
    printf -- '--%s\nContent-Type: text/plain; charset=utf-8\nContent-Transfer-Encoding: 8bit\n\n%s\n\n' "$boundary" "$2"
    printf -- '--%s\nContent-Type: text/html; charset=utf-8\nContent-Transfer-Encoding: 8bit\n\n%s\n\n' "$boundary" "$3"
    printf -- '--%s--\n' "$boundary"
  } | /usr/sbin/sendmail -t -oi
}

# One row of the values table; $4 = 1 when over the limit (shown in red)
html_row() {
  local color="#0f172a" weight=400
  [ "$4" = 1 ] && color="#dc2626" weight=600
  printf '<tr><td style="padding:6px 10px;border-bottom:1px solid #e2e8f0;color:#64748b;">%s</td>' "$1"
  printf '<td style="padding:6px 10px;border-bottom:1px solid #e2e8f0;font-family:ui-monospace,monospace;color:%s;font-weight:%s;">%s</td>' "$color" "$weight" "$2"
  printf '<td style="padding:6px 10px;border-bottom:1px solid #e2e8f0;color:#94a3b8;font-size:12px;">%s</td></tr>\n' "$3"
}

# A titled monospace block; $1 = title, $2 = text, $3 = optional note
html_block() {
  [ -z "$2" ] && return
  printf '<h2 style="margin:20px 0 6px;font-size:15px;">%s</h2>\n' "$1"
  [ -n "$3" ] && printf '<div style="font-size:12px;color:#64748b;margin-bottom:6px;">%s</div>\n' "$3"
  printf '<pre style="background:#f8fafc;border:1px solid #e2e8f0;border-radius:8px;padding:10px;font-family:ui-monospace,Menlo,Consolas,monospace;font-size:12px;line-height:1.35;overflow-x:auto;white-space:pre;margin:0;">%s</pre>\n' \
    "$(printf '%s' "$2" | esc)"
}

# $1 = status color, $2 = status text, $3 = inner HTML
html_page() {
  local dash=""
  [ -n "$DASHBOARD_URL" ] && dash="<p style=\"margin:16px 0 0;\"><a href=\"$DASHBOARD_URL\">Open dashboard</a></p>"
  cat <<EOF
<!DOCTYPE html>
<html><head><meta charset="utf-8"></head>
<body style="font-family:system-ui,-apple-system,Segoe UI,sans-serif;line-height:1.45;color:#0f172a;max-width:760px;margin:0 auto;padding:16px;">
  <div style="border-bottom:3px solid $1;padding-bottom:12px;margin-bottom:16px;">
    <div style="font-size:12px;color:#64748b;">Server health</div>
    <h1 style="margin:6px 0 4px;font-size:20px;">$host</h1>
    <div style="font-weight:600;color:$1;">$2</div>
  </div>
  $3
  $dash
  <p style="font-size:11px;color:#94a3b8;margin-top:24px;">Generated $(date -u '+%F %T') UTC by server-resources.sh</p>
</body></html>
EOF
}

# --- Checks -----------------------------------------------------------------

reasons=()
load_high=0 disk_high=0 ram_high=0
if awk -v a="$load5" -v b="$MAX_LOAD" 'BEGIN { exit !(a > b) }'; then
  load_high=1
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

uptime_text=$(uptime -p | sed 's/^up //')

summary="Load: $load1 / $load5 / $load15 (1m / 5m / 15m, $cpus CPUs, limit $MAX_LOAD on 5m)
Disk: $disk% (limit $MAX_DISK%)
RAM:  $ram% (limit $MAX_RAM%)
Up:   $uptime_text"

values_table="<table style=\"border-collapse:collapse;width:100%;font-size:14px;\">
$(html_row "Load (1m / 5m / 15m)" "$load1 / $load5 / $load15" "limit $MAX_LOAD on 5m, $cpus CPUs" "$load_high")
$(html_row "Disk /" "$disk%" "limit $MAX_DISK%" "$disk_high")
$(html_row "RAM" "$ram%" "limit $MAX_RAM%" "$ram_high")
$(html_row "Uptime" "$uptime_text" "" 0)
</table>"

dash_plain=""
[ -n "$DASHBOARD_URL" ] && dash_plain=$'\n\n'"Dashboard: $DASHBOARD_URL"

# --- Recovered: send one short mail and clear the state -----------------------

if [ ${#reasons[@]} -eq 0 ]; then
  if [ -e "$ACTIVE" ]; then
    started=$(date -d "@$(stat -c %Y "$ACTIVE")" '+%F %T %Z')
    plain="$host is back within limits (problem started $started).

$summary$dash_plain"
    html=$(html_page "#059669" "Recovered" \
      "<p style=\"margin:0 0 12px;\">Back within limits. The problem started $started.</p>$values_table")
    send_mail "$host: recovered" "$plain" "$html"
    [ "$DRY_RUN" = 0 ] && rm -f "$ACTIVE"
  fi
  exit 0
fi

# Cooldown: skip if an alert was sent recently (dry runs always print)
now=$(date +%s)
last=$(cat "$STAMP" 2>/dev/null || echo 0)
(( now - last < COOLDOWN )) && [ "$DRY_RUN" = 0 ] && exit 0

subject="$host: ${reasons[0]}"
for r in "${reasons[@]:1}"; do subject+="; $r"; done

# --- Details ----------------------------------------------------------------

# top's second sample covers the last second, so %CPU is current, not a lifetime average.
top_out=$(top -b -n 2 -d 1 -w 160 -o %CPU | awk '/^top -/ { n++ } n == 2' | sed -n '1,5p;7,17p')

stuck=$(ps -eo state=,pid=,etime=,args= | awk '$1 ~ /^D/' | cut -c1-160)

# Repeats are folded into one line, so jobs that run every minute don't bury the rest.
jobs=$(
  {
    journalctl -q --since "-10min" -t CRON -o short-iso | grep ' CMD ' | sed 's/ CRON\[[0-9]*\]: / /'
    journalctl -q --since "-10min" _PID=1 -o short-iso | grep ' Starting ' | sed 's/ systemd\[1\]: Starting / systemd: /; s/ - .*//'
  } | sort | awk '{
      t = substr($1, 12, 8); $1 = ""; $2 = ""; k = substr($0, 3)
      if (!(k in c)) { first[k] = t; order[++n] = k }
      c[k]++
    }
    END { for (i = 1; i <= n; i++) printf "%s %3dx  %s\n", first[order[i]], c[order[i]], order[i] }' | cut -c1-200
)

mem_out="" disk_out=""
if [ "$ram_high" = 1 ]; then
  mem_out="$(free -h)

$(ps -eo pid,user,%mem,rss,etime,comm --sort=-rss | head -11)"
fi
if [ "$disk_high" = 1 ]; then
  disk_out=$(timeout 60 du -xh --max-depth=2 / 2>/dev/null | sort -rh | head -15)
fi

# --- Plain-text part ----------------------------------------------------------

plain="$summary$dash_plain

== top (1 s sample) ==
$top_out"
[ -n "$stuck" ] && plain+="

== Waiting on disk (D state) ==
$stuck"
plain+="

== Started by cron and systemd in the last 10 minutes (first run, count) ==
$jobs"
[ -n "$mem_out" ] && plain+="

== Memory, top 10 by memory ==
$mem_out"
[ -n "$disk_out" ] && plain+="

== Largest directories on / ==
$disk_out"

# --- HTML part ----------------------------------------------------------------

reason_html=$(printf '%s; ' "${reasons[@]}" | sed 's/; $//' | esc)
html=$(html_page "#dc2626" "Over the limit: $reason_html" "$values_table
$(html_block "top (1 s sample)" "$top_out" "High <b>wa</b> = waiting on disk. High <b>st</b> = another VM on the same host is using the CPU.")
$(html_block "Waiting on disk (D state)" "$stuck")
$(html_block "Started by cron and systemd in the last 10 minutes" "$jobs" "First run (UTC), how many times, command.")
$(html_block "Memory, top 10 by memory" "$mem_out")
$(html_block "Largest directories on /" "$disk_out")")

send_mail "$subject" "$plain" "$html"

if [ "$DRY_RUN" = 0 ]; then
  echo "$now" > "$STAMP"
  [ -e "$ACTIVE" ] || touch "$ACTIVE"
fi
