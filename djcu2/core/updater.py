"""Automatic update checking, SemVer comparison, settings persistence, and verified downloads."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
import hashlib
import html
import json
import os
from pathlib import Path
import re
from typing import Any, Callable, Optional
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

from djcu2 import __version__
from djcu2.core.platform_paths import app_config_dir, is_linux, is_macos

DEFAULT_GITHUB_REPO = "gleft4dead05-sys/djcu2-win"
DEFAULT_CHECK_INTERVAL_HOURS = 24.0
DEFAULT_TIMEOUT_SECONDS = 8.0
GITHUB_API_BASE = "https://api.github.com"
GITHUB_WEB_BASE = "https://github.com"
ALLOWED_URL_SCHEMES = ("https", "http")
_ATOM_NS = {"a": "http://www.w3.org/2005/Atom"}
_ASSET_HREF_RE = re.compile(r'href="(/[^"]+/releases/download/[^"]+)"')

_VERSION_RE = re.compile(
    r"^[vV]?(?P<major>\d+)(?:\.(?P<minor>\d+))?(?:\.(?P<patch>\d+))?"
    r"(?:-(?P<pre>[0-9A-Za-z.-]+))?(?:\+(?P<build>[0-9A-Za-z.-]+))?$"
)
_COMPACT_PRE_RE = re.compile(
    r"^[vV]?(?P<major>\d+)(?:\.(?P<minor>\d+))?(?:\.(?P<patch>\d+))?"
    r"(?P<pre>(?:a|alpha|b|beta|rc)[0-9A-Za-z.-]*)(?:\+(?P<build>[0-9A-Za-z.-]+))?$",
    re.IGNORECASE,
)
_SHA256_RE = re.compile(r"\b([a-fA-F0-9]{64})\b")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def normalize_version(version_str: str) -> str:
    """Strip whitespace and any leading 'v' / 'V' prefix."""
    text = (version_str or "").strip()
    if text.lower().startswith("v"):
        text = text[1:].strip()
    return text


def _split_version_parts(version_str: str) -> tuple[int, int, int, Optional[str]]:
    raw = (version_str or "").strip()
    if not raw:
        raise ValueError("Empty version string")
    match = _VERSION_RE.match(raw) or _COMPACT_PRE_RE.match(raw)
    if match is None:
        raise ValueError(f"Invalid version string: {version_str!r}")
    major = int(match.group("major"))
    minor = int(match.group("minor") or 0)
    patch = int(match.group("patch") or 0)
    pre = match.group("pre")
    return major, minor, patch, pre


def is_prerelease_version(version_str: str) -> bool:
    """Return True if ``version_str`` carries a prerelease tag (ignoring +build)."""
    try:
        _, _, _, pre = _split_version_parts(version_str)
        return bool(pre)
    except ValueError:
        stripped = (version_str or "").split("+", 1)[0].strip().lower()
        return any(tok in stripped for tok in ("-alpha", "-beta", "-rc", "alpha", "beta", "rc"))


def parse_version(
    version_str: str,
) -> tuple[int, int, int, int, tuple[tuple[int, Any], ...]]:
    """Parse SemVer string into a comparable tuple.

    Stable releases receive ``stability_rank = 1`` and prereleases receive ``0`` so
    ``2.1.0 > 2.1.0-rc.1 > 2.1.0-beta.2 > 2.1.0-alpha.1 > 2.0.0``.
    """
    major, minor, patch, pre = _split_version_parts(version_str)
    if not pre:
        return (major, minor, patch, 1, ())

    segments: list[tuple[int, Any]] = []
    # Also separate compact tags like "rc1" or "beta2" into ("rc", 1) for sensible ordering
    raw_tokens = [seg for seg in re.split(r"[.-]", pre) if seg]
    for tok in raw_tokens:
        if tok.isdigit():
            segments.append((0, int(tok)))
        else:
            compact_parts = re.findall(r"[A-Za-z]+|\d+", tok)
            if len(compact_parts) > 1:
                for sub in compact_parts:
                    if sub.isdigit():
                        segments.append((0, int(sub)))
                    else:
                        segments.append((1, sub.lower()))
            else:
                segments.append((1, tok.lower()))
    return (major, minor, patch, 0, tuple(segments))


def is_newer_version(candidate: str, current: str) -> bool:
    """Return True if ``candidate`` is strictly newer than ``current``."""
    try:
        return parse_version(candidate) > parse_version(current)
    except ValueError:
        return False


def is_safe_http_url(url: str) -> bool:
    """Return True if ``url`` uses http/https and includes a network host."""
    if not url or not isinstance(url, str):
        return False
    parsed = urllib.parse.urlparse(url.strip())
    return parsed.scheme.lower() in ALLOWED_URL_SCHEMES and bool(parsed.netloc)


def default_update_settings_path() -> Path:
    """Return the default update settings path under the platform config directory."""
    return app_config_dir() / "update_settings.json"


@dataclass
class UpdateSettings:
    """Persistent preferences and check history for automatic update checks."""

    auto_check: bool = True
    check_interval_hours: float = DEFAULT_CHECK_INTERVAL_HOURS
    include_prereleases: bool = False
    skipped_version: Optional[str] = None
    last_checked_at: Optional[str] = None
    last_seen_version: Optional[str] = None
    repo: str = DEFAULT_GITHUB_REPO
    manifest_url: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": 1,
            "auto_check": bool(self.auto_check),
            "check_interval_hours": float(self.check_interval_hours),
            "include_prereleases": bool(self.include_prereleases),
            "skipped_version": self.skipped_version,
            "last_checked_at": self.last_checked_at,
            "last_seen_version": self.last_seen_version,
            "repo": self.repo or DEFAULT_GITHUB_REPO,
            "manifest_url": self.manifest_url,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "UpdateSettings":
        if not isinstance(data, dict):
            return cls()
        interval_raw = data.get("check_interval_hours", DEFAULT_CHECK_INTERVAL_HOURS)
        try:
            interval = float(interval_raw)
        except (TypeError, ValueError):
            interval = DEFAULT_CHECK_INTERVAL_HOURS
        repo_raw = str(data.get("repo") or DEFAULT_GITHUB_REPO).strip() or DEFAULT_GITHUB_REPO
        manifest_raw = data.get("manifest_url")
        manifest = str(manifest_raw).strip() if manifest_raw else None
        skipped_raw = data.get("skipped_version")
        skipped = str(skipped_raw).strip() if skipped_raw else None
        last_checked_raw = data.get("last_checked_at")
        last_checked = str(last_checked_raw).strip() if last_checked_raw else None
        last_seen_raw = data.get("last_seen_version")
        last_seen = str(last_seen_raw).strip() if last_seen_raw else None
        return cls(
            auto_check=bool(data.get("auto_check", True)),
            check_interval_hours=max(0.0, interval),
            include_prereleases=bool(data.get("include_prereleases", False)),
            skipped_version=skipped,
            last_checked_at=last_checked,
            last_seen_version=last_seen,
            repo=repo_raw,
            manifest_url=manifest,
        )


def load_update_settings(path: Optional[Path | str] = None) -> UpdateSettings:
    """Load update settings from JSON, falling back to safe defaults if missing/corrupt."""
    target = Path(path) if path is not None else default_update_settings_path()
    if not target.is_file():
        return UpdateSettings()
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
        return UpdateSettings.from_dict(raw)
    except Exception:
        return UpdateSettings()


def save_update_settings(
    settings: UpdateSettings,
    path: Optional[Path | str] = None,
) -> Path:
    """Persist ``settings`` as pretty UTF-8 JSON and return the written file path."""
    target = Path(path) if path is not None else default_update_settings_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(settings.to_dict(), indent=2), encoding="utf-8")
    return target


def should_auto_check(
    settings: UpdateSettings,
    now: Optional[datetime] = None,
) -> bool:
    """Return True if an automatic update check should run now."""
    if not settings.auto_check:
        return False
    if settings.check_interval_hours <= 0 or not settings.last_checked_at:
        return True
    try:
        last_dt = datetime.fromisoformat(settings.last_checked_at.replace("Z", "+00:00"))
    except ValueError:
        return True
    if last_dt.tzinfo is None:
        last_dt = last_dt.replace(tzinfo=timezone.utc)
    now_utc = now or datetime.now(timezone.utc)
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)
    elapsed_s = (now_utc - last_dt).total_seconds()
    return elapsed_s >= settings.check_interval_hours * 3600.0


class UpdateStatus(str, Enum):
    """Outcome of checking for an application update."""

    UP_TO_DATE = "up_to_date"
    UPDATE_AVAILABLE = "update_available"
    ERROR = "error"


@dataclass
class UpdateAsset:
    """Downloadable release artifact for an update."""

    name: str
    download_url: str
    size_bytes: int = 0
    sha256_url: Optional[str] = None
    content_type: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "download_url": self.download_url,
            "size_bytes": int(self.size_bytes),
            "sha256_url": self.sha256_url,
            "content_type": self.content_type,
        }


@dataclass
class UpdateCheckResult:
    """Structured result returned by ``check_for_updates``."""

    status: UpdateStatus
    current_version: str
    latest_version: Optional[str] = None
    release_name: str = ""
    release_notes: str = ""
    release_url: str = ""
    published_at: str = ""
    is_prerelease: bool = False
    is_skipped: bool = False
    assets: list[UpdateAsset] = field(default_factory=list)
    preferred_asset: Optional[UpdateAsset] = None
    checked_at: str = field(default_factory=_utc_now_iso)
    source: str = "github_releases"
    error_message: str = ""

    @property
    def update_available(self) -> bool:
        return self.status == UpdateStatus.UPDATE_AVAILABLE

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status.value,
            "update_available": self.update_available,
            "current_version": self.current_version,
            "latest_version": self.latest_version,
            "release_name": self.release_name,
            "release_notes": self.release_notes,
            "release_url": self.release_url,
            "published_at": self.published_at,
            "is_prerelease": self.is_prerelease,
            "is_skipped": self.is_skipped,
            "assets": [a.to_dict() for a in self.assets],
            "preferred_asset": self.preferred_asset.to_dict() if self.preferred_asset else None,
            "checked_at": self.checked_at,
            "source": self.source,
            "error_message": self.error_message,
        }


def _is_auxiliary_asset(name: str) -> bool:
    lower = name.lower()
    return lower.endswith((".sha256", ".sha256sum", ".sig", ".asc", ".minisig"))


def select_preferred_macos_asset(assets: list[UpdateAsset]) -> Optional[UpdateAsset]:
    """Select the best macOS Apple Silicon release asset from ``assets``."""
    candidates = [a for a in assets if not _is_auxiliary_asset(a.name)]
    if not candidates:
        return None

    def _rank(asset: UpdateAsset) -> tuple[int, str]:
        lower = asset.name.lower()
        if "macos" in lower and "arm64" in lower and lower.endswith(".dmg"):
            return (0, lower)
        if "arm64" in lower and lower.endswith(".dmg"):
            return (1, lower)
        if "macos" in lower and "arm64" in lower and lower.endswith(".zip"):
            return (2, lower)
        if "arm64" in lower and lower.endswith(".zip"):
            return (3, lower)
        if lower.endswith(".dmg"):
            return (4, lower)
        if lower.endswith(".pkg"):
            return (5, lower)
        if "macos" in lower and lower.endswith(".zip"):
            return (6, lower)
        if lower.endswith(".zip"):
            return (7, lower)
        return (8, lower)

    return min(candidates, key=_rank)


def select_preferred_asset(
    assets: list[UpdateAsset],
    platform: Optional[str] = None,
) -> Optional[UpdateAsset]:
    """Select the best release asset from ``assets`` for the current or requested platform."""
    if is_macos(platform):
        return select_preferred_macos_asset(assets)
    candidates = [a for a in assets if not _is_auxiliary_asset(a.name)]
    if not candidates:
        return None

    if is_linux(platform):

        def _rank_linux(asset: UpdateAsset) -> tuple[int, str]:
            lower = asset.name.lower()
            is_linux_archive = lower.endswith((".tar.gz", ".appimage", ".zip"))
            if "linux" in lower and ("x64" in lower or "x86_64" in lower) and is_linux_archive:
                return (0, lower)
            if "linux" in lower and (
                is_linux_archive or lower.endswith((".tgz", ".tar.xz", ".deb", ".rpm"))
            ):
                return (1, lower)
            if lower.endswith(".tar.gz"):
                return (2, lower)
            if lower.endswith(".zip"):
                return (3, lower)
            return (4, lower)

        return min(candidates, key=_rank_linux)

    def _rank_windows(asset: UpdateAsset) -> tuple[int, str]:
        lower = asset.name.lower()
        if "win" in lower and "x64" in lower and lower.endswith(".zip"):
            return (0, lower)
        if lower.endswith("setup.exe") or lower.endswith(".exe"):
            return (1, lower)
        if lower.endswith(".zip"):
            return (2, lower)
        return (3, lower)

    return min(candidates, key=_rank_windows)


def select_preferred_windows_asset(assets: list[UpdateAsset]) -> Optional[UpdateAsset]:
    """Select the best Windows release asset from ``assets``."""
    return select_preferred_asset(assets, platform="win32")


def _resolve_github_token() -> Optional[str]:
    token = os.environ.get("DJCU2_GITHUB_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if token:
        cleaned = token.strip()
        return cleaned or None
    return None


def _build_request_headers(url: str) -> dict[str, str]:
    headers = {
        "User-Agent": f"DJCU2-Win/{__version__} (+https://github.com/{DEFAULT_GITHUB_REPO})",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    parsed = urllib.parse.urlparse(url)
    if parsed.netloc.lower() == "api.github.com":
        token = _resolve_github_token()
        if token:
            headers["Authorization"] = f"Bearer {token}"
    return headers


def _default_http_get_json(url: str, timeout: float = DEFAULT_TIMEOUT_SECONDS) -> Any:
    if not is_safe_http_url(url):
        raise ValueError(f"Unsupported or unsafe URL scheme: {url!r}")
    req = urllib.request.Request(url, headers=_build_request_headers(url))
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    return json.loads(raw)


def _default_http_get_text(url: str, timeout: float = DEFAULT_TIMEOUT_SECONDS) -> str:
    if not is_safe_http_url(url):
        raise ValueError(f"Unsupported or unsafe URL scheme: {url!r}")
    headers = {
        "User-Agent": f"DJCU2-Win/{__version__} (+{GITHUB_WEB_BASE}/{DEFAULT_GITHUB_REPO})",
        "Accept": "application/atom+xml, text/html, */*",
    }
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def _html_to_plain_text(raw_html: str) -> str:
    if not raw_html:
        return ""
    text = raw_html
    text = re.sub(r"<\s*br\s*/?\s*>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"</\s*(?:p|div|li|h[1-6]|tr|pre|blockquote)\s*>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<\s*li(?:\s[^>]*)?>", "- ", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    lines = [line.rstrip() for line in text.splitlines()]
    out = "\n".join(lines).strip()
    return re.sub(r"\n{3,}", "\n\n", out)


def _parse_github_assets(raw_assets: Any) -> list[UpdateAsset]:
    if not isinstance(raw_assets, list):
        return []
    sha_urls: dict[str, str] = {}
    primary: list[UpdateAsset] = []

    for row in raw_assets:
        if not isinstance(row, dict):
            continue
        name = str(row.get("name") or "").strip()
        dl_url = str(row.get("browser_download_url") or row.get("download_url") or "").strip()
        if not name or not is_safe_http_url(dl_url):
            continue
        lower = name.lower()
        if lower.endswith(".sha256"):
            base_name = name[: -len(".sha256")]
            sha_urls[base_name] = dl_url
            continue
        if _is_auxiliary_asset(name):
            continue
        try:
            size_val = max(0, int(row.get("size", row.get("size_bytes", 0)) or 0))
        except (TypeError, ValueError):
            size_val = 0
        sha_explicit = str(row.get("sha256_url") or "").strip()
        sha_url = sha_explicit if is_safe_http_url(sha_explicit) else None
        primary.append(
            UpdateAsset(
                name=name,
                download_url=dl_url,
                size_bytes=size_val,
                sha256_url=sha_url,
                content_type=str(row.get("content_type") or ""),
            )
        )

    for asset in primary:
        if asset.sha256_url is None and asset.name in sha_urls:
            asset.sha256_url = sha_urls[asset.name]
    return primary


def _format_http_error(exc: urllib.error.HTTPError, repo: str) -> str:
    code = getattr(exc, "code", None)
    reason = getattr(exc, "reason", "") or str(exc)
    if code == 401:
        return (
            f"HTTP 401 Unauthorized from GitHub for {repo}. "
            "Check DJCU2_GITHUB_TOKEN or GITHUB_TOKEN."
        )
    if code == 403:
        return (
            f"HTTP 403 Forbidden / rate-limited by GitHub for {repo}. "
            "Set DJCU2_GITHUB_TOKEN to increase limits or retry later."
        )
    if code == 404:
        return (
            f"HTTP 404 Not Found for {repo}. "
            "No published releases or tags found (or repository is private without DJCU2_GITHUB_TOKEN)."
        )
    return f"HTTP {code} error while checking updates: {reason}"


def _build_check_result(
    *,
    current_version: str,
    latest_version_raw: str,
    release_name: str,
    release_notes: str,
    release_url: str,
    published_at: str,
    is_prerelease: bool,
    assets: list[UpdateAsset],
    skipped_version: Optional[str],
    source: str,
) -> UpdateCheckResult:
    latest_norm = normalize_version(latest_version_raw)
    safe_release_url = release_url if is_safe_http_url(release_url) else ""
    preferred = select_preferred_asset(assets)
    newer = is_newer_version(latest_norm, current_version)
    if newer:
        status = UpdateStatus.UPDATE_AVAILABLE
        skipped = bool(
            skipped_version
            and normalize_version(skipped_version).lower() == latest_norm.lower()
        )
    else:
        status = UpdateStatus.UP_TO_DATE
        skipped = False

    return UpdateCheckResult(
        status=status,
        current_version=normalize_version(current_version) or current_version,
        latest_version=latest_norm,
        release_name=release_name,
        release_notes=release_notes,
        release_url=safe_release_url,
        published_at=published_at,
        is_prerelease=is_prerelease,
        is_skipped=skipped,
        assets=assets,
        preferred_asset=preferred,
        source=source,
    )


def _check_custom_manifest(
    *,
    manifest_url: str,
    current_version: str,
    include_prereleases: bool,
    skipped_version: Optional[str],
    timeout: float,
    fetcher: Callable[[str, float], Any],
) -> UpdateCheckResult:
    data = fetcher(manifest_url, timeout)
    if not isinstance(data, dict):
        raise ValueError("Custom update manifest must be a JSON object.")

    latest_raw = str(data.get("version") or data.get("tag_name") or "").strip()
    if not latest_raw:
        raise ValueError("Custom update manifest is missing a 'version' or 'tag_name' field.")
    parse_version(latest_raw)  # Validate SemVer

    is_pre = bool(data.get("prerelease", False)) or is_prerelease_version(latest_raw)
    if is_pre and not include_prereleases:
        return UpdateCheckResult(
            status=UpdateStatus.UP_TO_DATE,
            current_version=normalize_version(current_version) or current_version,
            latest_version=normalize_version(current_version) or current_version,
            release_name=str(data.get("release_name") or data.get("name") or ""),
            release_notes="",
            release_url="",
            published_at=str(data.get("published_at") or ""),
            is_prerelease=False,
            source="custom_manifest",
        )

    assets = _parse_github_assets(data.get("assets"))
    flat_url = str(data.get("download_url") or "").strip()
    if flat_url and is_safe_http_url(flat_url):
        flat_name = str(data.get("asset_name") or Path(urllib.parse.urlparse(flat_url).path).name or f"DJCU2-Win-v{normalize_version(latest_raw)}-win-x64.zip")
        try:
            flat_size = max(0, int(data.get("size_bytes", 0) or 0))
        except (TypeError, ValueError):
            flat_size = 0
        sha_raw = str(data.get("sha256_url") or "").strip()
        flat_sha = sha_raw if is_safe_http_url(sha_raw) else None
        assets.insert(
            0,
            UpdateAsset(
                name=flat_name,
                download_url=flat_url,
                size_bytes=flat_size,
                sha256_url=flat_sha,
            ),
        )

    return _build_check_result(
        current_version=current_version,
        latest_version_raw=latest_raw,
        release_name=str(data.get("release_name") or data.get("name") or f"v{normalize_version(latest_raw)}"),
        release_notes=str(data.get("release_notes") or data.get("body") or ""),
        release_url=str(data.get("release_url") or data.get("html_url") or ""),
        published_at=str(data.get("published_at") or ""),
        is_prerelease=is_pre,
        assets=assets,
        skipped_version=skipped_version,
        source="custom_manifest",
    )


def _check_github_tags_fallback(
    *,
    repo: str,
    current_version: str,
    include_prereleases: bool,
    skipped_version: Optional[str],
    timeout: float,
    fetcher: Callable[[str, float], Any],
) -> UpdateCheckResult:
    tags_url = f"{GITHUB_API_BASE}/repos/{repo}/tags?per_page=20"
    tags_data = fetcher(tags_url, timeout)
    if not isinstance(tags_data, list):
        raise ValueError("GitHub tags endpoint returned an unexpected payload.")

    best_tag: Optional[str] = None
    best_parsed: Optional[tuple[int, int, int, int, tuple[tuple[int, Any], ...]]] = None
    best_pre = False

    for entry in tags_data:
        if not isinstance(entry, dict):
            continue
        tag_name = str(entry.get("name") or "").strip()
        if not tag_name:
            continue
        try:
            parsed = parse_version(tag_name)
        except ValueError:
            continue
        is_pre = is_prerelease_version(tag_name)
        if is_pre and not include_prereleases:
            continue
        if best_parsed is None or parsed > best_parsed:
            best_parsed = parsed
            best_tag = tag_name
            best_pre = is_pre

    if best_tag is None:
        return UpdateCheckResult(
            status=UpdateStatus.UP_TO_DATE,
            current_version=normalize_version(current_version) or current_version,
            latest_version=normalize_version(current_version) or current_version,
            source="github_tags",
        )

    release_url = f"https://github.com/{repo}/releases/tag/{urllib.parse.quote(best_tag)}"
    return _build_check_result(
        current_version=current_version,
        latest_version_raw=best_tag,
        release_name=best_tag,
        release_notes=f"Tag {best_tag} found on GitHub (no formal release notes published).",
        release_url=release_url,
        published_at="",
        is_prerelease=best_pre,
        assets=[],
        skipped_version=skipped_version,
        source="github_tags",
    )


def _fetch_github_web_assets(
    repo: str,
    tag_name: str,
    timeout: float,
    text_fetcher: Callable[[str, float], str],
) -> list[UpdateAsset]:
    """Fetch release asset download links from GitHub's un-rate-limited expanded_assets fragment."""
    encoded_tag = urllib.parse.quote(tag_name, safe="")
    assets_url = f"{GITHUB_WEB_BASE}/{repo}/releases/expanded_assets/{encoded_tag}"
    try:
        frag_html = text_fetcher(assets_url, timeout)
    except Exception:
        return []

    raw_rows: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    for rel_path in _ASSET_HREF_RE.findall(frag_html or ""):
        full_url = f"{GITHUB_WEB_BASE}{html.unescape(rel_path)}"
        if full_url in seen_urls or not is_safe_http_url(full_url):
            continue
        seen_urls.add(full_url)
        parsed_path = urllib.parse.urlparse(full_url).path
        asset_name = urllib.parse.unquote(parsed_path.rsplit("/", 1)[-1]).strip()
        if asset_name:
            raw_rows.append({"name": asset_name, "download_url": full_url})
    return _parse_github_assets(raw_rows)


