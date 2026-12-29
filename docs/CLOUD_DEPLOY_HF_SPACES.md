# Cloud deployment with Hugging Face Spaces

## Availability and access requirements

CPU Basic is advertised with 2 vCPU and 16 GB RAM. Hugging Face currently states that creating Docker Spaces requires a paid plan even though CPU Basic compute has no hourly charge. Free hardware can sleep after 48 hours of inactivity. GitHub scheduled workflows can be delayed and public-repository schedules are disabled after 60 days without repository activity. The health workflow provides best-effort monitoring. It cannot guarantee uninterrupted operation or a permanently free deployment.

Official references

- https://huggingface.co/docs/hub/spaces-overview
- https://huggingface.co/docs/hub/spaces-gpus
- https://huggingface.co/docs/hub/spaces-sdks-docker
- https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule

Do not run the Windows bot and cloud bot simultaneously against the same accounts or state dataset. Stop the local bot before migration. Snapshots preserve automation switches. Review those switches before enabling the cloud instance, especially approved Facebook posts. This deployment adds no live publishing or message-sending steps.

## 1. Create the Space and private dataset

1. Create a Docker SDK Space using CPU Basic if your Hugging Face account is eligible. Keep its application publicly reachable so the Cloudflare Worker can reach its https://OWNER-SPACE.hf.space origin. The application itself requires admin login. Private Space access needs a separate Hugging Face access design.
2. Create a **private** dataset such as khangnd-design/anhome-ctv-state. A fine-grained token needs read/write access to that dataset. Automatic repository creation additionally needs permission to create datasets in the selected namespace. The application rejects a public state dataset.
3. Deploy this repository, including its Dockerfile and README metadata, to the Space. Never upload .env, data/, browser profiles or database files to the Space Git repository.

## 2. Configure secrets and variables

Generate a Fernet key locally and keep a separate secure recovery copy.

~~~powershell
.\.venv\Scripts\python.exe -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
~~~

Add these **Space Secrets** through Hugging Face settings. Use real values privately. Never commit credentials.

| Secret | Value |
| --- | --- |
| DASHBOARD_ADMIN_PASSWORD | A long unique admin password |
| DASHBOARD_SESSION_SECRET | A separate random secret, recommended |
| HF_TOKEN | Dataset read/write token |
| HF_STATE_DATASET_REPO | khangnd-design/anhome-ctv-state |
| STATE_ENCRYPTION_KEY | The generated Fernet key |
| NHATROVN_USERNAME | CTV login name |
| NHATROVN_PASSWORD | CTV password |

Set PUBLIC_BASE_URL=https://ttd0912.ggff.net once that domain works. During initial setup use the actual HTTPS Space origin instead. Optional variables include DASHBOARD_ADMIN_USERNAME=admin, CLOUD_BACKUP_INTERVAL_MINUTES=30, NOVNC_ENABLED=1, and DATABASE_URL=sqlite+aiosqlite:////app/data/anhome_bot.db. The Docker image supplies IN_DOCKER=1, DISPLAY=:99 and port 7860. Startup fails closed without an admin password.

Leaving the password empty preserves local Windows behavior when IN_DOCKER=false and PUBLIC_BASE_URL is empty. Internet-facing operation requires a password. Login and health/webhook routes are the only public exceptions. Login is limited to ten failed attempts per IP in five minutes.

## 3. Migrate existing Windows data

1. Install updated dependencies using the existing virtual environment.
2. Put the same dataset credentials and encryption key in the local .env. Keep the cloud Space stopped until the upload succeeds.
3. Stop start.bat and close local automated browser windows for a consistent browser-profile snapshot.
4. Run from the project directory.

~~~powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe scripts\migrate_local_to_cloud.py
~~~

The script uploads only state_snapshot.tar.gz.enc. The main database uses SQLite's online backup API. Images and browser profiles are included, with caches and lock files excluded. Temporary plaintext archives are deleted after use. Encryption is Fernet, with a random-salt PBKDF2-SHA256 derivation when a passphrase is supplied. Prefer the generated Fernet key.

On a fresh Space, restore runs before database initialization. Existing local databases are preserved. A failed download, decryption or validation stops startup to protect the saved state. A missing snapshot in a newly created dataset permits a fresh database. Restore rebases stored Windows image paths to /app/data/images. Browser cookies encrypted by Windows/Chrome may be unusable on Linux. Re-authenticate through noVNC as needed. Never assume cross-platform cookies will work.

