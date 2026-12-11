#!/usr/bin/env bash
# ==============================================================================
# BeE Printer Platform - Official Android (Termux) 1-Command Server Installer
# Runs BOTH official ARM64 images (Core + Pro Cython) WITHOUT Docker & WITHOUT Root!
#
# Architecture:
#   - Pulls official linux/arm64 OCI images directly from GHCR:
#       * ghcr.io/lqdung95ntp/bee-core:latest (Port 8000)
#       * ghcr.io/lqdung95ntp/bee-pro:latest  (Port 8001)
#   - Runs each isolated rootfs via Termux `proot` with persistent data volumes
#   - Auto-restart watchdog + `bee` CLI manager (start/stop/restart/status/logs/update)
#   - Optional auto-start on boot via Termux:Boot (~/.termux/boot/start-bee.sh)
#
# Requirements: Android 8+ (ARM64 / aarch64), RAM >= 3GB, Termux (F-Droid / GitHub)
# ==============================================================================
set -e

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
CYAN='\033[0;36m'
BOLD='\033[1m'
NC='\033[0m'

echo -e "${CYAN}${BOLD}"
echo "================================================================================"
echo "        BeE PRINTER PLATFORM - ANDROID SERVER INSTALLER (CORE + PRO)            "
echo "           No Root • No Docker Required • Native ARM64 GHCR Images              "
echo "================================================================================"
echo -e "${NC}"

# 1. Verify Termux environment (must NOT be nested inside proot-distro)
if [ -z "${PREFIX:-}" ] || ! command -v pkg >/dev/null 2>&1; then
    echo -e "${RED}[ERROR]${NC} Script này phải chạy trực tiếp trong ứng dụng ${BOLD}Termux${NC} (không chạy bên trong proot-distro/Debian)."
    echo -e "👉 Nếu bạn đang ở trong Debian (root@localhost), hãy gõ ${BOLD}exit${NC} để quay về màn hình Termux (~ $) rồi chạy lại lệnh này."
    exit 1
fi

ARCH="$(uname -m)"
if [ "$ARCH" != "aarch64" ] && [ "$ARCH" != "arm64" ]; then
    echo -e "${RED}[ERROR]${NC} Thiết bị đang dùng CPU kiến trúc ${BOLD}${ARCH}${NC}."
    echo -e "BeE Printer Platform yêu cầu điện thoại Android 64-bit (${BOLD}aarch64 / arm64${NC})."
    exit 1
fi

echo -e "${GREEN}[✓]${NC} Phát hiện môi trường Termux ARM64 (${ARCH})."

# 2. Install required Termux packages
echo -e "${BLUE}[1/5]${NC} Cài đặt các gói hệ thống cần thiết trên Termux (proot, python, curl, tar)..."
pkg update -y
pkg install -y proot python curl tar coreutils procps

# 3. Setup directory layout
BEE_HOME="${BEE_HOME:-$HOME/bee-server}"
mkdir -p \
    "$BEE_HOME/bin" \
    "$BEE_HOME/rootfs" \
    "$BEE_HOME/cache/blobs" \
    "$BEE_HOME/data/core" \
    "$BEE_HOME/data/pro" \
    "$BEE_HOME/logs" \
    "$BEE_HOME/run" \
    "$BEE_HOME/tmp/core" \
    "$BEE_HOME/tmp/pro" \
    "$BEE_HOME/shm/core" \
    "$BEE_HOME/shm/pro" \
    "$BEE_HOME/proc_mock"

# Create minimal mock /proc files in case Android SELinux restricts /proc/*
cat > "$BEE_HOME/proc_mock/stat" << 'EOF'
cpu  1000 0 1000 10000 0 0 0 0 0 0
cpu0 1000 0 1000 10000 0 0 0 0 0 0
intr 0
ctxt 0
btime 1700000000
processes 100
procs_running 1
procs_blocked 0
EOF
echo "0.10 0.10 0.10 1/100 1" > "$BEE_HOME/proc_mock/loadavg"
echo "1000.00 1000.00" > "$BEE_HOME/proc_mock/uptime"

# 4. Write OCI ARM64 Puller & Extractor (pure Python stdlib, supports caching & OCI whiteouts)
echo -e "${BLUE}[2/5]${NC} Cài đặt bộ tải & giải nén OCI Image (GHCR ARM64)..."
cat > "$BEE_HOME/bin/pull_oci.py" << 'PYEOF'
#!/usr/bin/env python3
"""
Lightweight OCI/Docker Image Puller & Rootfs Extractor for Termux (Non-Root).
Pulls linux/arm64 images from GHCR directly into a proot-ready rootfs directory.
Supports blob caching by SHA256 and full OCI whiteout semantics (.wh.*).
"""
import hashlib
import json
import os
import shutil
import stat
import sys
import tarfile
import urllib.request

GHCR_REGISTRY = "https://ghcr.io"


def http_get_json(url: str, headers: dict | None = None) -> dict:
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode("utf-8"))


def get_token(repo: str) -> str:
    url = f"{GHCR_REGISTRY}/token?service=ghcr.io&scope=repository:{repo}:pull"
    data = http_get_json(url)
    return data["token"]


