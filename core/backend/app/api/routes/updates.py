"""Update checking and management routes."""

import asyncio
from datetime import datetime, timezone
import logging
import os
import re
import shutil
import sys
import time

import httpx
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.core.auth import RequirePermissionIfAuthEnabled
from backend.app.core.config import APP_VERSION, GITHUB_REPO, settings
from backend.app.core.database import get_db
from backend.app.core.permissions import Permission
from backend.app.models.settings import Settings
from backend.app.models.user import User

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/updates", tags=["updates"])

# Global state for update progress
_update_status = {
    "status": "idle",  # idle, checking, downloading, installing, complete, error
    "progress": 0,
    "message": "",
    "error": None,
}

# GitHub rate-limit backoff (#1420): when api.github.com returns 403 with
# X-RateLimit-Remaining=0, refuse to retry until X-RateLimit-Reset (epoch
# seconds). Falls back to a 1-hour pause if the header is absent. Prevents
# the update checker from hammering GitHub once the unauthenticated quota
# (60 req/hr per source IP) is exhausted.
_GITHUB_RATE_LIMIT_FALLBACK_SECONDS = 3600
_github_rate_limit_until: float = 0.0


def _seconds_until_github_unblocked() -> float:
    """Return seconds remaining until GitHub backoff lifts, or 0 if unblocked."""
    remaining = _github_rate_limit_until - time.time()
    return remaining if remaining > 0 else 0.0


def _record_github_rate_limit(response: httpx.Response) -> None:
    """Set the backoff window from a GitHub 403 response's headers."""
    global _github_rate_limit_until
    reset_header = response.headers.get("X-RateLimit-Reset")
    reset_at: float | None = None
    if reset_header:
        try:
            reset_at = float(reset_header)
        except ValueError:
            reset_at = None
    if reset_at is None:
        reset_at = time.time() + _GITHUB_RATE_LIMIT_FALLBACK_SECONDS
    # Floor at a 60s minimum: protects against clock skew between the container
    # and GitHub (parsed reset epoch in the past would otherwise leave us with
    # no real backoff and we'd hammer GitHub again immediately).
    reset_at = max(reset_at, time.time() + 60)
    # Only extend the window — never shorten it via an out-of-order response.
    if reset_at > _github_rate_limit_until:
        _github_rate_limit_until = reset_at
    logger.warning(
        "GitHub rate limit hit; suppressing update checks for %.0fs (reset header=%s)",
        _seconds_until_github_unblocked(),
        reset_header,
    )


def _is_github_rate_limit_response(response: httpx.Response) -> bool:
    """Detect a rate-limit response from GitHub (403/429 with Remaining=0)."""
    if response.status_code not in (403, 429):
        return False
    remaining = response.headers.get("X-RateLimit-Remaining")
    if remaining == "0":
        return True
    # Some proxies strip the header; fall back to body inspection.
    try:
        body = response.text or ""
    except Exception:
        body = ""
    return "rate limit" in body.lower() or "API rate limit exceeded" in body


def _is_docker_environment() -> bool:
    """Detect if running inside a Docker container."""
    if os.path.exists("/.dockerenv"):
        return True
    try:
        with open("/proc/1/cgroup") as f:
            if "docker" in f.read():
                return True
    except (FileNotFoundError, PermissionError):
        pass  # cgroup file unavailable; continue with other detection methods
    # Check container runtime hint (systemd sets this for Docker/podman,
    # but NOT for LXC/LXD — avoids false positives on Proxmox containers)
    try:
        with open("/run/systemd/container") as f:
            runtime = f.read().strip()
            if runtime in ("docker", "podman", "oci"):
                return True
    except (FileNotFoundError, PermissionError):
        pass
    return False


def _is_ha_addon() -> bool:
    """Detect if running as a Home Assistant Supervisor addon.

    HA Supervisor injects ``SUPERVISOR_TOKEN`` into every addon container;
    the variable is not set in any other environment, so a single env-var
    check is sufficient with no false-positive surface.
    """
    return bool(os.environ.get("SUPERVISOR_TOKEN"))


def _is_termux_environment() -> bool:
    """Detect if running inside the Termux Android proot runtime.

    The official Android installer (`install-android.sh`) runs extracted OCI
    images inside Termux `proot` without Docker daemon or git. Older installs
    may not export `BEE_RUNTIME=termux`, so we also check mountinfo and the
    OCI container entrypoint sentinel paired with Android/Termux hints.
    """
    if os.environ.get("BEE_RUNTIME", "").strip().lower() == "termux":
        return True
    if os.environ.get("TERMUX_VERSION"):
        return True
    if os.environ.get("PREFIX", "").startswith("/data/data/com.termux"):
        return True
    try:
        with open("/proc/self/mountinfo", encoding="utf-8", errors="ignore") as f:
            if "com.termux" in f.read():
                return True
    except OSError:
        pass
    if (
        not _is_docker_environment()
        and os.path.isfile("/usr/local/bin/docker-entrypoint.sh")
        and not (settings.app_dir / ".git" / "objects").is_dir()
    ):
        if os.environ.get("BEE_DEVICE_ID", "").startswith("BEE-DEV-"):
            return True
        try:
            with open("/proc/version", encoding="utf-8", errors="ignore") as f:
                if "android" in f.read().lower():
                    return True
        except OSError:
            pass
    return False


# Mount points the shipped compose file gives Printbuddy. Only these are
# consulted when guessing the compose directory — an arbitrary bind mount
# (a NAS share, an external library root) says nothing about where the
# compose file lives.
_COMPOSE_BIND_MOUNTPOINTS = ("/app/data", "/app/logs")

