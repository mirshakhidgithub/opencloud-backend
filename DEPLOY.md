# Deploying Open Cloud (cabinet.opencloud.uz)

The server already runs **PostgreSQL** and **nginx**, so neither is containerised
here. What ships in Docker is the software we write plus Redis:

```
                 internet
                    │  443/tcp
              ┌─────▼──────┐
              │ nginx (host)│  TLS, one origin: cabinet.opencloud.uz
              └──┬───────┬──┘
     /api/v1/*   │       │   everything else
     /static/*   │       │
        ┌────────▼──┐  ┌─▼─────────────┐
        │ web :8000 │  │ frontend :3000│      both published on 127.0.0.1 only
        │ (gunicorn)│  │ (next start)  │
        └──┬─────┬──┘  └───────┬───────┘
           │     │             │ server-side calls → http://web:8000
     ┌─────▼─┐ ┌─▼──────┐      │
     │ redis │ │ worker │      └─ docker network `opencloud` (shared)
     │       │ │ beat   │
     └───────┘ └────┬───┘
                    │ 5432 over the docker gateway
            ┌───────▼────────┐
            │ PostgreSQL (host)│
            └─────────────────┘
```

Two compose stacks, one per repository, joined by an external network. They are
separate because the repositories are, and because the console can be rebuilt
without restarting anything that holds state.

---

## 1. Server prerequisites

```bash
docker --version && docker compose version   # 20.10+ for host-gateway
psql --version
nginx -v
```

Create the shared network once. The subnet is pinned so the database can be
opened to exactly this network and nothing wider:

```bash
docker network create --subnet 172.28.0.0/16 opencloud
```

## 2. PostgreSQL on the host

```bash
sudo -u postgres createuser opencloud --pwprompt
sudo -u postgres createdb opencloud --owner=opencloud
```

The containers reach the database through the docker gateway, so Postgres has to
listen on more than loopback and accept that network. Check the first before
changing it — a host already serving other applications usually listens widely
already, and `listen_addresses` is the one setting here that needs a **restart**,
which interrupts every other database on the box:

```bash
sudo -u postgres psql -tAc 'show listen_addresses'    # '*' → nothing to change
```

The access rule is narrow on purpose — this role, this database, this docker
network — and `pg_hba.conf` only needs a **reload**, so nobody else's connections
are dropped:

```bash
# /etc/postgresql/<version>/main/pg_hba.conf
host    opencloud    opencloud    172.28.0.0/16    scram-sha-256

sudo -u postgres psql -c 'select pg_reload_conf()'
```

Make sure the host firewall does not expose 5432 to the world; only the docker
bridge needs it.

## 3. Backend

```bash
git clone <backend repo> /srv/opencloud/backend
cd /srv/opencloud/backend
cp .env.example .env
```

Fill `.env`. The values that must not be left at a default — production settings
refuse to start otherwise, which is the point:

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(64))"                       # DJANGO_SECRET_KEY
python3 -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"  # TOKEN_VAULT_KEY
```

```ini
DJANGO_DEBUG=false
DJANGO_ALLOWED_HOSTS=cabinet.opencloud.uz,admin-cabinet.opencloud.uz,127.0.0.1,localhost,web,web-admin
CORS_ALLOWED_ORIGINS=https://cabinet.opencloud.uz
CSRF_TRUSTED_ORIGINS=https://cabinet.opencloud.uz
FRONTEND_BASE_URL=https://cabinet.opencloud.uz
DATABASE_URL=postgres://opencloud:PASSWORD@host.docker.internal:5432/opencloud
ZADARA_SERVICE_ACCOUNT=...        # service (cloud-admin) credentials
ZADARA_SERVICE_USERNAME=...
ZADARA_SERVICE_PASSWORD=...
ZADARA_SERVICE_PROJECT=...
BILLING_SELLER_NAME=...           # and INN / ADDRESS / ACCOUNT — see §7
```

Two of these fail quietly rather than loudly. `FRONTEND_BASE_URL` goes into the
password-reset e-mail Zadara sends, so a leftover `localhost:3000` reaches real
inboxes. And **`web` and `web-admin` must both be in `DJANGO_ALLOWED_HOSTS`**: each
console's route guards call `http://web:8000/api/v1/auth/me` (the cabinet) or
`http://web-admin:8000/api/v1/platform/auth/me` (the admin panel) over the docker
network, and without the hostname Django answers 400 DisallowedHost, which the
guard cannot distinguish from "not signed in" — every page behind the login
redirects to /login and the console is unusable while looking healthy. Both
processes read this one `.env`, so the list carries both public domains and both
service names.

