#!/usr/bin/env python3
"""
Photos Backup Fix — command-line interface (same engine as the web UI).

  python cli.py takeout   SRC DST [--dry-run] [--layout date|date_numeric|preserve|flat] ...
  python cli.py sort      SRC DST [--dry-run] ...          (sort by filename date)
  python cli.py fix-dates DRIVE   [--dry-run]              (stamp missing dates in place)
  python cli.py rename    DRIVE   [--dry-run]              (01/15 → January/January_15)
  python cli.py dupes     FOLDER [FOLDER2] [--move]        (find identical files)
  python cli.py unpack    DOWNLOADS DEST                   (unpack Takeout .zip/.tgz files)
  python cli.py analyze   FOLDER                           (what is in here / what to do next)
  python cli.py album-sync    LIBRARY EXPORT... [--camera "Pixel 8a"] [--name-prefix PXL_] ...
                                                           (new files from a shared album → LIBRARY/new/<run>/)
  python cli.py immich-upload LIBRARY FOLDER --album NAME  (upload a run folder into an Immich album)
  python cli.py album-mark    LIBRARY FOLDER amazon|immich (record a manual upload, e.g. Amazon Photos)

Exit codes: 0 = success, 1 = could not run / stopped, 2 = finished with errors.
"""

from __future__ import annotations

import argparse
import os
import signal
import sys
import time

from pathlib import Path

from core import __version__ as core_version
from core import (OUTPUT_MODES, SYNC_TARGETS, AlbumSync, ArchiveExtractor, DriveFixer,
                  DuplicateFinder, FolderRenamer, ImmichUpload, ProcessOptions, Processor,
                  SyncOptions, _fmt_size, analyze_folder, find_archives, mark_uploaded, safe_console)


def _printer(verbose: bool):
    def log(level: str, text: str) -> None:
        if level == 'file' and not verbose:
            return
        stream = sys.stderr if level == 'error' else sys.stdout
        try:
            print(text, file=stream, flush=True)
        except UnicodeEncodeError:
            print(text.encode('ascii', 'replace').decode(), file=stream, flush=True)
    return log


