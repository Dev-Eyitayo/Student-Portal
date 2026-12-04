# Olivet GCP (90-Day Trial) + Neon Production Playbook

This playbook deploys the Olivet backend (`api` Uvicorn + `worker` Celery + `redis`) on a **GCP Compute Engine VM** paired with **Neon Serverless Postgres**, **Nginx + Let's Encrypt SSL**, and **Cloudflare Pages** for the frontend.

> **GCP Trial Note:** The **$300 GCP credit** is a **one-time total valid for 90 days** (not $300/month). Within that 90-day window, an **`e2-small` (`2 GB` RAM, ~$13/mo)** or **`e2-micro` (`1 GB` RAM)** plus an ephemeral/static external IPv4 (~$3.60/mo) is easily covered by the $300 credit.

---

## 1. Provision Neon Postgres (Same US Region)

1. Create a Neon project in the **same US region** as your GCP VM (for example **AWS `us-east-1`** if your GCP VM is in **`us-east1`**).
2. Copy **two** connection strings from the Neon dashboard:
   - **Direct connection** (`neondb_owner`, no `-pooler`) -> used for `MIGRATION_DATABASE_URL` and `DATABASE_SYNC_URL`
   - **Pooled connection** (`-pooler`) -> used as the host for `DATABASE_URL` once the runtime role is created
3. **Create the least-privilege runtime role** so PostgreSQL Row-Level Security (`RLS`) is enforced (Neon's default `neondb_owner` has `BYPASSRLS`):
   ```bash
   export DATABASE_SYNC_URL="postgresql://neondb_owner:<OWNER_PASSWORD>@ep-xxxx.us-east-1.aws.neon.tech/neondb?sslmode=require"

   docker run --rm -v "$PWD/scripts:/scripts:ro" postgres:16-alpine \
     psql "$DATABASE_SYNC_URL" -v ON_ERROR_STOP=1 \
     -v runtime_user=olivet_runtime \
     -v runtime_password='<STRONG_RUNTIME_PASSWORD>' \
     -v admin_user=neondb_owner \
     -f /scripts/provision_runtime_role.sql
   ```
   Verify the final query prints `rolsuper = f` and `rolbypassrls = f`.

---

## 2. Create the GCP VM & Firewall Rules via CLI

```bash
# 1. Create VM (use e2-small for 2 GB RAM headroom, or e2-micro for 1 GB)
gcloud compute instances create olivet-api \
  --zone=us-east1-b \
  --machine-type=e2-small \
  --boot-disk-size=30GB \
  --boot-disk-type=pd-standard \
  --image-family=ubuntu-2404-lts-amd64 \
  --image-project=ubuntu-os-cloud \
  --tags=http-server,https-server

# 2. Ensure HTTP/HTTPS firewall rules exist
gcloud compute firewall-rules create allow-http \
  --allow=tcp:80 --target-tags=http-server --source-ranges=0.0.0.0/0 || true
gcloud compute firewall-rules create allow-https \
  --allow=tcp:443 --target-tags=https-server --source-ranges=0.0.0.0/0 || true
```

Point your DNS `A` record (`api.yourdomain.com`) to the VM's external IP:

```bash
gcloud compute instances describe olivet-api --zone=us-east1-b \
  --format='get(networkInterfaces[0].accessConfigs[0].natIP)'
```

---

## 3. Bootstrap the VM (Swap + Docker + Nginx)

SSH into the VM:

```bash
gcloud compute ssh olivet-api --zone=us-east1-b
```

Run as `root` (`sudo -i`):

```bash
# 1. Add 2 GB swap (prevents OOM kills during bulk imports or traffic spikes)
fallocate -l 2G /swapfile
chmod 600 /swapfile
mkswap /swapfile
swapon /swapfile
echo '/swapfile none swap sw 0 0' >> /etc/fstab
sysctl vm.swappiness=10
echo 'vm.swappiness=10' >> /etc/sysctl.conf

# 2. Install Docker Engine + Compose plugin + Nginx + Certbot
apt update && apt upgrade -y
apt install -y ca-certificates curl openssl git nginx certbot python3-certbot-nginx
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

> **Never build the Docker image on the VM.** Always build in GitHub Actions (`.github/workflows/docker-publish.yml`) and pull the pre-built image from GHCR.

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

# Keep pools small for Neon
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

# Worker tuning (safe for 1-2 GB RAM; bump on larger VMs)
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
```

> Note: `app/core/config.py` automatically translates `sslmode=require` to `ssl=require`, strips `channel_binding`, and sets `prepared_statement_cache_size=0` whenever `-pooler` appears in `DATABASE_URL`.

---

## 5. Start the Stack & Configure Nginx + HTTPS

If your GHCR package is private, log in first:

```bash
echo "<GITHUB_PAT_READ_PACKAGES>" | docker login ghcr.io -u <GITHUB_USERNAME> --password-stdin
```

Pull and start `redis`, `migrate` (runs `alembic upgrade head` against Neon), `api`, and `worker`:

```bash
cd /opt/olivet
docker compose -f docker-compose.prod.yml pull
docker compose -f docker-compose.prod.yml up -d
```

Configure Nginx reverse proxy for `api.yourdomain.com`:

```bash
cat <<'EOF' > /etc/nginx/sites-available/olivet-api
server {
    listen 80;
    server_name api.yourdomain.com;

    client_max_body_size 15M;

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
EOF

ln -sf /etc/nginx/sites-available/olivet-api /etc/nginx/sites-enabled/
rm -f /etc/nginx/sites-enabled/default
nginx -t && systemctl reload nginx

# Issue Let's Encrypt TLS certificate
certbot --nginx -d api.yourdomain.com --non-interactive --agree-tos -m you@yourdomain.com --redirect
```

---

## 6. Verify Health & Resource Usage

```bash
docker compose -f docker-compose.prod.yml ps -a
curl -fsS https://api.yourdomain.com/health
docker exec olivet_worker celery -A app.core.celery_app inspect ping
free -h
```

---

## 7. Routine Deploys

```bash
cd /opt/olivet
git pull origin main
docker compose -f docker-compose.prod.yml pull
docker compose -f docker-compose.prod.yml up -d
```
