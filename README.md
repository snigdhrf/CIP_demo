# Rinsewise: CIP intelligence for food and beverage plants

Rinsewise watches every Clean-in-Place (CIP) run as it happens. It checks each step against its validated
time limit, raises an alert the moment a clean goes off-spec, and keeps a named, time-stamped audit trail
for quality teams. It also tracks the water each clean drains and the plant's daily water use against
targets.

This folder is the client-facing product. It is multi-tenant: each customer company gets its own
branded sign-in link, users and isolated data. It contains no client names or data: the demo plant,
"Northfield Dairy", is an anonymised copy of real CIP logs from a dairy site. Every line and equipment name
has been changed, and the dates are moved.

## Run it

```bash
cp .env.example .env        # then edit it: see "Before going live"
docker compose up -d --build
```

The same single command works on a Mac (Docker Desktop or Colima) and on an EC2 host. It starts PostgreSQL
(`db`) and the app (`rinsewise`). The app waits for the database, runs migrations,
seeds the demo, and then serves on port 7080. The first start takes about a minute.

| URL | Who | Demo credentials |
|---|---|---|
| `http://<host>:7080/platform` (or just `http://<host>:7080`) | Platform console (platform **Tenant Admin**) | `tenantadmin` / `demo123` |
| `http://<host>:7080/s0qo2jrloryv/login` | Rinsewise demo tenant (its **Tenant Admin**) | `admin` / `demo123` |

The demo id `s0qo2jrloryv` comes from `DEMO_TENANT_ID` in `.env`. Every other tenant gets a random
12-character id when it is onboarded. Company names never appear in URLs, and an unknown id shows the same
generic "not found" page as a wrong one. Stop with `docker compose down`; add `-v` to wipe all tenants,
users and uploads.

On start the app loads the plant's history, up to two plant days before the end of the data, and then waits.
Press **Start replay** in the sidebar (Tenant Admin or operator) to play the rest at 60× speed (one plant day takes
24 minutes), and **Stop replay** to pause it. A replay that nobody stops pauses by itself after 10 minutes; starting
it again continues where it was. After the last reading the button reads **Replay again** and starts over. While it
waits, the replay uses no CPU. The data is shifted so it always ends today, so the demo never looks stale.

| Setting in `.env` | Default | Meaning |
|---|---|---|
| `UI_REFRESH_SECONDS` | 15 | How often an open page asks for new figures, in seconds. Hidden browser tabs ask for nothing. |
| `REPLAY_REFRESH_SECONDS` | 1 | The same, while a replay is playing. |
| `REPLAY_MAX_MINUTES` | 10 | A started replay stops by itself after this long. 0 = no limit. |
| `REPLAY_AUTOSTART` | 0 | 1 = the replay starts with the app and loops for ever (no time limit). |

Run `docker compose up -d` after changing them.

The demo opens with most of its history already reviewed. Every alert older than a week is acknowledged,
along with the oldest 70% of the last week, so Alerts shows only the newest 30% plus whatever the replay
raises live. These reviews are signed by "QA team", "Shift supervisor" or "Hygiene lead" and marked
`demoBacklog` in the audit trail. Change the share with `DEMO_BACKLOG_REVIEWED` in `.env` (0 leaves every
alert open).

## Tenants and roles

Each tenant (customer company) has its own PostgreSQL schema `t_<code>`. It holds the tenant's alerts,
audit trail, runs, targets and users, and all of its data. There is no file storage. The `public` schema
holds only the tenant list and the platform users.

Uploaded files are read once, when they arrive, and their rows are written to tables. Restarts and replays read
the tables, never the workbooks, and the replay streams its readings from the database a few hours at a time. The
database lives in the `rinsewise-pg` Docker volume. The workbook itself is not kept. A file that cannot be read is refused and changes nothing. Removing an upload removes its rows.

