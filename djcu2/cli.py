"""Command-line interface for DJCU2-Win."""

from __future__ import annotations

import argparse
from dataclasses import asdict
import json
from pathlib import Path
import sys
from typing import Optional

from djcu2 import __version__
from djcu2.adapters import detect_all_sources, get_adapter
from djcu2.core.backup import BackupManager
from djcu2.core.demo import create_demo_library
from djcu2.core.engine import ConversionEngine
from djcu2.core.model import (
    ConversionOptions,
    CueType,
    FormatId,
    Library,
    NormalizationMode,
    PathRemapRule,
)
from djcu2.core.usb import (
    DualUSBOptions,
    DualUSBSyncEngine,
    DualUSBSyncMode,
    detect_usb_drives,
    inspect_usb_target,
)


def _parse_format(value: str) -> FormatId:
    try:
        return FormatId(value.strip().lower())
    except ValueError as exc:
        valid = ", ".join(f.value for f in FormatId)
        raise argparse.ArgumentTypeError(
            f"Unknown format {value!r}. Valid formats: {valid}"
        ) from exc


def _parse_target_spec(spec: str, out_dir: Optional[str]) -> tuple[FormatId, str]:
    if "=" in spec:
        fmt_str, path_str = spec.split("=", 1)
        fmt = _parse_format(fmt_str)
        return fmt, path_str.strip()
    fmt = _parse_format(spec)
    adapter = get_adapter(fmt)
    return fmt, adapter.default_export_path(out_dir)


def _parse_remap_spec(spec: str) -> PathRemapRule:
    if "=" not in spec:
        raise argparse.ArgumentTypeError(f"Remap rule must be SRC=DST, got {spec!r}")
    src, dst = spec.split("=", 1)
    return PathRemapRule(source_prefix=src, target_prefix=dst)


def _summarize_library(lib: Library) -> dict:
    hot_cues = 0
    memory_cues = 0
    loops = 0
    dynamic_grids = 0
    for t in lib.tracks.values():
        if t.beatgrid.is_dynamic:
            dynamic_grids += 1
        for c in t.cues:
            if c.cue_type == CueType.LOOP or c.is_loop:
                loops += 1
            elif c.cue_type == CueType.MEMORY_CUE:
                memory_cues += 1
            elif c.cue_type == CueType.HOT_CUE:
                hot_cues += 1
    playlists = [{"path": p, "tracks": len(node.track_ids)} for p, node in lib.root_playlist.iter_playlists()]
    return {
        "source_format": lib.source_format.value,
        "source_path": lib.source_path,
        "tracks": len(lib.tracks),
        "playlists": playlists,
        "hot_cues": hot_cues,
        "memory_cues": memory_cues,
        "loops": loops,
        "dynamic_beatgrids": dynamic_grids,
        "warnings": list(lib.warnings),
    }


def _cmd_detect(args: argparse.Namespace) -> int:
    detected = detect_all_sources()
    if args.json:
        print(json.dumps({k.value: v for k, v in detected.items()}, indent=2))
        return 0
    print("Detected DJ libraries:")
    for fmt, paths in detected.items():
        if paths:
            for p in paths:
                print(f"  [{fmt.value}] {p}")
        else:
            print(f"  [{fmt.value}] (none detected)")
    return 0


def _cmd_inspect(args: argparse.Namespace) -> int:
    fmt = _parse_format(args.format)
    adapter = get_adapter(fmt)
    lib = adapter.read(args.path)
    summary = _summarize_library(lib)
    if args.json:
        print(json.dumps(summary, indent=2))
        return 0
    print(f"Format:            {summary['source_format']}")
    print(f"Source Path:       {summary['source_path']}")
    print(f"Tracks:            {summary['tracks']}")
    print(f"Hot Cues:          {summary['hot_cues']}")
    print(f"Memory Cues:       {summary['memory_cues']}")
    print(f"Loops:             {summary['loops']}")
    print(f"Dynamic Beatgrids: {summary['dynamic_beatgrids']}")
    print(f"Playlists ({len(summary['playlists'])}):")
    for pl in summary["playlists"]:
        print(f"  - {pl['path']} ({pl['tracks']} tracks)")
    if summary["warnings"]:
        print("Warnings:")
        for w in summary["warnings"]:
            print(f"  ! {w}")
    return 0