### The provisioning password (a file, not `.env`)

Self-service orders are turned into cloud accounts by a separate MSP login,
`msp_provisioner` (Symp API policies: `IdentityFullAccess`, `QuotasFullAccess`,
`VPCFullAccess`, `StratoReadOnlyAccess`; no MFA — nobody is there to answer it).
It can create accounts, users and quotas anywhere in the cloud, so its password
does **not** go in `.env`: that file reaches every container, the public cabinet
API included. Account, user name and project do go in `.env`
(`ZADARA_PROVISIONER_ACCOUNT/USERNAME/PROJECT`); the password goes in a file that
compose mounts into the **worker alone** — the only process that creates accounts.

```bash
cd /srv/opencloud/backend                              # as root
install -d -m 700 secrets
# The stack does not start without the file. Until the account exists, leave it
# empty: the worker then just reports provisioning as not configured.
install -m 600 /dev/null secrets/zadara_provisioner_password
# The password is typed at a hidden prompt, so it lands in no shell history:
read -rsp 'Provisioner password: ' PW && printf '%s' "$PW" > secrets/zadara_provisioner_password; unset PW; echo
chown 10001 secrets/zadara_provisioner_password && chmod 400 secrets/zadara_provisioner_password
```

Owner `10001` is the uid the containers run as; without swarm, compose mounts
the file with its host owner and mode, so nobody else on the host or in other
containers can read it. `secrets/` is in `.gitignore` and `.dockerignore`.

Production refuses to start if the password appears anywhere else: as
`ZADARA_PROVISIONER_PASSWORD` in the environment (e.g. left in `.env`), or in
any process but the worker (`OPENCLOUD_PROCESS`, set per service in the compose
file). After `up`, check it from the worker — read-only, it creates nothing:

```bash
docker compose -f docker-compose.prod.yml exec worker python manage.py zadara_provisioner_check har-test
```

A `✗ … → needs <Policy>` line names the Symp API policy the account is missing.

```bash
docker compose -f docker-compose.prod.yml up -d --build
docker compose -f docker-compose.prod.yml ps          # web and web-admin healthy
curl -fsS http://127.0.0.1:8010/api/v1/health         # cabinet API
curl -fsS http://127.0.0.1:8020/api/v1/health         # platform admin API
```

Ports: **8010** the cabinet API, **8020** the platform admin API, **3010** the
cabinet, **3020** the admin panel — not 8000/3000, because this host already runs
other applications there. `WEB_PORT` / `WEB_ADMIN_PORT` / `FRONTEND_PORT` move
them, and the nginx upstreams must say the same.

`web-admin` is the same image as `web` with `PLATFORM_ADMIN_PROCESS=true`, which
gives it a URLconf holding only `/api/v1/platform/*`. Two checks that it is
wired correctly, both of which should fail:

```bash
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8020/api/v1/user/vms   # expect 404
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8010/api/v1/platform/accounts  # expect 404
```

Migrations run when `web` starts, so a deploy can never serve against a schema it
does not match. `web-admin` runs the same image but is given an explicit gunicorn
command that skips them: the two share one database, and one migrator is the only
safe number — both running the image's default CMD would race for the migration
lock on every deploy. If `web-admin` comes up first after a schema change it will
error until `web` has migrated, which is the right way round.

## 4. Frontend

`next build` wants a couple of gigabytes of RAM. On a host shared with other
people's processes, build the image somewhere else and load it instead of letting
the OOM killer choose a victim:

```bash
# elsewhere — --platform matters: an arm64 image from an Apple Silicon machine
# loads on the server without complaint and then restart-loops with exit 255
docker build --platform linux/amd64 -t opencloud-frontend:prod .
docker save opencloud-frontend:prod | gzip -1 | ssh HOST 'gunzip | sudo docker load'

# on the host — no --build, so it uses the image that was just loaded
git clone <frontend repo> /srv/opencloud/cabinet-tz
cd /srv/opencloud/cabinet-tz
docker compose -f docker-compose.prod.yml up -d --build   # no .env needed here:
                                                         # the compose sets both
                                                         # values the image wants
curl -fsS -o /dev/null -w '%{http_code}\n' http://127.0.0.1:3010/login   # 200
```

