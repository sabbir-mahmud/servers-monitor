# Servers plan: alerts you can trust, then deeper monitoring

*December 2026. Linux servers only, for Developer and Company accounts. IDs like D4 are the
ones in [Missing features](../features.md#missing-features). This plan replaces items 6.2,
6.3 and 6.6 of the [v4 plan](plan-v4-roles-and-broker.md#phase-6-developer-depth); v4's
[rules for every phase](plan-v4-roles-and-broker.md#3-rules-for-every-phase) apply here too.*

## 1. Where we are

The server page already covers CPU, memory, disks, network, services, containers, processes,
temperatures, GPUs, logs, actions and a terminal. Two kinds of gap remain:

- **Data we receive but don't use well.** One disk alert for all disks, one limit for all
  servers, slow offline alerts, no load or network charts.
- **Things the agent never looks at.** Pending updates, disk health, failed services, open
  ports, sign-ins.

The first kind needs only a dashboard update, so it comes first.

## 2. Phases at a glance

| Phase | Result | Agent update | Size | Needs |
|---|---|:-:|:-:|---|
| [1](#phase-1-alerts-you-can-trust) | The right alert, for the right disk, on time | No | M | |
| [2](#phase-2-history-and-restarts) | Load and network charts, restarts noticed | No | M | |
| [3](#phase-3-server-health-in-depth) | Updates, disk health, failed services | Yes | L | |
| [4](#phase-4-containers) | Container logs and restart | Yes | M | |
| [5](#phase-5-backups-that-survive-the-server) | Database backups kept off the server | Yes | M | |
| [6](#phase-6-security-view) | Open ports, sign-ins, firewall | Yes | M | 3 |
| [7](#phase-7-log-search) | Search logs, alert on a pattern | Yes | L | |

**Built together:** all agent changes are in one release, **2.5.1**, so each server is upgraded
once.
Sizes are S, M and L, as in features.md.

---

## Phase 1: alerts you can trust

**Goal:** every real problem opens one clear alert, and normal use opens none.

| # | Work | Size |
|---|---|:-:|
| 1.1 | **One alert per disk (D12).** Today only the fullest disk is checked, so a second one filling up is silent. Open one per mount and name it: "/var at 92% on web-01". | S |
| 1.2 | **Limits per server (D13).** Optional CPU, memory and disk limits on the server's Edit page, under More options. Empty means the install's default. The red numbers on the server list and page follow the same limits; they're fixed at 90 today. | M |
| 1.3 | **Faster offline alerts (D14).** About 6 minutes instead of 12 with the default 2-minute reports. See below. | S |
| 1.4 | **Memory averages three reports,** as CPU already does, so one spike isn't an alert. | S |

**1.1 details:** an alert's `subject` holds 100 characters and a mount path can have 200, so
shorten long paths in a way that stays unique. Disk alerts open during the upgrade have no
subject: give them their mount instead of closing and reopening them, so nobody is notified
twice. A disk that's no longer reported closes its alert.

**1.3 details:** offline after 3 missed reports, but not under 3 minutes, and never later
than today's 6 missed reports. Reports stay 2 minutes apart, so **Redis use doesn't change**.

| Reports every | Offline today | Offline after 1.3 |
|---|---|---|
| 5 s | 40 s | 40 s |
| 30 s | 3 min 10 s | 3 min 10 s |
| 2 min (default) | 12 min 10 s | 6 min 10 s |
| 1 hour | 6 h | 3 h |

An install that sets `MONITOR_OFFLINE_AFTER_INTERVALS` itself keeps its value.

**Done when**
- Two full disks open two alerts, and freeing one closes only that one.
- A server with a 97% memory limit stays quiet at 92%, and another server still alerts.
- A normal server reboot, back within 5 minutes, opens no offline alert.
- Upgrading with an open disk alert sends no second notification.

## Phase 2: history and restarts

**Goal:** see what changed over time, and know when a server restarted.

| # | Work | Size |
|---|---|:-:|
| 2.1 | **Load and network charts (D15).** Both are already saved with each report. Add two charts to History. | S |
| 2.2 | **Keep network history.** Hourly rollups store load but not network: add average in and out. Raw samples last 14 days, so existing servers start with at most that much. | S |
| 2.3 | **Unexpected restart (D16).** Uptime going down means a restart. Send a one-time alert, unless it was started from NexGuard (the reboot task or an automation) or falls in a maintenance window or mute. | M |
| 2.4 | **"Restart needed" on the server list,** as small text under the name, like other notes there. No banner. | S |
| 2.5 | **GPUs get their own section** with use and memory. They're listed under Temperatures today. | S |

**2.3 details:** one-time alerts (`is_event`) exist for devices only; extend them to servers.
Allow a few seconds of clock drift, so a small correction isn't taken for a restart.

**Done when**
- All six charts work from 1 hour to 90 days, and say when recording began.
- A restart outside NexGuard alerts once; one started from NexGuard doesn't.

## Phase 3: server health in depth

**Goal:** catch the failures that CPU, memory and disk don't show. **One agent release (2.5)**
holds all of it, so servers are upgraded once.

| # | Work | Size |
|---|---|:-:|
| 3.1 | **A root helper for slow checks.** The agent runs as an ordinary user and stays that way. `smctl` gets a read-only `collect` command, run hourly by a systemd timer, that writes a small file the agent reads. Opt-in per server: `sudo smctl health on`. | M |
| 3.2 | **Pending updates (D17),** with security updates counted where the package manager says. Shown on the server list and page, next to the existing Upgrade task. Alert when security updates wait more than 7 days. | M |
| 3.3 | **Swap and disk speed (D4).** Swap used, and read and write per second. | S |
| 3.4 | **Disk health (D4).** S.M.A.R.T. status through `smartctl`, with a critical alert for a failing disk. Uses 3.1. | M |
| 3.5 | **File count limit (D18).** Inodes used per disk, with the same limit and alert as disk space. | S |
| 3.6 | **Failed services (D19).** Any systemd service in the failed state, declared or not. A warning, with a way to ignore one. | S |

**Works without root:** 3.3, 3.5, 3.6, and 3.2 from package lists already on the server.
**Needs 3.1:** refreshing those lists, and 3.4.

**Heartbeat size:** a report is about 6 KB, and 500 are kept if the dashboard is away. Send
slow facts only when they change and once an hour. The dashboard must then **keep the last
value** when a report leaves them out; today a missing field is overwritten with an empty one.

**Virtual servers** usually have no S.M.A.R.T. data. Say "Not available on this server",
never "healthy".

**Done when**
- Each check opens and closes its alert in a test, on apt and dnf at least.
- With the helper off, the agent behaves as 2.4 does, and nothing new runs as root.
- A 2.4 agent still reports to the new dashboard, and a 2.5 agent to the old one.

## Phase 4: containers

**Goal:** handle a container from the server page, without declaring it as a service first.

| # | Work | Size |
|---|---|:-:|
| 4.1 | **Container logs (D20).** Show the last lines or follow live, using the existing log viewer. | M |
| 4.2 | **Restart (D20),** with a confirmation, for the same roles that restart services. | S |
| 4.3 | **Restarting over and over.** Report restart counts and alert on a loop. | S |

**Permission:** Docker access is equivalent to root, so it's opt-in today
(`sudo smctl docker enable`). That was described as letting the agent *see* containers.
Logs and restart need their own switch, `sudo smctl docker control on`, so an existing
server doesn't gain them by upgrading.

**Done when**
- Logs and restart work for a container nobody declared.
- The agent refuses both when the switch is off, even for a correctly signed command.

## Phase 5: backups that survive the server

**Goal:** losing a server doesn't lose its backups (D7).

| # | Work | Size |
|---|---|:-:|
| 5.1 | **Upload to S3-compatible storage** in the PostgreSQL, MySQL and folder templates. Keys stay in a file on the server and never reach the dashboard or Redis. | M |
| 5.2 | **Restore template,** which restores into a new database and never over the live one. | M |
| 5.3 | **Missed backup alert,** using the existing heartbeat monitors, set up with the template. | S |

**Done when:** a backup is made, uploaded, restored and compared in a test, and a failed
upload turns the run red even though the local copy worked.

## Phase 6: security view

**Goal:** see how a server is exposed. Read-only.

| # | Work | Size |
|---|---|:-:|
| 6.1 | **Open ports (D21):** port, process, and whether it listens publicly or only locally. | M |
| 6.2 | **SSH sign-ins (D21):** who, from where and when, plus a count of failed tries. | M |
| 6.3 | **Firewall (D21):** on or off, for ufw, firewalld and nftables. | S |
| 6.4 | **Alerts,** off by default: a new public port, or a sign-in from a new address. | S |

Uses the helper from 3.1, behind its own switch: `sudo smctl security on`.

**Privacy:** sign-ins are personal data in a company. Only Owners and Admins see them, for 30
days, and the server's page says they're collected.

**Done when**
- A Viewer and an Operator can't reach sign-ins by any page.
- A new public port alerts once.

## Phase 7: log search

**Goal:** find a line in a log without opening a terminal (D2).

| # | Work | Size |
|---|---|:-:|
| 7.1 | **Search on the server.** The search goes out as a command and only matches come back. Logs aren't stored in Redis or the dashboard, as v4 decided. | L |
| 7.2 | **Search several servers at once,** with results grouped by server. | M |
| 7.3 | **Pattern alerts:** "`ERROR` more than 20 times in 5 minutes". The agent counts and sends only the number and one sample line. | M |

**Limits:** only logs the server already declares. Cap time, lines and size per search, and
use plain text or a pattern engine that can't be made to hang.

**Done when:** a search over a 1 GB log stays within its time limit without slowing reports,
and a pattern alert opens and closes.

---

## 3. Risks

| Risk | What we do |
|---|---|
| Faster offline alerts are noisy on poor connections | A 3-minute minimum, and per-install settings still win |
| The helper runs as root | Read-only, fixed commands, no input from the dashboard, opt-in |
| Reports grow and cost more | Slow facts hourly or on change; measure report size in a test |
| Alert overload after phase 3 | New alerts start as warnings, except a failing disk |
| Servers stay on an old agent | The page offers only what the agent supports, as it does today |

## 4. Not in this plan

- **Unusual-usage alerts (D10)** and **JSON and WebSocket checks (D3):** still in v4 phase 6.
- **Roles limited to some servers (C10)** and **on-call (C9):** v4 phase 7.
- **Storing full logs, or a Prometheus export:** decided against in v4.

## 5. Assumptions it was built on

1. Offline after about 6 minutes by default (1.3).
2. Security updates alert after 7 days (3.2). `ALERT_SECURITY_UPDATE_DAYS` changes it.
3. Only Owners and Admins see SSH sign-ins, kept 30 days (6.2). `SERVER_LOGIN_DAYS` changes it.

## 6. Progress

- **Done:** phases 1 to 7, unreleased.
- **Still to try on real servers:** the hourly root job with systemd, drive health on physical
  disks, container restart, an upload to a real S3 bucket and a PostgreSQL restore. Tests
  cover these with sample output and a stand-in storage server.