def _build_conversion_options(args: argparse.Namespace) -> ConversionOptions:
    remaps = [_parse_remap_spec(r) for r in (args.remap or [])]
    return ConversionOptions(
        selected_playlists=args.playlist if args.playlist else None,
        incremental_merge=not args.no_merge,
        include_hot_cues=not args.no_hot_cues,
        include_memory_cues=not args.no_memory_cues,
        include_loops=not args.no_loops,
        include_beatgrids=not args.no_beatgrids,
        include_colors=not args.no_colors,
        include_ratings_plays=not args.no_ratings,
        include_playlists=not args.no_playlists,
        key_format=args.key_format,
        enrich_mixed_in_key=args.mik,
        mik_override_key=args.mik_override_key,
        cue_offset_ms=args.cue_offset_ms,
        path_remaps=remaps,
        create_backup=not args.no_backup,
        backup_dir=args.backup_dir,
        dry_run=args.dry_run,
        bundle_audio_in_archive=getattr(args, "bundle_audio", False),
        normalization_mode=NormalizationMode(getattr(args, "normalize", "off")),
        target_lufs=float(getattr(args, "target_lufs", -9.0)),
        true_peak_dbtp=float(getattr(args, "true_peak", -1.0)),
        write_replaygain_tags=bool(getattr(args, "write_replaygain_tags", False)),
        normalized_audio_dir=getattr(args, "normalize_audio_dir", None),
    )


def _output_report(report, args: argparse.Namespace) -> int:
    if getattr(args, "report_json", None):
        Path(args.report_json).write_text(
            json.dumps(report.to_dict(), indent=2), encoding="utf-8"
        )
    if getattr(args, "report_md", None):
        Path(args.report_md).write_text(report.to_markdown(), encoding="utf-8")

    if getattr(args, "json", False):
        print(json.dumps(report.to_dict(), indent=2))
    else:
        print(report.to_markdown())

    return 0 if all(r.success for r in report.results) else 1


def _cmd_convert(args: argparse.Namespace) -> int:
    if not args.demo and (not args.source_format or not args.source):
        print("Error: --from and --source are required unless --demo is passed.", file=sys.stderr)
        return 2
    targets = [_parse_target_spec(spec, args.out_dir) for spec in args.to]
    options = _build_conversion_options(args)
    engine = ConversionEngine()
    if args.demo:
        lib = create_demo_library()
        report = engine.convert_library(lib, targets, options)
    else:
        src_fmt = _parse_format(args.source_format)
        report = engine.convert(src_fmt, args.source, targets, options)
    return _output_report(report, args)


def _cmd_demo(args: argparse.Namespace) -> int:
    lib = create_demo_library()
    if not args.to:
        summary = _summarize_library(lib)
        if args.json:
            print(json.dumps(summary, indent=2))
        else:
            print(f"Demo Library: {summary['tracks']} tracks, {len(summary['playlists'])} playlists")
            print(f"Dynamic beatgrids: {summary['dynamic_beatgrids']}, Hot cues: {summary['hot_cues']}, Loops: {summary['loops']}")
            for pl in summary["playlists"]:
                print(f"  - {pl['path']} ({pl['tracks']} tracks)")
        return 0
    targets = [_parse_target_spec(spec, args.out_dir) for spec in args.to]
    options = ConversionOptions(
        key_format=args.key_format,
        dry_run=args.dry_run,
        create_backup=not args.no_backup,
        backup_dir=args.backup_dir,
    )
    report = ConversionEngine().convert_library(lib, targets, options)
    return _output_report(report, args)


