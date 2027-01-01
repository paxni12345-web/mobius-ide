# Möbius.ide Cloud Runbook (Spec 30)

คู่มือปฏิบัติการสำหรับติดตั้ง อัปเดต rollback และกู้คืน backup ของระบบ **Möbius.ide** บนคลาวด์แบบครบวงจร
(Backend, PostgreSQL, Sandbox Server และ Object Storage อยู่บนคลาวด์ทั้งหมด — อุปกรณ์ผู้ใช้เป็นเพียงหน้าจอ PWA / Desktop / Android)

> **Security Gate ก่อนเปิดให้ผู้อื่นเข้าถึง (Spec 30)**
> 1. **Spec 18** — เปิดใช้ Google OIDC (`MOBIUS_GOOGLE_CLIENT_ID`, `MOBIUS_GOOGLE_CLIENT_SECRET`, `MOBIUS_SESSION_SECRET`) และ `MOBIUS_PUBLIC_URL` ต้องเป็น `https://`
> 2. **Spec 20** — Sandbox Server ต้องรัน **Kata Containers** (`io.containerd.kata.v2`) บนเครื่อง Linux ที่มี `/dev/kvm`
> 3. **Spec 23** — โหลด `docker/nftables.conf` ปิดเข้าถึง metadata (`169.254.169.254`) และ private subnet จาก sandbox/browser

---

## 1. ติดตั้งจากเครื่องเปล่า (Fresh Install)

### 1.1 สิ่งที่ต้องเตรียม
- **โดเมน DNS**: ชี้ `A`/`AAAA` record ของ `mobius.example.com` มาที่ Public IP ของ **App Server** (และ optional `artifacts.example.com`)
- **App Server**: Linux (Ubuntu 24.04 แนะนำ), Docker + Docker Compose v2, เปิดพอร์ต inbound เฉพาะ `80`, `443`, `22` (ไม่เปิด `8000` หรือ `5432`)
- **Database**: Managed PostgreSQL 16 (หรือเครื่องแยกที่อยู่ใน private network เท่านั้น, ห้ามเปิดสู่สาธารณะ, เปิด daily automated backup)
- **Object Storage (S3-compatible)**: AWS S3 / Cloudflare R2 / Backblaze B2 / MinIO พร้อม bucket ส่วนตัว (block public access) และ IAM key ที่มีสิทธิ์ `PutObject`, `GetObject`, `HeadObject`, `DeleteObject`
- **Sandbox Server**: Linux ที่มี `/dev/kvm` เชื่อมกับ App Server ผ่าน private network / WireGuard เท่านั้น

### 1.2 ตั้งค่าฐานข้อมูล PostgreSQL
1. ตรวจสอบว่า firewall / VPC security group อนุญาตพอร์ต `5432` **เฉพาะ** Private IP ของ App Server
2. สร้าง role แยกสำหรับ API (`NOBYPASSRLS`) และ Worker ตาม migrations ใน `migrations/` (เมื่อ `api` สตาร์ทครั้งแรกจะรัน migrations อัตโนมัติด้วย `MOBIUS_DATABASE_URL`)
3. สร้าง role `mobius_api` และ `mobius_worker` ด้วยรหัสผ่านที่แข็งแรง และใส่ใน `deploy/.env` พร้อม `?sslmode=require`

### 1.3 ตั้งค่า Sandbox Server
ทำตามขั้นตอนทั้งหมดใน [deploy/compose.sandbox.md](../deploy/compose.sandbox.md) แล้วคัดลอกเฉพาะไฟล์ **`sandbox-ca.crt`** มาวางที่ App Server:

```bash
mkdir -p /opt/mobius/deploy/certs
scp ops@sandbox:/etc/mobius/certs/sandbox-ca.crt /opt/mobius/deploy/certs/sandbox-ca.crt
chmod 644 /opt/mobius/deploy/certs/sandbox-ca.crt
```

### 1.4 ตั้งค่า App Server
```bash
# ติดตั้ง Docker + Compose v2
curl -fsSL https://get.docker.com | sh
sudo usermod -aG docker "$USER"

# Clone repo
sudo mkdir -p /opt/mobius && sudo chown "$USER":"$USER" /opt/mobius
git clone https://github.com/paxni12345-web/mobius-ide.git /opt/mobius
cd /opt/mobius

# เตรียมไฟล์ environment
cp deploy/.env.example deploy/.env
chmod 600 deploy/.env
nano deploy/.env
```

> หากยังไม่มี Managed DB และต้องการรัน Postgres บน App Server ชั่วคราว (ยังปิดไม่เปิดพอร์ตออกสู่สาธารณะ) ให้เพิ่ม `--profile selfhosted-db` ในคำสั่ง `docker compose`

