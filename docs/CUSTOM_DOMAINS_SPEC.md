# Multi-Domain & School Portal Links Architecture

**Status:** Live  
**Related Models & Endpoints:**
- `SchoolDomain` (`school_domains` table) in `app/modules/identity/models.py`
- `CustomDomainStatusResponse` & `SchoolPublicResolveResponse` in `app/modules/identity/schemas.py`
- `/api/v1/identity/schools/resolve`, `/api/v1/identity/schools/{school_id}/domains*`, `/api/v1/identity/domains/tls-check`

---

## 1. Overview

Olive supports three ways to reach a school's branded portals (Staff Sign-in, Accept Invite, School Fee Payment, and Report Card Verification):

1. **Path-based school links (works immediately on any host):**
   - `/s/<code-or-slug>/login`
   - `/s/<code-or-slug>/accept-invite`
   - `/s/<code-or-slug>/pay`
   - `/s/<code-or-slug>/results/verify`
2. **Optional platform subdomains (when `PLATFORM_ROOT_DOMAIN` is configured):**
   - `https://<code-or-slug>.<PLATFORM_ROOT_DOMAIN>/login`, `/pay`, `/results/verify`
   - `/` on any school subdomain or custom domain redirects `302` to `/login`.
3. **Self-serve verified custom domains (e.g. `portal.yourschool.com.ng`):**
   - Managed from **Settings → School Profile → Custom Portal Domain**.
   - Verified via DNS `TXT` (`_olive-verify.<domain>`) + `CNAME` (with `/.well-known/olive-domain-check` fallback for proxied CDNs like Cloudflare).
   - Provisioned with automatic HTTPS via Caddy `on_demand_tls` gated by `GET /api/v1/identity/domains/tls-check`.

---

## 2. Database & Isolation

- **`school_domains` table** (PostgreSQL RLS enabled & forced):
  - Partial unique index `uq_school_domains_active_domain` on `(domain) WHERE deleted_at IS NULL`.
  - Partial unique index `uq_school_domains_primary_per_school` on `(school_id) WHERE deleted_at IS NULL AND is_primary IS TRUE`.
  - Deleting a primary domain automatically promotes the oldest remaining verified domain.
- **Slug & `official_code` rules:**
  - `School.slug` is immutable after creation (`3–63` lowercase `a-z0-9-`), and both `slug` and `official_code` reject reserved infrastructure names (`api`, `api-*`, `*-api`, `www`, `admin`, `app`, `pay`, `login`, `results`, etc.).
  - Public portal resolution accepts either `slug` or `official_code` case-insensitively.
- **Cross-school isolation:**
  - `POST /api/v1/identity/login`, `POST /api/v1/identity/mfa/challenge`, and `get_current_authenticated_user` verify that the user belongs to the portal's school (rejecting `SUPER_ADMIN` and cross-school logins/tokens with `403`).
  - Public payment lookup, checkout initialization, `callback_url` origin validation, and result token verification enforce school boundaries.

---

## 3. Production Deployment (Vercel/Cloudflare Frontend + Docker/Caddy Backend)

See `docker/Caddyfile` and `docker-compose.prod.yml`:
- The frontend is deployed on Vercel or Cloudflare, which handles HTTPS termination for `/s/<code-or-slug>/...`, platform subdomains, and custom school domains.
- The backend runs via Docker Compose (`api`, `worker`, `migrate`, `redis`, `caddy`), where `caddy` terminates HTTPS for `API_DOMAIN` (e.g. `api.<PLATFORM_ROOT_DOMAIN>`) and proxies to `api:8000`.
- When proxying `/api/*` from Vercel/Cloudflare to `API_DOMAIN`, forward `X-Forwarded-Host` (with the proxy's IP/CIDR in `TRUSTED_PROXY_IPS`) or pass `school_slug` in requests so same-origin `/api/v1/...` cookies and tenant isolation work seamlessly.
