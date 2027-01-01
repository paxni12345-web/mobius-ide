# Sandbox Server Setup (`containerd` + `nerdctl` + Kata Containers — Specs 20, 23, 30)

เครื่อง Sandbox Server แยกออกจาก App Server และต้องเป็น **Linux ที่มี `/dev/kvm`** (bare-metal หรือ cloud VM ที่เปิด nested virtualization)
ตัว `sandbox-manager` เป็น service เดียวที่แตะ `/run/containerd/containerd.sock` และ `/dev/kvm` โดยไม่มีการเปิดพอร์ตออกสู่อินเทอร์เน็ตสาธารณะ (คุยกับ App Server ผ่าน private network/WireGuard + TLS เท่านั้น)

---

## 1. ตรวจสอบฮาร์ดแวร์ `/dev/kvm`

```bash
ls -la /dev/kvm
sudo apt-get update && sudo apt-get install -y cpu-checker nftables jq curl ca-certificates openssl
kvm-ok
```

> หากไม่พบ `/dev/kvm` ให้หยุดทันที — `mobius.sandbox.manager` บังคับ runtime `io.containerd.kata.v2` และ **ไม่ fallback กลับเป็น `runc`**

---

## 2. ติดตั้ง `containerd`, `nerdctl`, CNI plugins และ Kata Containers

```bash
# 1) containerd
sudo apt-get install -y containerd

# 2) nerdctl + CNI plugins (เลือก release ล่าสุดที่รองรับ architecture ของเครื่อง)
NERDCTL_VER=2.0.3
curl -fsSL "https://github.com/containerd/nerdctl/releases/download/v${NERDCTL_VER}/nerdctl-full-${NERDCTL_VER}-linux-amd64.tar.gz" \
  | sudo tar -C /usr/local -xz

# 3) Kata Containers runtime (วาง shim ที่ /usr/local/bin/containerd-shim-kata-v2)
KATA_VER=3.12.0
curl -fsSL "https://github.com/kata-containers/kata-containers/releases/download/${KATA_VER}/kata-static-${KATA_VER}-amd64.tar.xz" \
  | sudo tar -C / -xJf -
sudo ln -sf /opt/kata/bin/containerd-shim-kata-v2 /usr/local/bin/containerd-shim-kata-v2
sudo /opt/kata/bin/kata-runtime check
```

เพิ่ม runtime `kata` ใน `/etc/containerd/config.toml`:

```toml
version = 2

[plugins."io.containerd.grpc.v1.cri".containerd.runtimes.kata]
  runtime_type = "io.containerd.kata.v2"
  privileged_without_host_devices = true
  [plugins."io.containerd.grpc.v1.cri".containerd.runtimes.kata.options]
    ConfigPath = "/opt/kata/share/defaults/kata-containers/configuration.toml"
```

```bash
sudo systemctl restart containerd
sudo systemctl enable containerd
```

---

## 3. สร้าง Private CA และ TLS Certificate สำหรับ `sandbox-manager`

แทนที่ `10.10.0.20` ด้วย Private IP (หรือ WireGuard IP) ของ Sandbox Server:

```bash
sudo mkdir -p /etc/mobius/certs
cd /etc/mobius/certs

# CA
sudo openssl genrsa -out sandbox-ca.key 4096
sudo openssl req -x509 -new -nodes -key sandbox-ca.key -sha256 -days 825 \
  -subj "/CN=Mobius Sandbox CA" -out sandbox-ca.crt

# Server cert with SAN
cat <<'EOF' | sudo tee sandbox-ext.cnf
subjectAltName = IP:10.10.0.20,DNS:sandbox.internal
extendedKeyUsage = serverAuth
EOF

sudo openssl genrsa -out sandbox-server.key 4096
sudo openssl req -new -key sandbox-server.key -subj "/CN=10.10.0.20" -out sandbox-server.csr
sudo openssl x509 -req -in sandbox-server.csr -CA sandbox-ca.crt -CAkey sandbox-ca.key \
  -CAcreateserial -out sandbox-server.crt -days 397 -sha256 -extfile sandbox-ext.cnf
sudo chmod 600 sandbox-ca.key sandbox-server.key
```

คัดลอก **เฉพาะ** `sandbox-ca.crt` ไปวางบน App Server ที่ `deploy/certs/sandbox-ca.crt` (ห้ามคัดลอก `.key` ออกนอกเครื่อง)

---

## 4. สร้างเครือข่ายแยก `mobius-box` / `mobius-egress` และ Firewall (`nftables`)