### 1.5 เริ่มระบบและตรวจสอบ
```bash
cd /opt/mobius
docker compose -f deploy/compose.app.yml --env-file deploy/.env pull || true
docker compose -f deploy/compose.app.yml --env-file deploy/.env up -d --build

# ตรวจสถานะ container
docker compose -f deploy/compose.app.yml --env-file deploy/.env ps

# ตรวจ HTTPS + API health
curl -fsS https://mobius.example.com/healthz

# ตรวจว่า PWA manifest & service worker ไม่ถูก cache
curl -fsSI https://mobius.example.com/manifest.webmanifest
curl -fsSI https://mobius.example.com/sw.js

# ตรวจว่าพอร์ต 8000 ไม่เปิดออกสู่ภายนอก (ต้อง fail/refused)
ss -lntp | grep -E '8000|5432' || echo "OK: internal only"
```

### 1.6 ตั้งค่า Google OAuth และ Stripe
- **Google Cloud Console** → Authorized redirect URI: `https://mobius.example.com/auth/callback`
- **Stripe Dashboard** → Webhook URL: `https://mobius.example.com/webhooks/stripe`
- **GitHub Actions Secrets/Variables** (สำหรับ auto-deploy ใน `.github/workflows/deploy.yml`):
  - Secrets: `DEPLOY_HOST`, `DEPLOY_USER`, `DEPLOY_SSH_KEY`, `DEPLOY_PATH` (`/opt/mobius`)
  - Variable: `MOBIUS_DOMAIN` (`mobius.example.com`)

### 1.7 ทดสอบเกณฑ์ผ่าน (Spec 30)
1. เปิด `https://mobius.example.com` บน Chrome/Edge (Desktop) และ Chrome (Android) → กดติดตั้งเป็นแอป (PWA `Möbius`, `display: standalone`)
2. ล็อกอินด้วย Google → สั่งงานใหม่ 1 งาน → ปิดแอปทันที
3. เปิดจากอีกเครื่อง/เบราว์เซอร์ → ล็อกอินบัญชีเดิม → งานต้องยังเดินต่อจากสถานะจริงและ stream SSE ต่อจาก `last_seq` โดยไม่กระตุกหรือซ้ำ

---

## 2. อัปเดตเวอร์ชัน (Upgrade)

ทุกการ push ขึ้น `main` จะผ่าน workflow **Deploy Möbius.ide** (`.github/workflows/deploy.yml`):
1. รัน `web` (`tsc`, `build`, `test`), `desktop` (`build`, `test`), และ `backend` (`ruff`, `mypy`, `pytest` บน Postgres 16)
2. หากเทสผ่านทั้งหมด → build & push Docker image `ghcr.io/<owner>/mobius-ide:<git-sha>` และ `:latest`
3. Deploy ไป App Server ด้วย `docker compose -f deploy/compose.app.yml --env-file deploy/.env up -d --remove-orphans`
4. ตรวจ `https://$MOBIUS_DOMAIN/healthz` อัตโนมัติ (หากไม่ผ่านจะ rollback กลับ image ก่อนหน้าเอง)

กรณีอัปเดตด้วยมือบน App Server:
```bash
cd /opt/mobius
git pull origin main

# แนะนำสำรอง DB ก่อนอัปเกรดทุกครั้งที่มี migration ใหม่
pg_dump "$MOBIUS_DATABASE_URL" -Fc -f "/tmp/mobius-pre-upgrade-$(date +%F-%H%M).dump"

sed -i 's|^MOBIUS_IMAGE=.*|MOBIUS_IMAGE=ghcr.io/paxni12345-web/mobius-ide:<NEW_SHA>|' deploy/.env
docker compose -f deploy/compose.app.yml --env-file deploy/.env pull api worker
docker compose -f deploy/compose.app.yml --env-file deploy/.env up -d --remove-orphans

# ตรวจ log และ SSE stream (ต้องไม่ถูก buffer)
docker compose -f deploy/compose.app.yml --env-file deploy/.env logs -f --tail=50 api worker
```

> เมื่อมี Service Worker เวอร์ชันใหม่ ผู้ใช้ที่เปิด PWA อยู่จะเห็นแถบ **"พบเวอร์ชันใหม่ของ Möbius"** พร้อมปุ่ม **"รีเฟรชอัปเดต"**

---

## 3. Rollback

### 3.1 Rollback ผ่าน GitHub Actions (แนะนำ)
1. ไปที่ GitHub → **Actions** → **Deploy Möbius.ide** → **Run workflow**
2. ใส่ค่า `image_tag` เป็น Git SHA เวอร์ชันก่อนหน้าที่ใช้งานได้ปกติ
3. ระบบจะ checkout commit (`git checkout --detach`) + สลับ image เก่า และตรวจ `/healthz` (หาก healthcheck ล้มเหลวจะ rollback **ทั้งโค้ดและ image** กลับอัตโนมัติ)

### 3.2 Rollback ด้วยมือบน App Server
```bash
cd /opt/mobius
docker images ghcr.io/paxni12345-web/mobius-ide

git fetch --prune origin
git checkout --detach <PREVIOUS_SHA>
sed -i 's|^MOBIUS_IMAGE=.*|MOBIUS_IMAGE=ghcr.io/paxni12345-web/mobius-ide:<PREVIOUS_SHA>|' deploy/.env
docker compose -f deploy/compose.app.yml --env-file deploy/.env pull api worker
docker compose -f deploy/compose.app.yml --env-file deploy/.env up -d --remove-orphans

curl -fsS https://mobius.example.com/healthz
```

