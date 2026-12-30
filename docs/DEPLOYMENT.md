# Paper AutoTranslate V5 — Personal Deployment & Operations Manual

Target host: Linux host (rootless Podman + systemd Quadlet).  
Production safety: keep V4 backups and artifacts intact until V5 has been verified live.

## 1. Quick Commands (`Makefile`)

```sh
make test             # Run all V5 Python, plugin JS, and XPI build tests
make lint             # Ruff lint on V5 Python sources
make build-images     # Build the 3 local images (app, index, ocr) & update deploy/quadlet/images.json
make verify-images    # Confirm local Podman images match deploy/quadlet/images.json
make install-quadlet  # Render & install Quadlet + systemd units and reload systemd
make build-plugin     # Package Zotero 10 XPI to build/Paper-AutoTranslate-0.2.0.xpi
make migrate-db       # Run Alembic upgrade head against PostgreSQL 17
make backup           # Create a verified quiesced local backup bundle
make upgrade-deps     # Upgrade locked deps via uv, sync, and run full tests
make status           # Show live V4/V5 services, containers, and disk usage
```

## 2. Runtime Paths & Secrets

- V5 state root: `$HOME/.local/state/paper-auto-v5`
- Live OCR gateway state (preserved across V4→V5): `$HOME/.local/state/ocr-gateway`
- Required `0600` credential files under `$STATE/secrets/`:
  `backend.token`, `zotero.json`, `webdav.json`, `ocr.token`, `stepfun.key`,
  `index.env`, `ocr-config.toml`, `paddle.token`, `openviking.token`,
  `zotero.token`, `postgres.password`, `rclone.conf`, `offsite.key`, `offsite.known_hosts`.

## 3. V4 → V5 Cutover Procedure

1. **Ensure images and Quadlets are current and verified**:
   ```sh
   make verify-images
   make install-quadlet
   systemctl --user start paper-v5-postgres.service
   make migrate-db
   ```
2. **Pause and drain V4**:
   ```sh
   curl --noproxy '*' -fsS -X POST http://127.0.0.1:8892/pause \
     -H "Authorization: Bearer $(cat $STATE/secrets/backend.token)" \
     -H 'Content-Type: application/json' --data '{"paused":true}'
   ```
   Confirm `running == 0` via `/status`, take a consistent SQLite snapshot from `zotero-lenovo-production:/var/lib/zotero-autotranslate/queue.sqlite`, and verify its SHA-256.
3. **Migrate V4 SQLite → V5 PostgreSQL**:
   ```sh
   uv run python tools/migrate_v4_to_v5.py \
     --sqlite /private/v4-final.sqlite \
     --database-url "postgresql+psycopg://paper-api@/paper_auto?host=$STATE/backup/socket" \
     --legacy-state-dir $HOME/.local/state/lenovo-migration/zotero-server-lenovo-20261126.7Dog2QPY/data/var/lib/zotero-autotranslate \
     --state-dir "$STATE" --dry-run
   # Re-run without --dry-run after confirming 0 mismatches
   ```
4. **Stop V4 & host OCR, then start V5**:
   ```sh
   systemctl --user disable --now zotero-lenovo-stack.service
   systemctl --user stop ocr-gateway.service
   systemctl --user enable --now paper-v5-postgres.service paper-v5-index.service \
     paper-v5-ocr.service paper-v5-api.service paper-v5-dispatch.service paper-v5-backup.timer
   ```
5. **Verify health & Tailscale routes** (routes `8450→8891`, `8451→8892`, `8453→18197` require no changes):
   ```sh
   curl --noproxy '*' -fsS http://127.0.0.1:8892/healthz
   curl --noproxy '*' -fsS http://127.0.0.1:8891/health
   curl --noproxy '*' -fsS http://127.0.0.1:18197/healthz
   ```

## 4. Backup & Self-Contained Restore

Daily automated backups run via `paper-v5-backup.timer` (`Type=oneshot`, `Restart=no`), capturing PostgreSQL dumps, translation memory, canonical IR, outputs, and PaperLocale sidecars for fully self-contained restore.

```sh
# Manual backup
make backup

# Scratch / disaster restore
uv run python tools/restore_v5.py \
  --bundle "$STATE/backup/<tag>" \
  --target-state-dir /tmp/paper-v5-restore-test \
  --postgres-socket-dir /path/to/target-pg/socket
```

## 5. Exact V4 Rollback

1. Stop V5 writers:
   ```sh
   systemctl --user stop paper-v5-api.service paper-v5-dispatch.service
   systemctl --user stop 'paper-job@*.service' 'paper-compat@*.service'
   ```
2. Export a V4-compatible candidate SQLite ledger (preserves any V5 publications):
   ```sh
   uv run python tools/export_v5_to_v4.py \
     --database-url "postgresql+psycopg://paper-api@/paper_auto?host=$STATE/backup/socket" \
     --output /private/v4-rollback-candidate.sqlite
   ```
3. Stop remaining V5 services (`paper-v5-ocr`, `paper-v5-index`, `paper-v5-postgres`, `paper-v5-backup.timer`), keep all V5 state untouched, install the verified SQLite candidate if V5 published new items, and re-enable V4:
   ```sh
   systemctl --user enable --now zotero-lenovo-stack.service ocr-gateway.service
   ```