def download_blob(repo: str, digest: str, size: int, token: str, cache_dir: str, idx: int, total: int) -> str:
    os.makedirs(cache_dir, exist_ok=True)
    safe_name = digest.replace(":", "_")
    blob_path = os.path.join(cache_dir, safe_name)

    if os.path.exists(blob_path) and os.path.getsize(blob_path) == size:
        print(f"  [{idx}/{total}] Dùng cache: {digest[:19]} ({size / 1048576:.1f} MB)")
        return blob_path

    tmp_path = blob_path + ".part"
    url = f"{GHCR_REGISTRY}/v2/{repo}/blobs/{digest}"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})

    downloaded = 0
    hasher = hashlib.sha256()
    expected_hex = digest.split(":", 1)[1] if ":" in digest else ""

    with urllib.request.urlopen(req, timeout=180) as resp, open(tmp_path, "wb") as out:
        while True:
            chunk = resp.read(262144)
            if not chunk:
                break
            out.write(chunk)
            hasher.update(chunk)
            downloaded += len(chunk)
            pct = (downloaded * 100.0 / size) if size > 0 else 100.0
            sys.stdout.write(
                f"\r  [{idx}/{total}] Đang tải {digest[:19]}: "
                f"{downloaded / 1048576:.1f}/{size / 1048576:.1f} MB ({pct:5.1f}%)"
            )
            sys.stdout.flush()
    sys.stdout.write("\n")

    if expected_hex and hasher.hexdigest() != expected_hex:
        os.remove(tmp_path)
        raise RuntimeError(f"Checksum mismatch for {digest}")

    os.replace(tmp_path, blob_path)
    return blob_path


def make_writable(path: str) -> None:
    try:
        if os.path.islink(path):
            return
        st = os.lstat(path)
        mode = stat.S_IMODE(st.st_mode)
        if os.path.isdir(path):
            new_mode = mode | 0o700
        else:
            new_mode = mode | 0o600
        if new_mode != mode:
            os.chmod(path, new_mode)
    except OSError:
        pass


def force_remove(path: str) -> None:
    if not os.path.lexists(path):
        return
    if os.path.islink(path) or not os.path.isdir(path):
        make_writable(os.path.dirname(path))
        make_writable(path)
        os.unlink(path)
        return
    for root, dirs, files in os.walk(path, topdown=False, followlinks=False):
        make_writable(root)
        for name in files:
            p = os.path.join(root, name)
            make_writable(p)
            try:
                os.unlink(p)
            except OSError:
                pass
        for name in dirs:
            p = os.path.join(root, name)
            make_writable(p)
            try:
                if os.path.islink(p):
                    os.unlink(p)
                else:
                    os.rmdir(p)
            except OSError:
                pass
    make_writable(os.path.dirname(path))
    make_writable(path)
    try:
        os.rmdir(path)
    except OSError:
        shutil.rmtree(path, ignore_errors=True)


def resolve_inside_rootfs(rootfs: str, rel_path: str, follow_last: bool = False) -> str:
    """Resolve a path strictly inside rootfs, safely following symlinks (e.g. Debian usrmerge)."""
    rootfs = os.path.realpath(rootfs)
    parts = [p for p in rel_path.lstrip("/").split("/") if p and p != "."]
    cur = rootfs
    depth = 0
    i = 0
    while i < len(parts):
        part = parts[i]
        is_last = (i == len(parts) - 1)
        if part == "..":
            if cur != rootfs:
                cur = os.path.dirname(cur)
            i += 1
            continue
        nxt = os.path.join(cur, part)
        if os.path.islink(nxt) and (not is_last or follow_last):
            depth += 1
            if depth > 40:
                return nxt
            target = os.readlink(nxt)
            rest = parts[i + 1 :]
            if target.startswith("/"):
                cur = rootfs
                parts = [p for p in target.lstrip("/").split("/") if p and p != "."] + rest
            else:
                parts = [p for p in target.split("/") if p and p != "."] + rest
            i = 0
            continue
        cur = nxt
        i += 1
    return cur


def extract_layer(blob_path: str, rootfs: str) -> None:
    hardlinks: list[tuple[str, str]] = []

    with tarfile.open(blob_path, mode="r:*") as tf:
        members = tf.getmembers()

        # Pass 1: Process OCI whiteouts first
        for m in members:
            name = m.name.lstrip("./")
            if not name:
                continue
            base = os.path.basename(name)
            parent_rel = os.path.dirname(name)
            if base == ".wh..wh..opq":
                parent_dir = resolve_inside_rootfs(rootfs, parent_rel, follow_last=True)
                if os.path.isdir(parent_dir):
                    make_writable(parent_dir)
                    for entry in os.listdir(parent_dir):
                        force_remove(os.path.join(parent_dir, entry))
            elif base.startswith(".wh."):
                target_name = base[4:]
                parent_dir = resolve_inside_rootfs(rootfs, parent_rel, follow_last=True)
                force_remove(os.path.join(parent_dir, target_name))

        # Pass 2: Extract files, dirs, symlinks
        for m in members:
            name = m.name.lstrip("./")
            if not name:
                continue
            base = os.path.basename(name)
            if base.startswith(".wh."):
                continue
            if m.isdev() or m.ischr() or m.isblk() or m.isfifo():
                continue

            dest = resolve_inside_rootfs(rootfs, name, follow_last=False)
            parent = os.path.dirname(dest)
            os.makedirs(parent, exist_ok=True)
            make_writable(parent)

            if m.isdir():
                if os.path.islink(dest):
                    # Existing symlink (e.g. /bin -> usr/bin), ensure target dir exists
                    real_target = resolve_inside_rootfs(rootfs, name, follow_last=True)
                    os.makedirs(real_target, exist_ok=True)
                    make_writable(real_target)
                elif os.path.exists(dest) and not os.path.isdir(dest):
                    force_remove(dest)
                    os.makedirs(dest, exist_ok=True)
                else:
                    os.makedirs(dest, exist_ok=True)
                try:
                    os.chmod(dest, (m.mode & 0o777) | 0o700)
                except OSError:
                    pass
            elif m.issym():
                force_remove(dest)
                os.symlink(m.linkname, dest)
            elif m.islnk():
                hardlinks.append((m.linkname.lstrip("./"), dest))
            elif m.isfile():
                force_remove(dest)
                src = tf.extractfile(m)
                if src is not None:
                    with src, open(dest, "wb") as out:
                        shutil.copyfileobj(src, out, length=262144)
                    try:
                        mode = (m.mode & 0o777) | 0o600
                        os.chmod(dest, mode)
                    except OSError:
                        pass

    # Pass 3: Apply hardlinks (Termux Python omits os.link on Android -> fallback to copy)
    for link_rel, dest in hardlinks:
        src_path = resolve_inside_rootfs(rootfs, link_rel, follow_last=False)
        if not os.path.lexists(src_path):
            continue
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        force_remove(dest)
        linked = False
        if hasattr(os, "link"):
            try:
                os.link(src_path, dest)
                linked = True
            except (OSError, AttributeError):
                pass
        if not linked:
            if os.path.islink(src_path):
                os.symlink(os.readlink(src_path), dest)
            elif os.path.isfile(src_path):
                try:
                    shutil.copy2(src_path, dest)
                except OSError:
                    shutil.copyfile(src_path, dest)
                make_writable(dest)


