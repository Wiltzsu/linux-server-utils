# Database backup script

Dumps a list of MySQL/MariaDB and PostgreSQL databases to `/var/backups/db`, one file per database per run, and deletes local dumps older than `RETENTION_DAYS`. Intended for root cron on app servers; pairs with [restic-vault](../restic-vault/README.md) for off-server copies of the same directory.

- MySQL: `mysqldump --single-transaction` (consistent InnoDB dump without locking tables), gzipped: `<db>_db_backup_<timestamp>.sql.gz`
- PostgreSQL: `pg_dump -Fc` as the `postgres` user (compressed custom format): `<db>_db_backup_<timestamp>.dump`
- The directory is `700` and dumps are `600`, because they hold user data and password hashes.
- A dump is written to `*.tmp` and renamed when complete, so a failed run never leaves a half file that looks like a backup.
- If any dump fails, the others still run, the script prints the failed names to stderr (cron mails it) and exits 1.

## Configure

Settings live on the server in `/etc/database-backup.conf`, not in the script. Start from the example:

```bash
sudo install -m 600 database-backup.conf.example /etc/database-backup.conf
sudo nano /etc/database-backup.conf
```

| Setting | Default | Meaning |
| -- | -- | -- |
| `MYSQL_DATABASES` | empty | Space-separated MySQL databases |
| `POSTGRES_DATABASES` | empty | Space-separated PostgreSQL databases |
| `MYSQL_USER` | `root` | Needs to run without a password (`auth_socket`) |
| `BACKUP_DIR` | `/var/backups/db` | Where dumps go |
| `RETENTION_DAYS` | `7` | Local retention only (restic has its own policy) |
| `HEARTBEAT_URL` | empty | Optional. Called on success, `<url>/fail` on failure |

Set `DB_BACKUP_CONFIG=/path/to/file` to use another config file (handy for a test run into a scratch `BACKUP_DIR`).

## Install on a server

```bash
sudo install -m 755 database-backup.sh /usr/local/sbin/database-backup.sh
sudo crontab -e
```

Example cron (every 3 hours):

```cron
0 */3 * * * /usr/local/sbin/database-backup.sh >/dev/null
```

Stdout is silenced; errors go to stderr, which cron mails. Run restic after dumps exist (see restic-vault README).

## Restore

MySQL:

```bash
sudo zcat /var/backups/db/example_app_db_backup_2026-11-01_03-00-01.sql.gz | sudo mysql example_app
```

PostgreSQL (into a scratch database first, to check it):

```bash
sudo -u postgres createdb example_pg_restoretest
sudo cat /var/backups/db/example_pg_db_backup_2026-11-01_03-00-01.dump | sudo -u postgres pg_restore --no-owner -d example_pg_restoretest
sudo -u postgres dropdb example_pg_restoretest
```

To replace the live database, restore with `pg_restore --clean --if-exists -d example_pg`.
