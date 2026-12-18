# Tracelet — operations runbook

How to run production. Every procedure here has been done on the real box; the date says
when. Commands are copy-paste ready. Values that are secret or private (tokens, the chat ID,
passwords, the VM's address) never appear here: they live in the owner's password manager.

Production, today: one GCP e2-micro (Debian 12, 1 vCPU, 1 GB RAM, 2 GB swap, 30 GB disk),
the checkout at **`/opt/tracelet`** (owner `swaro`, group `docker`, mode 2775), reached only
through Cloudflare (ADR-0033, ADR-0038): links on **https://go.soliton.in**, the dashboard on
**https://tracelet.soliton.in**. The origin's ports accept Cloudflare's addresses only (§8).
Images come from Docker Hub, `swarooprayker/tracelet-api` and
`swarooprayker/tracelet-caddy`, tagged with the 12-character commit (ADR-0026).

Reach the VM from the owner's PC:

```bash
gcloud compute ssh <instance> --zone <zone>
```

On the VM, **every compose command uses the production override** without a flag:
`.env` sets `COMPOSE_FILE=docker-compose.yml:docker-compose.prod.yml`.

**Run `tl` and compose as `swaro`**, which owns `.env` (0600) and `secrets/cf-origin/` (0700).
The browser SSH session logs in as a different user, which can read neither, so prefix:
`sudo -u swaro sh -c 'cd /opt/tracelet && ./scripts/tl <task>'`. Files created there with
`sudo nano` belong to root: `chown` them to `swaro:docker` afterwards (§8a step 2).

---

## 1. What lives where

| Thing | Where | Notes |
|---|---|---|
| Configuration and secrets | `/opt/tracelet/.env` | `swaro:docker`, mode 0600. A copy is in the owner's password manager |
| IP and TOTP encryption key | `/opt/tracelet/secrets/ip_key` | uid 10001 (the api's user), mode 0400, 64 hex characters. A copy is in the password manager. **Not in any backup** (ADR-0007) |
| Database, backups, geo databases, certificates, fallback pages | Docker volumes `tracelet_*` | `docker compose down -v` deletes them all |
| What was deployed when | `/opt/tracelet/.deploy/history` | Time, tag, outcome, and the image digests that actually ran |
| Cloudflare Origin CA certificate and key | `/opt/tracelet/secrets/cf-origin/origin.pem`, `origin.key` | The key 0600 (§8a). In the password manager. Not in any backup |
| Password pepper, Brevo API key | `/opt/tracelet/.env` (`TRACELET_PASSWORD_PEPPER`, `TRACELET_BREVO_API_KEY`) | Losing the pepper means every admin resets through §9's CLI (ADR-0036) |
| Host baseline | `/etc/...` files from `deploy/host/` | §7 |

**The password-manager note** holds `.env` and `ip_key`, nothing else. Rules learned in the
restore drill (ERRORS E84):

- Store the file's lines exactly: no heading line inside the `.env` text.
- **Re-copy `.env` into the note after any change on the VM** -- a tuned value, a rotated
  token. On 2026-10-11 the note held two values from before the load-test tuning.
- `ip_key` is its own entry: 64 characters, `0-9a-f`, one line.

---

## 2. Regular duties

| When | What | Why |
|---|---|---|
| Weekly (the dashboard reminds after 7 days) | System Health → Backups → **Download** the newest backup to the PC | The only off-VM copy (F12.AC11, RISKS R11). A backup holds IPs only as ciphertext, so the file is safe to keep anywhere |
| When the banner shows | System Health: read the degradation banner | Stale geo database, a tripped breaker, a dead-lettered alert, low disk, a failed backup (F10.AC14) |
| After any `.env` change | Update the password-manager note | §1 |
| Monthly, automatic | Restore check of the newest backup into a scratch database | ADR-0022; the result is on System Health |

The box runs these itself (times in `TRACELET_REPORTING_TZ`, Asia/Kolkata):

| Time | Job | Setting |
|---|---|---|
| 02:00 | ASN profile rebuild, if a geo database changed (it slows every request for minutes, so only in the quiet hour; SPEC §11 row 34) | `TRACELET_GEODB_PROFILES_HOUR` |
| 03:00 | Nightly backup, then rotation (7 daily, 4 weekly) | `TRACELET_BACKUP_HOUR` |
| 1st of the month, after the backup | Restore check | ADR-0022 |
| Continuously | Geo database updates when due; a missing one is installed at once | F10.AC3 |

---

## 3. Release and deploy (routine)

On the **owner's PC**, from a clean commit (the release is exactly that commit):

```bash
./scripts/tl verify
./scripts/tl release --push
```

`tl release` builds both images from a `git archive` of `HEAD`, refuses a dirty tree,
checks that neither image carries a local trust root, and pushes. It prints the commit to
deploy.

On the **VM**:

```bash
cd /opt/tracelet && git fetch && git checkout <full commit> && ./scripts/tl deploy
```

`tl deploy` checks the host baseline (warns, never blocks), pins `TRACELET_IMAGE_TAG` in
`.env`, pulls, starts the database, migrates **with the new image**, starts everything, and
waits up to 120 s for the api to be healthy. It records the outcome and the image digests in
`.deploy/history`. Run it detached when the ssh session may drop:

```bash
nohup sh -c './scripts/tl deploy; echo TL_EXIT=$?' > ~/deploy.log 2>&1 &
```

Then, from the PC:

```bash
./scripts/tl live-check https://tracelet.soliton.in
```

Done on 2026-10-11 (`68d511cec87b`).

---

## 4. Rollback

Deploy the previous tag: check out the earlier commit and run `tl deploy`. The tags and the
digests that ran are in `.deploy/history`.

```bash
cd /opt/tracelet && tail -n 9 .deploy/history
git checkout <earlier full commit> && ./scripts/tl deploy
```

**Migrations are forward-only (F14.AC6).** If the release being rolled back applied a
migration, the old image may not run against the new schema; `alembic` will not go down.
Rolling back across a migration is a **restore** (§6) of the last backup taken before it --
and everything since that backup is lost. Read the release's commits for `alembic/versions`
before rolling back.

Docker Hub tags are mutable. If a tag was overwritten, pull by the digest recorded in
`.deploy/history` (`docker pull swarooprayker/tracelet-api@sha256:...`) and retag it.

---

## 5. First deploy on a new VM

1. **The VM:** e2-micro, Debian 12, 30 GB disk; firewall open on 22, 80 and 443 only; a 2 GB
   `/swapfile` in `/etc/fstab`. Docker Engine with the compose plugin; the deploying user in
   the `docker` group.
2. **The checkout:**
   ```bash
   sudo install -d -o "$USER" -g docker -m 2775 /opt/tracelet
   git clone https://github.com/swaroop-rayker/Tracelet.git /opt/tracelet
   cd /opt/tracelet && git checkout <released commit>
   ```
3. **Secrets.** Either fresh (a new system), which prints the names of what it made and
   never a value:
   ```bash
   ./scripts/tl secrets tracelet.soliton.in
   ```
   then fill in by hand the Telegram bot token, `TRACELET_TELEGRAM_OWNER_CHAT_ID`, and the
   MaxMind, IP2Location and IPinfo credentials, and **copy `.env` and `secrets/ip_key` into
   the password manager now**. Or, rebuilding an existing system, paste them from the note
   (§6 step 4).
4. **Host baseline** (§7), then **Cloudflare and the firewall** (§8a, §8):
   ```bash
   ./scripts/tl host-setup
   ```
5. **Deploy and create the owner:**
   ```bash
   ./scripts/tl deploy
   ```
   ```bash
   docker compose run --rm cli tracelet admin bootstrap --email <owner email> --name <name>
   ```
   The owner runs the second command themselves: it prints a one-time enrollment link.
   Then, in the dashboard: set the password, enrol TOTP, **save the 10 recovery codes**,
   verify the Telegram chat (Settings), and press "Send test message".
6. From the PC: `./scripts/tl live-check https://tracelet.soliton.in`.

---

## 6. Restore onto a new or wiped VM (ADR-0030)

What it needs: a backup `.dump` downloaded from the dashboard, and the password-manager note
(`.env`, `ip_key`). What it loses: everything since that backup was taken.

**Drill, 2026-10-11:** production wiped (`down -v`, `/opt/tracelet` removed, images pruned)
and rebuilt with exactly these steps. Counts and privileges equal to the pre-wipe record;
every `ip_enc` readable; the owner signed in with password and TOTP; MILESTONES M9.

1. **If the old system still runs**, take a fresh backup and download it: System Health →
   Backups → **Back up now**, wait for `ok`, **Download**. Check its SHA-256 against the row
   (`sha256sum` on the PC). Copy it to the VM:
   ```bash
   gcloud compute scp <file>.dump <instance>:~/ --zone <zone>
   ```
2. **Wipe**, only if rebuilding on the same VM (this deletes the database and every
   volume):
   ```bash
   cd /opt/tracelet && docker compose down -v && cd / && sudo rm -rf /opt/tracelet
   ```
3. **A fresh checkout** of the current release: §5 step 2.
4. **Secrets from the note**, by the owner (in the browser SSH session):
   ```bash
   sudo nano /opt/tracelet/.env
   sudo install -d -o swaro -g docker -m 2770 /opt/tracelet/secrets
   sudo nano /opt/tracelet/secrets/ip_key
   sudo chown swaro:docker /opt/tracelet/.env && sudo chmod 0600 /opt/tracelet/.env
   sudo chown 10001:10001 /opt/tracelet/secrets/ip_key && sudo chmod 0400 /opt/tracelet/secrets/ip_key
   ```
5. **Restore**, before anything else starts:
   ```bash
   cd /opt/tracelet && ./scripts/tl restore ~/<file>.dump
   ```
   It checks that the api image accepts `.env` (E84), refuses if the api is running or the
   database already has tables, restores in one transaction as the PostgreSQL superuser
   keeping owners and privileges, then **adopts** the backup: the file is copied into the
   backup volume and its row, which the dump holds as `running`, becomes `ok` with the
   restored counts; older rows whose files stayed behind become `pruned`. If the adoption
   alone fails, fix the cause and run the command it prints, **before** the api starts.
6. **Deploy:** `./scripts/tl deploy`. Migrations newer than the backup run now.
7. **Verify:**
   - The owner signs in with their existing password and TOTP code. The TOTP secret is
     sealed with `ip_key`, so this also proves the key.
   - System Health → Backups: the restored-from backup is `ok`; press **Verify now** on it.
   - A visit on a test link arrives as a Telegram alert.
   - `./scripts/tl live-check https://tracelet.soliton.in` from the PC.
   - The fallback pages and the geo databases come back by themselves within minutes (the
     api; the scheduler). The Origin CA certificate comes from the password manager (§8a). The ASN profiles wait for 02:00.

If the key is lost, the restore still works, but every `ip_enc` is unreadable and no admin
can pass TOTP. Generate a new key (`openssl rand -hex 32`, step 4's mode and owner), then the
owner clears and re-enrols two-factor with a one-time link (audited):

```bash
docker compose run --rm cli tracelet admin reset-totp --email <owner email>
```

---

## 7. Host baseline (ADR-0026)

Applied by `./scripts/tl host-setup` (idempotent, needs sudo) and checked, read-only, by
`./scripts/tl host-check` and at every deploy:

| Item | File in the repository | Effect |
|---|---|---|
| journald capped at 200 MB | `deploy/host/journald-tracelet.conf` | Logs cannot fill the disk |
| rsyslog rotated daily or at 100 MB, four kept | `deploy/host/logrotate-rsyslog` | Debian's weekly default grew unbounded |
| `vm.swappiness = 10` | `deploy/host/sysctl-tracelet.conf` | Page cache goes before program memory (E79) |
| Ops Agent and OS-config agent stopped and disabled, kept installed | -- | About 100 MB back (owner decision 2026-10-10); patching is unattended-upgrades' |
| DuckDNS updater **removed** (ADR-0038) | -- | `host-setup` deletes `/etc/cron.d/tracelet-duckdns` and its token if present; `host-check` warns while they remain |
| Container logs capped at 10 MB × 3 | `docker-compose.yml` | Travels with the repository |
| sshd: no X11 forwarding | `deploy/host/sshd-tracelet.conf` | Validated with `sshd -t` before the reload (ERRORS E106) |
| systemd-resolved: no LLMNR, no multicast DNS | `deploy/host/resolved-tracelet.conf` | Nothing listens on 5355 (ERRORS E106) |
| `tracelet_app` holds no predefined role | `db/init/03-least-privilege.sh` | Once per cluster: `./scripts/tl db-setup` (ERRORS E105) |

Not automated, set once on the VM: Debian 12, the 2 GB `/swapfile` in `/etc/fstab`. The
firewall is GCP's, not the VM's: §8.

---

## 8. The origin firewall: Cloudflare only (ADR-0038)

Production is reached only through Cloudflare. The GCP firewall lets web traffic in from
Cloudflare's published IPv4 ranges only; SSH is unchanged. Done 2026-12-15, from the PC
(`gcloud` with the custom CA bundle, see the owner's notes):

```bash
gcloud compute firewall-rules create tracelet-cloudflare-https --network default \
  --direction INGRESS --action ALLOW --rules tcp:443 --target-tags tracelet-cf \
  --source-ranges 173.245.48.0/20,103.21.244.0/22,103.22.200.0/22,103.31.4.0/22,141.101.64.0/18,108.162.192.0/18,190.93.240.0/20,188.114.96.0/20,197.234.240.0/22,198.41.128.0/17,162.158.0.0/15,104.16.0.0/13,104.24.0.0/14,172.64.0.0/13,131.0.72.0/22
gcloud compute instances add-tags <instance> --zone <zone> --tags tracelet-cf
gcloud compute instances remove-tags <instance> --zone <zone> --tags http-server,https-server
gcloud compute firewall-rules update allow-https-443 --disabled
```

In PowerShell quote a comma list (`"--tags=http-server,https-server"`), or it is split and
the command changes nothing. Applied 2026-12-16.

`allow-https-443` has no target tag, so it opened 443 on every instance; it is disabled, not
deleted, so `--no-disabled` restores it. Port 80 stays closed: Cloudflare reaches the origin on
443 (Full (strict)) and the Origin CA certificate needs no ACME challenge.

**Check**, from the PC: `curl.exe -m 5 https://<VM address>/` times out (it used to answer),
while `https://tracelet.soliton.in` still loads.

**When Cloudflare changes its ranges** (cloudflare.com/ips, rare), change together: this rule
(`gcloud compute firewall-rules update tracelet-cloudflare-https --source-ranges ...`), the
Caddyfile's `trusted_proxies`, `caddy/edge/cloudflare.caddy` and `tracelet/net.py`
(`test_caddyfile` keeps the last three equal).

**SSH only through Google's IAP** (ERRORS E106, M9.2 audit L10). Port 22 admits only IAP's
range, so sshd is not on the internet; `gcloud` tunnels to it:

```bash
gcloud compute firewall-rules update default-allow-ssh --source-ranges 35.235.240.0/20
gcloud compute instances add-metadata <instance> --zone <zone> --metadata block-project-ssh-keys=TRUE
gcloud compute ssh <instance> --zone <zone> --tunnel-through-iap --command '...'
gcloud compute scp <file> <instance>:drill/ --zone <zone> --tunnel-through-iap
```

The console's "SSH" button goes through the same range. Without `--tunnel-through-iap`,
`gcloud compute ssh` times out. To undo in one command:
`gcloud compute firewall-rules update default-allow-ssh --source-ranges 0.0.0.0/0`.
Applied 2026-12-16. The default compute service account still carries
`devstorage.read_only`; changing it needs a stop and start, which changes the address (R32), so
it waits for a planned stop.

**DuckDNS is retired** (ADR-0038). `tl host-setup` removes the updater
(`/etc/cron.d/tracelet-duckdns`) and its token; delete the name itself at duckdns.org. Links
on `tracelet.duckdns.org` no longer work.

---

## 8a. Cloudflare: `go.soliton.in` and `tracelet.soliton.in` (ADR-0033)

Done 2026-12-15. The only way in since ADR-0038 (§8).

**1. In the Cloudflare dashboard (zone `soliton.in`):**
- DNS: `go` and `tracelet`, type A, the VM's address, **Proxied**. The address is ephemeral
  and no static address is reserved, to stay free (RISKS R32): see **the restart rule** below.
- SSL/TLS → Overview: **Full (strict)**. SSL/TLS → Edge Certificates: Always Use HTTPS on.
- SSL/TLS → Origin Server → **Create Certificate**: RSA or ECC, hostnames `soliton.in` and
  `*.soliton.in`, 15 years. Copy the certificate and the private key now: the key is shown once.
- Rules → Transform Rules → Managed Transforms: **Add visitor location headers** on (gives
  `cf-timezone`, `cf-ipcity`, `cf-region`, `cf-region-code`).
- Off, because they rewrite or add to the capture page: Rocket Loader, Email Address
  Obfuscation, Cloudflare Web Analytics' automatic injection.
- Leave Authenticated Origin Pulls **off** until Caddy is configured for it (RISKS R31).

**2. On the VM, the certificate and key** (paste each in the browser SSH session, never in a
chat). The files must belong to `swaro`, or `tl deploy` cannot see them (2026-12-15: owned by
the browser-SSH user, the deploy reported `origin.pem is missing`):
```bash
sudo install -d -m 700 -o swaro -g docker /opt/tracelet/secrets/cf-origin
sudo nano /opt/tracelet/secrets/cf-origin/origin.pem       # the Origin Certificate
sudo nano /opt/tracelet/secrets/cf-origin/origin.key       # the private key
sudo chown swaro:docker /opt/tracelet/secrets/cf-origin/origin.*
sudo chmod 600 /opt/tracelet/secrets/cf-origin/origin.key
sudo chmod 644 /opt/tracelet/secrets/cf-origin/origin.pem
sudo openssl x509 -in /opt/tracelet/secrets/cf-origin/origin.pem -noout -subject -enddate -ext subjectAltName
sudo openssl x509 -in /opt/tracelet/secrets/cf-origin/origin.pem -noout -pubkey | sha256sum
sudo openssl pkey -in /opt/tracelet/secrets/cf-origin/origin.key -pubout | sha256sum   # the same hash
```
Copy both into the password manager.

**3. `.env` on the VM** (`sudo nano /opt/tracelet/.env`, then
`sudo chown swaro:docker /opt/tracelet/.env && sudo chmod 600 /opt/tracelet/.env`, then
update the password-manager note, §1). Each name once; `TRACELET_BEHIND_CLOUDFLARE` replaces
the existing `false` line:
```
TRACELET_SITE_ADDRESS=tracelet.soliton.in
TRACELET_EDGE_PROFILE=cloudflare
TRACELET_LINK_HOST=go.soliton.in
TRACELET_DASHBOARD_HOST=tracelet.soliton.in
TRACELET_BEHIND_CLOUDFLARE=true
TRACELET_PASSWORD_PEPPER=<openssl rand -hex 32>
```
`TRACELET_SITE_ADDRESS` must equal the dashboard host (ADR-0038): the api refuses to start
otherwise, and `tl deploy` refuses before restarting anything.

**4. Deploy** a release that contains ADR-0033 (§3). `tl deploy` runs `caddy validate` with the
real certificate before restarting anything and refuses a missing host, file or a key that is
not 0600; Caddy restarts once, for about a second.

**5. Verify, on the VM** (the TLS handshake must succeed; `-k` because the Origin CA is trusted
by Cloudflare, not by curl):
```bash
curl -vk --resolve go.soliton.in:443:127.0.0.1 https://go.soliton.in/r/<slug> -o /dev/null
curl -vk --resolve tracelet.soliton.in:443:127.0.0.1 https://tracelet.soliton.in/ -o /dev/null
curl -sk --resolve go.soliton.in:443:127.0.0.1 https://go.soliton.in/login -o /dev/null -w '%{http_code}\n'   # 404 (no such link)
```
Then from anywhere: `https://go.soliton.in/<slug>` and `https://go.soliton.in/r/<slug>` redirect and its visit shows a CF colo;
`https://tracelet.soliton.in` signs in. Change share links to the new host as they are reposted.

**6. Post-quantum check** (ADR-0036; any OpenSSL 3.5 client, e.g. the api container):
```bash
docker compose exec api openssl s_client -connect caddy:443 -servername tracelet.soliton.in \
  -groups X25519MLKEM768 </dev/null 2>/dev/null | grep -i 'temp key\|group'
```

### The restart rule (owner decision 2026-12-15: free, manual)

The VM's external address changes **only on a stop and start**. A reboot from inside the VM
and Google's live migration keep it.

- **Restart the VM with `sudo reboot`**, never Stop then Start in the GCP console.
- **If it was stopped and started anyway:** find the new address
  (`gcloud compute instances describe <instance> --zone <zone> --format='get(networkInterfaces[0].accessConfigs[0].natIP)'`),
  then in Cloudflare → DNS edit the `go` and `tracelet` A records to it. Links and the
  dashboard fail until then (Cloudflare 521/522); there is no other way in but SSH.

## 8b. Email (Brevo, ADR-0035)

1. Create a Brevo account (free plan). Senders, Domains → add `soliton.in` and authenticate it:
   Brevo shows DKIM, SPF and DMARC records to add in Cloudflare DNS (DNS only, not proxied).
2. Transactional → Settings: turn **open and click tracking off** (click tracking would route
   every reset and verification token through Brevo's redirector).
3. SMTP & API → API keys → create one. Optionally restrict it to the VM's address.
4. `.env`: `TRACELET_EMAIL_PROVIDER=brevo`, `TRACELET_BREVO_API_KEY=…`,
   `TRACELET_EMAIL_FROM=no-reply@soliton.in`, `TRACELET_EMAIL_FROM_NAME=Tracelet`; restart the
   api (`docker compose up -d api`).
5. Settings → Security → Email address → **Send verification link**; confirm from the inbox;
   then choose the channel and, if wanted, sign-in alerts.

---

## 9. Break-glass: locked out

In order of preference:

1. **A recovery code** on the sign-in page (10 were shown at enrolment).
2. **Reset by Telegram or email** from the sign-in page, if that channel was verified (F8.AC7).
3. **On the VM**, with shell access only (F8.AC8, audited):
   ```bash
   cd /opt/tracelet && docker compose run --rm cli tracelet admin reset-password --email <owner email>
   ```
   The owner runs it: it prints a one-time link.

---

## 9a. Starting again: `tl reset` (ADR-0039)

Erases every admin, link, visit, alert, geofence, annotation, saved view, label, backup and
the audit log, and keeps how the system runs (geo databases and ASN profiles, tuning,
retention and alert settings, `.env`, every secret, the Origin certificate). Done 2026-12-15
at the end of the test period. On the VM, in the browser SSH session (it asks for `ERASE`):

```bash
sudo -u swaro sh -c 'cd /opt/tracelet && ./scripts/tl reset <new owner email>'
```

1. It prints what it will erase and waits for `ERASE`.
2. **A final backup** to `~swaro/tracelet-final-<UTC stamp>.dump` (0600), with its SHA-256.
   If that fails, nothing is erased.
3. Stops the api (Caddy keeps redirecting from its fallback pages), erases in one transaction
   (`db/reset.sql`), removes the old backups, starts the api.
4. Creates the new owner and prints the one-time enrolment link: set the password, enrol
   TOTP, save the recovery codes, verify Telegram and email (Settings).

Then copy the final backup off the VM and delete it there (it is the only copy of the erased
data; restoring it needs `ip_key`, §6):
```bash
gcloud compute scp <instance>:/home/swaro/tracelet-final-<stamp>.dump . --zone <zone>
```

---

## 10. One-off commands

Always as the `cli` service, **never `run api`**: a run of `api` inherits its fixed address,
which the running api holds, and fails with "Address already in use" (ERRORS E80).

```bash
docker compose run --rm cli tracelet --help
docker compose run --rm cli tracelet geodb status
docker compose run --rm cli tracelet check-config
docker compose exec db psql -U tracelet -d tracelet
```

Long jobs go detached (`nohup ... &`, then read the log): an ssh session's output is lost when
it backgrounds. A probe on a full disk writes its files to `/dev/shm`.