def _progress():
    last = [0.0]

    def on_progress(cur, total, _name, fps):
        now = time.monotonic()
        if sys.stderr.isatty() and (now - last[0] > 1 or cur == total):
            last[0] = now
            eta = f'  ETA {int((total - cur) / fps)}s' if fps > 0 and total > cur else ''
            print(f'\r  {cur:,}/{total:,} ({cur * 100 // max(total, 1)}%) {fps:.1f} files/s{eta}   ',
                  end='' if cur < total else '\n', file=sys.stderr, flush=True)
    return on_progress


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog='cli.py', description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('-v', '--verbose', action='store_true', help='log every file')
    ap.add_argument('--version', action='version', version='Photos Backup Fix ' + core_version)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument('-v', '--verbose', action='store_true', default=argparse.SUPPRESS,
                        help='log every file')
    sub = ap.add_subparsers(dest='cmd', required=True)

    def copy_opts(p):
        p.add_argument('src')
        p.add_argument('dst')
        p.add_argument('--layout', choices=OUTPUT_MODES, default='date',
                       help='date = 2024/January/January_07 (default), date_numeric = 2024/01/07')
        p.add_argument('--overwrite-dates', action='store_true',
                       help='replace dates already embedded in files (default: keep them)')
        p.add_argument('--no-file-times', action='store_true', help="don't set file modified times")
        p.add_argument('--skip-undated', action='store_true', help="don't copy files with no date")
        p.add_argument('--filename-tz', choices=('local', 'utc'), default='local')
        p.add_argument('--workers', type=int, default=0, help='parallel ExifTool workers (0 = auto)')
        p.add_argument('--only', choices=('photos', 'videos'), help='process only photos or only videos')
        p.add_argument('--from', dest='date_from', metavar='YYYY-MM-DD', default='',
                       help='only files taken on/after this day')
        p.add_argument('--to', dest='date_to', metavar='YYYY-MM-DD', default='',
                       help='only files taken on/before this day')
        p.add_argument('--rename-to-date', action='store_true', help='name files 2024-03-15_14-30-22.jpg')
        p.add_argument('--dry-run', action='store_true')

    p = sub.add_parser('takeout', parents=[common], help='process a Google Takeout export')
    copy_opts(p)
    p.add_argument('--no-gps', action='store_true')
    p.add_argument('--no-extras', action='store_true', help='skip caption/people/favourite tags')
    p = sub.add_parser('sort', parents=[common], help='sort any folder by the dates in filenames')
    copy_opts(p)
    p = sub.add_parser('fix-dates', parents=[common], help='write folder dates into undated files on a drive (in place)')
    p.add_argument('drive')
    p.add_argument('--no-file-times', action='store_true')
    p.add_argument('--filename-tz', choices=('local', 'utc'), default='local')
    p.add_argument('--workers', type=int, default=0)
    p.add_argument('--fix-mismatched', action='store_true',
                   help='also move dates that disagree with their folder to the folder day')
    p.add_argument('--dry-run', action='store_true')
    p = sub.add_parser('rename', parents=[common], help='rename numeric month/day folders to January/January_07')
    p.add_argument('drive')
    p.add_argument('--dry-run', action='store_true')
    p = sub.add_parser('dupes', parents=[common], help='find byte-identical photos/videos')
    p.add_argument('folders', nargs='+')
    p.add_argument('--move', action='store_true', help='move extra copies to _duplicates/')
    p = sub.add_parser('unpack', parents=[common], help='unpack Google Takeout .zip/.tgz downloads')
    p.add_argument('src', help='folder containing the downloaded archives (searched recursively)')
    p.add_argument('dest', help='folder to unpack into')
    p = sub.add_parser('analyze', parents=[common], help="describe a folder and suggest what to do")
    p.add_argument('folder')
    p = sub.add_parser('album-sync', parents=[common],
                       help="copy files never synced before from a shared-album export into LIBRARY/new/<run>/")
    p.add_argument('library', help='folder that keeps the manifest, reports and new/ runs')
    p.add_argument('exports', nargs='+', help='Takeout / "Download all" zip(s) or unpacked folder(s)')
    p.add_argument('--album', default='', help='album name, stored in the manifest')
    p.add_argument('--camera', action='append', default=[], metavar='MODEL',
                   help='keep files whose camera model is MODEL (repeatable), e.g. "Pixel 8a"')
    p.add_argument('--name-prefix', action='append', default=[], metavar='PREFIX',
                   help='also keep files with no camera model whose name starts with PREFIX, e.g. PXL_')
    p.add_argument('--origin', action='append', default=[], metavar='KIND',
                   help='Takeout origin to keep, e.g. fromSharedAlbum (files without a sidecar pass)')
    p.add_argument('--from', dest='date_from', metavar='YYYY-MM-DD', default='')
    p.add_argument('--to', dest='date_to', metavar='YYYY-MM-DD', default='')
    p.add_argument('--only', choices=('photos', 'videos'))
    p.add_argument('--tz', default='', metavar='+09:00',
                   help="offset for times stored as UTC (videos); default: this PC's")
    p.add_argument('--since', default='', metavar='WHEN',
                   help='only files taken after this local time: "YYYY-MM-DD HH:MM", or "last" = the newest '
                        'file in the manifest / --previous folders')
    p.add_argument('--previous', action='append', default=[], metavar='FOLDER',
                   help='earlier backup folder (repeatable): files with the same name count as backed up')
    p.add_argument('--match-names', action='store_true',
                   help='also skip files whose name is already in the manifest')
    p.add_argument('--out', default='', metavar='FOLDER',
                   help='final folder for the files to transfer (default: LIBRARY/new/<date_time>/)')
    p.add_argument('--no-file-times', action='store_true', help="don't set the copies' modified time")
    p.add_argument('--dry-run', action='store_true')
    p = sub.add_parser('immich-upload', parents=[common],
                       help='upload a new/<run>/ folder into an Immich album (needs @immich/cli)')
    p.add_argument('library')
    p.add_argument('folder')
    p.add_argument('--album', default='', help='Immich album (created if missing)')
    p.add_argument('--server', default=os.environ.get('IMMICH_INSTANCE_URL', ''),
                   help='e.g. http://192.168.0.150:2283 (default: $IMMICH_INSTANCE_URL); '
                        'the API key is read from $IMMICH_API_KEY')
    p.add_argument('--no-fix-times', action='store_true',
                   help="don't set the local time of videos in Immich after the upload")
    p.add_argument('--dry-run', action='store_true')
    p = sub.add_parser('album-mark', parents=[common], help='mark a folder as uploaded (e.g. to Amazon Photos)')
    p.add_argument('library')
    p.add_argument('folder')
    p.add_argument('target', choices=SYNC_TARGETS)

    a = ap.parse_args(argv)
    safe_console()
    if a.cmd == 'analyze':
        return _analyze(a.folder)
    if a.cmd == 'album-mark':
        marked, unknown = mark_uploaded(a.library, a.folder, a.target)
        print(f'Marked {marked:,} file(s) as uploaded to {a.target}.'
              + (f' {unknown:,} file(s) are not in the manifest.' if unknown else ''))
        return 0
    cb = dict(on_log=_printer(a.verbose), on_progress=_progress())

    if a.cmd in ('takeout', 'sort'):
        opts = ProcessOptions(
            output_mode=a.layout, use_sidecars=(a.cmd == 'takeout'),
            keep_existing_dates=not a.overwrite_dates, copy_undated=not a.skip_undated,
            write_gps=not getattr(a, 'no_gps', False), write_extras=not getattr(a, 'no_extras', False),
            set_file_times=not a.no_file_times, filename_tz=a.filename_tz, dry_run=a.dry_run,
            kinds=a.only or 'all', date_from=a.date_from, date_to=a.date_to,
            rename_to_date=a.rename_to_date)
        job = Processor(a.src, a.dst, options=opts, workers=a.workers, **cb)
    elif a.cmd == 'fix-dates':
        job = DriveFixer(a.drive, dry_run=a.dry_run, set_file_times=not a.no_file_times,
                         filename_tz=a.filename_tz, fix_mismatched=a.fix_mismatched,
                         workers=a.workers, **cb)
    elif a.cmd == 'rename':
        job = FolderRenamer(a.drive, dry_run=a.dry_run, **cb)
    elif a.cmd == 'unpack':
        archives = find_archives(Path(a.src))
        if not archives:
            print(f'No .zip/.tgz/.tar archives found in {a.src}', file=sys.stderr)
            return 1
        job = ArchiveExtractor([str(x) for x in archives], a.dest, **cb)
    elif a.cmd == 'album-sync':
        opts = SyncOptions(cameras=tuple(a.camera), name_prefixes=tuple(a.name_prefix),
                           origins=tuple(a.origin), date_from=a.date_from, date_to=a.date_to,
                           kinds=a.only or 'all', tz=a.tz, since=a.since, previous=tuple(a.previous),
                           match_names=a.match_names, out_dir=a.out,
                           set_file_times=not a.no_file_times, dry_run=a.dry_run)
        job = AlbumSync(a.exports, a.library, album=a.album, options=opts, **cb)
    elif a.cmd == 'immich-upload':
        if not a.server:
            print('No Immich server: pass --server or set IMMICH_INSTANCE_URL', file=sys.stderr)
            return 1
        job = ImmichUpload(a.folder, a.library, server=a.server, album=a.album,
                           api_key=os.environ.get('IMMICH_API_KEY', ''),
                           fix_times=not a.no_fix_times, dry_run=a.dry_run, **cb)
    else:
        job = DuplicateFinder(a.folders, move=a.move, **cb)

    def on_sigint(_sig, _frm):
        print('\nStopping after files in progress…', file=sys.stderr, flush=True)
        job.stop()
    signal.signal(signal.SIGINT, on_sigint)

    ok = job.run()
    if not ok:
        return 1
    errors = getattr(job.stats, 'errors', 0) + getattr(job.stats, 'meta_failed', 0)
    return 2 if errors else 0