| Table | Holds | Comes from |
|---|---|---|
| `data_files` | One row per upload: name, kind, size, row count, load statistics | every upload |
| `cip_readings` | One row per one-minute reading (time, object, recipe, step, temperatures, flows, conductivity) | `CIP_Log*.xlsx` |
| `reference_limits` | One row per sheet row, values as JSON | `CIP Reference Limits.xlsx` |
| `water_consumption` | One row per day: meter reading and consumption | `Water Consumption.xlsx` |
| `site_settings`, `cip_lines` | Plant name and texts; display names of the CIP stations | `site.json` |
| `object_aliases` | Log equipment name to reference-workbook row | `object_aliases.json` |
| `branding_assets` | Logo images | logo uploads |
| `rule_sets` | The proposed temperature, flow and conductivity rules | `app/rules/proposed_tact_rules.json`, copied in when the tenant is created |

The tenant is taken from the signed login token, never from the URL. Each request runs with its database
search path set to that one tenant's schema. A token for one tenant cannot read another tenant's data
or logos, even if the URL is changed. The tests in `app/tests/` check this.

| Role | Signs in at | Can |
|---|---|---|
| Platform **Tenant Admin** | `/platform` | Onboard tenants. Edit name, branding and theme. Upload a tenant's CIP data files. Issue gateway tokens. Regenerate a tenant's sign-in id (the old link stops working). Disable or enable a tenant. Cannot open a tenant's app. |
| Tenant **Tenant Admin** | `/<id>/login` | Everything in the app, plus the **Users** page: add, edit, disable, delete and reset passwords. Cannot remove the last Tenant Admin. |
| Operator | `/<id>/login` | Acknowledge alerts and set water targets. No user management. |
| Viewer | `/<id>/login` | Read-only. |

Acknowledgements and target changes are recorded under the signed-in user's name.

### Onboarding a tenant

In `/platform`, choose **New tenant** and fill in the following. A live preview shows the sign-in page and
the app as you edit.
- Company name and an optional code.
- Sign-in headline and tagline.
- Up to five logos: main, dark background or sidebar, small icon or favicon, sign-in page, and report or
  PDF.
- A theme: one of eight presets or a custom primary colour, plus a dark, light or brand sidebar.
- The first Tenant Admin.

Anything left empty falls back to the Encytics defaults.

Saving creates the tenant's schema, runs its migrations and shows the sign-in link to send. The link is
built from the address you are browsing on, so it is correct on localhost, an IP or a domain.

A new tenant starts with no data. Give it data in one of two ways:
- **Replay:** upload its exports under **CIP data**, then choose **Reload**. See the table below.
- **Live:** create a **gateway token**. The plant gateway sends one-minute readings to `POST /api/readings`
  with `Authorization: Bearer <token>`. The schema is at `/api/readings/schema`. **Revoke** invalidates
  every gateway token of that tenant.

| File | What it is |
|---|---|
| `CIP_Log*.xlsx` | CIP station log reports, one row per minute (column headers on Excel row 14) |
| `CIP Reference Limits.xlsx` | Validated step times and flows per asset (sheets `Summary`, `Process CIP Water Consumption`) |
| `Water Consumption.xlsx` | Optional: daily flow-meter readings (`Date`, `FM reading`, `Per Day Consumption`) |
| `site.json` | Optional: plant name and display names of the CIP stations |

## Before going live

Set these in `.env`, then run `docker compose up -d`:

1. **`JWT_SECRET`**: a long random value, e.g. `openssl rand -hex 32`. It signs every login token. If it is
   empty, a built-in development secret is used and the app logs a warning. Changing it signs everyone out.
2. **`PLATFORM_ADMIN_PASSWORD`**: the platform Tenant Admin's password. It is re-applied on every start.
3. `POSTGRES_PASSWORD`. Also `DEMO_ADMIN_PASSWORD`, or `SEED_DEMO=0` to leave the demo tenant out.

Serve it behind HTTPS (for example a load balancer or a reverse proxy in front of port 7080). Sign-in ids
are kept out of the `Referer` header, but they are still sent in every request URL.

