"""Tests for tiered-cache operations: staged HDD wake-up, watermarks, quiet window,
oldest-first eviction, multi-drive auto balancing, and I/O pass optimization."""
import os
from pathlib import Path
import shutil
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import app.engine as engine_module
from app.engine import Engine, MoveError
from app.server import Service


class TieredCacheOpsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.roots = {name: self.base / name for name in ('ssd1', 'drive1', 'drive2', 'drive3')}
        for root in self.roots.values():
            root.mkdir()
        self.service = Service(self.roots, self.base / 'state', False, start_worker=False)
        self.service.save_global_settings({
            'location_roles': {'ssd1': 'cache', 'drive1': 'cold', 'drive2': 'cold', 'drive3': 'unassigned'},
            'margin_gb': 0,
            'wake_concurrency': 1,
            'low_io_priority': True,
        })

    def tearDown(self):
        self.tmp.cleanup()

    def put_folder(self, drive, category, name, size=100, age_seconds=0):
        folder = self.service.engine.folder(drive, category, name)
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / 'file.bin'
        path.write_bytes(b'x' * size)
        if age_seconds:
            ts = time.time() - age_seconds
            os.utime(path, (ts, ts))
        return folder

    def test_wake_concurrency_default_is_sequential_and_configurable(self):
        self.assertEqual(self.service.global_settings()['wake_concurrency'], 1)
        self.assertEqual(self.service.engine.wake_concurrency, 1)

        # Concurrency = 1 must never wake more than 1 drive simultaneously.
        active = 0
        peak = 0
        woken = []
        lock = threading.Lock()
        original = self.service.engine._wake_one

        def tracked_wake(name, progress=None, cancelled=lambda: False):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
                woken.append(name)
            try:
                time.sleep(0.03)
                return original(name, progress=progress, cancelled=cancelled)
            finally:
                with lock:
                    active -= 1

        with patch.object(self.service.engine, '_wake_one', side_effect=tracked_wake):
            self.service.engine.wake_drives()
        self.assertEqual(peak, 1)
        self.assertEqual(set(woken), set(self.roots))

        # Concurrency = 2 runs in bounded parallel waves up to 2.
        self.service.save_global_settings({**self.service.global_settings(), 'wake_concurrency': 2})
        self.assertEqual(self.service.engine.wake_concurrency, 2)
        active = 0
        peak = 0
        woken.clear()
        with patch.object(self.service.engine, '_wake_one', side_effect=tracked_wake):
            self.service.engine.wake_drives()
        self.assertLessEqual(peak, 2)
        self.assertGreaterEqual(peak, 2)
        self.assertEqual(set(woken), set(self.roots))

        # Persists across service restart.
        restarted = Service(self.roots, self.base / 'state', False, start_worker=False)
        self.assertEqual(restarted.global_settings()['wake_concurrency'], 2)
        self.assertEqual(restarted.engine.wake_concurrency, 2)

    def test_wake_cancellation_stops_before_waking_remaining_drives(self):
        self.put_folder('ssd1', 'Movies', 'Film', size=64)
        woken = []
        stop = [False]

        def progress(**event):
            if event['phase'] == 'waking':
                woken.append(event['current'])
                stop[0] = True

        with self.assertRaisesRegex(MoveError, 'Cancelled'):
            self.service.engine.move(
                dict(source='ssd1', target='drive1', category='Movies', name='Film'),
                progress=progress,
                cancelled=lambda: stop[0],
            )
        self.assertEqual(len(woken), 1)
        self.assertTrue(self.service.engine.folder('ssd1', 'Movies', 'Film').exists())

    def test_global_settings_validation_for_wake_and_ioprio(self):
        base = self.service.global_settings()
        for bad in (0, -1, 33, True, '1', 1.5):
            with self.subTest(wake_concurrency=bad):
                with self.assertRaisesRegex(MoveError, 'wake_concurrency'):
                    self.service.save_global_settings({**base, 'wake_concurrency': bad})
        for bad in ('yes', 1, None):
            with self.subTest(low_io_priority=bad):
                with self.assertRaisesRegex(MoveError, 'Low I/O priority'):
                    self.service.save_global_settings({**base, 'low_io_priority': bad})
        saved = self.service.save_global_settings({**base, 'low_io_priority': False, 'wake_concurrency': 3})
        self.assertFalse(saved['low_io_priority'])
        self.assertEqual(saved['wake_concurrency'], 3)

    def test_move_eliminates_redundant_hash_passes(self):
        self.put_folder('ssd1', 'Movies', 'BigMovie', size=128 * 1024)
        calls = []
        original_digest = engine_module.digest

        def counting_digest(path, cancelled=lambda: False):
            calls.append(path)
            return original_digest(path, cancelled)

        phases = []
        with patch('app.engine.digest', side_effect=counting_digest):
            self.service.engine.move(
                dict(source='ssd1', target='drive1', category='Movies', name='BigMovie'),
                progress=lambda **ev: phases.append(ev['phase']),
            )
        # 1 temp destination verification + 1 source pre-unlink + 1 dest pre-unlink = 3 (down from 6).
        self.assertEqual(len(calls), 3)
        self.assertIn('waking', phases)
        self.assertIn('completed', phases)
        self.assertFalse(self.service.engine.folder('ssd1', 'Movies', 'BigMovie').exists())
        self.assertEqual(
            (self.service.engine.folder('drive1', 'Movies', 'BigMovie') / 'file.bin').read_bytes(),
            b'x' * (128 * 1024),
        )

    def test_policy_evicts_oldest_folders_first(self):
        self.put_folder('ssd1', 'Movies', 'Alpha_New', size=100, age_seconds=1 * 86400)
        self.put_folder('ssd1', 'Movies', 'Middle_Mid', size=100, age_seconds=10 * 86400)
        self.put_folder('ssd1', 'Movies', 'Zebra_Old', size=100, age_seconds=30 * 86400)
        self.service.save_settings({
            **self.service.settings(),
            'source': 'ssd1', 'target': 'drive1', 'categories': ['Movies'],
            'age_days': 0, 'margin_gb': 0, 'max_folders': 2,
        })
        preview = self.service.policy()
        self.assertEqual([f['name'] for f in preview['folders']], ['Zebra_Old', 'Middle_Mid'])

    def test_policy_and_batch_balance_across_cold_drives_using_projected_space(self):
        self.put_folder('ssd1', 'Movies', 'First', size=600, age_seconds=20 * 86400)
        self.put_folder('ssd1', 'Movies', 'Second', size=600, age_seconds=10 * 86400)
        self.service.save_settings({
            **self.service.settings(),
            'source': 'ssd1', 'target': 'auto', 'categories': ['Movies'],
            'age_days': 0, 'margin_gb': 0, 'max_folders': 10,
        })
        usage_map = {
            'ssd1': shutil._ntuple_diskusage(10000, 5000, 5000),
            'drive1': shutil._ntuple_diskusage(10000, 9000, 1000),
            'drive2': shutil._ntuple_diskusage(10000, 9100, 900),
            'drive3': shutil._ntuple_diskusage(10000, 0, 10000),
        }

        def fake_usage(path):
            return usage_map[Path(path).name]

        with patch('app.engine.shutil.disk_usage', side_effect=fake_usage), \
                patch('shutil.disk_usage', side_effect=fake_usage):
            preview = self.service.policy()
            self.assertEqual(preview['errors'], [])
            self.assertEqual([(f['name'], f['target']) for f in preview['folders']],
                             [('First', 'drive1'), ('Second', 'drive2')])

            batch = self.service.review_batch([
                dict(source='ssd1', category='Movies', name='First', target='auto'),
                dict(source='ssd1', category='Movies', name='Second', target='auto'),
            ])
            self.assertEqual(batch['errors'], [])
            self.assertEqual([(f['name'], f['target']) for f in batch['items']],
                             [('First', 'drive1'), ('Second', 'drive2')])

    def test_watermarks_skip_below_threshold_and_stop_at_target(self):
        self.put_folder('ssd1', 'Movies', 'Oldest', size=2000, age_seconds=30 * 86400)
        self.put_folder('ssd1', 'Movies', 'Middle', size=2000, age_seconds=20 * 86400)
        self.put_folder('ssd1', 'Movies', 'Newest', size=2000, age_seconds=10 * 86400)
        self.service.save_settings({
            **self.service.settings(),
            'source': 'ssd1', 'target': 'drive1', 'categories': ['Movies'],
            'age_days': 0, 'margin_gb': 0, 'max_folders': 10,
            'min_fill_pct': 80, 'target_fill_pct': 50,
        })

        # At 60% used (< 80% threshold): nothing selected.
        def low_usage(path):
            if Path(path).name == 'ssd1':
                return shutil._ntuple_diskusage(10000, 6000, 4000)
            return shutil._ntuple_diskusage(100000, 0, 100000)

        with patch('app.engine.shutil.disk_usage', side_effect=low_usage), \
                patch('shutil.disk_usage', side_effect=low_usage):
            self.assertEqual(self.service.policy()['folders'], [])

        # At 85% used (>= 80% threshold): moves Oldest (85->65%) and Middle (65->45% <= 50%), stops before Newest.
        def high_usage(path):
            if Path(path).name == 'ssd1':
                return shutil._ntuple_diskusage(10000, 8500, 1500)
            return shutil._ntuple_diskusage(100000, 0, 100000)

        with patch('app.engine.shutil.disk_usage', side_effect=high_usage), \
                patch('shutil.disk_usage', side_effect=high_usage):
            preview = self.service.policy()
            self.assertEqual([f['name'] for f in preview['folders']], ['Oldest', 'Middle'])

    def test_watermark_validation(self):
        base = self.service.settings()
        with self.assertRaisesRegex(MoveError, 'threshold'):
            self.service.save_settings({**base, 'min_fill_pct': 0, 'target_fill_pct': 50})
        with self.assertRaisesRegex(MoveError, 'lower'):
            self.service.save_settings({**base, 'min_fill_pct': 60, 'target_fill_pct': 60})
        with self.assertRaisesRegex(MoveError, 'lower'):
            self.service.save_settings({**base, 'min_fill_pct': 60, 'target_fill_pct': 80})

    def test_quiet_minutes_skips_recently_modified_folders(self):
        self.put_folder('ssd1', 'Movies', 'ActiveDownload', size=100, age_seconds=30)
        self.put_folder('ssd1', 'Movies', 'Settled', size=100, age_seconds=25 * 60)
        self.service.save_settings({
            **self.service.settings(),
            'source': 'ssd1', 'target': 'drive1', 'categories': ['Movies'],
            'age_days': 0, 'margin_gb': 0, 'quiet_minutes': 15,
        })
        preview = self.service.policy()
        self.assertEqual([f['name'] for f in preview['folders']], ['Settled'])


if __name__ == '__main__':
    unittest.main()