def _cmd_backups(args: argparse.Namespace) -> int:
    mgr = BackupManager(args.backup_dir)
    entries = mgr.list_backups()
    if args.json:
        print(
            json.dumps(
                [
                    {
                        "backup_id": e.backup_id,
                        "backup_path": e.backup_path,
                        "original_path": e.original_path,
                        "format_name": e.format_name,
                        "created_at": e.created_at,
                        "is_directory": e.is_directory,
                        "size_bytes": e.size_bytes,
                    }
                    for e in entries
                ],
                indent=2,
            )
        )
        return 0
    if not entries:
        print(f"No backups found in {mgr.backup_root}")
        return 0
    print(f"Backups in {mgr.backup_root}:")
    for e in entries:
        kind = "DIR" if e.is_directory else "FILE"
        print(f"  - [{e.created_at}] ({e.format_name or kind}) {e.original_path} -> {e.backup_path}")
    return 0


def _cmd_restore(args: argparse.Namespace) -> int:
    mgr = BackupManager(args.backup_dir)
    restored = mgr.restore_backup(args.backup_path, restore_to=args.to)
    print(f"Restored backup to: {restored}")
    return 0


def _cmd_gui(args: argparse.Namespace) -> int:
    from djcu2.gui.main_window import launch_gui

    return int(launch_gui() or 0)


def _print_usb_drive_info(info) -> None:
    free_gb = info.free_bytes / (1024.0**3)
    total_gb = info.total_bytes / (1024.0**3)
    print(f"Drive:         {info.root_path}")
    print(f"  Label:       {info.label or '(Unlabeled)'}")
    print(f"  Filesystem:  {info.filesystem or 'Unknown'} ({info.drive_type})")
    print(f"  Capacity:    {free_gb:.2f} GB free / {total_gb:.2f} GB total")
    print(f"  Rekordbox:   {'Yes' if info.has_rekordbox else 'No'}" + (f" ({info.rekordbox_pdb_path})" if info.rekordbox_pdb_path else ""))
    print(f"  Engine DJ:   {'Yes' if info.has_engine_dj else 'No'}" + (f" ({info.engine_db_path})" if info.engine_db_path else ""))
    for w in info.warnings:
        print(f"  ! WARNING: {w}")


def _cmd_usb_drives(args: argparse.Namespace) -> int:
    drives = detect_usb_drives()
    if args.json:
        print(json.dumps([asdict(d) for d in drives], indent=2))
        return 0
    if not drives:
        print("No removable USB drives detected.")
        return 0
    for d in drives:
        _print_usb_drive_info(d)
    return 0


def _cmd_usb_inspect(args: argparse.Namespace) -> int:
    info = inspect_usb_target(args.path)
    if args.json:
        print(json.dumps(asdict(info), indent=2))
        return 0
    _print_usb_drive_info(info)
    return 0


def _cmd_usb_sync(args: argparse.Namespace) -> int:
    usb_root = args.usb_opt or args.usb_root_pos
    if not usb_root:
        print("Error: USB root path is required (pass positional path or --usb PATH).", file=sys.stderr)
        return 2

    mode = DualUSBSyncMode(args.mode)
    source_lib = None
    source_fmt: Optional[FormatId] = None
    source_path: Optional[str] = None

    if mode == DualUSBSyncMode.DUAL_FROM_SOURCE:
        if args.demo:
            source_lib = create_demo_library()
        elif args.source_format and args.source:
            source_fmt = _parse_format(args.source_format)
            source_path = args.source
        else:
            print(
                "Error: --from and --source (or --demo) are required when --mode is dual_from_source.",
                file=sys.stderr,
            )
            return 2

    conv_opts = _build_conversion_options(args)
    usb_opts = DualUSBOptions(
        mode=mode,
        audio_subdir=args.audio_subdir,
        copy_audio_files=not args.no_copy_audio,
        verify_audio_hash=args.verify_hash,
        conversion_options=conv_opts,
    )
    report = DualUSBSyncEngine().sync(
        usb_root=usb_root,
        options=usb_opts,
        source_library=source_lib,
        source_format=source_fmt,
        source_path=source_path,
    )
    if getattr(args, "report_json", None):
        Path(args.report_json).write_text(
            json.dumps(report.to_dict(), indent=2), encoding="utf-8"
        )
    if getattr(args, "report_md", None):
        Path(args.report_md).write_text(report.to_markdown(), encoding="utf-8")

    if args.json:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        print(report.to_markdown())
    return 0 if report.success else 1