## Updating

```bash
git pull
docker compose up -d --build
```

Migrations run on start: platform tables first, then each tenant schema up to the current version. Each is
guarded by a database lock, so a restart mid-update is safe. Tenant data, users, imported CIP data and logos
all live in the `rinsewise-pg` volume and are kept.

**First start after the file-store version.** Earlier versions kept uploads and logos in a
`rinsewise-files` volume. To move them into the database, add `- rinsewise-files:/files` under the
`rinsewise` service's `volumes` (and `rinsewise-files:` under the top-level `volumes`) for one start. Every
file and logo the database does not have yet is imported. Then remove those two lines again. When you are
happy, delete the old volume with `docker volume rm rinsewise_rinsewise-files`. The demo tenant needs none
of this: it is imported again from `demo-data/`.

**First start after the single-tenant version.** The old single-tenant SQLite state (the
`rinsewise-state` volume, with its acknowledgements and targets) is not carried over. The app no longer
mounts it, and the Rinsewise demo tenant is rebuilt from `demo-data/` with fresh users. Once you are happy,
remove the old volume with `docker volume rm rinsewise_rinsewise-state`. Any seeded demo logos or texts
that are missing are restored on every start.

## Tests

```bash
docker compose --profile test run --rm --build tests
```

The tests run against a throwaway database (`rinsewise_test`) and leave app data alone. They cover:
- **Tenant isolation:** schemas, search path, imported data and logos, forged or other-tenant tokens.
- **Data import:** readings, reference limits, water use and site settings loaded from the database match
  the source workbooks exactly; bad uploads are refused; removing an upload removes its rows.
- **Role boundaries:** platform versus tenant, Tenant Admin versus operator and viewer, last-admin
  protection, gateway tokens.
- **URL ids:** unknown, reserved, disabled and regenerated ids.

## Without Docker

You need Python 3.12 and a PostgreSQL 14 or later database:

```bash
cd app && pip install -r requirements.txt
DATABASE_URL=postgresql://user:pass@localhost:5432/rinsewise \
  DEMO_DATA_DIR=../demo-data JWT_SECRET=dev python scripts/platform_server.py
```

Then open `http://localhost:7000/platform` (set `PORT` to change it).

## What to show (5-minute walkthrough)

1. **Overview.** The headline states what happened in the selected period: cleans over limit, CIP hours
   beyond spec, and the right-first-time rate. Click a day in *Daily cleans* to see that day's breakdown.
2. **Plant floor.** Every tank and line, colour-coded. Watch a clean move through its programme live.
   Click a tile to see that asset's history and the pattern behind it.
3. **Alerts.** Open one. It shows each step's time against its limit, and the temperature, flow,
   conductivity and time readings the alert was based on. Acknowledge it with a note; it is signed with your name.
4. **Water.** Water drained per day by station, the plant's meter readings and the biggest users. Set a
   daily target and it appears on the charts.
5. **Audit trail.** Every alert, review and target change, exportable as a CSV.

Press **Start replay** first: new alerts pop up as toasts while the replay runs.

## Personalise a demo for a prospect

Onboard the prospect as a tenant in `/platform`, with their logos, colours and tagline. Then upload their
CIP exports to that tenant (see the table above). Their link shows only their own brand and data.

Alerts for the demo tenant can also go to Microsoft Teams or email. See the `CIP_TEAMS_WEBHOOK` and
`CIP_SMTP_*` settings in `docker-compose.yml`.

## What is real and what is suggested

- **Time rule (on).** A step alerts when it runs more than 10% over its validated time. This is the rule
  the demo shows.
- **Temperature, flow and conductivity rules (suggested).** These limits were derived from historical data.
  They appear in each alert's sensor charts for discussion, but raise no alerts until a plant's process
  team confirms them (`CIP_PROPOSED_RULES=alert`).
- **Water.** Drained water is measured from the return flow during tank drain-down. Plant consumption
  comes from the site meter file as recorded.