def _analyze(folder: str) -> int:
    if not Path(folder).is_dir():
        print(f'Folder not found: {folder}', file=sys.stderr)
        return 1
    i = analyze_folder(Path(folder))
    print(f'{folder}')
    print(f'  {i["photos"]:,} photos, {i["videos"]:,} videos, {_fmt_size(i["size"])} in {i["folders"]:,} folders'
          + ('  (partial: very large folder)' if i['partial'] else ''))
    facts = [
        (i['archives'], f'{len(i["archives"])} Takeout archive(s) not unpacked yet'),
        (i['sidecars'], f'{i["sidecars"]:,} Google Takeout .json files'),
        (i['dated_media'], f'{i["dated_media"]:,} files in year/month/day folders ({i["legacy_media"]:,} old-style)'),
        (i['name_dated'], f'{i["name_dated"]:,} files with a date in the name'),
        (i['sample_checked'], f'{i["sample_dated"]}/{i["sample_checked"]} sampled files have a date inside'),
        (i['empty'], f'{i["empty"]:,} empty files'),
        (i['other_total'], f'{i["other_total"]:,} other files ({i["other_desc"]})'),
    ]
    for show, text in facts:
        if show:
            print(f'  - {text}')
    print('What to do next:' if i['recommendations'] else 'Nothing to do here.')
    q = f'"{folder}"'
    cmd = {'unpack': f'unpack {q} DEST', 'takeout': f'takeout {q} DEST --dry-run',
           'filename': f'sort {q} DEST --dry-run', 'fixdrive': f'fix-dates {q} --dry-run',
           'rename': f'rename {q} --dry-run', 'dupes': f'dupes {q}'}
    for n, r in enumerate(i['recommendations'], 1):
        print(f'  {n}. {r["title"]}')
        print(f'     {r["why"]}')
        print(f'     python cli.py {cmd[r["tool"]]}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