def activate_stage(target_dir: str) -> None:
    staging_dir = target_dir + ".new"
    backup_dir = target_dir + ".old"
    if not os.path.exists(staging_dir):
        raise RuntimeError(f"Staging directory not found: {staging_dir}")
    if os.path.exists(backup_dir):
        force_remove(backup_dir)
    if os.path.exists(target_dir):
        os.rename(target_dir, backup_dir)
    os.rename(staging_dir, target_dir)
    if os.path.exists(backup_dir):
        force_remove(backup_dir)
    print(f"    [OK] Đã kích hoạt rootfs tại: {target_dir}")


def pull_image(repo: str, tag: str, target_dir: str, cache_dir: str, stage_only: bool = False) -> None:
    print(f"\n==> Đang kéo image: ghcr.io/{repo}:{tag} (linux/arm64)")
    token = get_token(repo)
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": ", ".join([
            "application/vnd.oci.image.index.v1+json",
            "application/vnd.docker.distribution.manifest.list.v2+json",
            "application/vnd.oci.image.manifest.v1+json",
            "application/vnd.docker.distribution.manifest.v2+json",
        ]),
    }

    manifest = http_get_json(f"{GHCR_REGISTRY}/v2/{repo}/manifests/{tag}", headers=headers)
    if "manifests" in manifest:
        arm64_entry = None
        for entry in manifest["manifests"]:
            plat = entry.get("platform", {})
            if plat.get("architecture") == "arm64" and plat.get("os", "linux") == "linux":
                arm64_entry = entry
                break
        if not arm64_entry:
            raise RuntimeError(f"Không tìm thấy bản build linux/arm64 cho {repo}:{tag}")
        manifest = http_get_json(
            f"{GHCR_REGISTRY}/v2/{repo}/manifests/{arm64_entry['digest']}",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": arm64_entry.get("mediaType", "application/vnd.oci.image.manifest.v1+json"),
            },
        )

    layers = manifest.get("layers", [])
    total_mb = sum(l.get("size", 0) for l in layers) / 1048576.0
    print(f"    Tìm thấy {len(layers)} layers (tổng nén: {total_mb:.1f} MB)")

    blob_paths = []
    for idx, layer in enumerate(layers, 1):
        bp = download_blob(repo, layer["digest"], layer.get("size", 0), token, cache_dir, idx, len(layers))
        blob_paths.append(bp)

    staging_dir = target_dir + ".new"
    backup_dir = target_dir + ".old"
    if os.path.exists(staging_dir):
        force_remove(staging_dir)
    os.makedirs(staging_dir, exist_ok=True)

    print(f"    Đang giải nén {len(blob_paths)} layers vào rootfs...")
    for idx, bp in enumerate(blob_paths, 1):
        sys.stdout.write(f"\r    Giải nén layer [{idx}/{len(blob_paths)}]...")
        sys.stdout.flush()
        extract_layer(bp, staging_dir)
    sys.stdout.write(" Xong!\n")

    # Configure DNS & localhost inside rootfs for Android
    etc_dir = os.path.join(staging_dir, "etc")
    os.makedirs(etc_dir, exist_ok=True)
    resolv = os.path.join(etc_dir, "resolv.conf")
    force_remove(resolv)
    with open(resolv, "w", encoding="utf-8") as f:
        f.write("nameserver 8.8.8.8\nnameserver 1.1.1.1\n")

    hosts = os.path.join(etc_dir, "hosts")
    force_remove(hosts)
    with open(hosts, "w", encoding="utf-8") as f:
        f.write("127.0.0.1 localhost\n::1 localhost\n")

    # Ensure mountpoint directories exist
    for rel in ("app/data", "app/logs", "tmp", "dev/shm"):
        os.makedirs(os.path.join(staging_dir, rel), exist_ok=True)

    if stage_only:
        print(f"    [OK] Đã chuẩn bị sẵn rootfs (staged) tại: {staging_dir}")
        return

    # Atomic swap
    activate_stage(target_dir)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--activate-stage":
        activate_stage(sys.argv[2])
        sys.exit(0)
    if len(sys.argv) < 5:
        print("Usage: pull_oci.py <repo> <tag> <target_dir> <cache_dir> [--stage-only]")
        print("       pull_oci.py --activate-stage <target_dir>")
        sys.exit(1)
    stage_only = "--stage-only" in sys.argv[5:]
    pull_image(sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4], stage_only=stage_only)
PYEOF
chmod +x "$BEE_HOME/bin/pull_oci.py"

