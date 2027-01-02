# Olive Backend — VPS Deployment Guide (`135.126.237.2`)

**VPS:** KVM Linux VPS (Ubuntu, 1 vCPU, 2 GB RAM, 40 GB SSD)  
**Backend Domain:** `olive-api.eyitayo.online`  
**Frontend Domain:** `olive.eyitayo.online` (Vercel)

> Each command block below has its own copy button in Markdown/GitHub/VS Code.

---

## 1. Local Laptop: Create Dedicated SSH Key & `~/.ssh/config` Entry

Because you SSH into multiple servers from this laptop, create a dedicated key and `Host` alias with `IdentitiesOnly yes` so SSH never tries the wrong keys or hits `Too many authentication failures`.

### 1.1 Ensure `~/.ssh` folder and permissions exist
```bash
mkdir -p ~/.ssh && chmod 700 ~/.ssh && touch ~/.ssh/config && chmod 600 ~/.ssh/config
```

### 1.2 Generate a dedicated Ed25519 key for this VPS
```bash
ssh-keygen -t ed25519 -f ~/.ssh/olive_vps_ed25519 -C "olive-vps"
```

### 1.3 Copy your public key to the VPS (enter root password once)
```bash
ssh-copy-id -i ~/.ssh/olive_vps_ed25519.pub root@135.126.237.2
```

### 1.4 Add `olive-vps` alias to `~/.ssh/config`
```bash
cat <<'EOF' >> ~/.ssh/config

Host olive-vps
    HostName 135.126.237.2
    User root
    IdentityFile ~/.ssh/olive_vps_ed25519
    IdentitiesOnly yes
EOF
```

### 1.5 Test key-based login before disabling passwords
```bash
ssh olive-vps
```

---

## 2. On the VPS: Disable Password Login, Add Swap, Firewall & Docker

*(Run these commands inside your `ssh olive-vps` session.)*

### 2.1 Disable SSH password login (key-only)
```bash
mkdir -p /etc/ssh/sshd_config.d
cat <<'EOF' > /etc/ssh/sshd_config.d/99-hardening.conf
PasswordAuthentication no
KbdInteractiveAuthentication no
PubkeyAuthentication yes
PermitRootLogin prohibit-password
EOF
sshd -t && (systemctl reload ssh || systemctl reload sshd)
```

> **Verify in a second terminal** that `ssh olive-vps` still connects without a password prompt before closing your first session.

### 2.2 Update system packages & install essentials
```bash
apt-get update && apt-get upgrade -y && apt-get install -y curl git ufw fail2ban
```

### 2.3 Add a 2 GB swapfile (safety buffer for 2 GB RAM)
```bash
fallocate -l 2G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile && echo '/swapfile none swap sw 0 0' >> /etc/fstab
```

### 2.4 Enable firewall (SSH, HTTP, HTTPS only)
```bash
ufw default deny incoming && ufw default allow outgoing && ufw allow OpenSSH && ufw allow 80/tcp && ufw allow 443/tcp && ufw --force enable
```

### 2.5 Install Docker & Docker Compose
```bash
curl -fsSL https://get.docker.com | sh && systemctl enable --now docker
```

---

## 3. DNS Records (Before Starting Caddy)

Configure these records at your DNS provider (Cloudflare / registrar):
- **`A` record:** `olive-api` → `135.126.237.2` *(keep Proxy **DNS only / grey cloud** while Caddy provisions HTTPS, or use Full Strict once live)*
- **Frontend (`olive.eyitayo.online`):** Point to Vercel, and set in Vercel Environment Variables:
  - `VITE_API_BASE_URL=https://olive-api.eyitayo.online`
  - `INTERNAL_API_URL=https://olive-api.eyitayo.online`

---

## 4. Clone Repository & Prepare Folders on the VPS

### 4.1 Clone the repo and create runtime directories
```bash
mkdir -p /opt/olive && cd /opt/olive && git clone -b feat/rate-limiting-and-b2-backups https://github.com/Dev-Eyitayo/Student-Portal.git . && mkdir -p config/keys var/storage var/logs
```
*(If you merge `feat/rate-limiting-and-b2-backups` into `main` first, omit `-b feat/rate-limiting-and-b2-backups`.)*

### 4.2 Generate production secrets
```bash
openssl rand -hex 32 && openssl rand -hex 24 && openssl rand -base64 32
```
*(Use the 3 outputs for `SECRET_KEY`, `TLS_ASK_SECRET`, and `BACKUP_ENCRYPTION_KEY` below.)*

### 4.3 Create `.env.prod`
```bash
cp /opt/olive/.env.example /opt/olive/.env.prod && nano /opt/olive/.env.prod
```