`NEXT_PUBLIC_*` is compiled into the browser bundle, so changing either of those
two needs `up -d --build`, not a restart.

## 5. nginx and TLS

TLS is the existing `*.opencloud.uz` wildcard — nothing to issue, nothing to
renew, and the site file already points at where this host keeps it
(`/etc/ssl/opencloud.crt` + `.key`), so it is copied as-is.

```bash
sudo cp deploy/nginx/cabinet.opencloud.uz.conf /etc/nginx/sites-available/
sudo ln -s /etc/nginx/sites-available/cabinet.opencloud.uz.conf /etc/nginx/sites-enabled/
sudo nginx -t && sudo systemctl reload nginx

# The chain, not just the leaf: nginx sends only what this file contains.
grep -c 'BEGIN CERTIFICATE' /etc/ssl/opencloud.crt        # more than 1
openssl s_client -connect cabinet.opencloud.uz:443 -servername cabinet.opencloud.uz \
  </dev/null 2>/dev/null | grep -E 'Verify return code'   # 0 (ok)
```

`X-Forwarded-Proto` is not optional. nginx owns the http→https redirect (the
compose sets `SECURE_SSL_REDIRECT=false`, because a redirect inside the stack
would break the console's own server-side calls), but Django still needs the
header to know a request arrived over TLS — it marks cookies and builds absolute
URLs from it.

## 6. Check it is actually working

```bash
curl -sI https://cabinet.opencloud.uz/login | head -1                  # 200
curl -s  https://cabinet.opencloud.uz/api/v1/health                    # {"data": ...}
```

Then in a browser: sign in with a real Zadara account, switch project, open
Compute — the VM list is the first screen that proves the service token, the
vault and Redis are all working together.

## 7. Before anyone is billed

- **Seller requisites.** `BILLING_SELLER_{NAME,INN,ADDRESS,ACCOUNT}` must be
  filled or the API refuses to issue an invoice (`requisites_incomplete`). VAT is
  off (`BILLING_VAT_RATE=0`) unless the invoice has to carry tax.
- **Tariffs.** Applied automatically: the web container runs
  `ensure_default_tariff` on every start, which creates the platform price list
  if — and only if — no tariff exists at all. An installation therefore never
  measures usage it charges nothing for, which is the one mistake that cannot be
  repaired later: an invoiced month cannot be re-priced. To change prices
  afterwards, or to give one account its own list:
  `docker compose -f docker-compose.prod.yml exec web python manage.py set_tariff --help`
- **The daily snapshot.** It is the only source of billing history and a missed
  day can never be recovered. Take one immediately so today is measured rather
  than waiting for beat:

  ```bash
  docker compose -f docker-compose.prod.yml exec web python manage.py capture_usage
  ```

  `BILLING_SNAPSHOT_HOUR/MINUTE` are UTC; Tashkent is UTC+5. Check the morning
  after that yesterday is there — beat running is not proof that it ran.

## 8. Backups

Invoices are the only data in the system that cannot be rebuilt from the cloud:
everything else is a cache of what Zadara already knows, but an issued document
carries a number, frozen prices and both parties' requisites. Back the database
up on the host, where Postgres lives:

```bash
# /etc/cron.d/opencloud-backup
30 1 * * * postgres pg_dump -Fc opencloud > /var/backups/opencloud/$(date +\%F).dump
```

Keep at least a month, and restore one into a scratch database once — a backup
nobody has restored is a hypothesis.

## 9. Updating

```bash
cd /srv/opencloud/backend   && git pull && docker compose -f docker-compose.prod.yml up -d --build
cd /srv/opencloud/cabinet-tz && git pull && docker compose -f docker-compose.prod.yml up -d --build
```

Rolling back is the same command on an earlier commit. A migration that has
already applied does not roll back with it — check `git log` for new migrations
before reverting past one.

## 10. Logs

```bash
docker compose -f docker-compose.prod.yml logs -f web worker beat
sudo tail -f /var/log/nginx/cabinet.opencloud.uz.error.log
```
