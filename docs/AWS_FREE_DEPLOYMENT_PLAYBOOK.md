# Olivet AWS Free Tier + Neon Production Playbook

This playbook deploys the Olivet backend (`api` Uvicorn + `worker` Celery + `redis`) on an **AWS Free Tier `t3.micro` EC2 instance** in **`us-east-2` (Ohio)** paired with **Neon Serverless Postgres** (`us-east-2`), **Nginx + Let's Encrypt SSL**, **Cloudinary** media storage, and **Cloudflare Pages** for the frontend.

> **Why AWS `us-east-2`?**
> - Your Neon Postgres database is in **AWS `us-east-2` (Ohio)**, giving **< 2 ms** latency between EC2 and Neon.
> - AWS Free Tier covers `750 hrs/month` of **`t3.micro`** (`2 vCPU`, `1 GB` RAM), `30 GB` `gp3` EBS, `1` attached Public IPv4, and `100 GB/month` outbound egress.

---

## 1. Provision Neon Postgres (`us-east-2`)

1. Use the **Direct connection** (`neondb_owner`, no `-pooler`) for `MIGRATION_DATABASE_URL` / `DATABASE_SYNC_URL` and the **Pooled connection** (`-pooler`) host for `DATABASE_URL`.
2. Ensure the least-privilege runtime role (`olivet_runtime`, `NOBYPASSRLS`) exists so PostgreSQL Row-Level Security (`RLS`) is enforced:
   ```bash
   export DATABASE_SYNC_URL="postgresql://neondb_owner:<OWNER_PASSWORD>@ep-xxxx.us-east-2.aws.neon.tech/neondb?sslmode=require"

   docker run --rm -v "$PWD/scripts:/scripts:ro" postgres:16-alpine \
     psql "$DATABASE_SYNC_URL" -v ON_ERROR_STOP=1 \
     -v runtime_user=olivet_runtime \
     -v runtime_password='<STRONG_RUNTIME_PASSWORD>' \
     -v admin_user=neondb_owner \
     -f /scripts/provision_runtime_role.sql
   ```
   Verify the final query prints `rolsuper = f` and `rolbypassrls = f`.

---

## 2. Create the EC2 Key Pair, Security Group & Instance via AWS CLI

Ensure `aws configure` is set to region **`us-east-2`**:

```bash
# 1. Create SSH key pair
mkdir -p ~/.ssh
aws ec2 create-key-pair \
  --region us-east-2 \
  --key-name olivet-api-key \
  --query 'KeyMaterial' \
  --output text > ~/.ssh/olivet-api-key.pem
chmod 600 ~/.ssh/olivet-api-key.pem

# 2. Create Security Group allowing SSH (22), HTTP (80), and HTTPS (443)
VPC_ID=$(aws ec2 describe-vpcs --region us-east-2 --filters Name=isDefault,Values=true --query 'Vpcs[0].VpcId' --output text)
SG_ID=$(aws ec2 create-security-group \
  --region us-east-2 \
  --group-name olivet-api-sg \
  --description "Olivet API SSH HTTP HTTPS" \
  --vpc-id "$VPC_ID" \
  --query 'GroupId' --output text)

aws ec2 authorize-security-group-ingress --region us-east-2 --group-id "$SG_ID" --protocol tcp --port 22 --cidr 0.0.0.0/0
aws ec2 authorize-security-group-ingress --region us-east-2 --group-id "$SG_ID" --protocol tcp --port 80 --cidr 0.0.0.0/0
aws ec2 authorize-security-group-ingress --region us-east-2 --group-id "$SG_ID" --protocol tcp --port 443 --cidr 0.0.0.0/0

# 3. Look up latest Ubuntu 24.04 LTS AMI in us-east-2
AMI_ID=$(aws ssm get-parameter \
  --region us-east-2 \
  --name /aws/service/canonical/ubuntu/server/24.04/stable/current/amd64/hvm/ebs-gp3/ami-id \
  --query 'Parameter.Value' --output text)

# 4. Launch t3.micro with 30 GB gp3 root volume
INSTANCE_ID=$(aws ec2 run-instances \
  --region us-east-2 \
  --image-id "$AMI_ID" \
  --instance-type t3.micro \
  --key-name olivet-api-key \
  --security-group-ids "$SG_ID" \
  --block-device-mappings '[{"DeviceName":"/dev/sda1","Ebs":{"VolumeSize":30,"VolumeType":"gp3"}}]' \
  --tag-specifications 'ResourceType=instance,Tags=[{Key=Name,Value=olivet-api}]' \
  --query 'Instances[0].InstanceId' --output text)

aws ec2 wait instance-running --region us-east-2 --instance-ids "$INSTANCE_ID"

PUBLIC_IP=$(aws ec2 describe-instances \
  --region us-east-2 \
  --instance-ids "$INSTANCE_ID" \
  --query 'Reservations[0].Instances[0].PublicIpAddress' --output text)
echo "EC2 Public IP: $PUBLIC_IP"
```