One active deployment must own a dataset. Backups replace the snapshot through one Hub commit. The encrypted archive limit is 512 MiB and restored content is limited to 4 GiB. Browser profile copies taken while Chromium is active are best effort. The main bot database is transactionally consistent. Graceful shutdown attempts a final backup, but a forced termination can lose changes since the last completed snapshot. Keep independent recovery copies and the encryption key.

## 4. Configure the domain and Cloudflare Worker

First verify DNS authority with customer.l53.net. Being assigned ttd0912.ggff.net does not establish control of the parent ggff.net Cloudflare zone. A Cloudflare Worker Custom Domain requires an active zone in the same Cloudflare account. Cloudflare's separate subdomain-zone setup is an Enterprise feature. A CNAME alone from the existing provider does not activate a free Cloudflare zone.

- If you control ggff.net, add the registered domain to Cloudflare and change its authoritative nameservers at the registrar. Create a Worker Custom Domain for ttd0912.ggff.net.
- If the provider controls ggff.net, ask it whether it can attach the hostname through its Cloudflare zone. Account-level DNS access and the provider's cooperation are necessary. This repository cannot make those changes.
- If neither path is available, use the Space origin or the Worker's workers.dev hostname, or use a registered domain that you control. Direct custom domains configured in Hugging Face have their own paid-plan requirements.

Deploy deploy/cloudflare-worker.js as an ES module Worker. Set its HF_SPACE_ORIGIN variable to the exact HTTPS *.hf.space origin, with no subpath or credentials. Bind the approved custom domain in Cloudflare and then set the application's PUBLIC_BASE_URL to that domain. The Worker forwards HTTP and WebSocket upgrades. It passes HTTPS forwarding headers and disables HTTP caching. It contains no Hugging Face token.

Official references

- https://developers.cloudflare.com/workers/configuration/routing/custom-domains/
- https://developers.cloudflare.com/dns/zone-setups/subdomain-setup/
- https://developers.cloudflare.com/workers/runtime-apis/websockets/
- https://huggingface.co/docs/hub/spaces-custom-domain

## 5. Verify login, noVNC and backup

1. Open https://ttd0912.ggff.net/login when DNS is ready. Sign in and confirm that anonymous /api/ requests return 401 while /api/health stays public.
2. Select **Mở màn hình trình duyệt (noVNC)** or open /vnc/. This uses the same admin cookie for HTTP and WebSocket traffic. Ports 5900 and 6080 bind to loopback inside the container. Do not expose them through another proxy.
3. Open login windows from the Dashboard and resolve required Zalo QR codes or account checkpoints manually. Do not publish or send messages as a deployment smoke test.
4. Select **Sao lưu Cloud ngay** and verify an encrypted snapshot appears in the private dataset. The schedule defaults to 30 minutes. Logging out removes the admin cookie. Sessions expire after 12 hours.
5. Enable .github/workflows/keep-alive.yml in an active GitHub repository. Set repository variable KEEP_ALIVE_URL if using another domain. The default pings the public health endpoint every 20 minutes. Follow provider usage policies and monitor failures.

## Linux VPS

Set the secrets in .env, give UID 1000 write access to data/, and run docker compose up --build -d. Compose publishes only 127.0.0.1:7860. Put an HTTPS reverse proxy in front of it with WebSocket upgrade support. The application trusts forwarding headers because the requested Uvicorn configuration allows all proxy IPs. Expose port 7860 only through a trusted proxy. The local data volume survives restarts, while the encrypted dataset is an additional backup.

## Recovery and validation

To force a restore, stop the application first and call restore_state_from_hf(force=True) from a maintenance script. Do not replace an open SQLite database. The regular startup path restores only when the local DB is absent.

~~~powershell
.\.venv\Scripts\python.exe -m compileall -q app tests scripts
.\.venv\Scripts\pytest.exe -v -W error
~~~

On a Docker-capable host also run docker compose config --quiet and docker build -t anhome-ctv-bot ., then test graceful container shutdown and a fresh restore with a disposable dataset. Local automated tests use fake Hub storage and no live accounts.
