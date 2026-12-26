# The agent and `smctl`

Every monitored server runs the **agent**: one Python file plus `psutil`, managed by systemd
as the unprivileged `server-monitor` user. It reports metrics and service state, and runs
only the actions its local allowlist declares. `smctl` is the command you use on the server
to manage it.

- [Installing](#installing)
- [The allowlist: agent.toml](#the-allowlist-agenttoml)
- [smctl reference](#smctl-reference)
- [What the agent reports](#what-the-agent-reports)
- [Cron jobs and backups (Heartbeat monitors)](#cron-jobs-and-backups-heartbeat-monitors)
- [Uptime checks from your servers](#uptime-checks-from-your-servers)
- [Scheduled and rolling jobs](#scheduled-and-rolling-jobs)
- [Following logs live](#following-logs-live)
- [Deploy actions that need root](#deploy-actions-that-need-root)
- [Upgrading and re-keying](#upgrading-and-re-keying)
- [Uninstalling](#uninstalling)
- [Troubleshooting](#troubleshooting)

## Installing

Requirements: Linux with systemd, Python 3.11+, `curl` and `sha256sum` (Ubuntu 22.04+,
Debian 12+, RHEL/Rocky/Alma 9+). The installer adds `python3-venv` if it's missing.

1. In the dashboard, **Servers → Add server**.
2. Copy the command it shows and run it on the server. It looks like:

   ```bash
   curl -fsSL https://raw.githubusercontent.com/sabbir-mahmud/servers-monitor/main/agent/install.sh -o sm-install.sh \
     && echo "<sha256>  sm-install.sh" | sha256sum -c --quiet - \
     && sudo SM_REF=main SM_SUMS=agent=<sha256>,smctl=<sha256>,unit=<sha256> bash sm-install.sh
   ```

3. When asked, paste the **connection string** from the same page. It's read at a hidden
   prompt, so it never appears in `ps` or your shell history.

The installer:

1. checks the installer's own checksum (that's the `sha256sum -c` step),
2. downloads the agent, `smctl` and the systemd unit, refusing any file that doesn't match
   the checksums from your dashboard,
3. logs in to the relay before writing any config,
4. detects running services (nginx, Postgres, Redis, gunicorn, your own units…) and log files,
   and adds them as monitor-only,
5. starts the service and sends one real heartbeat to prove it all works.

The dashboard page switches to **Connected** by itself.

**Unattended installs** (config management, cloud-init): write the connection string to a
root-only file and pass `SM_REDIS_FILE=/path/to/file` to the installer.

## The allowlist: agent.toml

`/etc/server-monitor-agent/agent.toml` (mode 640, owned by root) is the security boundary. The
dashboard can only offer, and the agent will only run, what it declares. Edit it with `smctl`
(below) or `sudo smctl edit`; both validate the result with the agent before saving.
[`agent/agent.example.toml`](../agent/agent.example.toml) documents every option.

```toml
[main]
redis_url = "rediss://sm-<id>:<password>@<host>:6379/?key=<signing key>"

[agent]
report_interval = 120          # the dashboard can change this live

[services.nginx]
kind = "systemd"               # systemd | docker | pm2 | process | http
unit = "nginx"
restartable = true             # shows a Restart button (exact sudo rule added)

[services.api-health]
kind = "http"
url = "http://127.0.0.1:8000/health/"   # internal URLs: checked from the server itself

[logs]
nginx_error = "/var/log/nginx/error.log"

[actions.deploy]
description = "Pull and restart"
command = ["/opt/deploy/deploy.sh"]     # argv list, never a shell string
cwd = "/var/www/app"
timeout = 900

[shell]
enabled = false                # free-form shell from the dashboard (Admin role, audited)
```

## smctl reference

All commands except `--help` need `sudo`.

| Command | What it does |
|---|---|
| `smctl status` | Is the agent running? Which relay? How much is allowed? Recent errors. |
| `smctl doctor` | Checks config, service, relay login, a real heartbeat, log permissions, units and sudo rules, and explains any problem it finds. |
| `smctl detect [--apply]` | Lists services and logs found on this host; `--apply` adds the new ones. |
| `smctl list` | What the dashboard can see and run. |
| `smctl service add NAME [--kind K] [--unit U] [--restartable]` | Monitor a service. |
| `smctl service restartable NAME on\|off` | Enable or disable its Restart button. |
| `smctl service rm NAME` | Stop monitoring it. |
| `smctl log add NAME PATH` / `log rm NAME` | Make a log tail-able from the dashboard. |
| `smctl action add NAME [-d TEXT] [-t SECONDS] [--cwd DIR] [--sudo] -- CMD ARGS…` | Add a one-click action. |
| `smctl action test NAME` | Run it here, as the agent user. |
| `smctl action rm NAME` | Remove it. |
| `smctl run NAME -- CMD ARGS…` | Run a cron job and report start, success or failure (with its exit code) to the Heartbeat monitor called NAME. Exits with the job's own code. |
| `smctl ping NAME [--fail] [--start] [--exit-code N]` | Report a job's heartbeat from your own script. |
| `smctl shell on\|off` | Allow or forbid free-form shell from the dashboard (also what script automations run through). |
| `smctl tasks on\|off [TASK…]` / `smctl tasks list` | Turn server tasks (`updates`, `upgrade`, `cleanup`, `reboot`) on or off; no names means all. |
| `smctl docker enable\|disable` | Let the agent see Docker containers. **The docker group is root-equivalent.** |
| `smctl docker control on\|off` | Let the dashboard read container logs and restart containers. Needs `docker enable` first; off by default. |
| `smctl health on\|off` | Every hour, as root: check drive health (S.M.A.R.T.) and refresh the package lists. Read-only otherwise. |
| `smctl security on\|off` | Every hour, as root: open ports, SSH sign-ins of the last day and the firewall's state, for Owners and Admins. |
| `smctl storage set\|test\|list\|put\|get\|latest\|off` | S3-compatible storage for backups. The keys stay on this server. |
| `smctl probes on\|off` | Let the dashboard run HTTP/TCP uptime checks from this server (off by default). |
| `smctl connect` | Install new relay credentials after a rotation (pasted at a hidden prompt). |
| `smctl edit` | Edit `agent.toml` in `$EDITOR`, validated before saving. |
| `smctl sync` | Rewrite the sudo rules from the config. |
| `smctl restart` / `smctl logs [-f]` | Restart the agent / read its log. |
| `smctl upgrade --ref REF --sums SUMS` | Verified upgrade; copy the exact command from the dashboard. |
| `smctl remote-upgrade on\|off` | Allow Admins to upgrade this agent from the dashboard (release tags only; off by default). |
| `smctl uninstall [--purge]` | Remove the agent (and with `--purge`, its config and user). |

Every change is applied immediately, and the dashboard shows it on the next heartbeat.

## What the agent reports

Every heartbeat (every 2 minutes by default) carries CPU, memory, disks, load, network,
uptime and the state and version of each declared service. Since 2.2 it also carries, unless
you set `[agent] inventory = false`:

- **Top processes** by CPU and by memory (10 each),
- **Containers** with their CPU and memory, read from cgroup v2 files, so the agent needs no
  Docker access. `sudo smctl docker enable` adds names and stopped containers via
  `docker ps` (the docker group is root-equivalent, so that's your call),
- **Temperatures** from the kernel's sensors and **NVIDIA GPUs** (`nvidia-smi`, if present).

The dashboard shows them on the server page and alerts when a running container stops, or a
sensor reaches its high (warning) or critical mark. A heartbeat stays under 32 KB.

Since 2.5 each report also has swap use, disk speed, each disk's file (inode) use and every
**failed systemd service**, declared or not. Once an hour, or when they change, it adds the
packages waiting to be updated, with security updates counted separately on apt, dnf, yum
and zypper.

### Health and security checks that need root

The agent runs as an ordinary user, so it can't read drive health or refresh package lists.
Two switches, both off by default, let a small root job do that every hour
(`server-monitor-collect.timer`):

```bash
sudo smctl health on      # drive health and fresh package lists (install smartmontools too)
sudo smctl security on    # open ports, SSH sign-ins, firewall
```

The job runs fixed commands and takes no input from the dashboard. It writes one file to
`/var/lib/server-monitor-health`, which the agent can read but not change. Sleeping disks
aren't woken. Virtual servers usually have no drive health to show, and the page says so.
Without `health on`, updates come from the lists already on the server (apt, apk and pacman).

`security on` sends **who signed in over SSH and from which address**. Tell the people who
use the server. Only Owners and Admins see it, for 30 days (`SERVER_LOGIN_DAYS`). Alerts for
a new open port or a sign-in from a new address are off until you turn them on under
*Edit → Alert limits*, and never name the person or address.

## Backups off the server

The PostgreSQL, MySQL and folder backup templates can also upload each backup to
S3-compatible storage (Amazon S3, Cloudflare R2, Backblaze B2, MinIO):

1. `sudo smctl storage set` asks for the endpoint, bucket and keys, writes and reads a test
   file, and saves them in `/etc/server-monitor-agent/storage.json`. **They never reach the
   dashboard or Redis.** The agent's user can read them, so use a key limited to this bucket.
2. In the template's script set `OFFSITE="yes"`. A failed upload makes the run fail, even
   though the local copy worked.
3. To hear about a night that didn't run at all, create a Heartbeat monitor and put its name
   in `HEARTBEAT`.

**PostgreSQL restore** is a template too: it downloads a backup, checks its checksum and
restores it into a **new** database, so the live one isn't touched. Old copies in the storage
aren't deleted by NexGuard: set a lifecycle rule on the bucket. One upload holds up to 5 GB.

## Cron jobs and backups (Heartbeat monitors)

Create a monitor of type **Heartbeat** on the dashboard, choose the server and a job name,
and say how often it runs. Then wrap the job on that server, for example in
`/etc/cron.d/backup`:

```cron
0 3 * * * root smctl run nightly-backup -- /opt/backup.sh
```

If no success arrives within the period plus its grace time, or the job reports a failure,
the monitor goes down and you're alerted. Pings are signed with the server's key and travel
through the relay like heartbeats, so nothing needs to reach the dashboard, and a server can
only report its own jobs. Needs agent 2.2.0 or later.

## Uptime checks from your servers

An HTTP or TCP application monitor can also be checked **from your servers**: for internal
URLs the dashboard can't reach (`http://10.0.0.5:8080/health`), or to see an app from several
places at once.

1. On each server that should check: `sudo smctl probes on`.
2. In the monitor's **Where from** section, tick those servers. Tick **Only from the servers
   below** for internal URLs, and set **Down when this many locations fail** (for example 2
   of 3, so one server's network blip doesn't page you).

The agent picks up its checks within one heartbeat, runs each at most once per heartbeat
interval (every 2 minutes by default), and sends the results with its next heartbeat: **no
extra Redis commands**. The monitor page lists every location's latest result; uptime and
alerts follow the quorum. Agents never contact cloud metadata or link-local addresses, and
monitors with secret request headers can only be checked from the dashboard.

## Scheduled and rolling jobs

**Rolling jobs.** On **Run on servers**, tick **Roll out in batches**: servers
are updated a batch at a time, in name order. After each batch the dashboard waits the pause
you set, then for the health-gate monitors you chose to pass a check made *after* the batch,
and only then starts the next one. If a server fails (or a gate isn't up within 10 minutes)
the job **halts** and later batches don't start; on the job page, **Resume** continues
(accepting the failures so far) and **Abort** cancels the remaining batches.

**Scheduled automations** (Automations → New automation, "On a schedule"; Admins) run an
action, a script or a deploy on a cron expression in the dashboard's `TIME_ZONE`: `0 3 * * *` (daily at 03:00), `30 2 * * mon`, `*/15 * * * *`, or
`@hourly`/`@daily`/`@weekly`. Targets can be servers, groups and environments, resolved each
time it runs, so new servers in a group are included automatically. It can roll out in
batches too, and can wait for an Admin's approval. Each run is an ordinary job, linked to
its automation in Activity. If the relay process was down at the time, a missed run happens
once when it's back, not once per missed slot, and a run never starts while the previous
one is still going.

## Following logs live

On a server's page, pick a log and press **Follow** (optionally with *Only lines containing*):
new lines stream in for up to 10 minutes, or until you press **Stop**. It survives log
rotation. The list also offers the **journals of declared systemd services**
(`journalctl -u … -f`), for which the `server-monitor` user needs to read the journal: on
Debian/Ubuntu it's in `adm` already; elsewhere add it to `systemd-journal`. Following costs
about one relay command every 3 seconds while it runs. Needs agent 2.2 or later.

## Searching logs, and alerts on log lines

**Search** finds the newest lines containing a text, in any case, in a declared log, a
declared service's journal or a container's log. The search runs on the server and only the
matches come back: at most 200 lines, for at most 30 seconds, newest first. For several
servers at once, use *Automations → Run once → Search log*.

**Alerts on log lines** (Admins) open when a text appears too often, for example `ERROR` 20
times in 5 minutes. The agent counts and sends the number and the last matching line, which
only people who can read the log see. The alert itself has just your text and the number.
Both need agent 2.5.

## Deploy actions that need root

Actions run as the unprivileged `server-monitor` user. If a script needs root, add it with
`--sudo`:

```bash
sudo smctl action add upgrade --sudo -- /usr/bin/apt-get -y upgrade
```

`smctl` then writes one `NOPASSWD` line to `/etc/sudoers.d/server-monitor` naming that **exact**
command and arguments, validated with `visudo`. Arguments with spaces, quotes or sudoers
special characters (`, : = \ * ?`) are refused: put that logic in a script instead.
Restartable systemd services get the same treatment (`systemctl restart <unit>`), and unit
names are restricted to letters, digits and `_ . : @ -`.

## Server tasks: updates, upgrades, cleanup, reboot

Routine maintenance, one click on the server's page (or as a schedule, e.g. a weekly
cleanup). Each server opts in, per task:

```bash
sudo smctl tasks on                    # all four
sudo smctl tasks on updates cleanup    # or just some
sudo smctl tasks list                  # what's on, and the package manager found
```

| Task | What runs (apt shown; dnf, yum, zypper, apk and pacman have their equivalents) | Who |
|---|---|---|
| `updates` | `apt-get update`, then `apt list --upgradable`. Changes nothing installed. | Operator+ |
| `upgrade` | `apt-get update`, then `apt-get -y upgrade`, keeping changed config files. Says if a reboot is needed. | Admin |
| `cleanup` | `apt-get autoremove`, `apt-get clean`, `journalctl --vacuum-time=14d` | Admin |
| `reboot` | `shutdown -r +1`: in one minute, so the result reaches the dashboard first | Admin |

The dashboard sends only the task's name. The agent runs `sudo -n /usr/local/bin/smctl task
<name>` under one exact sudo rule per enabled task, and `smctl` checks the config again as
root before doing anything, so a leftover sudo rule does nothing. Nothing waits for input
(`DEBIAN_FRONTEND=noninteractive`; `needrestart` only lists services). Servers whose
package lists say a reboot is pending (`/var/run/reboot-required`) show **Reboot needed**.
Needs agent 2.3.0.

## Git deploys

Push to a branch and its servers update. Create an automation of kind **Git deploy**
(repository, branch, servers, "On every push", and whether each push waits for an Admin
to approve), then on each server, once:

```bash
sudo smctl app add api --repo git@github.com:acme/api.git --branch main \
     --path /var/www/api --user deploy --dashboard-steps   # or --deploy ./deploy.sh
sudo smctl app test api        # can that user reach the repo? (git ls-remote)
sudo smctl app rm api
```

One server can host many apps. Add the webhook the automation's page shows (payload URL and
secret) to GitHub, GitLab, Gitea/Forgejo or Bitbucket. Each request is checked against the
secret (HMAC-SHA256, or GitLab's secret token) and each delivery is accepted once.

What happens on a deploy, on every server, as the app's user (`sudo -n -u deploy smctl
deploy-run api`, one exact sudo rule per app):

1. Clone the repo into the folder the first time, then `git fetch` the branch.
2. Check the commit exists and is on the branch (a webhook can't name some other commit),
   and that nobody edited the checkout by hand.
3. `git checkout --detach <commit>`.
4. Run the steps (`bash -eo pipefail`, stopping at the first failing line) or the
   server's own deploy script, with `NEXGUARD_APP`, `NEXGUARD_SHA`,
   `NEXGUARD_PREVIOUS_SHA` and `NEXGUARD_BRANCH` set.

The repo, branch, folder and user come from the root-owned app spec, never from the
dashboard. Steps written in the dashboard run only for apps added with
`--dashboard-steps`; otherwise only the server's script runs. Each server's log is kept on
the run's page.

One deploy per automation runs at a time: pushes that arrive meanwhile queue, and only the
newest of them deploys next (the others show as skipped). Deploys can roll out in batches
with health gates, like any job. **Redeploy this commit** on an earlier deploy rolls back
to it. Admins create automations, edit steps and approve; Operators can press Deploy latest
and redeploy (on automations that need approval, their request waits for an Admin). Needs agent 2.4.0.

## Upgrading and re-keying

**Upgrade the agent:** on the server's page, open **⋯ → Install / upgrade agent** and run the
verified upgrade command shown there (`sudo smctl upgrade --ref … --sums …`). The config is
kept.

**Upgrade from the dashboard, no SSH** (opt-in, per server):

```bash
sudo smctl remote-upgrade on
```

Then **⋯ → Upgrade agent now** on the server's page, or **Upgrade all outdated** on the System
page, which upgrades in batches and stops at the first failure. Needs `AGENT_REF` pinned to a
release tag. How it stays safe:

1. The dashboard sends a signed `_upgrade` command carrying its own `AGENT_REF` tag and the
   checksums of the agent files it was deployed with.
2. The agent (unprivileged) only writes `/var/lib/server-monitor-agent/upgrade-request.json`,
   and only if `remote_upgrade = true` in its root-owned config.
3. `server-monitor-upgrade.path` starts the root `server-monitor-upgrade.service`, which runs
   `smctl upgrade --from-request`. It treats the file as untrusted (no symlinks, small
   regular file only), checks the config again, accepts only a `vX.Y.Z` tag and 64-hex
   checksums, always uses the repository recorded at install, and runs the normal verified
   upgrade. The result (with the installer's output) comes back as the job's output.

*Threat note:* someone who controls the `server-monitor` user could request any **release
tag** of your recorded repository, and only with files matching the checksums they supply.
That's no more than the trust you already place in your releases; turn it off with
`sudo smctl remote-upgrade off`.

**Rotate credentials** (lost connection string, staff change, or a legacy server enrolled
before command signing): on the server's page, **⋯ → Rotate credentials**, then on the server:

```bash
sudo smctl connect      # paste the new connection string when asked
```

The old Redis password stops working immediately. The new connection string also carries a
new command-signing key.

## Uninstalling

```bash
sudo smctl uninstall            # keeps /etc/server-monitor-agent
sudo smctl uninstall --purge    # removes config and the server-monitor user too
```

Then delete the server in the dashboard, which also deletes its Redis user.

## Troubleshooting

Start with `sudo smctl doctor`. It names the problem and the fix. Common ones:

| Symptom | Cause and fix |
|---|---|
| Dashboard says **Waiting for the agent** | The dashboard's **relay process** isn't running: start it (`./run.sh`, `make dev`, or `systemctl start server-monitor-relay`). A banner warns you when it's down. |
| `relay refused the credentials` | Credentials were rotated or the server was deleted/disabled. Rotate and `sudo smctl connect`. |
| `cannot reach the relay` | Outbound TCP 6379 (or your provider's port) is blocked, or DNS fails. |
| `doesn't match what the dashboard expects` during install | GitHub has different agent files than your dashboard was deployed with. Redeploy the dashboard from the same commit, or pin `AGENT_REF` to a tag. |
| `Rejected an unsigned or forged message` in the agent log | Something wrote to the relay without the signing key. Commands from your dashboard are always signed; investigate who has your Redis admin credentials. |
| A log can't be tailed | The `server-monitor` user can't read it. Add the user to the file's group (it's already in `adm` on Debian/Ubuntu). |
| Following a journal shows nothing | The agent user can't read the journal: `sudo usermod -aG systemd-journal server-monitor && sudo smctl restart`. |
| A monitor says "probes are off on this server" | Run `sudo smctl probes on` on that server; it starts checking within one heartbeat. |
| No containers on the server page | cgroup v1 hosts aren't read; containers appear with `sudo smctl docker enable`. |
| No drive health | Run `sudo smctl health on` and install `smartmontools`. Virtual disks usually don't report any. |
| Health facts look old | `systemctl status server-monitor-collect.timer`; `sudo smctl doctor` warns about it too. |
| Restart button fails | Run `sudo smctl sync` to rewrite the sudo rules, then `sudo smctl doctor`. |
