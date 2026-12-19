"""Music Discovery engine: local crate digging, untracked folder scanning, online discovery, and wishlists."""

from __future__ import annotations

import copy
import csv
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
import hashlib
import io
import json
from pathlib import Path
import re
from typing import Any, Callable, Optional
import urllib.parse
import urllib.request

from mutagen import File as MutagenFile

from djcu2.core.loudness import AUDIO_EXTENSIONS
from djcu2.core.model import BeatGrid, BeatMarker, Library, Track, canonicalize_path
from djcu2.core.set_designer import estimate_track_energy, parse_camelot, score_transition
from djcu2.core.translate import normalize_key

_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalize_text_key(text: str) -> str:
    return _NON_ALNUM_RE.sub(" ", (text or "").lower()).strip()


def _artist_title_key(artist: str, title: str) -> tuple[str, str]:
    return _normalize_text_key(artist), _normalize_text_key(title)


class DiscoverySource(str, Enum):
    """Origin of a discovered track."""

    LOCAL_LIBRARY = "local_library"
    LOCAL_UNTRACKED = "local_untracked"
    DEEZER = "deezer"
    ITUNES = "itunes"


def build_store_search_links(artist: str, title: str) -> dict[str, str]:
    """Build store and digging search URLs for purchasing or researching a track."""
    query = " ".join(part.strip() for part in (artist, title) if part and part.strip()).strip()
    q = urllib.parse.quote_plus(query or "electronic music")
    return {
        "beatport": f"https://www.beatport.com/search?q={q}",
        "bandcamp": f"https://bandcamp.com/search?q={q}&item_type=t",
        "traxsource": f"https://www.traxsource.com/search?term={q}",
        "juno": f"https://www.junodownload.com/search/?q%5Ball%5D%5B%5D={q}",
        "youtube": f"https://www.youtube.com/results?search_query={q}",
    }


@dataclass
class DiscoveredTrack:
    """Normalized track discovery candidate from local crates or online catalogs."""

    id: str
    title: str
    artist: str = ""
    album: str = ""
    genre: str = ""
    bpm: Optional[float] = None
    musical_key: str = ""
    energy: Optional[int] = None
    duration_ms: Optional[float] = None
    source: DiscoverySource = DiscoverySource.LOCAL_LIBRARY
    reason: str = ""
    match_score: float = 0.0
    file_path: Optional[str] = None
    preview_url: Optional[str] = None
    artwork_url: Optional[str] = None
    store_url: Optional[str] = None
    track_id: Optional[str] = None
    play_count: int = 0
    extra: dict[str, Any] = field(default_factory=dict)

    def buy_links(self) -> dict[str, str]:
        """Return store search URLs (including direct store_url if provided)."""
        links = build_store_search_links(self.artist, self.title)
        if self.store_url:
            links = {"direct": self.store_url, **links}
        return links

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "artist": self.artist,
            "album": self.album,
            "genre": self.genre,
            "bpm": self.bpm,
            "musical_key": self.musical_key,
            "energy": self.energy,
            "duration_ms": self.duration_ms,
            "source": self.source.value,
            "reason": self.reason,
            "match_score": self.match_score,
            "file_path": self.file_path,
            "preview_url": self.preview_url,
            "artwork_url": self.artwork_url,
            "store_url": self.store_url,
            "track_id": self.track_id,
            "play_count": self.play_count,
            "extra": dict(self.extra),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "DiscoveredTrack":
        src_raw = str(data.get("source", DiscoverySource.LOCAL_LIBRARY.value))
        try:
            src = DiscoverySource(src_raw)
        except ValueError:
            src = DiscoverySource.LOCAL_LIBRARY
        return cls(
            id=str(data.get("id", "")),
            title=str(data.get("title", "")),
            artist=str(data.get("artist", "")),
            album=str(data.get("album", "")),
            genre=str(data.get("genre", "")),
            bpm=float(data["bpm"]) if data.get("bpm") is not None else None,
            musical_key=str(data.get("musical_key", "")),
            energy=int(data["energy"]) if data.get("energy") is not None else None,
            duration_ms=float(data["duration_ms"]) if data.get("duration_ms") is not None else None,
            source=src,
            reason=str(data.get("reason", "")),
            match_score=float(data.get("match_score", 0.0)),
            file_path=str(data["file_path"]) if data.get("file_path") is not None else None,
            preview_url=str(data["preview_url"]) if data.get("preview_url") is not None else None,
            artwork_url=str(data["artwork_url"]) if data.get("artwork_url") is not None else None,
            store_url=str(data["store_url"]) if data.get("store_url") is not None else None,
            track_id=str(data["track_id"]) if data.get("track_id") is not None else None,
            play_count=int(data.get("play_count", 0) or 0),
            extra=dict(data.get("extra") or {}),
        )

    def to_track(self) -> Track:
        """Promote this discovery item into a canonical ``Track`` model."""
        tid = (self.track_id or self.id or "").strip() or hashlib.sha1(
            f"{self.artist}|{self.title}|{self.file_path or ''}".encode("utf-8")
        ).hexdigest()[:12]
        markers = [BeatMarker(position_ms=0.0, bpm=self.bpm)] if (self.bpm and self.bpm > 0) else []
        return Track(
            track_id=tid,
            file_path=self.file_path or "",
            title=self.title,
            artist=self.artist,
            album=self.album,
            genre=self.genre,
            bpm=self.bpm,
            musical_key=self.musical_key,
            duration_ms=self.duration_ms,
            play_count=self.play_count,
            energy=self.energy,
            beatgrid=BeatGrid(markers=markers),
            extra=dict(self.extra),
        )


