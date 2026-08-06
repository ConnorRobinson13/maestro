# DEPLOY.md — running Maestro on your own hardware

Start-to-finish runbook for deploying the Maestro stack on a single Linux box
(Connor's reference deploy: WSL2 + Docker Desktop with an RTX GPU for Ollama;
everything below also works on bare Linux with the nvidia container toolkit).

Steps marked **`[!] operator`** touch the host OS or external accounts and are
executed by the human operator (Connor) — they cannot be done from inside the
repo. Everything else is scripted/committed.

---

## 0 · Prerequisites

- Docker Engine or Docker Desktop (compose v2), with WSL integration enabled
  if on Windows.
- NVIDIA GPU + container toolkit for Ollama (`docker run --gpus all` must
  work). CPU-only works but local inference will be slow.
- `git`, and Python 3.12 + `pip install -r orchestrator/requirements.txt` on
  the host only if you want to run tooling (`maestro.migrate --status`,
  pytest) outside containers.

## 1 · Clone + layout

The systemd units assume the repo lives at **`/opt/maestro`**. Either clone it
there or symlink your working checkout:

```bash
sudo ln -s ~/development/project_ironman /opt/maestro   # [!] operator
```

## 2 · Secrets — `infra/.env`

```bash
cd infra && cp .env.example .env    # then fill values — see comments in the file
```

Minimum for a working stack: `POSTGRES_PASSWORD`. For real operation also set
`WINDMILL_TOKEN` (created in step 4), and — for anything reachable beyond
localhost — `MAESTRO_WEBHOOK_SECRET` + `MAESTRO_API_TOKEN`
(`openssl rand -hex 32` each). **`.env` is gitignored; never commit it.** No
secret value ever appears in compose files — they are `${VAR}` handles only
(DESIGN.md §4.3).

## 3 · First `up`

```bash
docker compose -f infra/docker-compose.yml up -d --build
```

What happens, in order: postgres initializes (first boot runs `init.sql`,
which also creates the `windmill` database) → the one-shot **`migrate`**
service applies every `infra/postgres/migrations/*.sql` via
`python -m maestro.migrate` → the **orchestrator** host starts only after
migrate exits 0. Verify:

```bash
docker compose -f infra/docker-compose.yml logs migrate   # "done — N applied" / "up to date"
curl -s localhost:8002/health                             # {"ok":true,"agents":N,"schema":{"status":"ok",…}}
docker ps --filter name=infra- --format '{{.Names}}\t{{.Status}}'   # (healthy) across the board
```

## 4 · Windmill workspace + token  `[!] operator`

1. Open http://localhost:8000, create the admin account and the `ironman`
   workspace (or set `WINDMILL_WORKSPACE` in `.env` to your name).
2. User settings → Tokens → create a token; put it in `.env` as
   `WINDMILL_TOKEN`, then `docker compose -f infra/docker-compose.yml up -d`
   to restart the host with it.
3. Point Windmill's workspace **error handler** at the host so failures push:
   POST `http://orchestrator:8002/module/failure` with header
   `X-Maestro-Secret: <MAESTRO_WEBHOOK_SECRET>`. (The 30s watch poll is the
   backstop if you skip this.)
4. Note (NATIVE_MODE): the stack runs Windmill with `NATIVE_MODE: "true"` —
   native workers execute quick scripts; if you add heavyweight flows that
   need full workers, adjust `NUM_WORKERS`/worker groups in Windmill.

## 5 · Cockpit (frontend)

Not containerized. Dev mode:

```bash
cd frontend && npm ci && npm run dev    # http://localhost:3000 → host on :8002
```

If the cockpit runs anywhere other than `http://localhost:3000`, add that
origin to `MAESTRO_CORS_ORIGINS` in `.env`.

## 6 · Lifecycle: systemd timers  `[!] operator`

`restart: "no"` on every service is deliberate — systemd owns the lifecycle:

| Unit | Schedule | Action |
|---|---|---|
| `maestro-backup.timer` | daily 00:30 | `infra/backup.sh` — pg_dump maestro + windmill |
| `maestro-shutdown.timer` | daily 01:00 | OS poweroff (maintenance window) |
| `maestro-start.timer` | daily 09:00 | `docker compose up -d` (after BIOS/WoL boot) |

Install (WSL note: systemd must be enabled in `/etc/wsl.conf`; the 1AM
poweroff shuts the WSL VM, and morning start requires the box itself to be on
— on a real server enable RTC wake or WoL in BIOS):

```bash
cd /opt/maestro/infra/systemd && sudo ./install.sh
```