---

## 3. Bootstrap the EC2 Instance (Swap + Docker + Nginx)

SSH in as `ubuntu`:

```bash
ssh -i ~/.ssh/olivet-api-key.pem ubuntu@"$PUBLIC_IP"
```

Run as `root` (`sudo -i`):

```bash
# 1. Add 2 GB swap (critical on a 1 GB RAM t3.micro so spikes don't OOM-kill containers)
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

# 3. Cap Docker log sizes so logs never fill the 30 GB EBS volume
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

> **Never build the Docker image on `t3.micro`.** Always build in GitHub Actions (`.github/workflows/docker-publish.yml`) and pull the pre-built image from GHCR.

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
APP_URL=https://olive-api.eyitayo.online

# Generate with: openssl rand -hex 32
SECRET_KEY=<REPLACE_WITH_64_CHAR_HEX>
JWT_PRIVATE_KEY_PATH=config/keys/jwt_rs256.key
JWT_PUBLIC_KEY_PATH=config/keys/jwt_rs256.pub
ACCESS_TOKEN_EXPIRE_MINUTES=15
REFRESH_TOKEN_EXPIRE_DAYS=7

# Must match your frontend URL
CORS_ORIGINS=["https://olive-portal.eyitayo.online"]

# Neon Postgres (us-east-2):
# - DATABASE_URL uses the non-superuser `olivet_runtime` role (enforces RLS)
# - MIGRATION_DATABASE_URL uses `neondb_owner` on the DIRECT (non-pooler) host
DATABASE_URL=postgresql+asyncpg://olivet_runtime:<RUNTIME_PASSWORD>@ep-xxxx-pooler.us-east-2.aws.neon.tech/neondb?sslmode=require
MIGRATION_DATABASE_URL=postgresql+asyncpg://neondb_owner:<OWNER_PASSWORD>@ep-xxxx.us-east-2.aws.neon.tech/neondb?sslmode=require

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

# 1 GB RAM tuning defaults
UVICORN_WORKERS=1
CELERY_CONCURRENCY=1
CELERY_MAX_TASKS_PER_CHILD=100

# Cloudinary media storage
STORAGE_PROVIDER=cloudinary
CLOUDINARY_CLOUD_NAME=<CLOUDINARY_CLOUD_NAME>
CLOUDINARY_API_KEY=<CLOUDINARY_API_KEY>
CLOUDINARY_API_SECRET=<CLOUDINARY_API_SECRET>

# Mail delivery
MAIL_PROVIDER=<MAIL_PROVIDER>
MAIL_BASE_URL=<MAIL_BASE_URL>
MAIL_API_KEY=<MAIL_API_KEY>
MAIL_FROM_NAME="Olivet Academic Records Platform"
DEFAULT_FROM_EMAIL=<DEFAULT_FROM_EMAIL>
```

> Note: `app/core/config.py` automatically translates `sslmode=require` to `ssl=require`, strips `channel_binding`, and sets `prepared_statement_cache_size=0` whenever `-pooler` appears in `DATABASE_URL`.

---

## 5. Start the Stack & Configure Nginx + HTTPS

```bash
cd /opt/olivet
docker compose -f docker-compose.prod.yml pull
docker compose -f docker-compose.prod.yml up -d
```

Configure Nginx reverse proxy for `olive-api.eyitayo.online`:

```bash
cat <<'EOF' > /etc/nginx/sites-available/olivet-api
server {
    listen 80;
    server_name olive-api.eyitayo.online;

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
```

Once your DNS `A` record (`olive-api.eyitayo.online` -> `$PUBLIC_IP`) propagates, issue the Let's Encrypt TLS certificate:

```bash
certbot --nginx -d olive-api.eyitayo.online --non-interactive --agree-tos -m you@eyitayo.online --redirect
```

---

## 6. Verify Health & Routine Deploys

```bash
docker compose -f docker-compose.prod.yml ps -a
curl -fsS https://olive-api.eyitayo.online/health
docker exec olivet_worker celery -A app.core.celery_app inspect ping
free -h
```

Routine updates:

```bash
cd /opt/olivet
git pull origin main
docker compose -f docker-compose.prod.yml pull
docker compose -f docker-compose.prod.yml up -d
```
