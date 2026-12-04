# Olivet GCP Always-Free + Neon Production Playbook

This playbook deploys the Olivet backend (`api` Uvicorn + `worker` Celery + `redis`) on a **GCP Always Free `e2-micro` VM** paired with **Neon Serverless Postgres** (free tier) and **Cloudflare Pages** for the frontend.

> **Important Billing Note ($300 Credit vs Always Free)**
> - GCP's **$300 free trial credit** is a **one-time total valid for 90 days** (not $300/month).
> - After 90 days, only **Always Free** limits remain `$0/mo`:
>   - `1` `e2-micro` VM (`2` shared vCPUs, `1 GB` RAM) in **`us-west1` (Oregon)**, **`us-central1` (Iowa)**, or **`us-east1` (South Carolina)**
>   - `30 GB` standard persistent disk (`pd-standard`, **not** `pd-ssd` or `pd-balanced`)
>   - `1 GB/month` outbound network egress
> - **External IPv4 trap:** GCP charges ~$3.60/month for an external IPv4 address once trial credits end. Using the optional **Cloudflare Tunnel (`cloudflared`)** profile in `docker-compose.prod.yml` lets you run with **no external IPv4** (or behind Cloudflare Proxy with free HTTPS).

---

## 1. Provision Neon Postgres (Same US Region)

1. Create a Neon project in the **same US region** as your GCP VM (for example **AWS `us-east-1`** if your GCP VM is in **`us-east1`**).
2. Copy **two** connection strings from the Neon dashboard:
   - **Direct connection** (`neondb_owner`, no `-pooler`) -> used for `MIGRATION_DATABASE_URL` and `DATABASE_SYNC_URL`
   - **Pooled connection** (`-pooler`) -> used as the host for `DATABASE_URL` once the runtime role is created