def _check_github_releases_feed(
    *,
    repo: str,
    current_version: str,
    include_prereleases: bool,
    skipped_version: Optional[str],
    timeout: float,
    text_fetcher: Callable[[str, float], str],
) -> UpdateCheckResult:
    """Check GitHub Releases via public Atom feed + expanded_assets (no API rate limit)."""
    feed_url = f"{GITHUB_WEB_BASE}/{repo}/releases.atom"
    atom_xml = text_fetcher(feed_url, timeout)
    root = ET.fromstring(atom_xml)

    best_parsed: Optional[tuple[int, int, int, int, tuple[tuple[int, Any], ...]]] = None
    best_entry: Optional[tuple[str, str, str, str, str, bool]] = None

    for entry in root.findall("a:entry", _ATOM_NS):
        release_url = ""
        for link_el in entry.findall("a:link", _ATOM_NS):
            href = (link_el.attrib.get("href") or "").strip()
            rel = (link_el.attrib.get("rel") or "alternate").strip().lower()
            if href and (rel == "alternate" or not release_url):
                release_url = href

        tag_raw = ""
        if "/releases/tag/" in release_url:
            tag_raw = release_url.rsplit("/releases/tag/", 1)[-1].split("?", 1)[0].split("#", 1)[0]
        if not tag_raw:
            entry_id = (entry.findtext("a:id", "", _ATOM_NS) or "").strip()
            if entry_id:
                tag_raw = entry_id.rsplit("/", 1)[-1]
        tag_name = urllib.parse.unquote(tag_raw).strip()
        if not tag_name:
            continue

        try:
            parsed = parse_version(tag_name)
        except ValueError:
            continue

        is_pre = is_prerelease_version(tag_name)
        if is_pre and not include_prereleases:
            continue

        title = (entry.findtext("a:title", "", _ATOM_NS) or "").strip() or tag_name
        published_at = (entry.findtext("a:updated", "", _ATOM_NS) or "").strip()
        content_raw = entry.findtext("a:content", "", _ATOM_NS) or ""
        notes = _html_to_plain_text(content_raw)
        if not release_url:
            release_url = f"{GITHUB_WEB_BASE}/{repo}/releases/tag/{urllib.parse.quote(tag_name)}"

        if best_parsed is None or parsed > best_parsed:
            best_parsed = parsed
            best_entry = (tag_name, title, notes, release_url, published_at, is_pre)

    if best_entry is None:
        raise ValueError("No valid release entries in GitHub Atom feed.")

    tag_name, release_name, release_notes, release_url, published_at, is_pre = best_entry
    assets = _fetch_github_web_assets(repo, tag_name, timeout, text_fetcher)
    return _build_check_result(
        current_version=current_version,
        latest_version_raw=tag_name,
        release_name=release_name,
        release_notes=release_notes,
        release_url=release_url,
        published_at=published_at,
        is_prerelease=is_pre,
        assets=assets,
        skipped_version=skipped_version,
        source="github_releases_feed",
    )


