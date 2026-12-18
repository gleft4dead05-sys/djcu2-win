"""Unit and CLI tests for DJCU2-Win automatic update checking & verified downloads."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
from pathlib import Path
import urllib.error
import urllib.request

import pytest

from djcu2 import cli
from djcu2.core.updater import (
    UpdateAsset,
    UpdateCheckResult,
    UpdateSettings,
    UpdateStatus,
    check_for_updates,
    download_update_asset,
    is_newer_version,
    is_safe_http_url,
    load_update_settings,
    parse_version,
    save_update_settings,
    should_auto_check,
)


class _FakeHTTPResponse:
    def __init__(self, payload: bytes, headers: dict[str, str] | None = None) -> None:
        self._buf = io.BytesIO(payload)
        self.headers = headers or {"Content-Length": str(len(payload))}

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)

    def __enter__(self) -> "_FakeHTTPResponse":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False


def test_semver_parsing_and_ordering() -> None:
    assert is_newer_version("v2.1.0", "2.0.0")
    assert is_newer_version("2.0.1", "2.0.0")
    assert not is_newer_version("2.0.0", "2.0.0")
    assert not is_newer_version("1.9.9", "2.0.0")

    ordered = [
        "2.0.0",
        "2.1.0-alpha.1",
        "2.1.0-beta.2",
        "2.1.0-rc.1",
        "2.1.0",
    ]
    parsed = [parse_version(v) for v in ordered]
    assert parsed == sorted(parsed)

    # +build metadata does not affect precedence
    assert parse_version("2.1.0+win.x64") == parse_version("2.1.0")
    assert not is_newer_version("not-a-version", "2.0.0")
    assert not is_newer_version("2.1.0", "invalid")


def test_update_settings_persistence_and_interval_throttling(tmp_path: Path) -> None:
    cfg_path = tmp_path / "cfg" / "update_settings.json"
    default_loaded = load_update_settings(cfg_path)
    assert default_loaded.auto_check is True
    assert default_loaded.check_interval_hours == 24.0

    # Corrupt JSON safely returns defaults
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text("{not valid json", encoding="utf-8")
    assert load_update_settings(cfg_path).auto_check is True

    now = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
    settings = UpdateSettings(
        auto_check=True,
        check_interval_hours=24.0,
        include_prereleases=True,
        skipped_version="2.1.0",
        last_checked_at=(now - timedelta(hours=6)).isoformat(),
        last_seen_version="2.1.0",
    )
    save_update_settings(settings, cfg_path)
    reloaded = load_update_settings(cfg_path)
    assert reloaded.include_prereleases is True
    assert reloaded.skipped_version == "2.1.0"
    assert reloaded.last_seen_version == "2.1.0"

    # Throttled within 24h interval
    assert not should_auto_check(reloaded, now=now)
    # Allowed once interval expires
    assert should_auto_check(reloaded, now=now + timedelta(hours=25))
    # Interval 0 always checks
    reloaded.check_interval_hours = 0.0
    assert should_auto_check(reloaded, now=now)
    # Disabled never checks
    reloaded.auto_check = False
    assert not should_auto_check(reloaded, now=now + timedelta(days=30))


def test_check_for_updates_github_release_and_preferred_asset() -> None:
    def fake_get(url: str, timeout: float):
        assert url.endswith("/releases/latest")
        return {
            "tag_name": "v2.2.0",
            "name": "DJCU2-Win 2.2.0",
            "body": "## Highlights\n- Faster Rekordbox USB export",
            "html_url": "https://github.com/gleft4dead05-sys/djcu2-win/releases/tag/v2.2.0",
            "published_at": "2026-12-20T10:00:00Z",
            "prerelease": False,
            "assets": [
                {
                    "name": "DJCU2-Win-v2.2.0-Setup.exe",
                    "browser_download_url": "https://example.com/DJCU2-Win-v2.2.0-Setup.exe",
                    "size": 50_000_000,
                },
                {
                    "name": "DJCU2-Win-v2.2.0-win-x64.zip",
                    "browser_download_url": "https://example.com/DJCU2-Win-v2.2.0-win-x64.zip",
                    "size": 45_000_000,
                },
                {
                    "name": "DJCU2-Win-v2.2.0-win-x64.zip.sha256",
                    "browser_download_url": "https://example.com/DJCU2-Win-v2.2.0-win-x64.zip.sha256",
                    "size": 120,
                },
            ],
        }

    res = check_for_updates(current_version="2.0.0", http_get_json=fake_get)
    assert res.status == UpdateStatus.UPDATE_AVAILABLE
    assert res.update_available is True
    assert res.latest_version == "2.2.0"
    assert not res.is_skipped
    assert res.preferred_asset is not None
    assert res.preferred_asset.name == "DJCU2-Win-v2.2.0-win-x64.zip"
    assert res.preferred_asset.sha256_url == "https://example.com/DJCU2-Win-v2.2.0-win-x64.zip.sha256"
    # .sha256 sidecar excluded from primary asset list
    assert len(res.assets) == 2

    # Skipped version matching
    res_skip = check_for_updates(
        current_version="2.0.0",
        skipped_version="v2.2.0",
        http_get_json=fake_get,
    )
    assert res_skip.update_available is True
    assert res_skip.is_skipped is True

    # Already up to date
    res_cur = check_for_updates(current_version="2.2.0", http_get_json=fake_get)
    assert res_cur.status == UpdateStatus.UP_TO_DATE
    assert not res_cur.update_available

    res_dev = check_for_updates(current_version="2.3.0-alpha.1", http_get_json=fake_get)
    assert res_dev.status == UpdateStatus.UP_TO_DATE


def test_check_for_updates_prereleases_and_tags_fallback() -> None:
    def fake_releases_list(url: str, timeout: float):
        assert "/releases?per_page=" in url
        return [
            {
                "tag_name": "v2.0.0",
                "draft": False,
                "prerelease": False,
                "html_url": "https://github.com/gleft4dead05-sys/djcu2-win/releases/tag/v2.0.0",
                "assets": [],
            },
            {
                "tag_name": "v2.3.0-rc.2",
                "draft": False,
                "prerelease": True,
                "html_url": "https://github.com/gleft4dead05-sys/djcu2-win/releases/tag/v2.3.0-rc.2",
                "assets": [],
            },
            {
                "tag_name": "v2.4.0-alpha.1",
                "draft": True,
                "prerelease": True,
                "html_url": "https://github.com/gleft4dead05-sys/djcu2-win/releases/tag/v2.4.0-alpha.1",
                "assets": [],
            },
        ]

    res_pre = check_for_updates(
        current_version="2.0.0",
        include_prereleases=True,
        http_get_json=fake_releases_list,
    )
    assert res_pre.status == UpdateStatus.UPDATE_AVAILABLE
    assert res_pre.latest_version == "2.3.0-rc.2"
    assert res_pre.is_prerelease is True

    # 404 from /releases/latest falls back to /tags
    def fake_404_then_tags(url: str, timeout: float):
        if "/releases/latest" in url:
            raise urllib.error.HTTPError(url, 404, "Not Found", hdrs=None, fp=None)
        assert "/tags?" in url
        return [
            {"name": "v2.0.0"},
            {"name": "v2.1.5-beta.1"},
            {"name": "v2.1.0"},
        ]

    res_tags = check_for_updates(
        current_version="2.0.0",
        include_prereleases=False,
        http_get_json=fake_404_then_tags,
    )
    assert res_tags.status == UpdateStatus.UPDATE_AVAILABLE
    assert res_tags.latest_version == "2.1.0"
    assert res_tags.source == "github_tags"
    assert res_tags.release_url.endswith("/releases/tag/v2.1.0")


def test_check_for_updates_custom_manifest_and_errors() -> None:
    def fake_manifest(url: str, timeout: float):
        assert url == "https://updates.example.com/djcu2.json"
        return {
            "version": "2.5.0",
            "release_name": "DJCU2-Win v2.5.0",
            "release_notes": "Custom manifest update notes.",
            "release_url": "file:///C:/unsafe/local/file",  # must be stripped
            "download_url": "https://updates.example.com/DJCU2-Win-v2.5.0-win-x64.zip",
            "size_bytes": 12345,
        }

    res = check_for_updates(
        current_version="2.0.0",
        manifest_url="https://updates.example.com/djcu2.json",
        http_get_json=fake_manifest,
    )
    assert res.status == UpdateStatus.UPDATE_AVAILABLE
    assert res.source == "custom_manifest"
    assert res.release_url == ""
    assert not is_safe_http_url("file:///C:/temp/a.zip")
    assert res.preferred_asset is not None
    assert res.preferred_asset.name == "DJCU2-Win-v2.5.0-win-x64.zip"

    # Network failure returns ERROR cleanly
    def fake_error(url: str, timeout: float):
        raise TimeoutError("timed out")

    err_res = check_for_updates(current_version="2.0.0", http_get_json=fake_error)
    assert err_res.status == UpdateStatus.ERROR
    assert "timed out" in err_res.error_message


def test_download_update_asset_sha256_verify_mismatch_and_cancel(tmp_path: Path) -> None:
    payload = b"PK\x03\x04DJCU2-WIN-TEST-ARCHIVE" * 100
    good_sha = hashlib.sha256(payload).hexdigest()
    asset = UpdateAsset(
        name="DJCU2-Win-v2.2.0-win-x64.zip",
        download_url="https://example.com/DJCU2-Win-v2.2.0-win-x64.zip",
        size_bytes=len(payload),
        sha256_url="https://example.com/DJCU2-Win-v2.2.0-win-x64.zip.sha256",
    )

    progress_events: list[tuple[int, int]] = []

    def good_opener(url: str, timeout: float):
        if url.endswith(".sha256"):
            return _FakeHTTPResponse(f"{good_sha}  {asset.name}\n".encode("ascii"))
        return _FakeHTTPResponse(payload)

    dl_path, verified = download_update_asset(
        asset,
        tmp_path / "dl_ok",
        progress_cb=lambda d, t: progress_events.append((d, t)),
        url_opener=good_opener,
    )
    assert dl_path.is_file()
    assert dl_path.read_bytes() == payload
    assert verified is True
    assert progress_events[-1] == (len(payload), len(payload))

    # Mismatch raises ValueError and removes .part
    def bad_sha_opener(url: str, timeout: float):
        if url.endswith(".sha256"):
            return _FakeHTTPResponse(("0" * 64 + "  bad.zip\n").encode("ascii"))
        return _FakeHTTPResponse(payload)

    bad_dir = tmp_path / "dl_bad"
    with pytest.raises(ValueError, match="SHA-256 checksum mismatch"):
        download_update_asset(asset, bad_dir, url_opener=bad_sha_opener)
    assert not (bad_dir / f"{asset.name}.part").exists()
    assert not (bad_dir / asset.name).exists()

    # Cancel aborts cleanly
    cancel_dir = tmp_path / "dl_cancel"
    with pytest.raises(InterruptedError):
        download_update_asset(
            asset,
            cancel_dir,
            cancel_check=lambda: True,
            url_opener=good_opener,
        )
    assert not (cancel_dir / f"{asset.name}.part").exists()


def test_cli_update_check_and_auto_check_toggle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg_path = tmp_path / "cli_update_settings.json"

    rc = cli.main(["update", "--auto-check", "off", "--settings-path", str(cfg_path), "--json"])
    assert rc == 0
    out_toggle = json.loads(capsys.readouterr().out)
    assert out_toggle["auto_check"] is False
    assert load_update_settings(cfg_path).auto_check is False

    fake_result = UpdateCheckResult(
        status=UpdateStatus.UPDATE_AVAILABLE,
        current_version="2.0.0",
        latest_version="2.9.0",
        release_name="DJCU2-Win 2.9.0",
        release_url="https://github.com/gleft4dead05-sys/djcu2-win/releases/tag/v2.9.0",
        preferred_asset=UpdateAsset(
            name="DJCU2-Win-v2.9.0-win-x64.zip",
            download_url="https://example.com/DJCU2-Win-v2.9.0-win-x64.zip",
            size_bytes=123,
        ),
    )
    monkeypatch.setattr(cli, "check_for_updates", lambda **kwargs: fake_result)

    rc2 = cli.main(["update", "--settings-path", str(cfg_path), "--json"])
    assert rc2 == 0
    out_check = json.loads(capsys.readouterr().out)
    assert out_check["status"] == "update_available"
    assert out_check["latest_version"] == "2.9.0"
    assert load_update_settings(cfg_path).last_seen_version == "2.9.0"


_SAMPLE_ATOM_FEED = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>Release notes from djcu2-win</title>
  <entry>
    <id>tag:github.com,2008:Repository/12345/v2.3.0-rc.1</id>
    <updated>2026-12-22T12:00:00Z</updated>
    <link rel="alternate" type="text/html" href="https://github.com/gleft4dead05-sys/djcu2-win/releases/tag/v2.3.0-rc.1"/>
    <title>DJCU2-Win v2.3.0-rc.1</title>
    <content type="html">&lt;p&gt;Preview build notes.&lt;/p&gt;</content>
  </entry>
  <entry>
    <id>tag:github.com,2008:Repository/12345/v2.2.0</id>
    <updated>2026-12-18T18:09:59Z</updated>
    <link rel="alternate" type="text/html" href="https://github.com/gleft4dead05-sys/djcu2-win/releases/tag/v2.2.0"/>
    <title>DJCU2-Win v2.2.0</title>
    <content type="html">&lt;h2&gt;Added&lt;/h2&gt;&lt;ul&gt;&lt;li&gt;Mashup &amp;amp; Transition Finder&lt;/li&gt;&lt;/ul&gt;</content>
  </entry>
</feed>
"""

