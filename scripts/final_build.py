"""Build one merged, de-duplicated library from several sources.

usage: python -X utf8 scripts/final_build.py PLAN_DIR DEST LABEL=PATH [LABEL=PATH ...] [--dry-run] [--workers N]

Runs the normal Takeout processor (sidecar dates/GPS/captions restored,
YYYY/Month/Month_DD layout, no-date/ and error/ fallbacks) once per
source, in the given order, skipping every path listed in
PLAN_DIR/skip-<LABEL>.txt (written by final_plan.py). Sources are only
read, never changed.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import core  # noqa: E402


def main() -> int:
    core.safe_console()
    args = [a for a in sys.argv[1:] if a != '--dry-run']
    dry = '--dry-run' in sys.argv
    workers = 0
    if '--workers' in args:
        i = args.index('--workers')
        workers = int(args[i + 1])
        del args[i:i + 2]
    plan, dest = Path(args[0]), args[1]
    totals = {}
    ok_all = True
    for spec in args[2:]:
        label, src = spec.split('=', 1)
        skip_file = plan / f'skip-{label}.txt'
        skip = frozenset(x for x in skip_file.read_text(encoding='utf-8').splitlines() if x) \
            if skip_file.exists() else frozenset()
        print(f'\n=== {label}: {src}  (skipping {len(skip):,} duplicates)', flush=True)

        def log(level, text):
            if level != 'file':
                print(text, flush=True)

        job = core.Processor(src, dest, skip_files=skip, on_log=log, workers=workers,
                             options=core.ProcessOptions(output_mode='date', dry_run=dry))
        ok = job.run()
        ok_all = ok_all and ok
        totals[label] = {k: v for k, v in vars(job.stats).items() if v}
        if job.fatal:
            print(f'STOPPED: {job.fatal}', flush=True)
            break
    print('\n=== totals')
    for label, t in totals.items():
        print(f'  {label}: {t}')
    return 0 if ok_all else 1


if __name__ == '__main__':
    sys.exit(main())
