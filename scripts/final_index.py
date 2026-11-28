"""Index every photo/video in several backup sources (read-only).

usage: python -X utf8 scripts/final_index.py OUT.jsonl LABEL=PATH [LABEL=PATH ...] [--workers N]

Resumes: files already in OUT.jsonl are not read again. Use few workers
(1-2) for a spinning USB disk, where parallel reads only add seeking.

One JSON line per media file: source label, path, size, quick fingerprint,
has_sidecar, and the ExifTool fields used to spot the same photo saved
with different bytes (date taken + sub-seconds, camera, dimensions,
duration). Sources are listed in priority order (first = preferred keeper).
"""
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import core  # noqa: E402

# 'fast2' becomes -fast2: stop after the metadata instead of reading each JPEG to its
# end looking for trailers — no difference on an SSD, many times faster on a USB stick.
TAGS = ('fast2', 'DateTimeOriginal', 'SubSecTimeOriginal', 'CreateDate', 'Model', 'ImageWidth',
        'ImageHeight', 'Duration#')
CHUNK = 200


def main() -> int:
    core.safe_console()
    argv = sys.argv[1:]
    workers = 6
    if '--workers' in argv:
        i = argv.index('--workers')
        workers = int(argv[i + 1])
        del argv[i:i + 2]
    out = Path(argv[0])
    sources = [a.split('=', 1) for a in argv[1:]]
    done_paths = set()
    if out.exists():
        for line in open(out, encoding='utf-8'):
            try:
                done_paths.add(json.loads(line)['path'])
            except (ValueError, KeyError):
                pass
    files = []
    for prio, (label, root) in enumerate(sources):
        found = core.iter_media(Path(root))
        print(f'{label}: {len(found):,} media files in {root}', flush=True)
        files.extend((prio, label, root, p) for p in found if str(p) not in done_paths)
    if done_paths:
        print(f'resuming: {len(done_paths):,} already indexed, {len(files):,} to go', flush=True)
    local = threading.local()
    index = core.SidecarIndex()
    done = [0]
    lock = threading.Lock()
    t0 = time.monotonic()

    def work(chunk):
        et = getattr(local, 'et', None)
        if et is None:
            et = local.et = core.ExifTool()
        try:
            tags = et.read_tags([f[3] for f in chunk], TAGS)
        except core.ExifToolError:
            tags = {}
        rows = []
        for prio, label, root, p in chunk:
            t = tags.get(core._norm_key(p), {})
            try:
                size = os.path.getsize(core._fs(p))
                fp = core.quick_fingerprint(p)
            except OSError as e:
                rows.append({'src': label, 'prio': prio, 'path': str(p), 'error': str(e)})
                continue
            rows.append({
                'src': label, 'prio': prio, 'root': root, 'path': str(p), 'size': size, 'fp': fp,
                'sidecar': index.find(p) is not None,
                'dto': str(t.get('DateTimeOriginal') or ''), 'subsec': str(t.get('SubSecTimeOriginal') or ''),
                'cdate': str(t.get('CreateDate') or ''), 'model': str(t.get('Model') or '').strip(),
                'w': t.get('ImageWidth') or 0, 'h': t.get('ImageHeight') or 0,
                'dur': t.get('Duration') or 0,
            })
        with lock:
            done[0] += len(chunk)
            if done[0] % 5000 < CHUNK:
                rate = done[0] / max(time.monotonic() - t0, 1)
                print(f'  {done[0]:,}/{len(files):,}  {rate:.0f} files/s', flush=True)
        return rows

    chunks = [files[i:i + CHUNK] for i in range(0, len(files), CHUNK)]
    with open(out, 'a', encoding='utf-8') as f, ThreadPoolExecutor(max_workers=workers) as pool:
        for rows in pool.map(work, chunks):
            for r in rows:
                f.write(json.dumps(r, ensure_ascii=False) + '\n')
    print(f'indexed {len(files):,} files in {time.monotonic() - t0:.0f}s -> {out}', flush=True)
    return 0


if __name__ == '__main__':
    sys.exit(main())