def check_for_updates(
    *,
    current_version: str = __version__,
    repo: Optional[str] = None,
    manifest_url: Optional[str] = None,
    include_prereleases: bool = False,
    skipped_version: Optional[str] = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    http_get_json: Optional[Callable[[str, float], Any]] = None,
    http_get_text: Optional[Callable[[str, float], str]] = None,
) -> UpdateCheckResult:
    """Check GitHub Releases (or a custom JSON manifest) for a newer DJCU2-Win version."""
    fetcher = http_get_json or _default_http_get_json
    text_fetcher = http_get_text or _default_http_get_text
    eff_manifest = (manifest_url or os.environ.get("DJCU2_UPDATE_URL") or "").strip() or None
    eff_repo = (repo or os.environ.get("DJCU2_UPDATE_REPO") or DEFAULT_GITHUB_REPO).strip()

    try:
        if eff_manifest is not None:
            return _check_custom_manifest(
                manifest_url=eff_manifest,
                current_version=current_version,
                include_prereleases=include_prereleases,
                skipped_version=skipped_version,
                timeout=timeout,
                fetcher=fetcher,
            )

        # Prefer un-rate-limited GitHub Atom feed + expanded_assets for default public checks
        if http_get_json is None and _resolve_github_token() is None:
            try:
                return _check_github_releases_feed(
                    repo=eff_repo,
                    current_version=current_version,
                    include_prereleases=include_prereleases,
                    skipped_version=skipped_version,
                    timeout=timeout,
                    text_fetcher=text_fetcher,
                )
            except Exception:
                # Fall back to GitHub REST API (/releases -> /tags) if feed is empty/unavailable
                pass

        selected_release: Optional[dict[str, Any]] = None
        try:
            if not include_prereleases:
                payload = fetcher(f"{GITHUB_API_BASE}/repos/{eff_repo}/releases/latest", timeout)
                if not isinstance(payload, dict):
                    raise ValueError("GitHub latest release endpoint returned unexpected data.")
                selected_release = payload
            else:
                payload = fetcher(f"{GITHUB_API_BASE}/repos/{eff_repo}/releases?per_page=15", timeout)
                if not isinstance(payload, list):
                    raise ValueError("GitHub releases list endpoint returned unexpected data.")
                best_parsed: Optional[tuple[int, int, int, int, tuple[tuple[int, Any], ...]]] = None
                for rel in payload:
                    if not isinstance(rel, dict) or rel.get("draft"):
                        continue
                    tag = str(rel.get("tag_name") or "").strip()
                    if not tag:
                        continue
                    try:
                        parsed = parse_version(tag)
                    except ValueError:
                        continue
                    if best_parsed is None or parsed > best_parsed:
                        best_parsed = parsed
                        selected_release = rel
        except urllib.error.HTTPError as exc:
            code = getattr(exc, "code", None)
            if code in (403, 429) and (http_get_text is not None or http_get_json is None):
                return _check_github_releases_feed(
                    repo=eff_repo,
                    current_version=current_version,
                    include_prereleases=include_prereleases,
                    skipped_version=skipped_version,
                    timeout=timeout,
                    text_fetcher=text_fetcher,
                )
            if code == 404:
                return _check_github_tags_fallback(
                    repo=eff_repo,
                    current_version=current_version,
                    include_prereleases=include_prereleases,
                    skipped_version=skipped_version,
                    timeout=timeout,
                    fetcher=fetcher,
                )
            raise

        if selected_release is None:
            return _check_github_tags_fallback(
                repo=eff_repo,
                current_version=current_version,
                include_prereleases=include_prereleases,
                skipped_version=skipped_version,
                timeout=timeout,
                fetcher=fetcher,
            )

        tag_name = str(selected_release.get("tag_name") or "").strip()
        if not tag_name:
            raise ValueError("GitHub release payload is missing 'tag_name'.")
        parse_version(tag_name)

        assets = _parse_github_assets(selected_release.get("assets"))
        is_pre = bool(selected_release.get("prerelease", False)) or is_prerelease_version(tag_name)
        return _build_check_result(
            current_version=current_version,
            latest_version_raw=tag_name,
            release_name=str(selected_release.get("name") or tag_name),
            release_notes=str(selected_release.get("body") or ""),
            release_url=str(selected_release.get("html_url") or ""),
            published_at=str(selected_release.get("published_at") or ""),
            is_prerelease=is_pre,
            assets=assets,
            skipped_version=skipped_version,
            source="github_releases",
        )

    except urllib.error.HTTPError as exc:
        msg = _format_http_error(exc, eff_repo)
    except Exception as exc:
        msg = str(exc) or exc.__class__.__name__

    return UpdateCheckResult(
        status=UpdateStatus.ERROR,
        current_version=normalize_version(current_version) or current_version,
        source="custom_manifest" if eff_manifest else "github_releases",
        error_message=msg,
    )