@dataclass
class CrateWishlist:
    """Saved list of discovered tracks to buy, dig, or import later."""

    name: str = "Discovery Crate"
    items: list[DiscoveredTrack] = field(default_factory=list)
    updated_at: str = field(default_factory=_utc_now_iso)

    def add_item(self, item: DiscoveredTrack) -> bool:
        """Add ``item`` if not already present (dedup by id or normalized artist+title)."""
        norm = _artist_title_key(item.artist, item.title)
        for existing in self.items:
            if item.id and existing.id == item.id:
                return False
            if norm != ("", "") and _artist_title_key(existing.artist, existing.title) == norm:
                return False
        self.items.append(copy.deepcopy(item))
        self.updated_at = _utc_now_iso()
        return True

    def remove_item(self, item_id: str) -> bool:
        for idx, existing in enumerate(self.items):
            if existing.id == item_id:
                self.items.pop(idx)
                self.updated_at = _utc_now_iso()
                return True
        return False

    def clear(self) -> None:
        self.items.clear()
        self.updated_at = _utc_now_iso()

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": 1,
            "name": self.name,
            "updated_at": self.updated_at,
            "items": [item.to_dict() for item in self.items],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "CrateWishlist":
        return cls(
            name=str(data.get("name", "Discovery Crate")),
            items=[
                DiscoveredTrack.from_dict(raw)
                for raw in data.get("items", [])
                if isinstance(raw, dict)
            ],
            updated_at=str(data.get("updated_at") or _utc_now_iso()),
        )

    def save_json(self, path: Path | str) -> Path:
        out = Path(path)
        out.parent.mkdir(parents=True, exist_ok=True)
        self.updated_at = _utc_now_iso()
        out.write_text(json.dumps(self.to_dict(), indent=2), encoding="utf-8")
        return out

    @classmethod
    def load_json(cls, path: Path | str) -> "CrateWishlist":
        src = Path(path)
        data = json.loads(src.read_text(encoding="utf-8"))
        return cls.from_dict(data)

    def export_markdown(self) -> str:
        lines = [
            f"# {self.name}",
            "",
            f"- **Tracks:** {len(self.items)}",
            f"- **Updated:** {self.updated_at}",
            "",
            "| # | Artist | Title | BPM | Key | Source | Buy / Dig | Reason |",
            "| --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
        for idx, it in enumerate(self.items, start=1):
            bpm_str = f"{it.bpm:.1f}" if it.bpm else "-"
            links = it.buy_links()
            bp = f"[Beatport]({links['beatport']})"
            bc = f"[Bandcamp]({links['bandcamp']})"
            artist_md = it.artist.replace("|", "\\|") or "-"
            title_md = it.title.replace("|", "\\|")
            reason_md = it.reason.replace("|", "\\|")
            lines.append(
                f"| {idx} | {artist_md} | "
                f"{title_md} | {bpm_str} | {it.musical_key or '-'} | "
                f"`{it.source.value}` | {bp} · {bc} | {reason_md} |"
            )
        return "\n".join(lines) + "\n"

    def export_csv(self) -> str:
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(
            [
                "Artist",
                "Title",
                "Album",
                "Genre",
                "BPM",
                "Key",
                "Source",
                "MatchScore",
                "Reason",
                "BeatportURL",
                "BandcampURL",
                "TraxsourceURL",
                "StoreURL",
                "PreviewURL",
                "FilePath",
            ]
        )
        for it in self.items:
            links = it.buy_links()
            writer.writerow(
                [
                    it.artist,
                    it.title,
                    it.album,
                    it.genre,
                    f"{it.bpm:.2f}" if it.bpm else "",
                    it.musical_key,
                    it.source.value,
                    f"{it.match_score:.1f}",
                    it.reason,
                    links["beatport"],
                    links["bandcamp"],
                    links["traxsource"],
                    it.store_url or "",
                    it.preview_url or "",
                    it.file_path or "",
                ]
            )
        return buf.getvalue()


def _genre_tokens(genre: str) -> set[str]:
    return {tok for tok in _normalize_text_key(genre).split() if len(tok) >= 3}


def _track_to_discovered(
    track: Track,
    *,
    source: DiscoverySource = DiscoverySource.LOCAL_LIBRARY,
    reason: str = "",
    match_score: float = 0.0,
) -> DiscoveredTrack:
    return DiscoveredTrack(
        id=track.track_id,
        title=track.title or Path(track.file_path).stem or track.track_id,
        artist=track.artist,
        album=track.album,
        genre=track.genre,
        bpm=track.bpm or (track.beatgrid.primary_bpm if track.beatgrid else None),
        musical_key=normalize_key(track.musical_key, "camelot") if track.musical_key else "",
        energy=estimate_track_energy(track),
        duration_ms=track.duration_ms,
        source=source,
        reason=reason,
        match_score=round(max(0.0, min(100.0, match_score)), 1),
        file_path=track.file_path or None,
        track_id=track.track_id,
        play_count=int(track.play_count or 0),
    )


def discover_similar_in_library(
    seed_track: Track,
    library: Library,
    *,
    max_results: int = 25,
    prefer_unplayed: bool = False,
    exclude_ids: Optional[set[str]] = None,
) -> list[DiscoveredTrack]:
    """Find tracks in ``library`` harmonically, rhythmically, and stylistically compatible with ``seed_track``."""
    excluded = set(exclude_ids or set())
    excluded.add(seed_track.track_id)
    seed_genres = _genre_tokens(seed_track.genre)
    results: list[DiscoveredTrack] = []

    for cand in library.tracks.values():
        if cand.track_id in excluded:
            continue
        ts = score_transition(seed_track, cand)
        score = ts.overall_score
        reasons: list[str] = [ts.harmonic_label]
        if ts.bpm_delta_pct is not None:
            reasons.append(f"BPM {ts.bpm_delta_pct:.1f}% ({ts.bpm_relation})")

        cand_genres = _genre_tokens(cand.genre)
        if seed_genres and cand_genres and (seed_genres & cand_genres):
            score += 10.0
            reasons.append("matching genre")

        if prefer_unplayed and (cand.play_count or 0) == 0:
            score += 12.0
            reasons.append("unplayed gem")

        clamped = round(max(0.0, min(100.0, score)), 1)
        results.append(
            _track_to_discovered(
                cand,
                source=DiscoverySource.LOCAL_LIBRARY,
                reason="; ".join(reasons),
                match_score=clamped,
            )
        )

    results.sort(key=lambda item: (-item.match_score, item.play_count, item.title.lower(), item.id))
    return results[: max(0, max_results)]


def discover_hidden_gems(
    library: Library,
    *,
    max_play_count: int = 1,
    min_rating: int = 0,
    bpm_range: Optional[tuple[float, float]] = None,
    key_filter: Optional[str] = None,
    genre_filter: Optional[str] = None,
    limit: int = 40,
) -> list[DiscoveredTrack]:
    """Surface underplayed or forgotten tracks inside ``library`` worth revisiting."""
    target_cam = parse_camelot(key_filter) if key_filter else None
    genre_q = (genre_filter or "").strip().lower()
    gems: list[DiscoveredTrack] = []

    for tr in library.tracks.values():
        plays = int(tr.play_count or 0)
        if plays > max_play_count:
            continue
        rating = int(tr.rating or 0)
        if rating < min_rating:
            continue

        bpm_val = tr.bpm or (tr.beatgrid.primary_bpm if tr.beatgrid else None)
        if bpm_range is not None:
            lo, hi = min(bpm_range), max(bpm_range)
            if bpm_val is None or bpm_val < lo or bpm_val > hi:
                continue

        if target_cam is not None:
            cand_cam = parse_camelot(tr.musical_key)
            if cand_cam != target_cam:
                continue

        if genre_q and genre_q not in (tr.genre or "").lower():
            continue

        score = 55.0
        reasons: list[str] = []
        if plays == 0:
            score += 22.0
            reasons.append("0 plays")
        else:
            score += 10.0
            reasons.append(f"{plays} play")
        if rating > 0:
            score += min(20.0, rating * 4.0)
            reasons.append(f"rated {rating}/5")
        if tr.cues:
            score += min(10.0, len(tr.cues) * 2.5)
            reasons.append(f"{len(tr.cues)} cues")
        if tr.beatgrid and tr.beatgrid.markers:
            score += 5.0
            reasons.append("beatgridded")

        gems.append(
            _track_to_discovered(
                tr,
                source=DiscoverySource.LOCAL_LIBRARY,
                reason="; ".join(reasons) or "unplayed library track",
                match_score=min(100.0, score),
            )
        )

    gems.sort(key=lambda g: (-g.match_score, g.play_count, g.title.lower(), g.id))
    return gems[: max(0, limit)]


def _first_tag(tags: Any, keys: tuple[str, ...]) -> str:
    if not tags:
        return ""
    for key in keys:
        if key in tags and tags[key]:
            val = tags[key]
            if isinstance(val, (list, tuple)):
                if val:
                    return str(val[0]).strip()
            else:
                return str(val).strip()
    return ""


def _parse_audio_file_metadata(path: Path) -> dict[str, Any]:
    meta: dict[str, Any] = {
        "title": path.stem,
        "artist": "",
        "album": "",
        "genre": "",
        "bpm": None,
        "musical_key": "",
        "duration_ms": None,
    }
    try:
        audio = MutagenFile(str(path), easy=True)
    except Exception:
        audio = None

    if audio is not None:
        info = getattr(audio, "info", None)
        length_s = float(getattr(info, "length", 0.0) or 0.0) if info is not None else 0.0
        if length_s > 0:
            meta["duration_ms"] = round(length_s * 1000.0, 1)

        tags = getattr(audio, "tags", None)
        t = _first_tag(tags, ("title", "TIT2", "\xa9nam"))
        a = _first_tag(tags, ("artist", "TPE1", "\xa9ART"))
        al = _first_tag(tags, ("album", "TALB", "\xa9alb"))
        g = _first_tag(tags, ("genre", "TCON", "\xa9gen"))
        bpm_raw = _first_tag(tags, ("bpm", "TBPM", "tmpo"))
        key_raw = _first_tag(tags, ("initialkey", "TKEY", "key"))
        if t:
            meta["title"] = t
        if a:
            meta["artist"] = a
        if al:
            meta["album"] = al
        if g:
            meta["genre"] = g
        if bpm_raw:
            try:
                bval = float(re.search(r"\d+(?:\.\d+)?", bpm_raw).group(0))  # type: ignore[union-attr]
                if 30.0 <= bval <= 300.0:
                    meta["bpm"] = bval
            except Exception:
                pass
        if key_raw:
            meta["musical_key"] = normalize_key(key_raw, "camelot") or key_raw

    # Fallback filename "Artist - Title" split if title tag wasn't present
    if not meta["artist"] and " - " in path.stem:
        parts = path.stem.split(" - ", 1)
        meta["artist"] = parts[0].strip()
        meta["title"] = parts[1].strip() or path.stem
    return meta


def scan_untracked_local_folder(
    folder_path: Path | str,
    existing_library: Optional[Library] = None,
    *,
    recursive: bool = True,
    seed_track: Optional[Track] = None,
    max_files: int = 500,
) -> list[DiscoveredTrack]:
    """Scan a local folder for audio files not yet imported into ``existing_library``."""
    root = Path(folder_path)
    if not root.is_dir():
        raise FileNotFoundError(f"Folder not found: {folder_path}")

    known_paths: set[str] = set()
    known_names: set[tuple[str, str]] = set()
    if existing_library is not None:
        for tr in existing_library.tracks.values():
            if tr.file_path:
                try:
                    known_paths.add(canonicalize_path(str(Path(tr.file_path).resolve())))
                except OSError:
                    known_paths.add(canonicalize_path(tr.file_path))
            if tr.title:
                known_names.add(_artist_title_key(tr.artist, tr.title))

    iterator = root.rglob("*") if recursive else root.iterdir()
    discovered: list[DiscoveredTrack] = []
    scanned = 0

    for fp in sorted(iterator):
        if not fp.is_file() or fp.suffix.lower() not in AUDIO_EXTENSIONS:
            continue
        scanned += 1
        if scanned > max_files:
            break

        try:
            canon = canonicalize_path(str(fp.resolve()))
        except OSError:
            canon = canonicalize_path(str(fp))
        if canon in known_paths:
            continue

        meta = _parse_audio_file_metadata(fp)
        key_pair = _artist_title_key(meta["artist"], meta["title"])
        if key_pair != ("", "") and key_pair in known_names:
            continue

        item_id = "local_" + hashlib.sha1(canon.encode("utf-8")).hexdigest()[:12]
        cand_track = Track(
            track_id=item_id,
            file_path=str(fp.resolve()),
            title=meta["title"],
            artist=meta["artist"],
            album=meta["album"],
            genre=meta["genre"],
            bpm=meta["bpm"],
            musical_key=meta["musical_key"],
            duration_ms=meta["duration_ms"],
        )

        if seed_track is not None:
            ts = score_transition(seed_track, cand_track)
            score = ts.overall_score
            reason = f"Untracked file; {ts.harmonic_label}, BPM {ts.bpm_relation}"
        else:
            score = 72.0 if meta["bpm"] else 60.0
            reason = f"Not in current library ({fp.parent.name})"

        discovered.append(
            DiscoveredTrack(
                id=item_id,
                title=cand_track.title,
                artist=cand_track.artist,
                album=cand_track.album,
                genre=cand_track.genre,
                bpm=cand_track.bpm,
                musical_key=cand_track.musical_key,
                energy=estimate_track_energy(cand_track),
                duration_ms=cand_track.duration_ms,
                source=DiscoverySource.LOCAL_UNTRACKED,
                reason=reason,
                match_score=round(score, 1),
                file_path=str(fp.resolve()),
                track_id=item_id,
            )
        )

    discovered.sort(key=lambda d: (-d.match_score, d.title.lower(), d.id))
    return discovered


def _default_http_get_json(url: str, timeout: float = 8.0) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "DJCU2-Win/2.0 (+https://github.com/gleft4dead05-sys/djcu2-win)",
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    parsed = json.loads(raw)
    return parsed if isinstance(parsed, dict) else {}


def _score_online_candidate(
    item: DiscoveredTrack,
    *,
    target_bpm: Optional[float],
    bpm_tolerance: float,
    seed_genres: set[str],
    seed_artist_norm: str,
    is_related_artist: bool = False,
) -> float:
    score = 55.0
    reasons: list[str] = []
    if is_related_artist:
        score += 20.0
        reasons.append("related artist")

    if target_bpm and target_bpm > 0 and item.bpm and item.bpm > 0:
        diff = abs(item.bpm - target_bpm)
        if diff <= 3.0:
            score += 25.0
            reasons.append(f"tight BPM ({item.bpm:.0f})")
        elif diff <= bpm_tolerance:
            score += 15.0
            reasons.append(f"close BPM ({item.bpm:.0f})")
        else:
            half_diff = abs(item.bpm - target_bpm * 0.5)
            dbl_diff = abs(item.bpm - target_bpm * 2.0)
            if min(half_diff, dbl_diff) <= 3.0:
                score += 14.0
                reasons.append("half/double BPM match")
            else:
                score -= min(25.0, diff)
    elif item.bpm:
        score += 5.0

    item_genres = _genre_tokens(item.genre)
    if seed_genres and item_genres and (seed_genres & item_genres):
        score += 10.0
        reasons.append("genre match")

    if seed_artist_norm and _normalize_text_key(item.artist) == seed_artist_norm:
        score += 8.0
        reasons.append("same artist catalog")

    if not reasons:
        reasons.append(f"{item.source.value} catalog match")
    if not item.reason:
        item.reason = "; ".join(reasons)
    else:
        item.reason = f"{item.reason}; " + "; ".join(reasons)
    return round(max(0.0, min(100.0, score)), 1)


def discover_online_tracks(
    *,
    query: str = "",
    seed_track: Optional[Track] = None,
    seed_artist: str = "",
    genre: str = "",
    target_bpm: Optional[float] = None,
    bpm_tolerance: float = 8.0,
    providers: tuple[str, ...] = ("deezer", "itunes"),
    existing_library: Optional[Library] = None,
    exclude_owned: bool = True,
    limit: int = 25,
    timeout: float = 8.0,
    http_get_json: Optional[Callable[[str, float], dict[str, Any]]] = None,
) -> tuple[list[DiscoveredTrack], list[str]]:
    """Query public Deezer and iTunes catalogs for new tracks, 30s previews, and buy links."""
    fetcher = http_get_json or _default_http_get_json
    warnings: list[str] = []

    eff_artist = (seed_artist or (seed_track.artist if seed_track else "")).strip()
    eff_genre = (genre or (seed_track.genre if seed_track else "")).strip()
    eff_bpm = target_bpm if (target_bpm and target_bpm > 0) else (seed_track.bpm if seed_track else None)
    eff_query = (query or "").strip()
    if not eff_query:
        parts = [p for p in (eff_artist, eff_genre, seed_track.title if seed_track else "") if p]
        eff_query = " ".join(parts).strip() or "house techno dj"

    owned_pairs: set[tuple[str, str]] = set()
    if exclude_owned and existing_library is not None:
        for tr in existing_library.tracks.values():
            pair = _artist_title_key(tr.artist, tr.title)
            if pair != ("", ""):
                owned_pairs.add(pair)

    raw_items: list[tuple[DiscoveredTrack, bool]] = []

    # 1) Deezer catalog + related artists
    if "deezer" in providers:
        try:
            if eff_artist:
                aq = urllib.parse.quote_plus(eff_artist)
                art_resp = fetcher(f"https://api.deezer.com/search/artist?q={aq}&limit=1", timeout)
                art_data = art_resp.get("data") or []
                if art_data and isinstance(art_data[0], dict) and art_data[0].get("id"):
                    art_id = art_data[0]["id"]
                    rel_resp = fetcher(f"https://api.deezer.com/artist/{art_id}/related?limit=5", timeout)
                    for rel in (rel_resp.get("data") or [])[:4]:
                        rel_id = rel.get("id")
                        rel_name = str(rel.get("name", ""))
                        if not rel_id:
                            continue
                        top_resp = fetcher(f"https://api.deezer.com/artist/{rel_id}/top?limit=4", timeout)
                        for row in top_resp.get("data") or []:
                            item = _parse_deezer_track_row(row, fallback_artist=rel_name)
                            if item is not None:
                                item.reason = f"Similar to {eff_artist}"
                                raw_items.append((item, True))

            q_enc = urllib.parse.quote_plus(eff_query)
            srch = fetcher(f"https://api.deezer.com/search?q={q_enc}&limit=15", timeout)
            for row in srch.get("data") or []:
                item = _parse_deezer_track_row(row)
                if item is not None:
                    raw_items.append((item, False))
        except Exception as exc:
            warnings.append(f"Deezer discovery error: {exc}")

    # 2) iTunes catalog search
    if "itunes" in providers:
        try:
            term = urllib.parse.quote_plus(eff_query)
            it_resp = fetcher(
                f"https://itunes.apple.com/search?term={term}&media=music&entity=song&limit=25",
                timeout,
            )
            for row in it_resp.get("results") or []:
                item = _parse_itunes_track_row(row)
                if item is not None:
                    raw_items.append((item, False))
        except Exception as exc:
            warnings.append(f"iTunes discovery error: {exc}")

    seed_genres = _genre_tokens(eff_genre)
    seed_artist_norm = _normalize_text_key(eff_artist)
    deduped: dict[tuple[str, str], DiscoveredTrack] = {}

    for item, is_rel in raw_items:
        pair = _artist_title_key(item.artist, item.title)
        if pair == ("", ""):
            continue
        if exclude_owned and pair in owned_pairs:
            continue

        item.match_score = _score_online_candidate(
            item,
            target_bpm=eff_bpm,
            bpm_tolerance=bpm_tolerance,
            seed_genres=seed_genres,
            seed_artist_norm=seed_artist_norm,
            is_related_artist=is_rel,
        )
        existing = deduped.get(pair)
        if existing is None:
            deduped[pair] = item
        else:
            if not existing.preview_url and item.preview_url:
                existing.preview_url = item.preview_url
            if existing.bpm is None and item.bpm is not None:
                existing.bpm = item.bpm
            if not existing.genre and item.genre:
                existing.genre = item.genre
            if not existing.store_url and item.store_url:
                existing.store_url = item.store_url
            if item.match_score > existing.match_score:
                existing.match_score = item.match_score
                existing.reason = item.reason

    ordered = sorted(
        deduped.values(),
        key=lambda d: (-d.match_score, 0 if d.preview_url else 1, d.artist.lower(), d.title.lower()),
    )
    return ordered[: max(0, limit)], warnings


def _parse_deezer_track_row(row: Any, fallback_artist: str = "") -> Optional[DiscoveredTrack]:
    if not isinstance(row, dict):
        return None
    title = str(row.get("title") or row.get("title_short") or "").strip()
    if not title:
        return None
    artist_obj = row.get("artist") if isinstance(row.get("artist"), dict) else {}
    artist = str(artist_obj.get("name") or fallback_artist or "").strip()
    album_obj = row.get("album") if isinstance(row.get("album"), dict) else {}
    album = str(album_obj.get("title") or "").strip()
    artwork = str(album_obj.get("cover_medium") or album_obj.get("cover") or "").strip() or None
    bpm_raw = row.get("bpm")
    bpm = float(bpm_raw) if bpm_raw is not None and float(bpm_raw) > 0 else None
    dur_raw = row.get("duration")
    dur_ms = float(dur_raw) * 1000.0 if dur_raw is not None and float(dur_raw) > 0 else None
    preview = str(row.get("preview") or "").strip() or None
    link = str(row.get("link") or "").strip() or None
    dz_id = row.get("id") or hashlib.sha1(f"{artist}|{title}".encode("utf-8")).hexdigest()[:10]
    return DiscoveredTrack(
        id=f"deezer_{dz_id}",
        title=title,
        artist=artist,
        album=album,
        bpm=bpm,
        duration_ms=dur_ms,
        source=DiscoverySource.DEEZER,
        preview_url=preview,
        artwork_url=artwork,
        store_url=link,
    )


def _parse_itunes_track_row(row: Any) -> Optional[DiscoveredTrack]:
    if not isinstance(row, dict):
        return None
    title = str(row.get("trackName") or row.get("collectionName") or "").strip()
    if not title:
        return None
    artist = str(row.get("artistName") or "").strip()
    album = str(row.get("collectionName") or "").strip()
    genre = str(row.get("primaryGenreName") or "").strip()
    dur_raw = row.get("trackTimeMillis")
    dur_ms = float(dur_raw) if dur_raw is not None and float(dur_raw) > 0 else None
    preview = str(row.get("previewUrl") or "").strip() or None
    artwork = str(row.get("artworkUrl100") or row.get("artworkUrl60") or "").strip() or None
    link = str(row.get("trackViewUrl") or row.get("collectionViewUrl") or "").strip() or None
    it_id = row.get("trackId") or hashlib.sha1(f"{artist}|{title}".encode("utf-8")).hexdigest()[:10]
    return DiscoveredTrack(
        id=f"itunes_{it_id}",
        title=title,
        artist=artist,
        album=album,
        genre=genre,
        duration_ms=dur_ms,
        source=DiscoverySource.ITUNES,
        preview_url=preview,
        artwork_url=artwork,
        store_url=link,
    )