# 4b. Write lightweight local Termux HTTP Updater Sidecar (1-click Web UI & Auto-Update)
cat > "$BEE_HOME/bin/termux_updater.py" << 'UPDEOF'
#!/usr/bin/env python3
"""
Lightweight local HTTP Updater Sidecar for BeE Printer Platform on Android (Termux).
Listens on 127.0.0.1 only and implements the updater-sidecar contract (/health, /update, /jobs/{id})
so the Web UI "Update now" button and Safe Auto-Update work seamlessly without git or Docker.
"""
from __future__ import annotations

import hmac
import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BEE_HOME = os.environ.get("BEE_HOME", os.path.expanduser("~/bee-server"))
UPDATER_PORT = int(os.environ.get("BEE_UPDATER_PORT", "8787"))
UPDATER_TOKEN = os.environ.get("BEE_UPDATER_TOKEN", "").strip()
BEE_BIN = os.environ.get("BEE_BIN", os.path.join(os.environ.get("PREFIX", "/data/data/com.termux/files/usr"), "bin", "bee"))
PULL_SCRIPT = os.path.join(BEE_HOME, "bin", "pull_oci.py")
CACHE_DIR = os.path.join(BEE_HOME, "cache", "blobs")
CORE_ROOTFS = os.path.join(BEE_HOME, "rootfs", "core")
PRO_ROOTFS = os.path.join(BEE_HOME, "rootfs", "pro")

_lock = threading.Lock()
_jobs: dict[str, dict] = {}
_active_job_id: str | None = None


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _redact(text: str) -> str:
    if UPDATER_TOKEN:
        text = text.replace(UPDATER_TOKEN, "[REDACTED]")
    return text[-4000:]


def _run_cmd(args: list[str], log_chunks: list[str]) -> None:
    proc = subprocess.run(
        args,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.stdout:
        log_chunks.append(proc.stdout)
    if proc.returncode != 0:
        raise RuntimeError(f"Command failed (exit {proc.returncode}): {' '.join(args)}")


def _execute_update_job(job_id: str) -> None:
    global _active_job_id
    log_chunks: list[str] = []
    apps_stopped = False
    try:
        with _lock:
            job = _jobs[job_id]
            job["status"] = "pulling"
            job["message"] = "Downloading latest BeE Core ARM64 image..."
            job["steps"][0]["status"] = "running"

        _run_cmd(
            [sys.executable, PULL_SCRIPT, "lqdung95ntp/bee-core", "latest", CORE_ROOTFS, CACHE_DIR, "--stage-only"],
            log_chunks,
        )

        with _lock:
            job = _jobs[job_id]
            job["steps"][0]["status"] = "completed"
            job["steps"][1]["status"] = "running"
            job["message"] = "Downloading latest BeE Pro ARM64 image..."
            job["safe_log_tail"] = _redact("\n".join(log_chunks))

        _run_cmd(
            [sys.executable, PULL_SCRIPT, "lqdung95ntp/bee-pro", "latest", PRO_ROOTFS, CACHE_DIR, "--stage-only"],
            log_chunks,
        )

        with _lock:
            job = _jobs[job_id]
            job["steps"][1]["status"] = "completed"
            job["steps"][2]["status"] = "running"
            job["status"] = "recreating"
            job["message"] = "Swapping rootfs images and restarting BeE Core & Pro..."
            job["safe_log_tail"] = _redact("\n".join(log_chunks))

        # Give the UI one poll cycle to observe the recreating state before stopping Core
        time.sleep(1.5)

        _run_cmd([BEE_BIN, "_stop-apps"], log_chunks)
        apps_stopped = True
        _run_cmd([sys.executable, PULL_SCRIPT, "--activate-stage", CORE_ROOTFS], log_chunks)
        _run_cmd([sys.executable, PULL_SCRIPT, "--activate-stage", PRO_ROOTFS], log_chunks)
        _run_cmd([BEE_BIN, "_start-apps"], log_chunks)
        apps_stopped = False

        with _lock:
            job = _jobs[job_id]
            job["steps"][2]["status"] = "completed"
            job["status"] = "completed"
            job["exit_code"] = 0
            job["finished_at"] = _utc_now()
            job["message"] = "Update complete! BeE Core & Pro have restarted with the latest ARM64 images."
            job["safe_log_tail"] = _redact("\n".join(log_chunks))
    except Exception as exc:
        if apps_stopped:
            try:
                _run_cmd([BEE_BIN, "_start-apps"], log_chunks)
            except Exception:
                pass
        with _lock:
            job = _jobs[job_id]
            job["status"] = "failed"
            job["exit_code"] = 1
            job["finished_at"] = _utc_now()
            job["message"] = str(exc)
            job["safe_log_tail"] = _redact("\n".join(log_chunks))
    finally:
        with _lock:
            if _active_job_id == job_id:
                _active_job_id = None


class UpdaterHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args) -> None:
        sys.stdout.write(f"[{_utc_now()}] [termux-updater] {fmt % args}\n")
        sys.stdout.flush()

    def _send_json(self, status_code: int, body: dict) -> None:
        payload = json.dumps(body).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _check_auth(self) -> bool:
        if not UPDATER_TOKEN:
            self._send_json(503, {"detail": "Updater token is not configured"})
            return False
        auth = self.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            self._send_json(401, {"detail": "Missing bearer token"})
            return False
        provided = auth[len("Bearer "):].strip()
        if not hmac.compare_digest(provided, UPDATER_TOKEN):
            self._send_json(401, {"detail": "Invalid bearer token"})
            return False
        return True

    def do_GET(self) -> None:
        if not self._check_auth():
            return
        path = self.path.split("?", 1)[0]
        if path == "/health":
            self._send_json(
                200,
                {
                    "ok": os.path.isfile(PULL_SCRIPT) and os.path.isfile(BEE_BIN),
                    "service": "bee-termux-updater",
                    "docker_available": False,
                    "compose_file_available": False,
                },
            )
            return
        if path.startswith("/jobs/"):
            job_id = path[len("/jobs/"):]
            with _lock:
                job = _jobs.get(job_id)
                job_copy = json.loads(json.dumps(job)) if job else None
            if job_copy is None:
                self._send_json(404, {"detail": "Update job not found"})
                return
            self._send_json(200, job_copy)
            return
        self._send_json(404, {"detail": "Not found"})

    def do_POST(self) -> None:
        global _active_job_id
        if not self._check_auth():
            return
        path = self.path.split("?", 1)[0]
        if path != "/update":
            self._send_json(404, {"detail": "Not found"})
            return
        content_len = int(self.headers.get("Content-Length", "0") or "0")
        if content_len > 0:
            self.rfile.read(content_len)
        with _lock:
            if _active_job_id is not None:
                self._send_json(409, {"detail": "An update job is already running"})
                return
            job_id = f"termux_{int(time.time() * 1000)}"
            _jobs[job_id] = {
                "job_id": job_id,
                "status": "queued",
                "started_at": _utc_now(),
                "finished_at": None,
                "exit_code": None,
                "message": "Termux update queued...",
                "steps": [
                    {"name": "Pull latest BeE Core image (ARM64)", "status": "pending"},
                    {"name": "Pull latest BeE Pro image (ARM64)", "status": "pending"},
                    {"name": "Swap rootfs & restart BeE Core and Pro", "status": "pending"},
                ],
                "safe_log_tail": "",
            }
            if len(_jobs) > 10:
                oldest = next(iter(_jobs))
                if oldest != job_id:
                    _jobs.pop(oldest, None)
            _active_job_id = job_id

        worker = threading.Thread(target=_execute_update_job, args=(job_id,), daemon=True)
        worker.start()
        self._send_json(200, {"accepted": True, "job_id": job_id, "message": "Termux update started"})


