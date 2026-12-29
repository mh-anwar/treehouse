"""Copy completed snapshots, never an in-progress repository tree. Run by backup-mirror.nix."""
from datetime import datetime
import json
import os
from pathlib import Path
import runpy
import socket
import stat
import subprocess
import sys


def disks(path):
    """Include every backing disk (including both sides of an array, or the PVs of an LV)."""
    dev = os.stat(path).st_dev
    device = f'/dev/block/{os.major(dev)}:{os.minor(dev)}'
    rows = subprocess.check_output(['lsblk', '-snro', 'TYPE,MAJ:MIN', device], text=True)
    ids = {line.split()[1] for line in rows.splitlines() if line.startswith('disk ')}
    if not ids:
        raise ValueError('cannot identify physical drive')
    return ids


def destination(mount, sources):
    if not mount.is_mount() or mount.resolve() != mount:
        raise ValueError('mirror drive is not mounted')
    backing = disks(mount)
    for p in ['/', *sources]:
        if backing & disks(p):
            raise ValueError('mirror needs a separate physical drive')
    parent = mount / 'treehouse-mirror'
    for path in (mount, parent):
        if path == parent:
            path.mkdir(mode=0o700, exist_ok=True)
        st = path.lstat()
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o022:
            raise ValueError('mirror needs a protected directory')
    return parent


def restic(env, *args):
    # A failed request can include a URL with a password. Keep even stderr out of the journal.
    p = subprocess.run(['restic', *args], env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    if p.returncode:
        raise ValueError(f'restic {args[0]} exited with {p.returncode}')
    return p.stdout


def restic_env(repo, password):
    env = {'PATH': os.environ['PATH'], 'RESTIC_REPOSITORY': str(repo), 'RESTIC_PASSWORD': password}
    if os.environ.get('CACHE_DIRECTORY'):
        env['RESTIC_CACHE_DIR'] = os.environ['CACHE_DIRECTORY']
    else:
        env['RESTIC_NO_CACHE'] = 'true'
    return env


def copy_latest(source, password, host, folder):
    """Use the same recovery password as the original, never a key held only on the mirror."""
    env = restic_env(source, password)
    snaps = json.loads(restic(env, 'snapshots', '--json', '--no-lock', '--host', host, '--tag', 'hourly',
                              '--group-by', '', '--latest', '1'))
    if not snaps:
        return None
    # --latest gives one snapshot per set of backed-up folders, oldest first: once a folder was added, the first is stale
    snap = max(snaps, key=lambda s: datetime.fromisoformat(s['time']))
    dest = folder / host
    if dest.parent != folder or dest.is_symlink() or not host or host in ('.', '..'):
        raise ValueError('invalid mirror directory')
    out = dict(env, RESTIC_FROM_REPOSITORY=source, RESTIC_FROM_PASSWORD=password, RESTIC_REPOSITORY=str(dest))
    if not dest.exists():
        restic(out, 'init', '--copy-chunker-params')
    restic(out, 'copy', '--retry-lock', '5m', snap['id'])
    copies = json.loads(restic(out, 'snapshots', '--json', '--host', host))
    if not any(c.get('original') == snap['id'] or (c.get('tree') == snap['tree'] and c.get('time') == snap['time'])
               for c in copies):
        raise ValueError('snapshot not found after copying')
    return snap['id'][:8]


KEEP = ['--keep-daily', '7', '--keep-weekly', '4', '--keep-monthly', '3']


def room(folder, part):
    fs = os.statvfs(folder)
    return fs.f_bavail >= fs.f_blocks // part


def tidy(source, password, host, folder, days, newest_only=None):
    """While the drive is getting full, or always with newest_only (one backup of each machine, sharedbox-backup's rule): forget old copies, only ones that both this policy and the original let go. A source that was
    emptied or lost takes nothing with it here, and neither do snapshots with made-up dates. Returns how many went."""
    dest = folder / host
    if dest.is_symlink() or not (dest / 'config').exists():
        return 0
    there = json.loads(restic(restic_env(source, password), 'snapshots', '--json', '--no-lock', '--host', host))
    kept = {i for s in there for i in (s['id'], s.get('original')) if i}
    out = restic_env(dest, password)
    here = json.loads(restic(out, 'snapshots', '--json', '--host', host))
    newest = max(here, key=lambda s: datetime.fromisoformat(s['time']), default=None)
    if not newest or newest.get('original') not in kept and newest['id'] not in kept:
        return 0                # not the repository these were copied from
    if newest_only:
        rows = [dict(s, claimed=datetime.fromisoformat(s['time']).timestamp()) for s in here]
        rows.sort(key=lambda s: s['claimed'], reverse=True)
        old = {s['id'] for s in rows} - newest_only(rows)
    else:
        groups = json.loads(restic(out, 'forget', '--dry-run', '--json', '--host', host, '--group-by', '',
                                   '--keep-within', f'{days}d', *KEEP) or '[]')
        old = {s['id'] for g in groups for s in g.get('remove') or []}
    gone = [s['id'] for s in here if s['id'] in old and s['id'] not in kept and s.get('original') not in kept]
    if gone:
        restic(out, 'unlock')
        restic(out, 'forget', '--retry-lock', '5m', '--quiet', *gone)
        restic(out, 'prune', '--retry-lock', '5m', '--quiet')
    return len(gone)


def main(mount):
    bk = runpy.run_path('/usr/lib/sharedbox/sharedbox-backup')
    own = bk['config']()['repo']
    sources = {name: (r['repo'], r['repo_password']) for name, r in bk['machines']().items() if r.get('allowed')}
    if own:
        kind = bk['repo_kind'](own)
        if kind not in ('rest', 'local'):
            raise ValueError('only local and treehouse destinations can be mirrored')
        e = bk['restic_env'](own)
        password = e['RESTIC_PASSWORD'] if kind == 'rest' else Path(e['RESTIC_PASSWORD_FILE']).read_text().strip()
        sources[socket.gethostname()] = (e['RESTIC_REPOSITORY'], password)
    folder = destination(mount, [p for p, _ in sources.values() if p.startswith('/')])
    failed = False
    for name, (repo, password) in sources.items():
        try:
            newest = bk['newest_only'] if bk['keeps_newest']() else None
            if newest or not room(folder, 5):
                n = tidy(repo, password, name, folder, bk['keep_days'](), newest)
                if n:
                    print(f'{name}: {n} old copies removed to make room', flush=True)
            if not room(folder, 10):
                raise ValueError('less than a tenth of the drive free')
            ident = copy_latest(repo, password, name, folder)
            status = f'verified snapshot listing for {ident}' if ident else 'waiting for first hourly snapshot'
            print(f'{name}: {status}', flush=True)
        except (ValueError, OSError) as exc:
            print(f'{name}: {exc}', file=sys.stderr)
            failed = True
    return int(failed)


if __name__ == '__main__':
    sys.exit(main(Path(sys.argv[1])))