def _add_common_conversion_flags(p: argparse.ArgumentParser) -> None:
    p.add_argument("--playlist", action="append", default=None, help="Select playlist path (repeatable)")
    p.add_argument("--no-merge", action="store_true", help="Overwrite target instead of incremental merge")
    p.add_argument("--no-hot-cues", action="store_true")
    p.add_argument("--no-memory-cues", action="store_true")
    p.add_argument("--no-loops", action="store_true")
    p.add_argument("--no-beatgrids", action="store_true")
    p.add_argument("--no-colors", action="store_true")
    p.add_argument("--no-ratings", action="store_true")
    p.add_argument("--no-playlists", action="store_true")
    p.add_argument("--key-format", default="camelot", choices=["camelot", "open_key", "musical", "keep"])
    p.add_argument("--mik", action="store_true", help="Enrich tracks with Mixed In Key tags via mutagen")
    p.add_argument("--mik-override-key", action="store_true")
    p.add_argument("--cue-offset-ms", type=float, default=0.0)
    p.add_argument("--remap", action="append", default=None, help="Path prefix remap SRC=DST")
    p.add_argument("--no-backup", action="store_true")
    p.add_argument("--backup-dir", default=None)
    p.add_argument(
        "--normalize",
        default=NormalizationMode.OFF.value,
        choices=[m.value for m in NormalizationMode],
        help="Volume normalization mode (default: off)",
    )
    p.add_argument(
        "--target-lufs",
        type=float,
        default=-9.0,
        help="Target integrated loudness in LUFS (default: -9.0)",
    )
    p.add_argument(
        "--true-peak",
        type=float,
        default=-1.0,
        help="True peak ceiling in dBTP (default: -1.0)",
    )
    p.add_argument(
        "--write-replaygain-tags",
        action="store_true",
        help="Write ReplayGain 2.0 & DJCU2 loudness tags into audio files",
    )
    p.add_argument(
        "--normalize-audio-dir",
        default=None,
        help="Output directory for normalized audio copies (never modifies source originals)",
    )
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--report-json", default=None)
    p.add_argument("--report-md", default=None)
    p.add_argument("--json", action="store_true")


def _add_conversion_flags(p: argparse.ArgumentParser) -> None:
    p.add_argument("--to", action="append", required=True, help="Target spec FORMAT=PATH or FORMAT")
    p.add_argument("--out-dir", default=None, help="Base output directory when target path is omitted")
    _add_common_conversion_flags(p)
    p.add_argument("--bundle-audio", action="store_true")