## 7 · Private access — Tailscale  `[!] operator`

Internal services (host :8002, Windmill :8000, Grafana, Postgres) must NOT be
port-forwarded to the internet. Reach them from your other machines over
Tailscale:

```bash
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up                        # auth in browser
tailscale ip -4                          # e.g. 100.x.y.z
```

Then e.g. `http://100.x.y.z:8002/health` from any device on your tailnet.
Optionally `sudo tailscale serve https / http://localhost:8002` for TLS.
Set `MAESTRO_API_TOKEN`/`MAESTRO_WEBHOOK_SECRET` before exposing the host
beyond localhost, and add any cockpit origin to `MAESTRO_CORS_ORIGINS`.

## 8 · Public cockpit — Cloudflare tunnel  `[!] operator`

Only the cockpit goes public; it talks to the host API, so tunnel BOTH
hostnames and keep auth on:

```bash
# one-time
cloudflared tunnel login
cloudflared tunnel create maestro
cloudflared tunnel route dns maestro cockpit.example.com
cloudflared tunnel route dns maestro maestro-api.example.com
```

`~/.cloudflared/config.yml`:

```yaml
tunnel: maestro
credentials-file: /home/YOU/.cloudflared/<TUNNEL_ID>.json
ingress:
  - hostname: cockpit.example.com
    service: http://localhost:3000
  - hostname: maestro-api.example.com
    service: http://localhost:8002
  - service: http_status:404
```

Run `cloudflared tunnel run maestro` (or install its service). Then:
`MAESTRO_CORS_ORIGINS=https://cockpit.example.com` in `.env`, point the
cockpit's host base URL at `https://maestro-api.example.com`, and REQUIRE
`MAESTRO_API_TOKEN` (set it before the tunnel goes live — operator writes are
otherwise open). Strongly consider Cloudflare Access in front of both
hostnames.

## 9 · Backups + restore

`infra/backup.sh` (scheduled by `maestro-backup.timer`, or run by hand) dumps
both databases in `pg_restore` custom format to `/opt/maestro/backups`
(override with `BACKUP_DIR=`), keeps `KEEP_DAYS` (default 14) days.

Restore into a fresh stack:

```bash
docker compose -f infra/docker-compose.yml up -d postgres   # postgres only
cat backups/globals-<STAMP>.sql | docker exec -i infra-postgres-1 psql -U maestro -d postgres
#   ("role maestro already exists" errors here are EXPECTED — init created it)
docker exec -i infra-postgres-1 pg_restore -U maestro -d maestro --clean --if-exists \
  < backups/maestro-<STAMP>.dump
docker exec -i infra-postgres-1 pg_restore -U maestro -d windmill --clean --if-exists \
  < backups/windmill-<STAMP>.dump
docker compose -f infra/docker-compose.yml up -d            # rest of the stack
python -m maestro.migrate --status   # run from the REPO ROOT (reads infra/.env)
```

Quarterly fire-drill: verify a dump actually restores
(`pg_restore --list backups/maestro-<latest>.dump | head`).

## 10 · Troubleshooting

- **Host unhealthy / `/health` refused** — `docker compose logs orchestrator`;
  most common cause is `migrate` failing (its logs name the exact migration +
  SQL error; fix, then `up -d` again — applied migrations never re-run).
- **Host exits at startup with `SCHEMA MISMATCH`** — the database is missing
  migrations this build needs (`python -m maestro.migrate` applies them; the
  compose stack does it for you). The guard is deliberate: a host booted
  against an out-of-date schema half-works, and `/health` would look green.
  `MAESTRO_SCHEMA_GUARD=warn` downgrades the refusal to a loud log if you must
  boot anyway; `off` skips the check.
- **A stale host answering :8002** — if you ever ran uvicorn by hand, kill it
  (`pgrep -af uvicorn`); the container can't bind while it lives. `curl -s
  localhost:8002/health | jq .schema` names this case too: an old process
  against a migrated database reports `"status":"ahead"` with `ok:false`.
- **Windmill crashloop on fresh box** — postgres init only runs on an empty
  volume; if you wiped `postgres_data` partially, `windmill` DB may be
  missing: `docker exec infra-postgres-1 psql -U maestro -d postgres -c
  'CREATE DATABASE windmill'`.
- **Ollama slow / CPU-bound** — check `docker exec infra-ollama-1 nvidia-smi`;
  if empty, the nvidia container toolkit isn't wired into Docker.
- **Never** run `docker compose down -v` on a live deploy — `-v` deletes the
  postgres volume. Backups exist, but still.