if __name__ == "__main__":
    server = ThreadingHTTPServer(("127.0.0.1", UPDATER_PORT), UpdaterHandler)
    print(f"[{_utc_now()}] [termux-updater] Listening on http://127.0.0.1:{UPDATER_PORT}", flush=True)
    server.serve_forever()
UPDEOF
chmod +x "$BEE_HOME/bin/termux_updater.py"

# 5. Generate persistent .env & BEE_DEVICE_ID (only on first install)
ENV_FILE="$BEE_HOME/.env"
if [ ! -f "$ENV_FILE" ]; then
    DEV_ID="BEE-DEV-$(python3 -c 'import secrets; print(secrets.token_hex(6).upper())')"
    UPDATER_TOKEN="$(python3 -c 'import secrets; print(secrets.token_hex(24))')"
    # Auto-detect Wi-Fi LAN IP & subnet reliably via Python UDP socket
    LAN_IP="$(python3 -c "import socket; s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM); s.connect(('8.8.8.8',80)); print(s.getsockname()[0])" 2>/dev/null || true)"
    SUBNET="192.168.1.0/24"
    if [[ "$LAN_IP" =~ ^([0-9]+\.[0-9]+\.[0-9]+)\.[0-9]+$ ]]; then
        SUBNET="${BASH_REMATCH[1]}.0/24"
    fi
    cat > "$ENV_FILE" << EOF
# BeE Printer Platform Android Server Configuration
BEE_PORT=8000
BEE_PRO_PORT=8001
BEE_UPDATER_PORT=8787
BEE_UPDATER_TOKEN=${UPDATER_TOKEN}
BEE_DEVICE_ID=${DEV_ID}
DISCOVERY_EXTRA_SUBNETS=${SUBNET}
TZ=Asia/Ho_Chi_Minh
EOF
    echo -n "$DEV_ID" > "$BEE_HOME/data/pro/.bee_device_id"
    echo -e "${GREEN}[✓]${NC} Đã khởi tạo Device ID cố định: ${BOLD}${DEV_ID}${NC} (Subnet: ${SUBNET})"
else
    echo -e "${GREEN}[✓]${NC} Giữ nguyên cấu hình hiện tại tại ${ENV_FILE}"
    if ! grep -q '^BEE_UPDATER_PORT=' "$ENV_FILE"; then
        echo "BEE_UPDATER_PORT=8787" >> "$ENV_FILE"
    fi
    if ! grep -q '^BEE_UPDATER_TOKEN=' "$ENV_FILE"; then
        UPDATER_TOKEN="$(python3 -c 'import secrets; print(secrets.token_hex(24))')"
        echo "BEE_UPDATER_TOKEN=${UPDATER_TOKEN}" >> "$ENV_FILE"
        echo -e "${GREEN}[✓]${NC} Đã kích hoạt cấu hình cập nhật 1 chạm (Termux Updater Sidecar)."
    fi
fi

# 6. Pull BOTH official ARM64 images (Core + Pro)
echo -e "${BLUE}[3/5]${NC} Tải & giải nén 2 container chính thức ARM64 (Core ~470MB + Pro ~165MB)..."
echo -e "${YELLOW}⏳ Lần đầu sẽ mất khoảng 2-5 phút tùy tốc độ Wi-Fi. Vui lòng giữ màn hình sáng...${NC}"
python3 "$BEE_HOME/bin/pull_oci.py" "lqdung95ntp/bee-core" "latest" "$BEE_HOME/rootfs/core" "$BEE_HOME/cache/blobs"
python3 "$BEE_HOME/bin/pull_oci.py" "lqdung95ntp/bee-pro" "latest" "$BEE_HOME/rootfs/pro" "$BEE_HOME/cache/blobs"