def _default_url_opener(url: str, timeout: float = 30.0) -> Any:
    if not is_safe_http_url(url):
        raise ValueError(f"Unsupported or unsafe URL scheme: {url!r}")
    headers = {
        "User-Agent": f"DJCU2-Win/{__version__} (+https://github.com/{DEFAULT_GITHUB_REPO})",
        "Accept": "application/octet-stream",
    }
    parsed = urllib.parse.urlparse(url)
    if parsed.netloc.lower() == "api.github.com":
        token = _resolve_github_token()
        if token:
            headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    return urllib.request.urlopen(req, timeout=timeout)


def _extract_sha256_hex(text: str) -> str:
    match = _SHA256_RE.search(text or "")
    if match is None:
        raise ValueError("Unable to parse SHA-256 checksum from checksum file.")
    return match.group(1).lower()


def download_update_asset(
    asset: UpdateAsset,
    dest_dir: Path | str,
    *,
    verify_sha256: bool = True,
    progress_cb: Optional[Callable[[int, int], None]] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
    timeout: float = 30.0,
    url_opener: Optional[Callable[..., Any]] = None,
) -> tuple[Path, Optional[bool]]:
    """Download ``asset`` into ``dest_dir``, optionally verifying its SHA-256 checksum.

    Returns ``(downloaded_path, sha256_verified)`` where ``sha256_verified`` is ``True``
    if a ``sha256_url`` was verified, or ``None`` if no checksum URL was provided or
    verification was skipped.
    """
    if not is_safe_http_url(asset.download_url):
        raise ValueError(f"Unsafe or invalid download URL: {asset.download_url!r}")

    safe_name = Path(asset.name or "DJCU2-Win-update.zip").name.strip() or "DJCU2-Win-update.zip"
    target_dir = Path(dest_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    dest_path = target_dir / safe_name
    part_path = target_dir / f"{safe_name}.part"
    opener = url_opener or _default_url_opener

    hasher = hashlib.sha256()
    bytes_done = 0
    total_bytes = max(0, int(asset.size_bytes or 0))

    try:
        with opener(asset.download_url, timeout) as resp:
            if total_bytes <= 0 and hasattr(resp, "headers") and resp.headers is not None:
                cl = resp.headers.get("Content-Length")
                if cl and str(cl).isdigit():
                    total_bytes = int(cl)
            with part_path.open("wb") as fh:
                while True:
                    if cancel_check is not None and cancel_check():
                        raise InterruptedError("Update download cancelled.")
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    fh.write(chunk)
                    hasher.update(chunk)
                    bytes_done += len(chunk)
                    if progress_cb is not None:
                        progress_cb(bytes_done, total_bytes)

        if cancel_check is not None and cancel_check():
            raise InterruptedError("Update download cancelled.")

        verified: Optional[bool] = None
        if verify_sha256 and asset.sha256_url:
            if not is_safe_http_url(asset.sha256_url):
                raise ValueError(f"Unsafe SHA-256 URL: {asset.sha256_url!r}")
            with opener(asset.sha256_url, timeout) as sha_resp:
                raw_sha = sha_resp.read().decode("utf-8", errors="replace")
            expected = _extract_sha256_hex(raw_sha)
            actual = hasher.hexdigest().lower()
            if actual != expected:
                raise ValueError(
                    f"SHA-256 checksum mismatch for {safe_name}: expected {expected}, got {actual}"
                )
            verified = True

        os.replace(part_path, dest_path)
        return dest_path, verified
    except Exception:
        try:
            if part_path.exists():
                part_path.unlink()
        except OSError:
            pass
        raise