# A named volume resolves to ``.../docker/volumes/<project>_data/_data``
# in mountinfo. That names the compose *project* but reveals nothing about
# the directory holding the compose file, so these entries are skipped.
_DOCKER_NAMED_VOLUME_ROOT = re.compile(r"/docker/volumes/[^/]+/_data/?$")


def _compose_dir_from_mountinfo() -> str | None:
    """Guess the host directory holding the compose file, or None."""
    try:
        with open("/proc/self/mountinfo") as f:
            lines = f.readlines()
    except OSError:
        return None

    for line in lines:
        parts = line.split()
        if len(parts) < 5:
            continue
        root, mount_point = parts[3], parts[4]
        if mount_point not in _COMPOSE_BIND_MOUNTPOINTS:
            continue
        if _DOCKER_NAMED_VOLUME_ROOT.search(root):
            continue
        parent, _, leaf = root.rstrip("/").rpartition("/")
        if parent and leaf == mount_point.rsplit("/", 1)[-1]:
            return parent
    return None


def _detect_compose_dir() -> str | None:
    """Best-effort compose directory for update instructions."""
    env_dir = os.environ.get("PRINTBUDDY_COMPOSE_DIR", "").strip() or os.environ.get("BAMBUDDY_COMPOSE_DIR", "").strip()
    if env_dir:
        return env_dir
    if not _is_docker_environment():
        return None
    return _compose_dir_from_mountinfo()



def _short_source_ref(source_ref: str | None) -> str | None:
    """Return a compact display form for git-style source refs."""
    if not source_ref:
        return None
    cleaned = source_ref.strip()
    if re.fullmatch(r"[0-9a-fA-F]{40}", cleaned):
        return cleaned[:7]
    return cleaned


def _get_source_ref() -> str | None:
    """Return the exact repository revision this runtime was built from.

    Docker/Home Assistant add-on builds download a GitHub tarball, so there is
    usually no usable .git directory at runtime. The add-on Dockerfile exports
    PRINTBUDDY_REF for that case. Native/git installs fall back to reading HEAD.
    """
    env_ref = os.environ.get("PRINTBUDDY_REF", "").strip()
    if env_ref:
        return env_ref

    git_dir = settings.app_dir / ".git"
    head_path = git_dir / "HEAD"
    try:
        head = head_path.read_text(encoding="utf-8").strip()
    except OSError:
        return None

    if head.startswith("ref:"):
        ref_name = head.removeprefix("ref:").strip()
        ref_path = git_dir / ref_name
        try:
            return ref_path.read_text(encoding="utf-8").strip() or None
        except OSError:
            # Some installations only have packed refs.
            packed_refs = git_dir / "packed-refs"
            try:
                for line in packed_refs.read_text(encoding="utf-8").splitlines():
                    if not line or line.startswith("#") or line.startswith("^"):
                        continue
                    commit, _, name = line.partition(" ")
                    if name == ref_name:
                        return commit.strip() or None
            except OSError:
                return None
            return None

    if re.fullmatch(r"[0-9a-fA-F]{40}", head):
        return head
    return None


def _find_executable(name: str) -> str | None:
    """Find an executable in PATH or common locations."""
    # Try standard PATH first
    path = shutil.which(name)
    if path:
        return path

    # Common locations for executables (useful when running as systemd service)
    common_paths = [
        f"/usr/bin/{name}",
        f"/usr/local/bin/{name}",
        f"/opt/homebrew/bin/{name}",
        f"/home/linuxbrew/.linuxbrew/bin/{name}",
        f"{os.path.expanduser('~')}/.nvm/current/bin/{name}",
        f"{os.path.expanduser('~')}/.local/bin/{name}",
    ]

    for p in common_paths:
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p

    return None


def _parse_github_remote(url: str) -> tuple[str, str] | None:
    """Extract `(owner, repo)` from a GitHub remote URL, or None if it isn't a
    GitHub URL we recognise.

    Handles the four forms `git remote -v` typically prints:
      - `git@github.com:owner/repo.git`         (SSH, the dev default)
      - `git@github.com:owner/repo`             (SSH without .git suffix)
      - `https://github.com/owner/repo.git`     (HTTPS, what _perform_update sets)
      - `https://github.com/owner/repo`         (HTTPS without .git)

    Anything else (a fork URL, a different host, a malformed value, the empty
    string from a missing origin) returns None so the caller treats it as
    "not pointing at our repo" and resets it.
    """
    s = url.strip()
    if not s:
        return None
    # SSH form: git@github.com:owner/repo[.git]
    ssh_prefix = "git@github.com:"
    https_prefix_a = "https://github.com/"
    https_prefix_b = "http://github.com/"  # tolerated for legacy
    if s.startswith(ssh_prefix):
        path = s[len(ssh_prefix) :]
    elif s.startswith(https_prefix_a):
        path = s[len(https_prefix_a) :]
    elif s.startswith(https_prefix_b):
        path = s[len(https_prefix_b) :]
    else:
        return None
    if path.endswith(".git"):
        path = path[:-4]
    parts = path.strip("/").split("/")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        return None
    return (parts[0], parts[1])


