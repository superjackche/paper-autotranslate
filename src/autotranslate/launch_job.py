#!/opt/zotero-pdf2zh/venv/bin/python
"""Root-owned sudo entry: accepts only a job digest, never a command/path."""
import json
from pathlib import Path
import re
import subprocess
import sys

if len(sys.argv) != 2 or not re.fullmatch(r"[0-9a-f]{64}", sys.argv[1]):
    raise SystemExit("Expected one task digest")
job = sys.argv[1]
config = "/etc/zotero-translation/autotranslate.json"
cfg = json.loads(Path(config).read_text())
credential = cfg.get("job_paddle_token_file", "/home/jack/.config/vps-ops/openviking/aistudio.key")
gateway = cfg.get("job_ocr_gateway_token_file")
threads = cfg.get("job_compute_threads")
extras = []
if gateway:
    extras.append("--property=LoadCredential=ocr_gateway_token:" + gateway)
if threads is not None:
    if type(threads) is not int or threads < 1:
        raise ValueError("job_compute_threads must be a positive integer")
    extras.extend([f"--setenv=OPENBLAS_NUM_THREADS={threads}", f"--setenv=OMP_NUM_THREADS={threads}"])
subprocess.run([
    "systemd-run", "--collect", "--quiet", "--unit=zotero-paper-" + job,
    "--property=User=zotero-translate", "--property=Group=zotero-translate",
    "--property=WorkingDirectory=" + cfg["state_dir"], "--property=UMask=0077",
    "--property=NoNewPrivileges=yes", "--property=PrivateTmp=yes", "--property=ProtectSystem=strict",
    "--property=ProtectHome=yes", "--property=ReadWritePaths=" + cfg["state_dir"] + " /var/lib/zotero-translation",
    "--property=LoadCredential=paddle_token:" + credential, *extras,
    "--property=MemoryMax=" + str(cfg["job_memory_max_bytes"]),
    "--property=RuntimeMaxSec=24h", "--property=Restart=no",
    cfg["job_python"], "/opt/zotero-autotranslate/run_job.py", config, job
], check=True)