3. **Create the least-privilege runtime role** so PostgreSQL Row-Level Security (`RLS`) is enforced (Neon's default `neondb_owner` has `BYPASSRLS`):
   ```bash
   export DATABASE_SYNC_URL="postgresql://neondb_owner:<OWNER_PASSWORD>@ep-xxxx.us-east-1.aws.neon.tech/neondb?sslmode=require"

   psql "$DATABASE_SYNC_URL" -v ON_ERROR_STOP=1 \
     -v runtime_user=olivet_runtime \
     -v runtime_password='<STRONG_RUNTIME_PASSWORD>' \
     -v admin_user=neondb_owner \
     -f scripts/provision_runtime_role.sql
   ```
   Verify the final query prints `rolsuper = f` and `rolbypassrls = f`.

---

## 2. Create the GCP `e2-micro` VM

In Google Cloud Console -> **Compute Engine -> VM instances -> Create instance** (or via `gcloud`):

- **Region / Zone:** `us-east1-b` (or `us-central1-a` / `us-west1-b`)
- **Machine type:** `e2-micro` (2 vCPU shared, 1 GB memory)
- **Boot disk:** Ubuntu `24.04 LTS` (or Debian `12`), **Standard persistent disk (`pd-standard`)**, **`30 GB`**
- **Networking:**
  - *Free forever option (recommended):* Set External IPv4 to **None** (enable **Cloud NAT** only during initial setup, or keep an external IPv4 during setup and remove it after Cloudflare Tunnel works)
  - *Simple option (uses ~$3.60/mo after 90-day credits):* Keep ephemeral External IPv4 + Nginx/Certbot

```bash
# Example gcloud command (Always-Free eligible specs)
gcloud compute instances create olivet-api \
  --zone=us-east1-b \
  --machine-type=e2-micro \
  --boot-disk-size=30GB \
  --boot-disk-type=pd-standard \
  --image-family=ubuntu-2404-lts-amd64 \
  --image-project=ubuntu-os-cloud
```

---

## 3. Bootstrap the VM (Swap + Docker)

SSH into the VM:

```bash
gcloud compute ssh olivet-api --zone=us-east1-b
```

Run as `root` (`sudo -i`):

```bash
# 1. Add 2 GB swap (critical on a 1 GB RAM VM so spikes don't OOM-kill containers)
fallocate -l 2G /swapfile
chmod 600 /swapfile
mkswap /swapfile
swapon /swapfile
echo '/swapfile none swap sw 0 0' >> /etc/fstab
sysctl vm.swappiness=10
echo 'vm.swappiness=10' >> /etc/sysctl.conf

# 2. Install Docker Engine + Compose plugin
apt update && apt upgrade -y
apt install -y ca-certificates curl openssl git
curl -fsSL https://get.docker.com | sh

# 3. Cap Docker log sizes so logs never fill the 30 GB disk
cat <<'EOF' > /etc/docker/daemon.json
{
  "log-driver": "json-file",
  "log-opts": {
    "max-size": "10m",
    "max-file": "3"
  }
}
EOF
systemctl restart docker
```

> **Never build the Docker image on the `e2-micro` VM.** Always build in GitHub Actions (`.github/workflows/docker-publish.yml`) and pull the pre-built image from GHCR.

---

## 4. Configure `.env.prod` & RS256 Keys

```bash
mkdir -p /opt/olivet && cd /opt/olivet
git clone https://github.com/Dev-Eyitayo/Student-Portal.git .

# Generate RS256 JWT keypair
mkdir -p config/keys var/storage
openssl genrsa -out config/keys/jwt_rs256.key 2048
openssl rsa -in config/keys/jwt_rs256.key -pubout -out config/keys/jwt_rs256.pub
chmod 600 config/keys/jwt_rs256.key
```

Create `/opt/olivet/.env.prod`:

```env
ENVIRONMENT=production
DEBUG=False
APP_NAME="Olivet Academic Records Platform"
APP_URL=https://api.yourdomain.com

# Generate with: openssl rand -hex 32
SECRET_KEY=<REPLACE_WITH_64_CHAR_HEX>
JWT_PRIVATE_KEY_PATH=config/keys/jwt_rs256.key
JWT_PUBLIC_KEY_PATH=config/keys/jwt_rs256.pub
ACCESS_TOKEN_EXPIRE_MINUTES=15
REFRESH_TOKEN_EXPIRE_DAYS=7

# Must match your Cloudflare Pages / Vercel frontend URL
CORS_ORIGINS=["https://app.yourdomain.com"]

# Neon Postgres:
# - DATABASE_URL uses the non-superuser `olivet_runtime` role (enforces RLS)
# - MIGRATION_DATABASE_URL uses `neondb_owner` on the DIRECT (non-pooler) host
DATABASE_URL=postgresql+asyncpg://olivet_runtime:<RUNTIME_PASSWORD>@ep-xxxx-pooler.us-east-1.aws.neon.tech/neondb?sslmode=require
MIGRATION_DATABASE_URL=postgresql+asyncpg://neondb_owner:<OWNER_PASSWORD>@ep-xxxx.us-east-1.aws.neon.tech/neondb?sslmode=require

# Keep pools small for Neon + 1 GB VM
DB_POOL_SIZE=5
DB_MAX_OVERFLOW=5
DB_POOL_RECYCLE_SECONDS=300

# Redis (local container in docker-compose.prod.yml)
REDIS_HOST=redis
REDIS_PORT=6379
REDIS_DB=0
REDIS_URL=redis://redis:6379/0
REDIS_BROKER_URL=redis://redis:6379/0
CELERY_RESULT_BACKEND=redis://redis:6379/0
REDIS_MAXMEMORY=64mb

# 1 GB VM tuning defaults (already defaulted in docker-compose.prod.yml)
UVICORN_WORKERS=1
CELERY_CONCURRENCY=1
CELERY_MAX_TASKS_PER_CHILD=100

# Media storage (recommended: Cloudflare R2 free 10 GB tier)
STORAGE_PROVIDER=s3
S3_BUCKET=olivet-media
S3_REGION=auto
S3_ENDPOINT_URL=https://<CLOUDFLARE_ACCOUNT_ID>.r2.cloudflarestorage.com
AWS_ACCESS_KEY_ID=<R2_ACCESS_KEY_ID>
AWS_SECRET_ACCESS_KEY=<R2_SECRET_ACCESS_KEY>
STORAGE_PUBLIC_BASE_URL=https://media.yourdomain.com

# Optional: Cloudflare Tunnel token (Zero Trust -> Networks -> Tunnels)
# Required only if running with `--profile tunnel`
TUNNEL_TOKEN=<CLOUDFLARE_TUNNEL_TOKEN>
```

> Note: `app/core/config.py` automatically translates `sslmode=require` to `ssl=require`, strips `channel_binding`, and sets `prepared_statement_cache_size=0` whenever `-pooler` appears in `DATABASE_URL`.

---

## 5. Start the Stack (Without Local Postgres)

If your GHCR package is private, log in first:

```bash
echo "<GITHUB_PAT_READ_PACKAGES>" | docker login ghcr.io -u <GITHUB_USERNAME> --password-stdin
```

Pull and start `redis`, `migrate` (runs `alembic upgrade head` against Neon), `api`, and `worker`:

```bash
cd /opt/olivet

# Option A: With Cloudflare Tunnel (recommended for $0 IPv4 cost)
docker compose -f docker-compose.prod.yml --profile tunnel pull
docker compose -f docker-compose.prod.yml --profile tunnel up -d

# Option B: Without Cloudflare Tunnel (if using Nginx + VM external IP)
# docker compose -f docker-compose.prod.yml pull
# docker compose -f docker-compose.prod.yml up -d
```

If using **Cloudflare Tunnel**, configure the tunnel's **Public Hostname** in Cloudflare Zero Trust:
- Subdomain/Domain: `api.yourdomain.com`
- Service: `http://api:8000`

---

## 6. Verify Health & Resource Usage

```bash
# 1. Check migration exited 0 and api/worker/redis are healthy
docker compose -f docker-compose.prod.yml ps -a

# 2. Check API health locally on the VM
curl -fsS http://127.0.0.1:8000/health

# 3. Check Celery worker registered tasks
docker exec olivet_worker celery -A app.core.celery_app inspect ping

# 4. Check RAM + swap headroom
free -h
docker stats --no-stream
```

---

## 7. Host Frontend Separately (Stay Under 1 GB Egress)

Deploy `student-portal-frontend` on **Cloudflare Pages** or **Vercel** (free tier, unlimited/generous static bandwidth) with `VITE_API_BASE_URL=https://api.yourdomain.com`. That keeps your GCP `e2-micro` serving only compressed JSON payloads.

---

## 8. Routine Deploys & Rollbacks

```bash
cd /opt/olivet
git pull origin main
docker compose -f docker-compose.prod.yml --profile tunnel pull
docker compose -f docker-compose.prod.yml --profile tunnel up -d
```