def build_parser() -> argparse.ArgumentParser:
    """Build the top-level CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="djcu2",
        description="DJCU2-Win: Multi-format DJ library converter for Windows",
    )
    parser.add_argument("--version", action="version", version=f"DJCU2-Win {__version__}")
    sub = parser.add_subparsers(dest="command")

    p_detect = sub.add_parser("detect", help="Auto-detect installed DJ libraries on Windows")
    p_detect.add_argument("--json", action="store_true")
    p_detect.set_defaults(func=_cmd_detect)

    p_inspect = sub.add_parser("inspect", help="Inspect a DJ library source read-only")
    p_inspect.add_argument("format", help="Source format ID (e.g. rekordbox_xml, traktor_nml, serato)")
    p_inspect.add_argument("path", help="Path to source file or folder")
    p_inspect.add_argument("--json", action="store_true")
    p_inspect.set_defaults(func=_cmd_inspect)

    p_convert = sub.add_parser("convert", help="Convert a DJ library into one or more target formats")
    p_convert.add_argument("--from", dest="source_format", default=None, help="Source format ID")
    p_convert.add_argument("--source", default=None, help="Source file or directory path")
    p_convert.add_argument("--demo", action="store_true", help="Use built-in 12-track demo library as source")
    _add_conversion_flags(p_convert)
    p_convert.set_defaults(func=_cmd_convert)

    p_demo = sub.add_parser("demo", help="Inspect or export the built-in 12-track demo library")
    p_demo.add_argument("--to", action="append", default=None, help="Target spec FORMAT=PATH or FORMAT")
    p_demo.add_argument("--out-dir", default=None)
    p_demo.add_argument("--key-format", default="camelot", choices=["camelot", "open_key", "musical", "keep"])
    p_demo.add_argument("--no-backup", action="store_true")
    p_demo.add_argument("--backup-dir", default=None)
    p_demo.add_argument("--dry-run", action="store_true")
    p_demo.add_argument("--json", action="store_true")
    p_demo.set_defaults(func=_cmd_demo)

    p_backups = sub.add_parser("backups", help="List timestamped target backups")
    p_backups.add_argument("--backup-dir", default=None)
    p_backups.add_argument("--json", action="store_true")
    p_backups.set_defaults(func=_cmd_backups)

    p_restore = sub.add_parser("restore", help="Restore a timestamped backup")
    p_restore.add_argument("backup_path", help="Backup snapshot directory path")
    p_restore.add_argument("--to", default=None, help="Optional alternate destination path")
    p_restore.add_argument("--backup-dir", default=None)
    p_restore.set_defaults(func=_cmd_restore)

    p_gui = sub.add_parser("gui", help="Launch the PySide6 desktop GUI")
    p_gui.set_defaults(func=_cmd_gui)

    p_usb = sub.add_parser("usb", help="Inspect removable USB drives and sync dual Rekordbox + Engine DJ USBs")
    usb_sub = p_usb.add_subparsers(dest="usb_command")

    p_usb_drives = usb_sub.add_parser("drives", help="Detect mounted removable USB drives")
    p_usb_drives.add_argument("--json", action="store_true")
    p_usb_drives.set_defaults(func=_cmd_usb_drives)

    p_usb_inspect = usb_sub.add_parser("inspect", help="Inspect a USB drive or directory for DJ databases")
    p_usb_inspect.add_argument("path", help="USB drive root or directory path")
    p_usb_inspect.add_argument("--json", action="store_true")
    p_usb_inspect.set_defaults(func=_cmd_usb_inspect)

    p_usb_sync = usb_sub.add_parser("sync", help="Build or update a single-copy Dual Rekordbox + Engine DJ USB")
    p_usb_sync.add_argument("usb_root_pos", nargs="?", default=None, help="Target USB root directory (e.g. E:\\)")
    p_usb_sync.add_argument("--usb", dest="usb_opt", default=None, help="Target USB root directory (alternative to positional)")
    p_usb_sync.add_argument(
        "--mode",
        default=DualUSBSyncMode.DUAL_FROM_SOURCE.value,
        choices=[m.value for m in DualUSBSyncMode],
        help="Dual USB sync workflow mode",
    )
    p_usb_sync.add_argument("--from", dest="source_format", default=None, help="Source format ID (for dual_from_source)")
    p_usb_sync.add_argument("--source", default=None, help="Source library path (for dual_from_source)")
    p_usb_sync.add_argument("--demo", action="store_true", help="Use built-in 12-track demo library as source")
    p_usb_sync.add_argument("--audio-subdir", default="Contents", help="Shared audio subfolder on USB (default: Contents)")
    p_usb_sync.add_argument("--no-copy-audio", action="store_true", help="Skip copying external audio files to USB")
    p_usb_sync.add_argument("--verify-hash", action="store_true", help="Verify SHA-256 hash when checking existing USB audio")
    _add_common_conversion_flags(p_usb_sync)
    p_usb_sync.set_defaults(func=_cmd_usb_sync)

    return parser


def main(argv: Optional[list[str]] = None) -> int:
    """CLI entry point."""
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "command", None):
        return _cmd_gui(args)
    if args.command == "usb" and not getattr(args, "usb_command", None):
        parser.parse_args(["usb", "--help"])
        return 2
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