async def _origin_points_at_repo(git_path: str, git_config: list[str], base_dir, expected_repo: str) -> bool:
    """Return True iff the working tree's `origin` already resolves to
    `<owner>/<repo>` matching `expected_repo` (e.g. "vmhomelab/Printbuddy"),
    regardless of whether it's the SSH or HTTPS form. Used to skip the
    `git remote set-url origin https://...` rewrite when the developer's
    SSH origin is already correct — see `_perform_update` for context."""
    try:
        process = await asyncio.create_subprocess_exec(
            git_path,
            *git_config,
            "remote",
            "get-url",
            "origin",
            cwd=str(base_dir),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await process.communicate()
    except (OSError, asyncio.CancelledError):
        # Fail closed: let the caller go through the rewrite branch if we
        # can't even invoke git. The unconditional set-url is the safer
        # fallback, only mildly destructive.
        return False
    if process.returncode != 0:
        # Most likely cause: no `origin` defined yet (fresh clone-style
        # checkout). Caller will set it.
        return False
    parsed = _parse_github_remote(stdout.decode().strip())
    if parsed is None:
        return False
    owner, repo = parsed
    expected_owner, expected_repo_name = expected_repo.split("/", 1)
    return owner == expected_owner and repo == expected_repo_name


def parse_version(version: str) -> tuple:
    """Parse version string into tuple for comparison.

    Returns (major, minor, patch, micro, is_prerelease, prerelease_num)
    where is_prerelease is 0 for release, 1 for prerelease.
    This ensures releases sort higher than prereleases of same version.

    Examples:
        "0.1.5"    -> (0, 1, 5, 0, 0, 0)   # release
        "0.1.5b7"  -> (0, 1, 5, 0, 1, 7)   # beta 7
        "0.1.5b10" -> (0, 1, 5, 0, 1, 10)  # beta 10
        "0.1.8.1"  -> (0, 1, 8, 1, 0, 0)   # patch release
    """
    # Remove 'v' prefix if present
    version = version.lstrip("v")

    # Strip daily build suffix (e.g., "0.2.2b4-daily.20260313" -> "0.2.2b4")
    version = re.sub(r"-daily\.\d+$", "", version)

    # Match version pattern: major.minor.patch[.micro][b|beta|alpha|rc]N
    match = re.match(r"(\d+)\.(\d+)\.(\d+)(?:\.(\d+))?(?:b|beta|alpha|rc)?(\d+)?", version)

    if match:
        major = int(match.group(1))
        minor = int(match.group(2))
        patch = int(match.group(3))
        micro = int(match.group(4)) if match.group(4) else 0
        prerelease_num = int(match.group(5)) if match.group(5) else 0

        # Check if this is a prerelease (has b/beta/alpha/rc/daily suffix anywhere)
        is_prerelease = 1 if re.search(r"[a-zA-Z]", version) else 0

        return (major, minor, patch, micro, is_prerelease, prerelease_num)

    # Fallback: try simple split
    parts = []
    for part in version.split("."):
        try:
            parts.append(int(part))
        except ValueError:
            num = "".join(c for c in part if c.isdigit())
            parts.append(int(num) if num else 0)

    return tuple(parts) + (0, 0, 0)


def _version_sort_key(version: str) -> tuple:
    """Return a sortable key where stable beats prerelease for the same base."""
    parsed = parse_version(version)
    base = parsed[:4]
    is_prerelease = parsed[4] if len(parsed) > 4 else 0
    prerelease_num = parsed[5] if len(parsed) > 5 else 0
    stable_rank = 0 if is_prerelease else 1
    return (*base, stable_rank, prerelease_num)


def _select_latest_release(releases: list[dict], include_beta: bool) -> dict | None:
    """Select the highest versioned release from GitHub's release payload.

    GitHub's `/releases` endpoint is not a contract for semantic-version
    ordering. During the 0.2.5.1 beta cycle it returned v0.2.5.1b9 before
    newer v0.2.5.1b11, which made the updater stop at b9 and report "up to
    date" for users already on b9. Sort by Printbuddy's parsed version instead.
    """
    candidates: list[dict] = []
    for release in releases:
        tag = release.get("tag_name", "")
        if not tag:
            continue
        parsed = parse_version(tag)
        if include_beta or parsed[4] == 0:
            candidates.append(release)

    if not candidates:
        return None

    return max(candidates, key=lambda release: _version_sort_key(release.get("tag_name", "")))


def is_newer_version(latest: str, current: str) -> bool:
    """Check if latest version is newer than current.

    Properly handles prerelease versions:
    - 0.1.5 > 0.1.5b7 (release is newer than any beta)
    - 0.1.5b8 > 0.1.5b7 (later beta is newer)
    - 0.1.6b1 > 0.1.5 (next version beta is newer than current release)
    """
    try:
        latest_parsed = parse_version(latest)
        current_parsed = parse_version(current)

        # Compare (major, minor, patch, micro) first
        latest_base = latest_parsed[:4]
        current_base = current_parsed[:4]

        if latest_base > current_base:
            return True
        elif latest_base < current_base:
            return False

        # Same base version - compare prerelease status
        # is_prerelease: 0 = release, 1 = prerelease
        # Release (0) should be "greater" than prerelease (1)
        latest_is_prerelease = latest_parsed[4] if len(latest_parsed) > 4 else 0
        current_is_prerelease = current_parsed[4] if len(current_parsed) > 4 else 0

        if latest_is_prerelease < current_is_prerelease:
            # latest is release, current is prerelease -> latest is newer
            return True
        elif latest_is_prerelease > current_is_prerelease:
            # latest is prerelease, current is release -> latest is NOT newer
            return False

        # Both are same type (both release or both prerelease)
        # Compare prerelease numbers
        latest_prerelease_num = latest_parsed[5] if len(latest_parsed) > 5 else 0
        current_prerelease_num = current_parsed[5] if len(current_parsed) > 5 else 0

        return latest_prerelease_num > current_prerelease_num

    except Exception:
        return False


@router.get("/version")
async def get_version():
    """Get current application version and the running repository revision.

    Note: Unauthenticated - needed to display version in UI without login.
    """
    source_ref = _get_source_ref()
    source_ref_short = _short_source_ref(source_ref)
    display_version = APP_VERSION
    if source_ref_short:
        display_version = f"{APP_VERSION} ({source_ref_short})"

    return {
        "version": APP_VERSION,
        "display_version": display_version,
        "source_ref": source_ref,
        "source_ref_short": source_ref_short,
        "repo": GITHUB_REPO,
    }


async def _fetch_all_github_releases(client: httpx.AsyncClient) -> tuple[list[dict], bool, str | None]:
    """Fetch releases and git tags from GitHub, merging them into release candidate dicts.

    Returns:
        (releases, is_rate_limited, error_message)
    """
    headers = {"Accept": "application/vnd.github.v3+json"}

    # 1. Fetch releases (if repository uses GitHub Releases)
    try:
        rel_resp = await client.get(
            f"https://api.github.com/repos/{GITHUB_REPO}/releases?per_page=20",
            headers=headers,
            timeout=10.0,
        )
        if _is_github_rate_limit_response(rel_resp):
            _record_github_rate_limit(rel_resp)
            return [], True, "GitHub rate limit reached; retry later"

        if rel_resp.status_code == 200:
            data = rel_resp.json()
            if isinstance(data, list) and len(data) > 0:
                return data, False, None
    except httpx.HTTPError as exc:
        logger.debug("Failed to fetch GitHub releases: %s", exc)

    # 2. Fetch git tags (crucial fallback when repository only has git tags without GitHub release UI objects)
    try:
        tags_resp = await client.get(
            f"https://api.github.com/repos/{GITHUB_REPO}/tags?per_page=20",
            headers=headers,
            timeout=10.0,
        )
        if _is_github_rate_limit_response(tags_resp):
            _record_github_rate_limit(tags_resp)
            return [], True, "GitHub rate limit reached; retry later"

        if tags_resp.status_code == 200:
            tags_data = tags_resp.json()
            if isinstance(tags_data, list):
                synthetic_releases = [
                    {
                        "tag_name": tag["name"],
                        "name": f"Bee Platform {tag['name']}",
                        "body": f"Release {tag['name']}",
                        "html_url": f"https://github.com/{GITHUB_REPO}/releases/tag/{tag['name']}",
                        "published_at": "",
                    }
                    for tag in tags_data
                    if isinstance(tag, dict) and "name" in tag and "commit" in tag
                ]
                return synthetic_releases, False, None
    except httpx.HTTPError as exc:
        logger.debug("Failed to fetch GitHub tags: %s", exc)

    return [], False, None


@router.get("/check")
async def check_for_updates(
    db: AsyncSession = Depends(get_db),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.SYSTEM_READ),
):
    """Check GitHub for available updates."""
    global _update_status

    # Respect the check_updates setting
    result = await db.execute(select(Settings).where(Settings.key == "check_updates"))
    setting = result.scalar_one_or_none()
    if setting and setting.value.lower() == "false":
        return {
            "update_available": False,
            "current_version": APP_VERSION,
            "latest_version": None,
            "message": "Update checks are disabled",
        }

    # Check if beta updates should be included
    result = await db.execute(select(Settings).where(Settings.key == "include_beta_updates"))
    beta_setting = result.scalar_one_or_none()
    include_beta = beta_setting and beta_setting.value.lower() == "true"

    # Short-circuit if we're still inside a GitHub rate-limit backoff window (#1420).
    backoff_remaining = _seconds_until_github_unblocked()
    if backoff_remaining > 0:
        _update_status = {
            "status": "error",
            "progress": 0,
            "message": "GitHub rate limit reached",
            "error": "GitHub rate limit reached; retry later",
        }
        return {
            "update_available": False,
            "current_version": APP_VERSION,
            "latest_version": None,
            "error": "GitHub rate limit reached; retry later",
            "retry_after_seconds": int(backoff_remaining),
        }

    _update_status = {
        "status": "checking",
        "progress": 0,
        "message": "Checking for updates...",
        "error": None,
    }

    try:
        async with httpx.AsyncClient() as client:
            releases, is_limited, limit_err = await _fetch_all_github_releases(client)
            if is_limited:
                _update_status = {
                    "status": "error",
                    "progress": 0,
                    "message": "GitHub rate limit reached",
                    "error": limit_err or "GitHub rate limit reached; retry later",
                }
                return {
                    "update_available": False,
                    "current_version": APP_VERSION,
                    "latest_version": None,
                    "error": limit_err or "GitHub rate limit reached; retry later",
                    "retry_after_seconds": int(_seconds_until_github_unblocked()),
                }

            # Find the appropriate release based on beta setting. Do not trust
            # GitHub response order; select by parsed version.
            release_data = _select_latest_release(releases, bool(include_beta)) if releases else None

            if not release_data:
                _update_status = {
                    "status": "idle",
                    "progress": 100,
                    "message": "No releases found",
                    "error": None,
                }
                return {
                    "update_available": False,
                    "current_version": APP_VERSION,
                    "latest_version": None,
                    "message": "No releases found",
                }

            latest_version = release_data.get("tag_name", "").lstrip("v")
            release_name = release_data.get("name", latest_version)
            release_notes = release_data.get("body", "")
            release_url = release_data.get("html_url", "")
            published_at = release_data.get("published_at", "")

            update_available = is_newer_version(latest_version, APP_VERSION)

            _update_status = {
                "status": "idle",
                "progress": 100,
                "message": "Update available" if update_available else "Up to date",
                "error": None,
            }

            is_docker = _is_docker_environment()
            is_ha_addon = _is_ha_addon()
            is_termux = _is_termux_environment()
            if is_ha_addon:
                update_method = "ha_addon"
            elif is_termux:
                update_method = "termux"
            elif is_docker:
                update_method = "docker"
            else:
                update_method = "git"
            return {
                "update_available": update_available,
                "current_version": APP_VERSION,
                "latest_version": latest_version,
                "release_name": release_name,
                "release_notes": release_notes,
                "release_url": release_url,
                "published_at": published_at,
                "is_docker": is_docker,
                "is_ha_addon": is_ha_addon,
                "is_termux": is_termux,
                "update_method": update_method,
                "compose_dir_detected": _detect_compose_dir() if (is_docker or update_method == "docker") else None,
            }

    except httpx.HTTPError as e:
        logger.error("Failed to check for updates: %s", e)
        _update_status = {
            "status": "error",
            "progress": 0,
            "message": "Failed to check for updates",
            "error": "Failed to check for updates",
        }
        return {
            "update_available": False,
            "current_version": APP_VERSION,
            "latest_version": None,
            "error": "Failed to check for updates",
        }