```bash
# Network สำหรับ sandbox (ปิด ICC และ IPv6)
sudo nerdctl network create \
  --driver bridge \
  --subnet 172.30.0.0/24 \
  --opt com.docker.network.bridge.enable_icc=false \
  mobius-box

# Network สำหรับ browser (internal + ส่งออกผ่าน Squid เท่านั้น)
sudo nerdctl network create \
  --internal \
  --subnet 172.31.0.0/24 \
  mobius-egress

# รัน Squid egress proxy ที่ 172.31.0.2:3128 (เชื่อมทั้ง mobius-egress และ bridge ขาออก, ห้ามใส่ -p เปิดพอร์ตสาธารณะ)
sudo nerdctl run -d --name mobius-proxy --restart unless-stopped \
  --network mobius-egress --ip 172.31.0.2 \
  -v /opt/mobius/docker/squid.conf:/etc/squid/squid.conf:ro \
  ubuntu/squid:6.6-24.04_beta
sudo nerdctl network connect bridge mobius-proxy

# โหลด firewall ตาม spec 23 (รวมกฎขากลับจาก proxy 172.31.0.2:3128)
sudo nft -f /opt/mobius/docker/nftables.conf
sudo systemctl enable nftables

# จำกัดพอร์ต 8080 ของ sandbox-manager ให้เข้าได้เฉพาะจาก App Server (เช่น 10.10.0.10)
sudo nft add rule inet mobius input ip saddr != 10.10.0.10 tcp dport 8080 drop

# จำกัดแบนด์วิดท์ (ถ้ามี script ใน repo)
sudo bash /opt/mobius/docker/tc-limit.sh || true
```

---

## 5. Build Images `mobius-sandbox:1` และ `mobius-browser:1` ใน `containerd`

```bash
cd /opt/mobius
sudo nerdctl build -f docker/sandbox.Dockerfile -t mobius-sandbox:1 .
sudo nerdctl build -f docker/browser.Dockerfile -t mobius-browser:1 .
```

---

## 6. ติดตั้ง `mobius-sandbox-manager` ด้วย `systemd`

สร้าง `/etc/mobius/sandbox.env` (chmod `600`):

```bash
MOBIUS_SANDBOX_TOKEN=CHANGE_ME_MATCH_APP_SERVER
MOBIUS_SANDBOX_IMAGE=mobius-sandbox:1
MOBIUS_BROWSER_IMAGE=mobius-browser:1
MOBIUS_SANDBOX_NETWORK=mobius-box
MOBIUS_BROWSER_NETWORK=mobius-egress
MOBIUS_KATA_RUNTIME=io.containerd.kata.v2
MOBIUS_EGRESS_PROXY=http://172.31.0.2:3128
MOBIUS_BROWSER_EGRESS_PROXY=http://172.31.0.2:3128
MOBIUS_SANDBOX_DATA_DIR=/var/lib/mobius
MOBIUS_WORKSPACE_QUOTA_BYTES=2147483648
MOBIUS_DAILY_EGRESS_BYTES_CAP=2147483648
MOBIUS_CPU_LIMIT=2.0
MOBIUS_CPU_SUSTAINED_SECONDS=600
MOBIUS_CPU_HIGH_THRESHOLD_PERCENT=95.0
MOBIUS_IDLE_VM_SECONDS=900
MOBIUS_VOLUME_RETENTION_DAYS=30
MOBIUS_SANDBOX_TLS_CERT=/etc/mobius/certs/sandbox-server.crt
MOBIUS_SANDBOX_TLS_KEY=/etc/mobius/certs/sandbox-server.key
MOBIUS_SANDBOX_TLS_CA=/etc/mobius/certs/sandbox-ca.crt
MOBIUS_METADATA_CHECK_IP=169.254.169.254
MOBIUS_INTERNAL_CHECK_HOST=172.30.0.1
```

สร้าง `/etc/systemd/system/mobius-sandbox-manager.service`:

```ini
[Unit]
Description=Möbius.ide Sandbox Manager (Kata + containerd)
After=network-online.target containerd.service nftables.service
Requires=containerd.service

[Service]
Type=simple
WorkingDirectory=/opt/mobius
EnvironmentFile=/etc/mobius/sandbox.env
ExecStart=/opt/mobius/.venv/bin/python3 -m mobius.sandbox.manager
Restart=always
RestartSec=5
NoNewPrivileges=true

[Install]
WantedBy=multi-user.target
```

เปิดใช้งานและตรวจสอบ preflight (ต้องผ่านทั้ง Kata test และ firewall block metadata/internal):

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now mobius-sandbox-manager
sudo journalctl -u mobius-sandbox-manager -n 50 --no-pager

# ทดสอบจาก App Server (ต้องได้ {"status":"ok"} ผ่าน TLS + CA)
curl --cacert deploy/certs/sandbox-ca.crt https://10.10.0.20:8080/healthz
```

---

## 7. อัปเดตและ Cleanup

- อัปเดต image: `git pull` → `sudo nerdctl build ...` → `sudo systemctl restart mobius-sandbox-manager`
- VM ที่ idle เกิน `MOBIUS_IDLE_VM_SECONDS` (ค่าเริ่มต้น 900 วินาที) จะถูก reaper ลบ container ออกอัตโนมัติ โดยเก็บ workspace volume ไว้ตาม `MOBIUS_VOLUME_RETENTION_DAYS`
