# v4 plan: cumulative roles, everything through the broker

*December 2026. Builds on [features.md](../features.md); IDs like P1, D3 and X1 are the ones
in its [Missing features](../features.md#missing-features) list.*

## 1. What we decided

1. **Three account types, each containing the one before.**
   Parent ⊂ Developer ⊂ Company. The type is chosen at sign-up, so we always know who is a
   parent, a developer or a company.
2. **Parents connect computers with one command** (Mac, Linux, Windows) and phones with the
   **React Native app** (Android, iPhone).
3. **Developers get every parent feature, plus Linux servers.**
4. **Companies get every parent and developer feature, plus a team and staff.**
5. **No feature API.** Machines and the dashboard talk only through a message broker.

### Who gets what

| | Parent | Developer | Company |
|---|:-:|:-:|:-:|
| Computers (one command) and phones (app) | ✓ | ✓ | ✓ |
| People, places, SOS, screen time, websites, limits | ✓ family | ✓ family and own devices | ✓ staff |
| Second parent (Guardian) | ✓ | ✓ **new** | – (uses Admin) |
| Linux servers, monitors, automations, deploys, terminal | | ✓ | ✓ |
| Maintenance windows and Mute | | ✓ **new** | ✓ |
| Team roles, staff policies, inventory, on-call | | | ✓ |

### Broker: Redis, not RabbitMQ

| | Redis | RabbitMQ |
|---|---|---|
| Already in use | Servers, computers and phones all run on it | Nothing; every client would be rewritten |
| Phones | HTTPS through Upstash REST | Needs a held-open socket (MQTT or STOMP over WebSocket), which phones cut in the background |
| Per-device permissions | Built: one user per device, limited to its own keys | Possible, with topic *and* queue permissions |
| Servers and computers | Small client built into each agent | A new client library in each |
| Built-in acknowledgement and routing | No; we do it with message ids and expiry | Yes, its real strength |

RabbitMQ's advantage doesn't outweigh a rewrite. Keep the message format independent of the
broker, so this can change later.

### What "no API" can't cover

Three things still need HTTP. None of them is a feature API that devices call.

| Exception | Why |
|---|---|
| Downloading the installer, agent and `.apk` | A new computer has no broker login yet |
| Push through Apple (APNs) and Google (FCM) | Nothing else can wake a closed iPhone app. The push only says "wake up"; the content stays in Redis |
| Git webhooks | GitHub and GitLab only send HTTP. Already built |

The REST API and Prometheus export are **removed**, so **D5** (wider API) and **D6** (MCP
server) are dropped.

## 2. Phases at a glance

| Phase | Result | For | Needs |
|---|---|---|---|
| [1](#phase-1-accounts-and-safe-roles) | Cumulative account types, private data protected | All | |
| [2](#phase-2-one-broker-protocol) | Any command reaches any device through Redis | All | |
| [3](#phase-3-connect-in-one-step) | One command per computer, one app per phone | All | 2 |
| [4](#phase-4-parent-limits-and-schedules) | Limits, bedtime, pause, categories | Parent and up | 2 |
| [5](#phase-5-phones-that-respond) | Locate now, iPhone ring, iPhone controls | Parent and up | 2, 3 |
| [6](#phase-6-developer-depth) | Better checks, disk health, log search | Developer and up | 1 |
| [7](#phase-7-company-fleet) | Policies, inventory, patches, on-call | Company | 1, 2, 4 |
| [8](#phase-8-scale-and-privacy) | Export, PostgreSQL, languages | All | 1 |

Phase 6 doesn't depend on 3 to 5, so it can run alongside them. **Release after each phase.**
Sizes are S, M and L, as in features.md.

**Start now, because others decide the timing:** Apple's Family Controls entitlement (P8),
the Apple Developer account, and a Windows code-signing certificate.

---

## Phase 1: accounts and safe roles

**Goal:** a developer can add their children, and nobody sees more than they should.

| # | Work | Size |
|---|---|:-:|
| 1.1 ✓ | **Split Guardian's permissions first.** Guardian holds every admin permission today, including the server shell. That's harmless only because families have no servers. In a Developer account it must cover people, devices, places and alerts, and **no servers, monitors, automations or terminal**. | S |
| 1.2 ✓ | **Tighten controls on solo devices.** Solo accounts allow monitoring controls on every device today. Change it to: the owner's own devices (no person set), a child's or a staff member's. Never a partner's. | S |
| 1.3 ✓ | **Private data permission (X1).** New `devices.view_activity` for location, screen time and websites: Owner, Admin and Guardian. Operator and Viewer see device health only. Covers device, person and places pages, alerts and the weekly report. | M |
| 1.4 ✓ | **Audit who looked (X2).** One entry per viewer, person and day. | S |
| 1.5 | **Nest the account types.** In `FEATURES_BY_KIND`, build Developer from Parent and Company from Developer. Developer gains `people`, `team` (Guardian only) and `maintenance` (D1). A Guardian there must also not see **server alerts, server audit entries or server notification channels**: those permissions cover the whole account today. | M |
| 1.6 | **Remove "solo has no people" from the screens:** sidebar, device form, controls, device and pair pages, and `PersonForm`, which treats every non-family account as a company. | M |
| 1.7 | **Accounts page for the site operator** (superuser): each account's type, owner, sign-up date, last activity, and counts of devices, servers and members. Filter by type. **No locations or activity.** | M |
| 1.8 | **Change type:** Parent → Developer → Company in Settings. Moving down is refused while the account has things the smaller type can't hold. | M |
| 1.9 | **Staff self-view (C1):** a login linked to `Person.user` sees only their own devices and what's collected. | M |

**Done when**
- A Guardian in a Developer account gets a 404 or 403 on every server, monitor, automation
  and terminal URL (test walks them all).
- A company Viewer can't reach location, screen time or websites by any page.
- Controls are refused on a partner's computer in all three account types.
- `test_isolation.py` still passes. Two of its tests assert that solo accounts have no
  people and no maintenance; rewrite those on purpose.

## Phase 2: one broker protocol

**Goal:** the dashboard can ask any device to do something and know whether it did. Today
only servers have a real command queue. Computers only read settings after a check-in (every
5 minutes), and Android polls one key for a beep.

| # | Work | Size |
|---|---|:-:|
| 2.1 | **Message catalogue** in `docs/protocol.md`: every type, its fields, limits, direction and which client version understands it. | S |
| 2.2 | **Command list per device.** `sm:d:<id>:cmd` becomes a list like a server's. Each command has an id, type, expiry and signature; the device answers `ack` and `res` in `:in`. Runs at most once. | M |
| 2.3 | **Computers:** the Go agent waits on its list (`BLPOP`), so a command arrives in about a second. | M |
| 2.4 | **Android:** try Upstash's `SUBSCRIBE` over HTTPS instead of polling every 30 s; Upstash REST has no blocking reads. Keep polling as the fallback. | M |
| 2.5 | **Capabilities:** each client reports what it supports, and the dashboard only offers that. Servers already do this. | S |
| 2.6 | **Command log** on the device page: sent, received, done, failed or expired. | S |
| 2.7 | **Old clients:** existing beep and settings keep working until a device updates; widen its Redis user at its first check-in, as was done for 1.2 phones. | M |

**Redis cost to watch.** Android polling is about 87,000 commands a month per phone today.
A computer waiting in 2-minute blocks and checking in every 5 minutes is about 30,000 a month
if it's never switched off. 2.4 should cut the phone figure sharply; measure it on the System page.

**Done when**
- A test command reaches Mac, Windows, Linux and Android and its result shows on the page.
- An expired, replayed, unsigned or wrong-device command does nothing (attack tests).
- A phone and a computer on today's versions still check in and beep.

## Phase 3: connect in one step

**Goal:** someone who isn't technical connects a device without help. Most of this is built;
the phase makes it reliable.

| # | Work | Size |
|---|---|:-:|
| 3.1 | **Show the one command right on the "Add device" page**, with a copy button per system. The link page stays for sending to someone else. | S |
| 3.2 | **Test on clean machines:** Windows 10 and 11, Intel and Apple silicon Macs, Ubuntu, Fedora; with and without an administrator. | M |
| 3.3 | **Sign the Windows agent and notarise the Mac one**, so security software doesn't stop it. | M |
| 3.4 | **Agent updates itself**, checksum-verified, triggered by a Phase 2 command. Without this, every later phase means reinstalling. | L |
| 3.5 | **Phone app:** scan a QR code *or* type the 6 digits. | S |
| 3.6 | **iPhone release** through TestFlight, then the App Store. | M |
| 3.7 | **Google Play readiness (X3):** declare the monitoring flag, drop removal protection from the Play build, and no location for partners or other adults. The direct `.apk` stays available. | M |

The commands, as they work today:

```sh
curl -fsSL https://<dashboard>/d/<code>/install.sh | sh      # Mac, Linux
irm https://<dashboard>/d/<code>/install.ps1 | iex           # Windows
```

**Needs:** the dashboard's address must be reachable over HTTPS from the computer for this
download. After that, everything goes through Redis.

**Done when:** each system in 3.2 goes from "Add device" to "Paired" with one paste, and an
agent updates itself without anyone touching the computer.

## Phase 4: parent limits and schedules

**Goal:** close the biggest gap against Qustodio and Family Link. Rules travel as signed
settings and are **enforced on the device**, so they hold without internet.

| # | Work | Size |
|---|---|:-:|
| 4.1 | **Rules per person (P9):** one set for a child, applied to all their devices, with a per-device exception. Everything below uses it. | M |
| 4.2 | **Pause now (P3)** on computers. The simplest enforcement, so it proves the path. | M |
| 4.3 | **Daily limit (P1)** on computers: warn at 5 minutes, then lock, and lock again until time is allowed. | L |
| 4.4 | **Bedtime and school time (P2)** on computers. | M |
| 4.5 | **Android trial, then build (P1 to P4).** A short trial first: how firmly can a normal app lock the phone or block another app, in a way Google Play accepts? | L |
| 4.6 | **Block or limit an app (P4)** on computers. | L |
| 4.7 | **Categories (P6):** gambling, social, games, dating. | M |
| 4.8 | **Ask for more time (P5)** and **new app alert (P7).** | M |

**Limits to say plainly in the product**
- Enforcement needs the administrator install. An agent running as the child can be removed
  by the child.
- Changing the clock must not add time: count time used, and compare the clock with the
  dashboard's at each check-in.
- A limit is per device in 4.3. One total across all of a child's devices needs them online
  to share it, so it comes after.

**Done when:** a child's Windows, Mac and Linux computer locks at the limit and at bedtime
with the network off, survives a restart, and the parent sees it happen.

## Phase 5: phones that respond

| # | Work | Size |
|---|---|:-:|
| 5.1 | **Push (X4)** through APNs and FCM: a wake-up with no personal data. The app then reads its Redis commands. | M |
| 5.2 | **Locate now, and ring for iPhone (X5).** | M |
| 5.3 | **iPhone screen time, limits and blocking (P8):** a Swift module in the React Native app, using Apple's Family Controls. **Blocked until Apple approves the entitlement.** | L |
| 5.4 | **Parent view in the app (P10):** alerts, the map, pause. Designed so it reads through Redis too, with the parent's own limited login. | L |

**Limits:** Apple doesn't guarantee silent pushes and advises no more than two or three an
hour. "Locate now" on iPhone therefore shows "asked, waiting", never a promise. Ring uses a
visible notification. With Family Controls, Apple may not let us send usage detail to the
dashboard; find out before designing the screens.

**Done when:** a locked Android phone answers "Locate now" within a minute, and an iPhone
rings while the app is closed.

## Phase 6: developer depth

Linux servers only, on the existing agent. Items 6.2, 6.3 and 6.6 are now planned in detail
in the [servers plan](plan-servers.md).

| # | Work | Size |
|---|---|:-:|
| 6.1 | **JSON query and WebSocket checks (D3).** | S |
| 6.2 | **Disk health, disk I/O and swap (D4),** with a failing-disk alert. | M |
| 6.3 | **Off-site database backups (D7)** to S3-compatible storage, with a restore test. | M |
| 6.4 | **Status page on your own domain, with subscribers (D9).** | M |
| 6.5 | **Unusual-usage alerts (D10).** | M |
| 6.6 | **Log search (D2).** Logs don't fit through Redis at volume. Keep them **on the server**, and send searches as commands that return matches. | L |

**Done when:** each new check raises and clears an alert, a backup is restored from S3 in a
test, and a log search returns without storing logs in Redis or the dashboard.

## Phase 7: company fleet

| # | Work | Size |
|---|---|:-:|
| 7.1 | **Policies by group (C2)** with **work hours only (C3)** and **company-owned or personal (C4).** Reuses the rules from 4.1; personal devices default to health only. | L |
| 7.2 | **Inventory (C5)** and **security posture (C7):** hardware, apps, disk encryption, firewall, antivirus. | M |
| 7.3 | **On-call and escalation (C9).** | M |
| 7.4 | **Patch status, then patching (C6)** for staff computers. | L |
| 7.5 | **Allowlisted actions on computers (C8).** The computer declares what's allowed, as servers do. Opt-in. | L |
| 7.6 | **Roles limited to some servers or teams (C10).** | L |

**Done when:** a new staff laptop picks up its team's policy by itself, collects nothing
outside work hours, and its owner can see exactly what's collected.

## Phase 8: scale and privacy

| # | Work | Size |
|---|---|:-:|
| 8.1 | **Export and delete one person's data (X6).** Bring this forward if you take on companies in the EU or UK. | M |
| 8.2 | **PostgreSQL (X7).** Required before hosting many accounts for other people. | M |
| 8.3 | **More languages (X8).** | M |
| 8.4 | **Plans and billing (X9),** only if you sell a hosted service. | L |

**Not planned yet:** P11 driving alerts, D8 preview deploys, D11 one-click apps, C11 lock and
wipe, C12 user provisioning.

---

## 3. Rules for every phase

1. **Only through Redis.** No new HTTP endpoint for a device. The three exceptions are in §1.
2. **Signed both ways,** with a key Redis never sees. Anything unsigned is ignored.
3. **Told first.** New kinds of collection are named on the pairing screen, and devices
   already paired are told before one is switched on.
4. **Tests include an attack:** another account, the wrong role, a forged message.
5. **Old clients keep working** until they update.
6. **Count the Redis commands** and note the cost in the change.
7. **Update** `features.md`, the changelog and the guide in the same change.

## 4. Risks

| Risk | What we do |
|---|---|
| Nesting roles gives a co-parent access to servers | 1.1 comes before 1.5, with a test over every URL |
| Apple delays or refuses Family Controls | Apply now; iPhones keep location, battery and SOS |
| Google Play refuses the app | A separate Play build; the direct download stays |
| Upstash becomes a single point of failure or cost | Servers and computers work with any Redis 6+; only phones need Upstash. Measure per device |
| Children get around limits | Administrator install, tamper alerts, and honest wording |

## 5. Confirmed (December 2026)

- **Nobody sees other people's details** unless they manage the account: Operators, Viewers
  and superusers lose location, screen time and websites (1.3).
- **A company adds only staff,** never children. It gets the parent *features*, applied to
  staff.
- **The REST API is removed completely.**

## 6. Progress

- **Done:** REST API removed; 1.1 to 1.4.
- **Next:** 1.5 and 1.6, nesting the account types.
