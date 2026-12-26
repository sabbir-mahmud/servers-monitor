# Features

What NexGuard does today, how it compares with the alternatives, and what it's missing.
Last checked against the code and competitors: 25 December 2026.

- **Built:** the area sections below. Each links to the doc with the details.
- **Who gets what:** [What each account kind gets](#what-each-account-kind-gets).
- **Missing:** [Competitor comparison](#competitor-comparison) and
  [Missing features](#missing-features), each tagged Parent, Developer or Company.

- [Accounts and people](#accounts-and-people)
- [Servers](#servers)
- [Operations and deploys](#operations-and-deploys)
- [Application monitors](#application-monitors)
- [Alerts and notifications](#alerts-and-notifications)
- [Computers (Windows, Mac, Linux)](#computers-windows-mac-linux)
- [Phones (Android, iPhone)](#phones-android-iphone)
- [How each kind of machine connects](#how-each-kind-of-machine-connects)
- [Web app](#web-app)
- [Running the dashboard](#running-the-dashboard)
- [Security](#security)
- [What each account kind gets](#what-each-account-kind-gets)
- [Competitor comparison](#competitor-comparison)
- [Missing features](#missing-features)
- [Deliberately left out](#deliberately-left-out)
- [Sources](#sources)

## Accounts and people

- **One install, many accounts**, each fully separate: no account ever sees another's
  servers, devices, alerts, jobs, tokens or audit log.
- **Three account kinds:**
  - **Parent:** children's phones, tablets and computers.
  - **Developers:** your own servers, websites and devices, just you.
  - **Company:** everything Developers get, plus a team and staff devices.
- **Roles per account:** owner, admin, guardian (a second parent), operator and viewer.
  One login can belong to several accounts with a different role in each, switched from
  the sidebar.
- **People:** a family's members (child, wife, husband, mother, father, partner, other
  family) with their age, or a company's staff, with or without a login. Each can have
  several devices. The age goes up by itself, a year after it was typed.
- **Shared devices** belong to the whole family rather than one person.
- **Company Devices page:** all staff and shared devices in one table, with who has each.
- **People page** (**Staff** in a company): one table of people with their devices, status and
  last seen, then a family's shared devices.
- **For parents:** alerts filter by person or shared devices, notification settings leave
  out servers and applications, and the audit log is in plain words.
- **Joining:** by invitation. Inviting an address that already has a login asks that
  person to sign in and join. Optional open sign-up (`ALLOW_SIGNUP`) asks which account
  kind to create.
- **Sign-in:**
  - two-factor with an authenticator app and recovery codes. It's required for owners
    and admins of solo and company accounts, and for superusers;
  - single sign-on (OIDC) with group-to-role mapping (`OIDC_ACCOUNT` picks the company
    account);
  - self-service or admin password resets.
- **Settings:** one page for your profile, password and two-factor, and for the account:
  rename it, see its owners, and switch or leave accounts.

See [security.md](security.md#accounts-and-the-web-ui) and
[configuration.md](configuration.md#accounts).

## Servers

- **Fleet dashboard:** CPU, memory, disk, load, network and uptime for every server,
  refreshed live. Filter by environment, group or health.
- **Disk forecasts:** "disk fills in ~6 days", per mount.
- **Server page:** ring gauges; services with state and version (systemd, Docker, pm2,
  process, HTTP); containers; top processes; temperatures and GPUs; disks; charts from 1
  hour to 90 days for CPU, memory, disk, load and network.
- **Health:** pending and security updates, failed systemd services, swap, disk speed, file
  (inode) limits and drive health (S.M.A.R.T.).
- **Security view** (Owner and Admin, opt-in per server): open ports, SSH sign-ins and the
  firewall's state.
- **Alert limits per server** for CPU, memory and disk.
- **Long-term history:** rolled up, so charts stay fast after raw samples are pruned.
- **Agent:** one Python file plus `psutil`, run by systemd as an unprivileged user.
  - **Verified install:** one command, every file checked against checksums from your
    dashboard.
  - **Local allowlist** (`agent.toml`): the server decides which services, logs and
    actions the dashboard may use.
- **`smctl` on each server:** detect services, add deploy actions, manage sudo rules, wrap
  cron jobs, turn on probes and remote upgrades, diagnose problems, upgrade.
- **Agent upgrades from the dashboard:** one server or the whole fleet in batches, with no
  SSH. Opt-in per server, release tags only, checksum-verified.

See [agent.md](agent.md).

## Operations and deploys

- **Run allowlisted actions** on one server or many, and watch the output stream in.
- **Rolling deploys:** batches with health gates between them.
- **Automations:** one record for anything you run on servers.
  - **What:** an action or server task, a saved Bash, sh or Python script, or a git deploy.
  - **Starts:** by hand, on a cron schedule or on a git push, each optionally after an
    Admin's approval.
  - **Templates:** 19 ready-made ones, such as package upgrades, database backups,
    certificate renewal and deploy steps for common stacks.
- **Git deploys:** signed webhooks from GitHub, GitLab, Gitea/Forgejo and Bitbucket. Each
  server opts in per app, and an earlier commit can be redeployed to roll back.
- **Server tasks:** check for updates, upgrade packages, clean up and reboot, opted in per
  server.
- **Service control:** restart services and containers; tail, **search** or **follow logs
  live** (files, systemd journals and containers).
- **Off-site backups:** the database and folder templates upload to S3-compatible storage,
  and a restore template brings one back into a new database.
- **Optional shell:** audited.
- **SSH terminal in the browser** (Owner and Admin): type the user, IP and port, sign in
  with a password or private key, and get a full interactive terminal (`top`, `vim`,
  `sudo`). The dashboard is the SSH client, so the server's SSH port must be reachable from
  the dashboard. Passwords and keys are used once unless you
  save the login, which is stored encrypted and private to you; host keys are saved on
  first connection and must match afterwards; opening and closing are audited; idle
  sessions close.
- **Safe delivery:**
  - jobs run at most once and never re-send;
  - a job expires if it can't be delivered within 5 minutes, so an offline server never
    runs a stale deploy later;
  - an outbox retries when Redis is briefly unreachable.

See [agent.md](agent.md#scheduled-and-rolling-jobs) and
[architecture.md](architecture.md#job-lifecycle).

## Application monitors

- **Check types:** HTTP(S) (GET, HEAD, POST, headers, body keywords, slow thresholds),
  TCP port, ping, DNS record and domain expiry.
- **Heartbeat monitors** for cron jobs and backups (`smctl run` / `smctl ping`).
- **Checks from many places:** from the dashboard and from your own servers (probes),
  with a quorum before something counts as down.
- **Results:** uptime bars, response-time charts, incidents, certificate expiry.

See [architecture.md](architecture.md#application-health-checks).

## Alerts and notifications

- **Alerts:** server offline, restarted unexpectedly, high CPU, high memory, each disk filling
  up or running out of files, disk will fill up (forecast), drive failing, security updates
  waiting, service down or failed, container stopped or restarting over and over, a log line
  appearing too often, new open port, SSH sign-in from a new address, running hot, application down, certificate
  expiring, domain expiring.
- **Device alerts:** not reporting (after `DEVICE_OFFLINE_ALERT_HOURS`, 4 by default),
  battery low and not charging (15 %, critical at 5 %), storage almost full (90 %, critical
  at 97 %), a computer's CPU (90 %) or memory (95 %) high for half an hour, SOS and tampering. A
  channel chooses whether it gets them.
- **No flapping:** alerts are deduplicated, with hysteresis.
- **Channels:** Telegram, email, Slack, Discord, Microsoft Teams (webhook), ntfy, Gotify,
  Pushover, PagerDuty, webhooks and **browser push**.
- **Delivery:** routing rules, reminders until acknowledged, retries and a delivery log.
- **Maintenance windows:** schedule one, or press **Mute** on a server or app. Alerts are
  still recorded, but nobody gets paged.
- **Weekly report** on Sunday at 18:00 to each channel that wants it: screen time, top
  apps and sites per person, devices that went quiet, application uptime and
  server alerts, whichever the account has.

See [architecture.md](architecture.md#alerts-and-notifications).

## Computers (Windows, Mac, Linux)

- **Connect with one link:**
  - the pair page gives a link (`/d/K7PQ-3MXA`) to open on the computer;
  - the link shows one line to paste into PowerShell or Terminal for that system;
  - it shows who will see the computer and asks first; saying no keeps the code valid;
  - nothing to install first.
- **NexGuard device agent** (Go, one static file, x86-64 and ARM):
  - with the administrator password, a **protected service** only an administrator can
    stop, which can block websites;
  - without it, the same agent **running as that person**, with no blocking.
- **Health:** CPU, memory, GPU, battery, storage, network (Wi-Fi, wired or mobile, with
  the Wi-Fi name where the system allows) and system version. Charts from 6 hours to
  30 days.
- **Location** (a switch under Controls):
  - Wi-Fi accuracy from the Windows location service or GeoClue on Linux;
  - none on a Mac, which doesn't share a position with background apps.
- **Controls**, only for a child's or staff member's computer, or your own in a solo
  account:
  - **Screen time:** minutes per day by app.
  - **Websites visited:** site, visits and time from Chrome, Edge, Brave, Arc, Vivaldi,
    Opera, Chromium, Firefox and Safari. Pages and searches never leave the computer.
  - **Blocking:** about 77,000 adult sites, SafeSearch on Google, Bing, DuckDuckGo and
    YouTube, and your own block and allow lists.
- **Tamper alerts:** uninstalling the agent tells the dashboard first; an edited blocked-sites
  list is put back and reported; dropping from the protected service to running as the
  person is reported.
- **Mac Full Disk Access:** the connect command asks for it; the device page names the
  browsers it can't read yet.
- **On the computer itself:**
  - `nexguard status` shows the pairing, the last check-in and the log;
  - the log is `logs/nexguard.log`, one JSON line per event, with no token, website or
    app names;
  - one line uninstalls it.
- **History:** activity, location and health are each kept 30 days
  (`DEVICE_ACTIVITY_DAYS`, `DEVICE_LOCATION_DAYS`, `DEVICE_METRICS_DAYS`) and deleted with
  the device.

See [devices.md](devices.md).

## Phones (Android, iPhone)

- **NexGuard phone app** (`phone-app/`, Expo SDK 58, built with EAS).
- **Getting the app:**
  - **Android:** your dashboard serves the `.apk` itself at `/d/app/NexGuard.apk`, and
    the pair page shows a QR code for the phone's camera;
  - **iPhone:** the pair page links to TestFlight or the App Store (`IOS_APP_URL`).
- **Pairing:**
  - type the pair page's 6-digit code in the app;
  - the app shows who will see the phone and what they can turn on, then asks for each
    permission with its reason, and only then pairs;
  - saying no to a permission still pairs; the device page shows what's missing.
- **Reports:** battery and charging, free and total storage, network type, model, system
  version, and location if allowed.
- **Android controls** (app 1.2, for a child's or staff member's phone, or your own in a
  solo account):
  - screen time by app, and websites visited (the site only);
  - adult-site blocking, SafeSearch, and your own block and allow lists;
  - **Beep:** rings for 30 seconds, even on silent;
  - **removal protection**, with an alert when any protection is turned off.
- **iPhone:** location, battery and SOS only.
- **SOS button:** press and hold; everyone on the account gets a critical alert with a map
  link to where the phone is, repeated until someone acknowledges it. **I'm OK** closes it.
- **Tamper alerts:** turning location off after sharing it, and unpairing on the phone
  itself, are both reported.
- **When it reports:**
  - every 15 minutes while open, and each time it's opened;
  - in the background (at most every 15 minutes, when the system allows) in the EAS
    builds;
  - in Expo Go, only while open.
- **Reports from anywhere:** check-ins go through the Redis relay (Upstash), not to the
  dashboard, so a phone keeps reporting on mobile data or any Wi-Fi.
- **Removing a phone** on the dashboard cuts it off; the app then returns to its pairing
  screen. Unpairing in the app stops it on the phone.
- **Development:** the app runs in Expo Go (`make phone-app`).

See [devices.md](devices.md#add-a-phone-android-or-iphone) and
[phone-app/README.md](../phone-app/README.md).

## How each kind of machine connects

| Machine | Talks to | How |
|---|---|---|
| Servers | Redis relay | Two lists per server (`sm:a:<id>:cmd` / `:in`), its own Redis user, signed messages |
| Phones | Redis relay (Upstash REST) | Its own Redis user: pushes signed check-ins to `sm:d:<id>:in`, reads signed settings (`:cfg`) and beeps (`:cmd`, Android); pairs through the relay |
| Computers | Redis relay | Its own Redis user: pushes signed check-ins to `sm:d:<id>:in`, reads signed settings (`:cfg`) and blocklist (`:bl`); pairs through the relay |

No machine needs a route to the dashboard: both sides dial out to Redis, and the dashboard
has no device API. Computers only fetch the install script and agent from it. See
[architecture.md](architecture.md#the-relay-protocol).

## Web app

- **Installable**, with an offline page and browser push.
- **No REST API**, on purpose: machines talk to the dashboard only through the relay.

## Running the dashboard

- **Small to run:** Django and SQLite, plus one background process (`manage.py relay`)
  that replaces Celery.
- **Watches itself:**
  - **watchdog:** pings `WATCHDOG_URL` every minute, so you hear if monitoring stops;
  - **downtime check:** notices when monitoring was down, and for how long;
  - **relay warning:** a banner when the relay process isn't running.
- **Backups:** daily database snapshots, plus optional Litestream.
- **System page** (superusers): relay health, a Redis usage meter with a cost estimate,
  and agent versions.
- **Runs anywhere:** a laptop, a Raspberry Pi or a VPS, with `run.sh` or systemd.

See [deployment.md](deployment.md).

## Security

- **No inbound ports** on servers. The dashboard can stay private as well; only computers
  need to reach it.
- **Signed messages:** commands and check-ins are signed (HMAC-SHA256) with per-machine
  keys that Redis never sees. Someone holding the Redis password can't run a command or
  forge a result.
- **Least privilege in Redis:** each server, computer and phone has its own Redis user,
  limited to its own keys and a few commands.
- **Verified installs:** checksums for the server agent, the device agent and installer
  scripts.
- **Web security:** encrypted secrets at rest, SSRF guards on outbound checks, and rate
  limits on sign-in and pairing.
- **Append-only audit log** for every account.
- **Consent first:** devices are told who will see what before anything is shared, and
  invasive controls are limited to children's, staff and your own computers.

See [security.md](security.md).

## What each account kind gets

"Developer" is the **Developers** account kind (`solo`) and "Parent" is `family` in the
code. The source of truth is `FEATURES_BY_KIND` in `main/apps/tenants/roles.py`.

| | Parent | Developer | Company |
|---|:-:|:-:|:-:|
| People | ✓ | | ✓ |
| Computers and phones | ✓ | ✓ (your own) | ✓ |
| Screen time, websites, blocking | ✓ (children) | ✓ (your own) | ✓ (staff) |
| Servers, automations, deploys, terminal | | ✓ | ✓ |
| Application monitors | | ✓ | ✓ |
| Alerts, notifications, weekly report | ✓ | ✓ | ✓ |
| Maintenance windows and Mute | | ✓ | ✓ |
| Members with roles | ✓ (guardian, viewer) | | ✓ (admin, operator, viewer) |
| Audit log | ✓ | ✓ | ✓ |

### Who sees private activity

Location, screen time and websites are for an account's **Owner, Admin and
Guardian** only. Operators, Viewers and superusers without one of those roles see a device's
health, and each look at someone's activity is audited. See
[security.md](security.md#accounts-and-the-web-ui).

### Still to fix in the split

1. **Staff can't see their own data.** `Person.user` exists for this, but no page uses it.
   → [C1](#company)

## Competitor comparison

✓ built · ◐ partly · ✗ missing · – not that product's job · ? not confirmed. A competitor's
✓ means its own site or docs say so ([Sources](#sources)); nothing was tested hands-on.

### Parent: family safety

| Feature | NexGuard | Qustodio | Google Family Link |
|---|:-:|:-:|:-:|
| Location | ✓ | ✓ | ✓ |
| Arrival and departure alerts | ✗ | ✓ | ✓ |
| Screen time by app | ◐ not iPhone; Linux total only | ✓ | ✓ |
| **Daily time limit** | ✗ | ✓ | ✓ |
| **Per-app limit or block** | ✗ | ✓ | ✓ |
| **Bedtime and school schedules** | ✗ | ✓ | ✓ |
| **Pause internet or lock now** | ✗ | ✓ | ✓ |
| Adult-site blocking, SafeSearch, own lists | ✓ not iPhone | ✓ | ✓ |
| **Filtering by category** | ✗ adult only | ✓ | ? |
| **New app alert or approval** | ✗ | ✓ alert | ✓ approval |
| YouTube, call or message monitoring | ✗ [on purpose](#deliberately-left-out) | ✓ | ? |
| SOS button | ✓ Android and iPhone | ◐ Android only | ? |
| Ring the phone | ◐ Android only | ? | ✓ |
| Windows, Mac and Linux computers | ✓ | ◐ no Linux | ? |
| Self-hosted, your data stays yours | ✓ | ✗ | ✗ |

**Life360** adds what neither does: crash detection, driving reports and roadside help.

**Verdict:** NexGuard *observes* well but can't *enforce* anything except websites. Limits,
schedules and pause are the core of this market, and we have none of them.

### Developer: monitoring and deploys

| Feature | NexGuard | Uptime Kuma | Beszel | Dokploy | Better Stack |
|---|:-:|:-:|:-:|:-:|:-:|
| HTTP, TCP, ping and DNS checks | ✓ | ✓ | ✓ | – | ✓ |
| Cron heartbeats | ✓ | ✓ | ? | – | ? |
| Checks from several places with a quorum | ✓ | ? | ? | – | ? |
| **JSON query, WebSocket checks** | ✗ | ✓ | ? | – | ? |
| Server metrics, containers, GPU, temperature | ✓ | – | ✓ | ◐ containers | ? |
| Disk health (S.M.A.R.T.), disk I/O | ✓ | – | ✓ | – | ? |
| Disk-full forecast | ✓ | – | ? | – | ? |
| Public status pages | – | ✓ | – | – | ✓ |
| Notification services | ◐ 11 | ✓ 90+ | ✓ many | ◐ | ✓ |
| Deploy on git push | ✓ | – | – | ✓ | – |
| Roll back a deploy | ✓ | – | – | ✓ | – |
| **Preview deploy per pull request** | ✗ | – | – | ✓ | – |
| **One-click apps and databases** | ✗ | – | – | ✓ 700+ | – |
| **Kept, searchable logs** | ◐ searched on the server, not kept | – | – | ◐ live | ✓ |
| **On-call and escalation** | ✗ | – | – | – | ✓ |
| **MCP server for AI assistants** | ✗ | ? | ? | ✓ | ✓ |
| No inbound ports on servers | ✓ | – | ? | ? | – |

**Coolify** sits next to Dokploy: git deploys, managed databases with backups, and preview
deployments.

**Verdict:** the strongest of the three roles. One tool covers what usually takes Uptime
Kuma, Beszel and a deploy tool. The gaps are depth: more check types and previews.

### Company: staff devices and teams

| Feature | NexGuard | Tactical RMM | NinjaOne |
|---|:-:|:-:|:-:|
| Computer health and offline alerts | ✓ | ✓ | ✓ |
| Windows, Mac and Linux agents | ✓ | ◐ Mac, Linux for sponsors | ✓ |
| Phones | ◐ | ? | ✓ full MDM |
| **Hardware and software inventory** | ✗ | ✓ | ✓ |
| **Patch staff computers** | ✗ servers only | ✓ Windows | ✓ all, plus apps |
| **Scripts and tasks on staff computers** | ✗ servers only | ✓ | ✓ |
| **Lock or wipe a lost device** | ✗ | ? | ✓ wipe |
| **Policies for groups of devices** | ✗ one by one | ? | ✓ |
| Remote desktop | ✗ [on purpose](#deliberately-left-out) | ✓ | ✓ |
| Ticketing | ✗ | ? | ✓ |
| Single sign-on | ✓ | ◐ sponsors | ? |
| Servers, uptime and deploys in the same tool | ✓ | ◐ servers | ◐ servers |

Employee-monitoring tools (**Hubstaff**, **ActivTrak**, **Teramind**) add time tracking,
productivity analytics and screenshots.

**Verdict:** servers are ready for a company; staff devices aren't. Today they work like a
child's laptop with a different label. Fleet basics (inventory, policies, patches) come first.

### Where NexGuard is ahead

- **One tool for servers, uptime, deploys and people's devices.** None of the products above
  covers all four.
- **No inbound ports:** every machine dials out to a relay.
- **The server decides** what the dashboard may do, through its own allowlist.
- **Consent on the device** before anything is shared, and only site names, never pages.
- **Self-hosted**, so a family's location history isn't in someone else's cloud.

## Missing features

The [v4 plan](planning/plan-v4-roles-and-broker.md) puts these into phases, and the
[servers plan](planning/plan-servers.md), now built, covered D2, D4, D7 and D12 to D21.
IDs are stable, so other documents can refer to them. **Priority:** P0 fix first, P1
expected by this market, P2 strong addition, P3 later. **Size:** S small, M medium, L large.

### All roles

| ID | Feature | Priority | Size | Notes |
|---|---|:-:|:-:|---|
| X1 | Separate permission for personal data (location, screen time, websites) | ✓ | S | **Built** (December 2026) |
| X2 | Audit who opened someone's personal data | ✓ | S | **Built** (December 2026) |
| X3 | Google Play readiness | P0 | M | See [below](#google-play-readiness). Blocks a store listing, not today's direct download |
| X4 | Push to phones (FCM, APNs) | P1 | M | No push library in the app today. Speeds up lock and locate, and replaces the 30-second beep check |
| X5 | "Locate now", and ring for iPhone | P1 | M | Needs X4 |
| X6 | Export and delete everything about one person | P1 | M | Privacy requests; retention is one setting per install today |
| X7 | PostgreSQL option | P2 | M | SQLite only today; needed before hosting many accounts |
| X8 | More languages | P2 | M | All text is English; matters most to parents |
| X9 | Plans, limits and billing | P3 | L | Only if NexGuard is offered as a hosted service |

### Parent

| ID | Feature | Priority | Size | Notes |
|---|---|:-:|:-:|---|
| P1 | Daily screen-time limit | P1 | L | Warn, then lock. Computers first: usage is already measured there |
| P2 | Bedtime and school-time schedules | P1 | M | Shares its enforcement with P1 |
| P3 | Pause now | P1 | M | One button for dinner time. Better with X4 |
| P4 | Block or limit one app | P1 | L | By app name on computers; Android needs an approach Play accepts |
| P5 | "Ask for more time" | P2 | M | The child asks, the parent taps yes or no. Needs P1 |
| P6 | Filter by category: gambling, social, games, dating | P1 | M | Blocklists and the DNS filter exist; needs sources and switches |
| P7 | New app installed alert | P2 | S | Android and computers |
| P8 | iPhone screen time and blocking | P1 | L | Needs Apple's Family Controls entitlement. **Apply now:** developers report waits from days to over a month |
| P9 | One set of rules per child, on all their devices | P1 | M | Controls are set device by device today |
| P10 | Parent view in the phone app | P2 | L | The app is only for the monitored phone; parents use the website |
| P11 | Driving and crash alerts | P3 | L | Life360's ground; don't chase it early |

### Developer

| ID | Feature | Priority | Size | Notes |
|---|---|:-:|:-:|---|
| D1 | Mute and maintenance windows for solo accounts | – | S | **Done** |
| D2 | Log search and pattern alerts | – | L | **Done:** searched on the server; logs aren't stored in the dashboard |
| D3 | JSON query and WebSocket checks | P1 | S | Fits the existing monitor kinds |
| D4 | Disk health (S.M.A.R.T.), disk I/O and swap | – | M | **Done:** drive health needs `smctl health on` |
| D5 | API to create monitors, servers and automations | – | M | **Dropped:** the REST API was removed; everything goes through the broker |
| D6 | MCP server | – | M | **Dropped** with D5 |
| D7 | Off-site backups for your databases (S3) | – | M | **Done:** backup and restore templates |
| D8 | Preview deploy per pull request | P2 | L | Needs routing and HTTPS per preview |
| D9 | Status page: own domain, subscribers | – | M | **Dropped:** status pages were removed |
| D10 | Anomaly alerts | P2 | M | "CPU is twice its usual for this hour", from stored history |
| D11 | One-click apps and databases | P3 | L | Dokploy and Coolify's ground |
| D12 | A disk alert for each disk | – | S | **Done** |
| D13 | Alert limits per server | – | M | **Done** |
| D14 | Faster offline alerts | – | S | **Done:** about 6 minutes by default |
| D15 | Load and network history | – | S | **Done** |
| D16 | Unexpected restart alert | – | M | **Done** |
| D17 | Pending and security updates per server | – | M | **Done** |
| D18 | Inode (file count) use and alert | – | S | **Done** |
| D19 | Failed systemd services | – | S | **Done** |
| D20 | Container logs and restart | – | M | **Done:** needs `smctl docker control on` |
| D21 | Security view: open ports, SSH sign-ins, firewall | – | M | **Done:** needs `smctl security on` |

### Company

Company accounts also get every Developer feature above.

| ID | Feature | Priority | Size | Notes |
|---|---|:-:|:-:|---|
| C1 | Staff self-view: "what my company sees" | P0 | M | Link a login to `Person.user`, limited to their own devices |
| C2 | Device policies by group | P1 | M | What's collected, applied to a team instead of one device at a time |
| C3 | Work hours only | P1 | M | No location or activity outside set hours. Part of C2 |
| C4 | Company-owned or personal device | P1 | S | Personal devices default to health only |
| C5 | Hardware and software inventory | P1 | M | The base for C6 |
| C6 | Patch status, then patching, for staff computers | P1 | L | Report pending updates first |
| C7 | Security posture: disk encryption, firewall, antivirus | P1 | M | Read-only and quick to show value |
| C8 | Allowlisted actions on staff computers | P2 | L | Same model as servers: the computer declares what's allowed |
| C9 | On-call rotation and escalation | P1 | M | Reminders until acknowledged already exist |
| C10 | Roles limited to some servers or teams | P2 | L | Every role covers the whole account today |
| C11 | Lock or wipe a lost device | P2 | L | Phones need proper device management (Android Enterprise, Apple MDM) |
| C12 | User provisioning (SCIM), audit log export | P3 | M | Asked for by larger companies |

### Google Play readiness

The Android app is downloaded from your dashboard today. Three things look incompatible with
Google Play's monitoring rules; this is our reading, so confirm it with Google before a
release.

| Google's rule | NexGuard today | To do |
|---|---|---|
| Monitoring apps must declare `isMonitoringTool` in the manifest | Not declared | Add it. Parent and Company use different values, so they may need separate builds |
| Apps must not prevent themselves from being uninstalled, including through device admin | Removal protection does this | Take it out of a Play build; keep the alert when protection is turned off |
| Only children and employees may be tracked, not a spouse or other adult, even with consent | A family can add a wife, husband, partner, parents and "Other family", and their phones share location | Remove location for them in a Play build |

### Order of work

See the [v4 plan](planning/plan-v4-roles-and-broker.md): eight phases, starting with safe
roles and one broker protocol.

## Deliberately left out

- **Reading messages, social media posts or photos.** The most invasive kind of monitoring,
  and it goes against telling the person exactly what's shared.
- **Keystroke logging and screenshots of staff.** The same reason, and restricted by law in
  many places.
- **Built-in remote desktop.** A large, security-sensitive product of its own. Link to
  MeshCentral or RustDesk instead.

## Sources

Read in December 2026. Mostly the vendors' own pages, so treat their claims as marketing.

- **Parent:** [Qustodio plans](https://www.qustodio.com/en/premium/),
  [Google Family Link](https://families.google/familylink/),
  [Life360 driving safety](https://www.life360.com/press/life360-introduces-driving-safety-features-delivering-peace-of-mind-when-families-are-on-the-road)
  and [roadside plans](https://www.life360.com/roadside-assistance-plans). Life360's plans
  page and Bark's site refused automated reading, so Bark isn't compared.
- **Developer:** [Uptime Kuma](https://github.com/louislam/uptime-kuma),
  [Beszel](https://beszel.dev/guide/what-is-beszel), [Dokploy](https://dokploy.com/),
  [Coolify](https://coolify.io/docs/get-started/introduction) and
  [its Dokploy comparison](https://coolify.io/compare/coolify-vs-dokploy),
  [Better Stack](https://betterstack.com/better-uptime/incident-management) and
  [its MCP server](https://betterstack.com/docs/getting-started/integrations/mcp.md).
- **Company:** [Tactical RMM](https://docs.tacticalrmm.com/),
  [NinjaOne endpoint management](https://www.ninjaone.com/endpoint-management/) and
  [MDM](https://www.ninjaone.com/mdm/mdm-endpoint/),
  [Hubstaff and Teramind](https://www.teramind.co/blog/hubstaff-vs-teramind/),
  [ActivTrak and Hubstaff](https://hubstaff.com/hubstaff-vs-activtrak).
- **Store rules:** [Google Play malware policy](https://support.google.com/googleplay/android-developer/answer/9888380)
  (stalkerware section), [`isMonitoringTool`](https://support.google.com/googleplay/android-developer/answer/12955211),
  [Apple Family Controls](https://developer.apple.com/documentation/xcode/configuring-family-controls)
  and [developers' reports on approval time](https://developer.apple.com/forums/thread/809190).
