"""A second copy is independent, including when the original repository is gone."""
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

mirror = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'nix/parts/backup-mirror.py'))


class Mirror(unittest.TestCase):
    def test_no_missing_or_shared_drive(self):
        dest = mirror['destination']
        with tempfile.TemporaryDirectory() as tmp:
            disk = Path(tmp).resolve()
            with self.assertRaisesRegex(ValueError, 'not mounted'):
                dest(disk, [])
            with mock.patch.object(Path, 'is_mount', return_value=True), mock.patch.dict(
                    dest.__globals__, disks=lambda p: {'system'} if p == '/' else {'backup'}):
                with self.assertRaisesRegex(ValueError, 'separate physical drive'):
                    dest(disk, ['/data'])
                self.assertFalse((disk / 'treehouse-mirror').exists())
                (disk / 'treehouse-mirror').symlink_to(tmp)
                with self.assertRaisesRegex(ValueError, 'protected directory'):
                    dest(disk, [])

    @unittest.skipUnless(shutil.which('restic'), 'needs restic')
    def test_independent_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            repo = d / 'source'
            env = dict(os.environ, RESTIC_REPOSITORY=str(repo), RESTIC_PASSWORD='test-only', RESTIC_CACHE_DIR=tmp + '/cache')

            def restic(*cmd):
                return subprocess.check_output(['restic', *cmd], env=env, text=True)

            restic('init')
            data = d / 'document'
            data.write_text('saved')
            restic('backup', '--tag', 'hourly', '--host', 'oakbox', str(data))
            with mock.patch.dict(os.environ, CACHE_DIRECTORY=tmp + '/mirror-cache'):
                for _ in range(2):
                    mirror['copy_latest'](str(repo), 'test-only', 'oakbox', d)
                # another folder is backed up from now on: the copy still follows the newest snapshot
                data.write_text('changed')
                more = d / 'more'
                more.mkdir()
                restic('backup', '--tag', 'hourly', '--host', 'oakbox', str(data), str(more))
                mirror['copy_latest'](str(repo), 'test-only', 'oakbox', d)
            repo.rename(d / 'offline')
            env['RESTIC_REPOSITORY'] = tmp + '/oakbox'
            self.assertEqual(restic('dump', 'latest', str(data)), 'changed')
            self.assertEqual(restic('snapshots', '--json').count('"short_id"'), 2)

    @unittest.skipUnless(shutil.which('restic'), 'needs restic')
    def test_old_copies_go_only_when_the_original_let_them_go_too(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, CACHE_DIRECTORY=tmp + '/mirror-cache'):
            d, folder = Path(tmp), Path(tmp) / 'mirror'
            folder.mkdir()
            repo, data = d / 'source', d / 'document'

            def restic(where, *cmd):
                env = dict(os.environ, RESTIC_REPOSITORY=str(where), RESTIC_PASSWORD='test-only', RESTIC_CACHE_DIR=tmp + '/cache')
                return subprocess.check_output(['restic', *cmd], env=env, text=True)

            def ids(where):
                return [s['short_id'] for s in json.loads(restic(where, 'snapshots', '--json'))]
            restic(repo, 'init')
            # three on one old day, one of today: the policy keeps the last one of that day, and always the very first
            for text, when in (('a', '2026-01-05 05:00:00'), ('m', '2026-01-05 12:00:00'), ('b', '2026-01-05 17:00:00'), ('c', None)):
                data.write_text(text)
                restic(repo, 'backup', '--tag', 'hourly', '--host', 'oakbox', *(['--time', when] if when else []), str(data))
                mirror['copy_latest'](str(repo), 'test-only', 'oakbox', folder)
            copy = folder / 'oakbox'

            def tidy(source=repo):
                return mirror['tidy'](str(source), 'test-only', 'oakbox', folder, 7)
            self.assertEqual((tidy(), len(ids(copy))), (0, 4))                # the original still has all of them
            restic(repo, 'forget', *ids(repo)[:2])
            self.assertEqual((tidy(), len(ids(copy))), (1, 3))                # the first one stays here: this policy wants it
            restic(copy, 'check')
            self.assertEqual(restic(copy, 'dump', 'latest', str(data)), 'c')
            other = d / 'other'                                               # the original was lost and started again
            restic(other, 'init')
            data.write_text('new')
            restic(other, 'backup', '--tag', 'hourly', '--host', 'oakbox', str(data))
            self.assertEqual((tidy(other), len(ids(copy))), (0, 3))
            rule = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'lib/sharedbox-backup'))['newest_only']

            def newest():
                return mirror['tidy'](str(repo), 'test-only', 'oakbox', folder, 7, rule)
            self.assertEqual(newest(), 1)                                     # what the original still has stays here too
            restic(repo, 'forget', *ids(repo)[:-1])
            self.assertEqual((newest(), len(ids(copy))), (1, 1))
            self.assertEqual(restic(copy, 'dump', 'latest', str(data)), 'c')