_SAMPLE_EXPANDED_ASSETS = """
<ul>
  <li><a href="/gleft4dead05-sys/djcu2-win/releases/download/v2.2.0/DJCU2-Win-v2.2.0-win-x64.zip">zip</a></li>
  <li><a href="/gleft4dead05-sys/djcu2-win/releases/download/v2.2.0/DJCU2-Win-v2.2.0-win-x64.zip.sha256">sha</a></li>
</ul>
"""


def test_check_for_updates_github_atom_feed_and_expanded_assets() -> None:
    def fake_get_text(url: str, timeout: float) -> str:
        if url.endswith("/releases.atom"):
            return _SAMPLE_ATOM_FEED
        if "/releases/expanded_assets/" in url:
            return _SAMPLE_EXPANDED_ASSETS
        raise AssertionError(f"Unexpected URL: {url}")

    # Stable check ignores v2.3.0-rc.1 and picks v2.2.0 + parses assets & notes
    res = check_for_updates(
        current_version="2.0.0",
        include_prereleases=False,
        http_get_text=fake_get_text,
    )
    assert res.status == UpdateStatus.UPDATE_AVAILABLE
    assert res.latest_version == "2.2.0"
    assert res.source == "github_releases_feed"
    assert "Mashup & Transition Finder" in res.release_notes
    assert res.preferred_asset is not None
    assert res.preferred_asset.name == "DJCU2-Win-v2.2.0-win-x64.zip"
    assert res.preferred_asset.sha256_url == (
        "https://github.com/gleft4dead05-sys/djcu2-win/releases/download/v2.2.0/"
        "DJCU2-Win-v2.2.0-win-x64.zip.sha256"
    )

    # Pre-release check picks v2.3.0-rc.1
    res_pre = check_for_updates(
        current_version="2.2.0",
        include_prereleases=True,
        http_get_text=fake_get_text,
    )
    assert res_pre.status == UpdateStatus.UPDATE_AVAILABLE
    assert res_pre.latest_version == "2.3.0-rc.1"
    assert res_pre.is_prerelease is True


def test_check_for_updates_403_rate_limit_falls_back_to_atom_feed() -> None:
    def fake_rate_limited_json(url: str, timeout: float):
        raise urllib.error.HTTPError(url, 403, "API rate limit exceeded", hdrs=None, fp=None)

    def fake_get_text(url: str, timeout: float) -> str:
        if url.endswith("/releases.atom"):
            return _SAMPLE_ATOM_FEED
        if "/releases/expanded_assets/" in url:
            return _SAMPLE_EXPANDED_ASSETS
        raise AssertionError(f"Unexpected URL: {url}")

    res = check_for_updates(
        current_version="2.0.0",
        http_get_json=fake_rate_limited_json,
        http_get_text=fake_get_text,
    )
    assert res.status == UpdateStatus.UPDATE_AVAILABLE
    assert res.latest_version == "2.2.0"
    assert res.source == "github_releases_feed"
    assert res.preferred_asset is not None
    assert res.preferred_asset.name == "DJCU2-Win-v2.2.0-win-x64.zip"