Set these key values in `/opt/olive/.env.prod`:
```env
ENVIRONMENT=production
DEBUG=false
SQL_ECHO=false

APP_NAME="Olive Academic Records Platform"
APP_URL=https://olive-api.eyitayo.online
FRONTEND_APP_URL=https://olive.eyitayo.online
API_DOMAIN=olive-api.eyitayo.online
ACME_EMAIL=your-email@eyitayo.online
PLATFORM_ROOT_DOMAIN=olive.eyitayo.online

CORS_ORIGINS=["https://olive.eyitayo.online"]
UVICORN_WORKERS=1
CELERY_CONCURRENCY=1

# Secrets (from step 4.2)
SECRET_KEY=<GENERATED_SECRET_KEY>
TLS_ASK_SECRET=<GENERATED_TLS_ASK_SECRET>
ALGORITHM=HS256

# Local Postgres container (--profile local-db)
POSTGRES_USER=olivet_app
POSTGRES_PASSWORD=<STRONG_ADMIN_DB_PASSWORD>
APP_POSTGRES_USER=olivet_runtime
APP_POSTGRES_PASSWORD=<STRONG_RUNTIME_DB_PASSWORD>
POSTGRES_DB=olivet_records
POSTGRES_HOST=db
POSTGRES_PORT=5432
DATABASE_URL=postgresql+asyncpg://olivet_runtime:<STRONG_RUNTIME_DB_PASSWORD>@db:5432/olivet_records
MIGRATION_DATABASE_URL=postgresql+asyncpg://olivet_app:<STRONG_ADMIN_DB_PASSWORD>@db:5432/olivet_records
DATABASE_SYNC_URL=postgresql://olivet_app:<STRONG_ADMIN_DB_PASSWORD>@db:5432/olivet_records

# Redis container
REDIS_HOST=redis
REDIS_PORT=6379
REDIS_URL=redis://redis:6379/0
REDIS_BROKER_URL=redis://redis:6379/0
CELERY_RESULT_BACKEND=redis://redis:6379/0

# Cloudflare R2 Storage
STORAGE_PROVIDER=s3
S3_BUCKET=<your-r2-bucket>
S3_REGION=auto
S3_ENDPOINT_URL=https://<cf-account-id>.r2.cloudflarestorage.com
STORAGE_PUBLIC_BASE_URL=https://files.eyitayo.online
AWS_ACCESS_KEY_ID=<r2-access-key>
AWS_SECRET_ACCESS_KEY=<r2-secret-key>

# Discord Security & Backup Alerts
DISCORD_SECURITY_WEBHOOK_URL=https://discord.com/api/webhooks/...

# Backblaze B2 Encrypted Backups (--profile backup)
BACKUP_DATABASE_URL=postgresql://olivet_app:<STRONG_ADMIN_DB_PASSWORD>@db:5432/olivet_records
BACKUP_ENCRYPTION_KEY=<GENERATED_BACKUP_ENCRYPTION_KEY>
B2_BUCKET=<your-b2-bucket>
B2_REGION=us-west-004
B2_ENDPOINT_URL=https://s3.us-west-004.backblazeb2.com
B2_KEY_ID=<b2-key-id>
B2_APPLICATION_KEY=<b2-app-key>
BACKUP_KEEP_LATEST=1
```

---

## 5. Build, Boot & Verify

### 5.1 Build images & start all services (`db`, `redis`, `migrate`, `api`, `worker`, `caddy`, `backup`)
```bash
cd /opt/olive && docker compose -f docker-compose.prod.yml --profile local-db --profile backup up -d --build
```
*(Or if pulling prebuilt backend image from GHCR instead of building on the VPS, run `docker login ghcr.io` first, then `docker compose -f docker-compose.prod.yml --profile local-db --profile backup pull && docker compose -f docker-compose.prod.yml --profile local-db --profile backup up -d --build backup`.)*

### 5.2 Watch startup & migration logs
```bash
cd /opt/olive && docker compose -f docker-compose.prod.yml logs -f migrate api caddy
```

### 5.3 Check container status
```bash
cd /opt/olive && docker compose -f docker-compose.prod.yml --profile local-db --profile backup ps
```

### 5.4 Verify HTTPS API health endpoint
```bash
curl -i https://olive-api.eyitayo.online/api/v1/health
```

### 5.5 Run a manual test backup to Backblaze B2
```bash
docker exec olivet_backup /usr/local/bin/backup_db_b2.sh
```

---

## 6. Routine Maintenance Commands

### Update & redeploy after pushing code changes
```bash
cd /opt/olive && git pull && docker compose -f docker-compose.prod.yml --profile local-db --profile backup up -d --build
```

### Decrypt & restore a backup from Backblaze B2
```bash
openssl enc -d -aes-256-cbc -pbkdf2 -iter 100000 -in olivet-YYYYMMDDTHHMMSSZ.dump.enc -out olivet.dump -pass env:BACKUP_ENCRYPTION_KEY && pg_restore --clean --if-exists --no-owner --no-privileges -d "$BACKUP_DATABASE_URL" olivet.dump
```

---

## 7. Enable GitHub Actions Auto-Deploy on Push to `main`

Once your VPS is running, `.github/workflows/docker-publish.yml` can automatically pull the new GHCR image and restart containers on every push to `main`:

1. In GitHub → **Settings → Secrets and variables → Actions**:
   - **Secrets:**
     - `VPS_HOST`: `135.126.237.2`
     - `VPS_USER`: `root`
     - `VPS_SSH_KEY`: contents of `~/.ssh/olive_vps_ed25519` (private key)
   - **Variables:**
     - `VPS_DEPLOY_ENABLED`: `true`