# Copy license_public.pem into persistent data/pro if not already present
if [ -f "$BEE_HOME/rootfs/pro/app/data/license_public.pem" ] && [ ! -f "$BEE_HOME/data/pro/license_public.pem" ]; then
    cp "$BEE_HOME/rootfs/pro/app/data/license_public.pem" "$BEE_HOME/data/pro/license_public.pem"
fi

# 7. Create the `bee` Server Manager CLI in $PREFIX/bin/bee
echo -e "${BLUE}[4/5]${NC} Cài đặt trình quản lý server '${BOLD}bee${NC}' (start/stop/restart/status/logs/update)..."
cat > "$PREFIX/bin/bee" << 'BEEEOF'
#!/usr/bin/env bash
set -e

BEE_HOME="${BEE_HOME:-$HOME/bee-server}"
ENV_FILE="$BEE_HOME/.env"
[ -f "$ENV_FILE" ] && source "$ENV_FILE"

BEE_PORT="${BEE_PORT:-8000}"
BEE_PRO_PORT="${BEE_PRO_PORT:-8001}"
BEE_UPDATER_PORT="${BEE_UPDATER_PORT:-8787}"
BEE_UPDATER_TOKEN="${BEE_UPDATER_TOKEN:-}"
BEE_DEVICE_ID="${BEE_DEVICE_ID:-}"
DISCOVERY_EXTRA_SUBNETS="${DISCOVERY_EXTRA_SUBNETS:-192.168.1.0/24}"
TZ="${TZ:-Asia/Ho_Chi_Minh}"

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
CYAN='\033[0;36m'
BOLD='\033[1m'
NC='\033[0m'

get_lan_ip() {
    local ip
    ip="$(python3 -c "import socket; s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM); s.connect(('8.8.8.8',80)); print(s.getsockname()[0])" 2>/dev/null || true)"
    [ -z "$ip" ] && ip="127.0.0.1"
    echo "$ip"
}

build_proc_binds() {
    local binds=""
    [ ! -r /proc/stat ] && binds="$binds -b $BEE_HOME/proc_mock/stat:/proc/stat"
    [ ! -r /proc/loadavg ] && binds="$binds -b $BEE_HOME/proc_mock/loadavg:/proc/loadavg"
    [ ! -r /proc/uptime ] && binds="$binds -b $BEE_HOME/proc_mock/uptime:/proc/uptime"
    echo "$binds"
}

run_core_once() {
    local proc_binds
    proc_binds="$(build_proc_binds)"
    local self_update_flag="false"
    if [ -n "$BEE_UPDATER_TOKEN" ]; then
        self_update_flag="true"
    fi
    unset LD_PRELOAD
    # shellcheck disable=SC2086
    proot \
        --link2symlink \
        --kill-on-exit \
        -0 \
        -r "$BEE_HOME/rootfs/core" \
        -w /app \
        -b /dev \
        -b /dev/urandom:/dev/random \
        -b /proc \
        -b /sys \
        $proc_binds \
        -b "$BEE_HOME/tmp/core:/tmp" \
        -b "$BEE_HOME/shm/core:/dev/shm" \
        -b "$BEE_HOME/data/core:/app/data" \
        -b "$BEE_HOME/logs:/app/logs" \
        /usr/bin/env -i \
            PATH="/usr/local/bin:/usr/local/sbin:/usr/sbin:/usr/bin:/sbin:/bin" \
            LANG="C.UTF-8" \
            HOME="/app" \
            USER="printbuddy" \
            LOGNAME="printbuddy" \
            PYTHONUNBUFFERED="1" \
            DATA_DIR="/app/data" \
            LOG_DIR="/app/logs" \
            MPLCONFIGDIR="/tmp/matplotlib" \
            PORT="$BEE_PORT" \
            BEE_RUNTIME="termux" \
            BEE_PRO_URL="http://127.0.0.1:${BEE_PRO_PORT}" \
            BEE_DEVICE_ID="$BEE_DEVICE_ID" \
            DISCOVERY_EXTRA_SUBNETS="$DISCOVERY_EXTRA_SUBNETS" \
            SELF_UPDATE_ENABLED="$self_update_flag" \
            UPDATER_MODE="updater-sidecar" \
            UPDATER_URL="http://127.0.0.1:${BEE_UPDATER_PORT}" \
            UPDATER_TOKEN="$BEE_UPDATER_TOKEN" \
            TZ="$TZ" \
        /usr/local/bin/python -m uvicorn backend.app.main:app --host 0.0.0.0 --port "$BEE_PORT" --loop asyncio
}

run_updater_once() {
    BEE_HOME="$BEE_HOME" \
    BEE_UPDATER_PORT="$BEE_UPDATER_PORT" \
    BEE_UPDATER_TOKEN="$BEE_UPDATER_TOKEN" \
    BEE_BIN="$PREFIX/bin/bee" \
    python3 "$BEE_HOME/bin/termux_updater.py"
}

run_pro_once() {
    local proc_binds
    proc_binds="$(build_proc_binds)"
    unset LD_PRELOAD
    # shellcheck disable=SC2086
    proot \
        --link2symlink \
        --kill-on-exit \
        -0 \
        -r "$BEE_HOME/rootfs/pro" \
        -w /app \
        -b /dev \
        -b /dev/urandom:/dev/random \
        -b /proc \
        -b /sys \
        $proc_binds \
        -b "$BEE_HOME/tmp/pro:/tmp" \
        -b "$BEE_HOME/shm/pro:/dev/shm" \
        -b "$BEE_HOME/data/pro:/app/data" \
        /usr/bin/env -i \
            PATH="/usr/local/bin:/usr/local/sbin:/usr/sbin:/usr/bin:/sbin:/bin" \
            LANG="C.UTF-8" \
            HOME="/app" \
            PYTHONUNBUFFERED="1" \
            BEE_PRO_PRO_HOST="0.0.0.0" \
            BEE_PRO_PRO_PORT="$BEE_PRO_PORT" \
            BEE_PRO_CORE_API_URL="http://127.0.0.1:${BEE_PORT}" \
            BEE_PRO_DATA_DIR="/app/data" \
            BEE_PRO_LICENSE_FILE="/app/data/bee_license.key" \
            BEE_DEVICE_ID="$BEE_DEVICE_ID" \
            TZ="$TZ" \
        /usr/local/bin/python run.py
}