> หากเวอร์ชันที่มีปัญหามี DB migration ที่ไม่ backward-compatible ให้กู้คืน DB จาก snapshot ก่อนอัปเกรดตามหัวข้อที่ 4

---

## 4. Backup และกู้คืน (Daily Backup & Restore)

### 4.1 ตั้งเวลา Backup รายวัน (กรณีไม่ใช้ Managed DB snapshot)
สร้างสคริปต์ `/usr/local/bin/mobius-backup.sh` (`chmod 700`):

```bash
#!/usr/bin/env bash
set -euo pipefail
source /opt/mobius/deploy/.env

STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
OUT="/tmp/mobius-${STAMP}.dump"
trap 'rm -f "$OUT" "${OUT}.age"' EXIT

pg_dump --format=custom --no-owner --no-privileges "$MOBIUS_DATABASE_URL" -f "$OUT"

# แนะนำเข้ารหัสก่อนอัปโหลดขึ้น S3 (เช่นด้วย age หรือ gpg)
# age -r "$BACKUP_AGE_PUBKEY" -o "${OUT}.age" "$OUT"
# AWS_ACCESS_KEY_ID="$MOBIUS_S3_KEY" AWS_SECRET_ACCESS_KEY="$MOBIUS_S3_SECRET" \
#   aws --endpoint-url "$MOBIUS_S3_ENDPOINT" s3 cp "${OUT}.age" "s3://${MOBIUS_S3_BUCKET}/backups/mobius-${STAMP}.dump.age"

AWS_ACCESS_KEY_ID="$MOBIUS_S3_KEY" AWS_SECRET_ACCESS_KEY="$MOBIUS_S3_SECRET" \
  aws --endpoint-url "$MOBIUS_S3_ENDPOINT" s3 cp "$OUT" "s3://${MOBIUS_S3_BUCKET}/backups/mobius-${STAMP}.dump"
```

ตั้ง `systemd` timer หรือ `cron` (`/etc/cron.d/mobius-backup`):
```cron
15 3 * * * root /usr/local/bin/mobius-backup.sh >> /var/log/mobius-backup.log 2>&1
```

ควรเปิด **Object Versioning / Lifecycle Retention** บน S3 bucket อย่างน้อย 30 วันสำหรับไฟล์ artifacts และ backups

### 4.2 กู้คืน Backup (Restore)
1. **หยุด `api` และ `worker` ชั่วคราว** เพื่อป้องกันการเขียนระหว่างกู้ข้อมูล:
   ```bash
   cd /opt/mobius
   docker compose -f deploy/compose.app.yml --env-file deploy/.env stop api worker
   ```
2. **ดาวน์โหลดไฟล์ dump ล่าสุดจาก S3**:
   ```bash
   source deploy/.env
   AWS_ACCESS_KEY_ID="$MOBIUS_S3_KEY" AWS_SECRET_ACCESS_KEY="$MOBIUS_S3_SECRET" \
     aws --endpoint-url "$MOBIUS_S3_ENDPOINT" s3 cp \
     "s3://${MOBIUS_S3_BUCKET}/backups/<BACKUP_FILE>.dump" /tmp/restore.dump
   ```
3. **กู้ข้อมูลลงฐานข้อมูลใหม่/ฐานข้อมูลเป้าหมาย**:
   ```bash
   pg_restore --clean --if-exists --no-owner --no-privileges \
     --dbname="$MOBIUS_DATABASE_URL" /tmp/restore.dump
   rm -f /tmp/restore.dump
   ```
4. **สตาร์ทระบบกลับและตรวจสอบ**:
   ```bash
   docker compose -f deploy/compose.app.yml --env-file deploy/.env start api worker
   curl -fsS https://mobius.example.com/healthz
   ```
5. **ตรวจสอบความสมบูรณ์**:
   - ล็อกอินเข้าเว็บ → ตรวจสอบรายการ tasks, ข้อความ, ledger และดาวน์โหลด artifact เก่าจาก S3
   - รันซ้อมกู้ backup ลง staging DB อย่างน้อยเดือนละ 1 ครั้ง

---

## 5. แก้ปัญหาที่พบบ่อย
- **SSE ตัดหรือดีเลย์**: ตรวจว่า Caddy มี `flush_interval -1` และ `read_timeout 0` สำหรับ `/v1/tasks/*/events` และไม่มี proxy ชั้นนอก (เช่น Cloudflare buffering) มาคั่น
- **Worker เชื่อม Sandbox Manager ไม่ได้**: ตรวจ `deploy/certs/sandbox-ca.crt` ตรงกับ CA ของ Sandbox Server และตรวจ firewall อนุญาต Private IP ของ App Server → พอร์ต `8080`
- **Artifacts โหลดไม่ได้ (404/500)**: ตรวจ `MOBIUS_S3_ENDPOINT`, `MOBIUS_S3_BUCKET`, `MOBIUS_S3_KEY`, `MOBIUS_S3_SECRET`, และ `MOBIUS_S3_REGION` ใน `deploy/.env`