async def _discover_target_release(db: AsyncSession) -> str | None:
    """Look up the tag we should install from GitHub releases/tags."""
    result = await db.execute(select(Settings).where(Settings.key == "include_beta_updates"))
    beta_setting = result.scalar_one_or_none()
    include_beta = beta_setting and beta_setting.value.lower() == "true"

    if _seconds_until_github_unblocked() > 0:
        logger.warning("Skipping update target discovery: GitHub rate-limit backoff still active")
        return None

    try:
        async with httpx.AsyncClient() as client:
            releases, is_limited, _ = await _fetch_all_github_releases(client)
            if is_limited or not releases:
                return None
    except (httpx.HTTPError, ValueError) as exc:
        logger.error("Could not fetch GitHub releases for update target: %s", exc)
        return None

    release = _select_latest_release(releases, bool(include_beta))
    if not release:
        return None
    tag = release.get("tag_name", "")
    return tag or None


async def _perform_update(target_ref: str):
    """Perform the actual update using git fetch and reset.

    `target_ref` is whatever git ref the caller wants to land on — typically
    a release tag like `v0.2.4b1` resolved by `_discover_target_release`,
    but accepts any ref `git reset --hard` understands (`origin/main`, a
    branch, a sha). Tag-based refs are the production path because they pin
    the install to a specific release artifact instead of whatever happens
    to be on a moving branch.
    """
    global _update_status

    try:
        base_dir = settings.base_dir

        # Find git executable (may not be in PATH when running as systemd service)
        git_path = _find_executable("git")
        if not git_path:
            _update_status = {
                "status": "error",
                "progress": 0,
                "message": "Git not found",
                "error": "Could not find git executable. Please ensure git is installed.",
            }
            return

        logger.info("Using git at: %s", git_path)

        # Git config to avoid safe.directory issues
        git_config = ["-c", f"safe.directory={base_dir}"]

        _update_status = {
            "status": "downloading",
            "progress": 10,
            "message": "Configuring git...",
            "error": None,
        }

        # Ensure remote points at the expected repo. We previously rewrote
        # origin to HTTPS unconditionally on the assumption that systemd
        # service users wouldn't have SSH keys configured — which is fine
        # for that case, but stomps on developer checkouts where origin is
        # legitimately `git@github.com:vmhomelab/Printbuddy.git` and the user
        # auths via SSH keys. After the rewrite, `git push` prompts for
        # HTTPS credentials and fails.
        # New behaviour: read the current origin, parse out the
        # `<owner>/<repo>` pair, and only rewrite if it doesn't already
        # resolve to the right GitHub repo. SSH origins pointing at the
        # correct repo are preserved; only missing / wrong / corrupted
        # origins get reset to HTTPS.
        https_url = f"https://github.com/{GITHUB_REPO}.git"
        if not await _origin_points_at_repo(git_path, git_config, base_dir, GITHUB_REPO):
            process = await asyncio.create_subprocess_exec(
                git_path,
                *git_config,
                "remote",
                "set-url",
                "origin",
                https_url,
                cwd=str(base_dir),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            await process.communicate()

        _update_status = {
            "status": "downloading",
            "progress": 20,
            "message": "Fetching latest changes...",
            "error": None,
        }

        # Fetch branches AND tags from origin so any ref the caller passes
        # (release tag like `v0.2.4b1`, a branch like `main`, or a sha) is
        # locally resolvable for the reset below. `--tags` is required —
        # plain `git fetch origin` doesn't bring tags by default, so a
        # release tag would not be resolvable.
        #
        # `--force` lets a moved tag on the remote overwrite the local copy.
        # Without it, any tag that was re-tagged upstream (e.g. v0.2.1 being
        # re-pointed after a hotfix re-tag) makes `git fetch --tags` return
        # a non-zero exit even though every other ref fetched cleanly —
        # which we'd then surface as "Failed to fetch updates" to the user.
        # The in-app updater's contract is "sync me to the remote"; force-
        # overwriting a stale local tag matches that intent.
        process = await asyncio.create_subprocess_exec(
            git_path,
            *git_config,
            "fetch",
            "--prune",
            "--tags",
            "--force",
            "origin",
            cwd=str(base_dir),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await process.communicate()

        if process.returncode != 0:
            error_msg = stderr.decode() if stderr else "Git fetch failed"
            logger.error("Git fetch failed: %s", error_msg)
            _update_status = {
                "status": "error",
                "progress": 0,
                "message": "Failed to fetch updates",
                "error": error_msg,
            }
            return

        _update_status = {
            "status": "downloading",
            "progress": 40,
            "message": "Applying updates...",
            "error": None,
        }

        # Hard reset to the target ref (clean update, no merge conflicts).
        # `target_ref` is typically a release tag like `v0.2.4b1` resolved
        # from the GitHub releases API by `_discover_target_release`. The
        # local branch name doesn't change — only HEAD moves. Falling back
        # to `origin/main` here was the source of the "in-app updater can't
        # reach beta releases" bug.
        process = await asyncio.create_subprocess_exec(
            git_path,
            *git_config,
            "reset",
            "--hard",
            target_ref,
            cwd=str(base_dir),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await process.communicate()

        if process.returncode != 0:
            error_msg = stderr.decode() if stderr else "Git reset failed"
            logger.error("Git reset failed: %s", error_msg)
            _update_status = {
                "status": "error",
                "progress": 0,
                "message": "Failed to apply updates",
                "error": error_msg,
            }
            return

        _update_status = {
            "status": "installing",
            "progress": 50,
            "message": "Installing dependencies...",
            "error": None,
        }

        # Install Python dependencies — must run from the source-code directory
        # (where requirements.txt lives), not the data dir. On native installs
        # systemd sets DATA_DIR=INSTALL_PATH/data, so `base_dir` is the data dir,
        # not the working tree. `git reset` above worked from base_dir because
        # git walks up looking for .git, but `pip install -r requirements.txt`
        # needs the file in cwd literally.
        app_dir = settings.app_dir
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "pip",
            "install",
            "-r",
            "requirements.txt",
            "-q",
            cwd=str(app_dir),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await process.communicate()

        if process.returncode != 0:
            logger.warning("pip install warning: %s", stderr.decode() if stderr else "unknown")

        # Try to build frontend if npm is available (optional - static files are pre-built)
        npm_path = _find_executable("npm")
        frontend_dir = app_dir / "frontend"

        if npm_path and frontend_dir.exists():
            _update_status = {
                "status": "installing",
                "progress": 70,
                "message": "Building frontend...",
                "error": None,
            }

            # npm install
            process = await asyncio.create_subprocess_exec(
                npm_path,
                "install",
                cwd=str(frontend_dir),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            await process.communicate()

            # npm run build
            process = await asyncio.create_subprocess_exec(
                npm_path,
                "run",
                "build",
                cwd=str(frontend_dir),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await process.communicate()

            if process.returncode != 0:
                logger.warning("Frontend build warning: %s", stderr.decode() if stderr else "unknown")
        else:
            logger.info("npm not found or frontend dir missing - using pre-built static files")

        _update_status = {
            "status": "complete",
            "progress": 100,
            "message": "Update complete! Please restart the application.",
            "error": None,
        }

        logger.info("Update completed successfully")

    except Exception as e:
        logger.error("Update failed: %s", e)
        _update_status = {
            "status": "error",
            "progress": 0,
            "message": "Update failed",
            "error": "Update failed unexpectedly",
        }


_watchtower_jobs: dict[str, dict] = {}
_watchtower_active_job_id: str | None = None
_watchtower_active_task: asyncio.Task | None = None
_WATCHTOWER_INITIAL_WAIT_SECONDS = 1.5


def _resolve_self_update_backend() -> tuple[str, str | None, str | None]:
    """Resolve the active Docker self-update backend: (mode, url, token)."""
    configured_mode = (getattr(settings, "updater_mode", None) or "auto").strip().lower()
    watchtower_url = getattr(settings, "watchtower_url", None)
    watchtower_token = getattr(settings, "watchtower_token", None)
    updater_url = getattr(settings, "updater_url", None)
    updater_token = getattr(settings, "updater_token", None)

    if configured_mode == "watchtower":
        return "watchtower", watchtower_url or updater_url, watchtower_token or updater_token
    if configured_mode == "updater-sidecar":
        return "updater-sidecar", updater_url, updater_token

    if watchtower_url:
        return "watchtower", watchtower_url, watchtower_token or updater_token
    return "updater-sidecar", updater_url, updater_token


async def trigger_watchtower_update(
    watchtower_url: str,
    watchtower_token: str,
    initial_wait: float = _WATCHTOWER_INITIAL_WAIT_SECONDS,
) -> dict:
    """Trigger Watchtower HTTP API (/v1/update) in the background.

    Watchtower's /v1/update endpoint is synchronous and may stop/recreate this
    very container before returning. We run the HTTP POST in a background task
    and wait briefly (`initial_wait`) to surface immediate auth/connection
    errors synchronously while returning quickly once Watchtower accepts the
    update and starts pulling images.
    """
    global _watchtower_active_job_id, _watchtower_active_task

    if _watchtower_active_task and not _watchtower_active_task.done() and _watchtower_active_job_id:
        existing = _watchtower_jobs.get(_watchtower_active_job_id)
        if existing:
            return {
                "accepted": True,
                "job_id": _watchtower_active_job_id,
                "mode": "watchtower",
                "message": "Watchtower update is already in progress.",
            }

    job_id = f"wt_{int(time.time() * 1000)}"
    job: dict = {
        "job_id": job_id,
        "mode": "watchtower",
        "status": "pulling",
        "started_at": datetime.now(timezone.utc).isoformat(),
        "finished_at": None,
        "exit_code": None,
        "message": "Watchtower is pulling the latest Docker images and restarting containers...",
        "steps": [
            {"name": "Trigger Watchtower HTTP API", "status": "completed"},
            {"name": "Pull latest Docker images & restart containers", "status": "running"},
        ],
    }
    _watchtower_jobs[job_id] = job
    # Keep bounded history
    if len(_watchtower_jobs) > 10:
        oldest_key = next(iter(_watchtower_jobs))
        if oldest_key != job_id:
            _watchtower_jobs.pop(oldest_key, None)

    headers = {"Authorization": f"Bearer {watchtower_token}"}
    endpoint = f"{watchtower_url.rstrip('/')}/v1/update"

    async def _run_update() -> None:
        try:
            async with httpx.AsyncClient() as client:
                response = await client.post(endpoint, headers=headers, timeout=300.0)
                response.raise_for_status()
            job["status"] = "completed"
            job["exit_code"] = 0
            job["finished_at"] = datetime.now(timezone.utc).isoformat()
            job["message"] = (
                "Watchtower finished checking for image updates. If containers did not restart, "
                "the newest Docker image may already be running or still building."
            )
            job["steps"] = [
                {"name": "Trigger Watchtower HTTP API", "status": "completed"},
                {"name": "Pull latest Docker images & restart containers", "status": "completed"},
            ]
        except httpx.HTTPStatusError as exc:
            detail = exc.response.text or f"Watchtower rejected the update request (HTTP {exc.response.status_code})"
            logger.warning("Watchtower update rejected (%s): %s", exc.response.status_code, detail)
            job["status"] = "failed"
            job["exit_code"] = exc.response.status_code
            job["finished_at"] = datetime.now(timezone.utc).isoformat()
            job["message"] = detail
            raise
        except httpx.HTTPError as exc:
            logger.warning("Watchtower trigger failed: %s", exc)
            job["status"] = "failed"
            job["exit_code"] = 1
            job["finished_at"] = datetime.now(timezone.utc).isoformat()
            job["message"] = "Watchtower is not reachable"
            raise

    task = asyncio.create_task(_run_update(), name=f"watchtower-update-{job_id}")
    _watchtower_active_job_id = job_id
    _watchtower_active_task = task

    def _consume_background_exception(done_task: asyncio.Task) -> None:
        if not done_task.cancelled():
            done_task.exception()

    done, _ = await asyncio.wait({task}, timeout=max(0.0, initial_wait))
    if task in done:
        exc = task.exception()
        if isinstance(exc, httpx.HTTPStatusError):
            detail = exc.response.text or "Watchtower rejected the update request"
            raise HTTPException(status_code=exc.response.status_code, detail=detail)
        if isinstance(exc, httpx.HTTPError):
            raise HTTPException(status_code=503, detail="Watchtower is not reachable")
        if exc is not None:
            raise HTTPException(status_code=500, detail="Watchtower update failed unexpectedly")
        return {
            "accepted": True,
            "job_id": job_id,
            "mode": "watchtower",
            "message": job["message"],
        }

    # Still running in background — attach callback to prevent "Task exception was never retrieved"
    task.add_done_callback(_consume_background_exception)
    return {
        "accepted": True,
        "job_id": job_id,
        "mode": "watchtower",
        "message": "Watchtower update triggered. Pulling latest images and restarting containers...",
    }


@router.post("/self-update")
async def start_self_update(
    db: AsyncSession = Depends(get_db),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.SETTINGS_UPDATE),
):
    """Trigger the configured Docker self-update backend (Watchtower or updater sidecar)."""
    if not settings.self_update_enabled:
        raise HTTPException(status_code=400, detail="Self-update is not enabled")

    mode, backend_url, backend_token = _resolve_self_update_backend()
    if mode == "watchtower":
        if not backend_url or not backend_token:
            raise HTTPException(status_code=503, detail="Watchtower updater is not configured")
        return await trigger_watchtower_update(backend_url, backend_token)

    if not backend_url or not backend_token:
        raise HTTPException(status_code=503, detail="Updater sidecar is not configured")

    headers = {"Authorization": f"Bearer {backend_token}"}
    target_ref = await _discover_target_release(db)
    payload = None
    if target_ref:
        payload = {"target_image": f"ghcr.io/lqdung95ntp/bee-core:{target_ref}"}
    try:
        async with httpx.AsyncClient() as client:
            response = await client.post(
                f"{backend_url.rstrip('/')}/update", headers=headers, json=payload, timeout=5.0
            )
            response.raise_for_status()
            return response.json()
    except httpx.HTTPStatusError as exc:
        detail = exc.response.text or "Updater sidecar rejected the update request"
        raise HTTPException(status_code=exc.response.status_code, detail=detail)
    except httpx.HTTPError as exc:
        logger.warning("Updater sidecar trigger failed: %s", exc)
        raise HTTPException(status_code=503, detail="Updater sidecar is not reachable")


@router.get("/self-update/status")
async def get_self_update_status(
    _: User | None = RequirePermissionIfAuthEnabled(Permission.SYSTEM_READ),
):
    """Report whether the configured Docker self-update backend is available and healthy."""
    mode, backend_url, backend_token = _resolve_self_update_backend()
    if not settings.self_update_enabled:
        return {"enabled": False, "available": False, "reason": "Self-update is not enabled", "mode": mode}

    if mode == "watchtower":
        if not backend_url or not backend_token:
            return {
                "enabled": True,
                "available": False,
                "reason": "Watchtower updater is not configured",
                "mode": "watchtower",
            }
        headers = {"Authorization": f"Bearer {backend_token}"}
        try:
            async with httpx.AsyncClient() as client:
                response = await client.get(
                    f"{backend_url.rstrip('/')}/v1/metrics", headers=headers, timeout=3.0
                )
        except httpx.HTTPError as exc:
            logger.info("Watchtower health check failed: %s", exc)
            return {
                "enabled": True,
                "available": False,
                "reason": "Watchtower is not reachable",
                "mode": "watchtower",
            }

        if response.status_code in (401, 403):
            return {
                "enabled": True,
                "available": False,
                "reason": "Watchtower authentication failed (check WATCHTOWER_TOKEN)",
                "mode": "watchtower",
            }
        # 200 means metrics + token are valid; 404 means HTTP server is up (metrics API disabled, update API still usable)
        if response.status_code in (200, 404):
            return {
                "enabled": True,
                "available": True,
                "reason": None,
                "mode": "watchtower",
                "health": {
                    "ok": True,
                    "service": "watchtower",
                    "docker_available": True,
                    "compose_file_available": True,
                },
            }
        return {
            "enabled": True,
            "available": False,
            "reason": f"Watchtower returned HTTP {response.status_code}",
            "mode": "watchtower",
        }

    if not backend_url or not backend_token:
        return {
            "enabled": True,
            "available": False,
            "reason": "Updater sidecar is not configured",
            "mode": "updater-sidecar",
        }

    headers = {"Authorization": f"Bearer {backend_token}"}
    try:
        async with httpx.AsyncClient() as client:
            response = await client.get(f"{backend_url.rstrip('/')}/health", headers=headers, timeout=3.0)
            response.raise_for_status()
            health = response.json()
    except httpx.HTTPError as exc:
        logger.info("Updater sidecar health check failed: %s", exc)
        return {
            "enabled": True,
            "available": False,
            "reason": "Updater sidecar is not reachable",
            "mode": "updater-sidecar",
        }

    return {
        "enabled": True,
        "available": bool(health.get("ok")),
        "reason": None if health.get("ok") else "Updater sidecar is not healthy",
        "mode": "updater-sidecar",
        "health": health,
    }


@router.get("/self-update/jobs/{job_id}")
async def get_self_update_job_status(
    job_id: str,
    _: User | None = RequirePermissionIfAuthEnabled(Permission.SYSTEM_READ),
):
    """Return Watchtower job state or proxy updater-sidecar job state to the frontend."""
    if not settings.self_update_enabled:
        raise HTTPException(status_code=400, detail="Self-update is not enabled")

    mode, backend_url, backend_token = _resolve_self_update_backend()
    if mode == "watchtower" or job_id.startswith("wt_"):
        job = _watchtower_jobs.get(job_id)
        if not job:
            raise HTTPException(
                status_code=404,
                detail="Update job not found (container may have restarted)",
            )
        return job

    if not backend_url or not backend_token:
        raise HTTPException(status_code=503, detail="Updater sidecar is not configured")

    headers = {"Authorization": f"Bearer {backend_token}"}
    try:
        async with httpx.AsyncClient() as client:
            response = await client.get(
                f"{backend_url.rstrip('/')}/jobs/{job_id}", headers=headers, timeout=3.0
            )
            response.raise_for_status()
            return response.json()
    except httpx.HTTPStatusError as exc:
        detail = exc.response.text or "Updater sidecar returned an error"
        raise HTTPException(status_code=exc.response.status_code, detail=detail)
    except httpx.HTTPError as exc:
        logger.info("Updater sidecar job status failed: %s", exc)
        raise HTTPException(status_code=503, detail="Updater sidecar is not reachable")


@router.post("/apply")
async def apply_update(
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.SETTINGS_UPDATE),
):
    """Apply available update (git pull + rebuild)."""
    global _update_status

    if _update_status["status"] in ["downloading", "installing"]:
        return {
            "success": False,
            "message": "Update already in progress",
            "status": _update_status,
        }

    # Check for managed deployment shapes that own the update lifecycle.
    # HA addons are also Docker, so check HA first to surface the more
    # specific message.
    if _is_ha_addon():
        return {
            "success": False,
            "is_ha_addon": True,
            "is_docker": True,
            "message": (
                "Bee Platform is running as a Home Assistant add-on. "
                "Updates are managed by the Home Assistant Supervisor "
                "(Settings → Add-ons → Update)."
            ),
        }
    if _is_termux_environment():
        return {
            "success": False,
            "is_termux": True,
            "message": (
                "BeE Printer Platform is running on Android (Termux) using OCI rootfs images "
                "and cannot be updated via git. Please run 'bee update' in Termux or enable "
                "the Termux self-updater."
            ),
        }
    if _is_docker_environment():
        return {
            "success": False,
            "is_docker": True,
            "message": (
                "Docker installations cannot be updated directly in-app. "
                "Please update via Docker Compose: "
                "docker compose pull && docker compose up -d"
            ),
        }

    # Discover which release tag to install. Resolved here (where we have
    # a DB session) and passed into the background task; the BG task can't
    # reuse this request's session since FastAPI closes it on response.
    target_ref = await _discover_target_release(db)
    if target_ref is None:
        return {
            "success": False,
            "message": (
                "Could not determine a release to install. Either GitHub is "
                "unreachable or no release matches your update channel "
                "(check the include_beta_updates setting)."
            ),
        }

    # Start update in background
    background_tasks.add_task(_perform_update, target_ref)

    _update_status = {
        "status": "downloading",
        "progress": 10,
        "message": "Starting update...",
        "error": None,
    }

    return {
        "success": True,
        "message": "Update started",
        "status": _update_status,
    }


@router.get("/status")
async def get_update_status(
    _: User | None = RequirePermissionIfAuthEnabled(Permission.SYSTEM_READ),
):
    """Get current update status."""
    return _update_status


@router.get("/auto-update/status")
async def get_auto_update_status(
    db: AsyncSession = Depends(get_db),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.SYSTEM_READ),
):
    """Get status of the automated safe update service."""
    from backend.app.services.auto_update import auto_update_service

    return await auto_update_service.get_service_status(db)


@router.post("/auto-update/trigger")
async def trigger_safe_auto_update(
    db: AsyncSession = Depends(get_db),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.SETTINGS_UPDATE),
):
    """Manually trigger the safe auto-update verification flow."""
    from backend.app.services.auto_update import auto_update_service

    result = await auto_update_service.run_safe_update_flow(db, force=True)
    return result