watchdog_loop() {
    local svc="$1"
    local log_file="$BEE_HOME/logs/${svc}.log"
    local pid_file="$BEE_HOME/run/${svc}.pid"
    local child_pid_file="$BEE_HOME/run/${svc}.child.pid"
    echo $$ > "$pid_file"

    trap '
        if [ -f "'"$child_pid_file"'" ]; then
            kill "$(cat "'"$child_pid_file"'")" 2>/dev/null || true
        fi
        rm -f "'"$pid_file"'" "'"$child_pid_file"'"
        exit 0
    ' TERM INT

    while true; do
        echo "[$(date '+%Y-%m-%d %H:%M:%S')] [watchdog] Starting BeE ${svc}..." >> "$log_file"
        if [ "$svc" = "core" ]; then
            run_core_once >> "$log_file" 2>&1 &
        elif [ "$svc" = "updater" ]; then
            run_updater_once >> "$log_file" 2>&1 &
        else
            run_pro_once >> "$log_file" 2>&1 &
        fi
        local cpid=$!
        echo "$cpid" > "$child_pid_file"
        wait "$cpid" || true
        echo "[$(date '+%Y-%m-%d %H:%M:%S')] [watchdog] BeE ${svc} exited. Restarting in 3s..." >> "$log_file"
        sleep 3
    done
}

is_running() {
    local svc="$1"
    local pf="$BEE_HOME/run/${svc}.pid"
    if [ -f "$pf" ] && kill -0 "$(cat "$pf")" 2>/dev/null; then
        return 0
    fi
    return 1
}

stop_service() {
    local svc="$1"
    local pf="$BEE_HOME/run/${svc}.pid"
    local cpf="$BEE_HOME/run/${svc}.child.pid"
    if [ -f "$pf" ]; then
        local pid
        pid="$(cat "$pf")"
        kill "$pid" 2>/dev/null || true
    fi
    if [ -f "$cpf" ]; then
        local cpid
        cpid="$(cat "$cpf")"
        kill "$cpid" 2>/dev/null || true
    fi
    sleep 1
    if [ -f "$pf" ]; then
        kill -9 "$(cat "$pf")" 2>/dev/null || true
        rm -f "$pf"
    fi
    if [ -f "$cpf" ]; then
        kill -9 "$(cat "$cpf")" 2>/dev/null || true
        rm -f "$cpf"
    fi
}

cmd_start_apps() {
    mkdir -p "$BEE_HOME/run" "$BEE_HOME/logs" "$BEE_HOME/tmp/core" "$BEE_HOME/tmp/pro" "$BEE_HOME/shm/core" "$BEE_HOME/shm/pro"
    command -v termux-wake-lock >/dev/null 2>&1 && termux-wake-lock || true

    if is_running core; then
        echo -e "${YELLOW}[i]${NC} BeE Core đang chạy sẵn."
    else
        echo -e "${CYAN}[*]${NC} Đang khởi động BeE Core (port ${BEE_PORT})..."
        nohup "$PREFIX/bin/bee" _watchdog core >/dev/null 2>&1 &
    fi

    if is_running pro; then
        echo -e "${YELLOW}[i]${NC} BeE Pro đang chạy sẵn."
    else
        echo -e "${CYAN}[*]${NC} Đang khởi động BeE Pro Sidecar (port ${BEE_PRO_PORT})..."
        nohup "$PREFIX/bin/bee" _watchdog pro >/dev/null 2>&1 &
    fi
}

cmd_stop_apps() {
    stop_service pro
    stop_service core
}

cmd_start() {
    cmd_start_apps

    if [ -n "$BEE_UPDATER_TOKEN" ] && [ -f "$BEE_HOME/bin/termux_updater.py" ]; then
        if ! is_running updater; then
            echo -e "${CYAN}[*]${NC} Đang khởi động BeE Termux Updater Sidecar (127.0.0.1:${BEE_UPDATER_PORT})..."
            nohup "$PREFIX/bin/bee" _watchdog updater >/dev/null 2>&1 &
        fi
    fi

    echo -n "⏳ Đang chờ Core & Pro sẵn sàng"
    local ok_core=0 ok_pro=0
    for _ in $(seq 1 30); do
        if [ "$ok_core" -eq 0 ] && curl -fsS "http://127.0.0.1:${BEE_PORT}/health" >/dev/null 2>&1; then
            ok_core=1
        fi
        if [ "$ok_pro" -eq 0 ] && curl -fsS "http://127.0.0.1:${BEE_PRO_PORT}/pro/api/v1/status" >/dev/null 2>&1; then
            ok_pro=1
        fi
        if [ "$ok_core" -eq 1 ] && [ "$ok_pro" -eq 1 ]; then
            echo ""
            break
        fi
        echo -n "."
        sleep 2
    done
    echo ""
    cmd_status
}

cmd_stop() {
    echo -e "${YELLOW}[*]${NC} Đang dừng BeE Core, BeE Pro & Updater..."
    cmd_stop_apps
    stop_service updater
    command -v termux-wake-unlock >/dev/null 2>&1 && termux-wake-unlock || true
    echo -e "${GREEN}[✓]${NC} Đã dừng toàn bộ server."
}

