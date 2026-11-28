"""Pick one keeper per photo across all indexed sources.

usage: python -X utf8 scripts/final_plan.py INDEX.jsonl[,MORE.jsonl] OUT_DIR [--order a,b,c]

--order gives the source priority by label when the index was built in
several parts (each part numbers its own sources from 0).

Groups:
  exact  same quick fingerprint, confirmed by a full hash
  same   same photo saved with different bytes (an already-processed copy,
         a re-download): same date taken incl. sub-seconds, camera and
         dimensions (+ the file-name stem when there are no sub-seconds,
         so camera bursts within one second stay separate). Videos: same
         creation time, duration and dimensions. "-edited" versions are
         never merged with their original.
Keeper: has a Takeout sidecar > earlier source in the index > bigger file.
Writes OUT_DIR/skip-<source>.txt (paths the processor must skip) and
OUT_DIR/plan.json (summary + every merged group).
"""
import json
import os
import re
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import core  # noqa: E402

_EDITED = re.compile(r'-(edited|bearbeitet|modifié|editado|編集済み)$', re.I)
_SUFFIX = re.compile(r'(\(\d+\)|_\d{1,3}|~\d+)$')


def stem_key(path: str) -> str:
    stem = os.path.splitext(os.path.basename(path))[0]
    stem = re.sub(r'\.mp$', '', stem, flags=re.I)          # PXL_x.MP.jpg → PXL_x
    return _SUFFIX.sub('', stem).lower()


def same_key(r: dict):
    edited = bool(_EDITED.search(os.path.splitext(os.path.basename(r['path']))[0]))
    is_video = os.path.splitext(r['path'])[1].lower() in core.VIDEO_EXTS
    if is_video:
        when = r.get('cdate', '')
        if not when or when.startswith('0000') or not r.get('dur'):
            return None
        return ('v', when, round(float(r['dur']), 1), r.get('w'), r.get('h'), edited)
    when = r.get('dto', '')
    if not when or when.startswith('0000') or not r.get('model'):
        return None
    dims = tuple(sorted((int(r.get('w') or 0), int(r.get('h') or 0))))
    sub = r.get('subsec', '')
    return ('p', when, sub, r['model'], dims, edited, '' if sub else stem_key(r['path']))


def main() -> int:
    core.safe_console()
    args = [a for a in sys.argv[1:]]
    order = []
    if '--order' in args:
        i = args.index('--order')
        order = args[i + 1].split(',')
        del args[i:i + 2]
    rows = []
    for part in args[0].split(','):
        rows.extend(json.loads(line) for line in open(part, encoding='utf-8') if line.strip())
    rows = [r for r in rows if 'fp' in r]
    seen_paths = set()
    rows = [r for r in rows if not (r['path'] in seen_paths or seen_paths.add(r['path']))]
    for r in rows:
        if order:
            r['prio'] = order.index(r['src']) if r['src'] in order else len(order)
    out = Path(args[1])
    out.mkdir(parents=True, exist_ok=True)

    parent = list(range(len(rows)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    by_fp = defaultdict(list)
    by_same = defaultdict(list)
    for i, r in enumerate(rows):
        by_fp[r['fp']].append(i)
        k = same_key(r)
        if k is not None:
            by_same[k].append(i)
    exact_links = same_links = 0
    for idx in by_fp.values():
        if len(idx) < 2:
            continue
        hashes = {}
        gone = []
        for i in idx:
            try:
                h = core.full_hash(Path(rows[i]['path']))
            except OSError:
                gone.append(i)       # file no longer there (e.g. staging already cleaned up)
                continue
            if h in hashes:
                union(hashes[h], i)
                exact_links += 1
            else:
                hashes[h] = i
        # A file that is gone can't be re-hashed; its indexed fingerprint (exact size + first
        # and last 64 KB) is then the identity, as long as it is unambiguous.
        if gone and len(hashes) <= 1:
            anchor = next(iter(hashes.values()), gone[0])
            for i in gone:
                if find(i) != find(anchor):
                    union(anchor, i)
                    exact_links += 1
    for idx in by_same.values():
        for i in idx[1:]:
            if find(i) != find(idx[0]):
                same_links += 1
            union(idx[0], i)

    groups = defaultdict(list)
    for i in range(len(rows)):
        groups[find(i)].append(i)
    skip = defaultdict(list)
    merged = []
    keep_bytes = 0
    keep_by_src = defaultdict(int)
    for idx in groups.values():
        idx.sort(key=lambda i: (not rows[i]['sidecar'], rows[i]['prio'], -rows[i]['size']))
        k = rows[idx[0]]
        keep_bytes += k['size']
        keep_by_src[k['src']] += 1
        for i in idx[1:]:
            skip[rows[i]['src']].append(rows[i]['path'])
        if len(idx) > 1:
            merged.append({'keep': k['path'], 'drop': [rows[i]['path'] for i in idx[1:]]})
    for src in {r['src'] for r in rows}:
        (out / f'skip-{src}.txt').write_text('\n'.join(skip.get(src, [])), encoding='utf-8')
    summary = {
        'files': len(rows), 'unique': len(groups), 'duplicates': len(rows) - len(groups),
        'exact_links': exact_links, 'same_photo_links': same_links,
        'keep_gb': round(keep_bytes / 1e9, 1),
        'keep_by_source': dict(keep_by_src),
        'skip_by_source': {s: len(v) for s, v in skip.items()},
    }
    (out / 'plan.json').write_text(json.dumps({'summary': summary, 'groups': merged}, indent=1,
                                              ensure_ascii=False), encoding='utf-8')
    print(json.dumps(summary, indent=1, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    sys.exit(main())
