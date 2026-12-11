# Server resource monitoring script

This script monitors your server’s key resources (CPU load, disk usage, and RAM usage) and sends an email alert if any threshold is exceeded. The alert carries enough context to see the cause, and a short mail follows when things are back to normal.

---

## Features

- **Monitors:**  
  - CPU load average  
  - Root disk usage  
  - RAM usage

- **Alerts:**  
  - Sends an email if any resource exceeds its configured threshold. The subject names the cause, e.g. `web1: load 2.40 (5m avg, 2 CPUs); disk 85%`.
  - The mail includes load 1/5/15, a 1-second `top` sample (CPU split incl. iowait and steal, busiest processes), processes stuck waiting on disk, and the cron jobs and systemd units started in the last 10 minutes.
  - RAM alerts add `free -h` and the top 10 processes by memory; disk alerts add the largest directories on `/`.
  - Sends a short "recovered" mail once all values are back within limits.
  - Mails have a plain-text and an HTML part: a coloured status header, a table of the values (red when over the limit) and the command output in monospace blocks, so columns line up in Gmail and other mail apps. Sent with `sendmail`, so `mailutils` is no longer needed (Postfix still is).

---

## Prerequisites

- **Mail tool:**  
  Email alerts are sent with `sendmail`, so you need a mail transfer agent (like Postfix) installed and configured.  
  See [these instructions](../../docs/install-postfix-mailutils.md) for setup.

---

## Configuration

Each setting can be overridden with an environment variable, for example in the cron line:

| Variable | Default | Meaning |
|---|---|---|
| `ALERT_EMAIL` | `root` | Alert recipient. Forward `root` to a real address in `/etc/aliases` (then run `newaliases`). |
| `MAX_LOAD` | CPU count (`nproc`) | Maximum 5-minute load average |
| `MAX_DISK` | `80` | Maximum root disk usage percentage |
| `MAX_RAM` | `80` | Maximum RAM usage percentage |
| `COOLDOWN` | `3600` | Minimum seconds between alert emails |
| `DASHBOARD_URL` | empty | Optional link (e.g. a metrics dashboard) added to every mail |
| `DRY_RUN` | `0` | `1` prints the plain-text mail, `html` prints the HTML part; neither sends anything or touches the state files |

While a problem lasts, the script sends at most one email per `COOLDOWN`, so a 5-minute cron doesn't flood the inbox. The time of the last alert is kept in `/var/tmp/monitor-last-alert`, and `/var/tmp/monitor-alert-active` exists while a problem is ongoing (it triggers the recovery mail).

The load check uses the 5-minute average on purpose: the 1-minute value jumps whenever several cron jobs start at once (backups, logrotate and so on at midnight) and would send false alarms. Test the output with `sudo DRY_RUN=1 MAX_LOAD=0 ./server-resources.sh`.

---

## Usage

Run it manually as root (it reads the journal):

```bash
sudo ./server-resources.sh
```

If any threshold is exceeded, you will receive an email alert. To see what an alert looks like without sending one, force a limit and print the mail:

```bash
sudo DRY_RUN=1 MAX_LOAD=0 ./server-resources.sh      # plain-text part
sudo DRY_RUN=html MAX_LOAD=0 ./server-resources.sh   # HTML part
```

---

## Scheduling with cron

To run the script automatically, add a root cron job (root so it can read the journal). Run it off the full minute, so it doesn't sample the burst of jobs that start at `:00`:

```bash
sudo crontab -e
```

Add the following line:

```cron
2-59/5 * * * * /path/to/monitoring/server-monitoring/server-resources.sh
# or with overrides:
# 2-59/5 * * * * ALERT_EMAIL=you@example.com MAX_DISK=90 DASHBOARD_URL=https://dashboard.example.com /path/to/monitoring/server-monitoring/server-resources.sh
```

Replace `/path/to/monitoring/server-monitoring/` with the actual path on your server. With the platform repo, Ansible installs this cron line for you (`linux_server_utils_cron_jobs`).

---

## Troubleshooting

- **No email received?**
  - Ensure Postfix is installed and configured.
  - Check `/var/log/mail.log` for errors.
  - Make sure the script is executable and the cron job is set up correctly.

- **Customizing checks:**  
  You can add more resource checks by extending the script.