cmd_status() {
    local ip
    ip="$(get_lan_ip)"
    echo -e "${CYAN}${BOLD}=== TRẠNG THÁI BeE PRINTER PLATFORM SERVER ===${NC}"
    if is_running core && curl -fsS "http://127.0.0.1:${BEE_PORT}/health" >/dev/null 2>&1; then
        echo -e "  Core (:${BEE_PORT}):  ${GREEN}● RUNNING (Healthy)${NC}"
    elif is_running core; then
        echo -e "  Core (:${BEE_PORT}):  ${YELLOW}● STARTING / CHECKING...${NC} (xem 'bee logs core')"
    else
        echo -e "  Core (:${BEE_PORT}):  ${RED}● STOPPED${NC}"
    fi

    if is_running pro && curl -fsS "http://127.0.0.1:${BEE_PRO_PORT}/pro/api/v1/status" >/dev/null 2>&1; then
        echo -e "  Pro  (:${BEE_PRO_PORT}):  ${GREEN}● RUNNING (Healthy)${NC}"
    elif is_running pro; then
        echo -e "  Pro  (:${BEE_PRO_PORT}):  ${YELLOW}● STARTING / CHECKING...${NC} (xem 'bee logs pro')"
    else
        echo -e "  Pro  (:${BEE_PRO_PORT}):  ${RED}● STOPPED${NC}"
    fi

    if is_running updater; then
        echo -e "  Updater:     ${GREEN}● RUNNING (127.0.0.1:${BEE_UPDATER_PORT})${NC}"
    fi

    echo -e "  Device ID:   ${BOLD}${BEE_DEVICE_ID}${NC}"
    echo -e "  Truy cập LAN: ${GREEN}${BOLD}http://${ip}:${BEE_PORT}${NC}"
    echo -e "  Trên máy này: ${GREEN}http://127.0.0.1:${BEE_PORT}${NC}"
}

cmd_logs() {
    local target="${1:-all}"
    case "$target" in
        core)    tail -n 80 -f "$BEE_HOME/logs/core.log" ;;
        pro)     tail -n 80 -f "$BEE_HOME/logs/pro.log" ;;
        updater) tail -n 80 -f "$BEE_HOME/logs/updater.log" ;;
        *)       tail -n 50 -f "$BEE_HOME/logs/core.log" "$BEE_HOME/logs/pro.log" ;;
    esac
}

cmd_update() {
    echo -e "${CYAN}[*]${NC} Đang cập nhật bản mới nhất từ GHCR (dữ liệu & license được giữ nguyên)..."
    cmd_stop_apps
    python3 "$BEE_HOME/bin/pull_oci.py" "lqdung95ntp/bee-core" "latest" "$BEE_HOME/rootfs/core" "$BEE_HOME/cache/blobs"
    python3 "$BEE_HOME/bin/pull_oci.py" "lqdung95ntp/bee-pro" "latest" "$BEE_HOME/rootfs/pro" "$BEE_HOME/cache/blobs"
    cmd_start
}

case "${1:-status}" in
    start)       cmd_start ;;
    stop)        cmd_stop ;;
    restart)     cmd_stop; cmd_start ;;
    status)      cmd_status ;;
    logs)        cmd_logs "${2:-all}" ;;
    update)      cmd_update ;;
    _watchdog)   watchdog_loop "$2" ;;
    _stop-apps)  cmd_stop_apps ;;
    _start-apps) cmd_start_apps ;;
    *)
        echo "Cách dùng: bee {start|stop|restart|status|logs [core|pro|updater]|update}"
        exit 1
        ;;
esac
BEEEOF
chmod +x "$PREFIX/bin/bee"

# 8. Setup Termux:Boot auto-start script (starts server automatically when phone reboots)
echo -e "${BLUE}[5/5]${NC} Cấu hình tự khởi động cùng máy (Termux:Boot) và khởi chạy server..."
mkdir -p "$HOME/.termux/boot"
cat > "$HOME/.termux/boot/start-bee.sh" << 'BOOTEOF'
#!/data/data/com.termux/files/usr/bin/sh
termux-wake-lock
sleep 10
bee start
BOOTEOF
chmod +x "$HOME/.termux/boot/start-bee.sh"

# Restart server so fresh installs start and existing installs pick up new rootfs & updater sidecar!
bee restart

echo ""
echo -e "${GREEN}${BOLD}================================================================================"
echo "🎉 CÀI ĐẶT THÀNH CÔNG BeE PRINTER PLATFORM (CORE + PRO) TRÊN ANDROID!"
echo "================================================================================${NC}"
echo -e "Các lệnh quản lý server hằng ngày:"
echo -e "  ${BOLD}bee status${NC}        → Xem trạng thái & địa chỉ IP truy cập"
echo -e "  ${BOLD}bee start / stop${NC}  → Bật / tắt server"
echo -e "  ${BOLD}bee restart${NC}       → Khởi động lại server"
echo -e "  ${BOLD}bee logs${NC}          → Xem log realtime (hoặc 'bee logs core' / 'bee logs pro')"
echo -e "  ${BOLD}bee update${NC}        → Cập nhật bản Core + Pro mới nhất từ GHCR"
echo ""
echo -e "${YELLOW}💡 Mẹo vận hành 24/7 như server thật:${NC}"
echo -e "  1. Vào Cài đặt Android → Pin → Tắt tối ưu hóa pin cho Termux."
echo -e "  2. (Tùy chọn) Cài app ${BOLD}Termux:Boot${NC} (từ F-Droid) để điện thoại tự bật BeE mỗi khi khởi động lại."
echo ""
