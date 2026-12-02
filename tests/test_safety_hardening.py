"""Regression checks for destructive races and unavailable/sleeping storage."""
from contextlib import nullcontext
import errno
import os
from pathlib import Path
import stat
import tempfile
import threading
import unittest
from unittest.mock import patch

import app.engine as module
from app.engine import Engine, MoveError
from app.server import Service
from scripts.label_volume import label_volume


class MoveSafetyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.roots = {name:self.base/name for name in ('source','target')}
        for root in self.roots.values():
            root.mkdir()
        self.source = self.roots['source']/'Category/Folder'
        self.source.mkdir(parents=True)
        self.file = self.source/'file'
        self.file.write_bytes(b'original version')
        self.destination = self.roots['target']/'Category/Folder'
        self.engine = Engine(self.roots, False, 0)
        self.request = dict(source='source',target='target',category='Category',name='Folder')

    def tearDown(self):
        self.tmp.cleanup()

    def test_source_change_during_last_destination_hash_is_retained(self):
        self.inject_cleanup_hash('source')
        self.assertEqual(self.file.read_bytes(),b'new writer data')
        self.assertEqual((self.destination/'file').read_bytes(),b'original version')

    def test_destination_change_during_last_hash_keeps_source(self):
        self.inject_cleanup_hash('destination')
        self.assertEqual(self.file.read_bytes(),b'original version')

    def test_identical_destination_replacement_during_last_hash_keeps_source(self):
        self.inject_cleanup_hash('replacement')
        self.assertEqual(self.file.read_bytes(),b'original version')

    def test_cancellation_during_last_hash_keeps_source(self):
        self.inject_cleanup_hash('cancel')
        self.assertEqual(self.file.read_bytes(),b'original version')

    def inject_cleanup_hash(self, change):
        cleaning = False
        fired = False
        stop = False
        original = module.digest
        def progress(**event):
            nonlocal cleaning
            cleaning |= event['phase']=='cleaning'
        def digest(path, cancelled=lambda:False):
            nonlocal fired, stop
            result = original(path,cancelled)
            if cleaning and not fired and isinstance(path,int) and os.fstat(path).st_ino==(self.destination/'file').stat().st_ino:
                fired = True
                if change=='source':
                    self.file.write_bytes(b'new writer data')
                elif change=='destination':
                    (self.destination/'file').write_bytes(b'corrupt destination')
                elif change=='replacement':
                    (self.destination/'file').rename(self.destination/'original-copy')
                    (self.destination/'file').write_bytes(b'original version')
                else:
                    stop = True
            return result
        with patch('app.engine.digest',side_effect=digest):
            with self.assertRaises(MoveError):
                self.engine.move(self.request,progress=progress,cancelled=lambda:stop)
        self.assertTrue(fired,'fault did not reach the final destination hash')

    def test_symlink_swap_before_directory_metadata_cannot_change_outside(self):
        outside = self.base/'outside'
        outside.mkdir(mode=0o755)
        self.source.chmod(0o700)
        def progress(**event):
            if event['phase']=='file_copied':
                self.destination.rename(self.destination.with_name('copied'))
                self.destination.symlink_to(outside,target_is_directory=True)
        with self.assertRaises(MoveError):
            self.engine.move(self.request,progress=progress)
        self.assertEqual(stat.S_IMODE(outside.stat().st_mode),0o755)
        self.assertEqual(self.file.read_bytes(),b'original version')

    def test_directory_swap_after_open_applies_metadata_only_to_pinned_directory(self):
        outside = self.base/'outside'
        outside.mkdir(mode=0o755)
        self.source.chmod(0o700)
        original = module.copy_metadata
        def metadata(src,dst,preserve_owner=False):
            if preserve_owner:
                self.destination.rename(self.destination.with_name('copied'))
                self.destination.symlink_to(outside,target_is_directory=True)
            original(src,dst,preserve_owner=preserve_owner)
        with patch('app.engine.copy_metadata',side_effect=metadata):
            with self.assertRaises(MoveError):
                self.engine.move(self.request)
        self.assertEqual(stat.S_IMODE(outside.stat().st_mode),0o755)
        self.assertTrue(self.file.exists())

    def test_replaced_temporary_file_cannot_change_outside_metadata(self):
        outside = self.base/'outside'
        outside.write_bytes(b'unrelated data')
        outside.chmod(0o644)
        self.file.chmod(0o600)
        fired = False
        def progress(**event):
            nonlocal fired
            if event['phase']=='copying' and event['completed_bytes'] and not fired:
                fired = True
                temporary = next(self.destination.glob('.mover-*'))
                temporary.unlink()
                temporary.symlink_to(outside)
        with self.assertRaises(MoveError):
            self.engine.move(self.request,progress=progress)
        self.assertTrue(fired)
        self.assertEqual(outside.read_bytes(),b'unrelated data')
        self.assertEqual(stat.S_IMODE(outside.stat().st_mode),0o644)
        self.assertTrue(self.file.exists())

    def test_scan_errors_and_false_empty_results_never_erase_source(self):
        original = os.scandir
        for fault in ('error','timeout','empty'):
            with self.subTest(fault=fault):
                def scan(path):
                    if Path(path)==self.source:
                        if fault=='error':raise OSError(errno.EIO,'drive error')
                        if fault=='timeout':raise TimeoutError('wake timeout')
                        return nullcontext(iter(()))
                    return original(path)
                with patch('app.engine.os.scandir',side_effect=scan):
                    with self.assertRaises((OSError,MoveError)):
                        self.engine.move(self.request)
                self.assertEqual(self.file.read_bytes(),b'original version')

    def test_file_and_directory_metadata_survive_descriptor_copy(self):
        self.source.chmod(0o750)
        self.file.chmod(0o640)
        os.utime(self.file,ns=(1000000000,2000000000))
        try:
            os.setxattr(self.file,'user.mover-test',b'file attribute')
            os.setxattr(self.source,'user.mover-test',b'directory attribute')
        except OSError as exc:
            if exc.errno in (errno.ENOTSUP,errno.EOPNOTSUPP):self.skipTest('filesystem has no xattrs')
            raise
        self.engine.move(self.request)
        self.assertEqual(stat.S_IMODE(self.destination.stat().st_mode),0o750)
        self.assertEqual(stat.S_IMODE((self.destination/'file').stat().st_mode),0o640)
        self.assertEqual((self.destination/'file').stat().st_mtime_ns,2000000000)
        self.assertEqual(os.getxattr(self.destination/'file','user.mover-test'),b'file attribute')
        self.assertEqual(os.getxattr(self.destination,'user.mover-test'),b'directory attribute')


class VolumeIdentityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.ids = {'Media':'expected-volume'}

    def tearDown(self):
        self.tmp.cleanup()

    def engine(self, ids=None):
        with patch('app.engine.os.path.ismount',return_value=True):
            return Engine({'Media':self.root},True,0,volume_ids=self.ids if ids is None else ids)

    def test_existing_empty_bind_mount_is_refused_without_explicit_identity(self):
        with self.assertRaisesRegex(MoveError,'MOVER_VOLUME_IDS'):
            self.engine({})
        with self.assertRaisesRegex(MoveError,'cannot read'):
            self.engine()
        self.assertEqual(list(self.root.iterdir()),[])

    def test_wrong_marker_is_refused_and_correct_marker_is_rechecked(self):
        marker = self.root/'.mover-volume-id'
        marker.write_text('wrong-volume')
        with self.assertRaisesRegex(MoveError,'mismatch'):self.engine()
        marker.write_text('expected-volume\n')
        engine = self.engine()
        marker.write_text('wrong-volume')
        with patch('app.engine.os.path.ismount',return_value=True):
            with self.assertRaisesRegex(MoveError,'mismatch'):
                engine.check_drives(verify_volume=True)

    def test_symlink_fifo_and_hardlinked_markers_are_refused(self):
        marker = self.root/'.mover-volume-id'
        other = self.root/'other'
        other.write_text('expected-volume')
        for kind in ('symlink','fifo','hardlink'):
            with self.subTest(kind=kind):
                if kind=='symlink':marker.symlink_to(other)
                elif kind=='fifo':os.mkfifo(marker)
                else:os.link(other,marker)
                try:
                    with self.assertRaises(MoveError):self.engine()
                finally:marker.unlink()

    def test_label_tool_never_overwrites_a_volume_identity(self):
        value = label_volume(self.root)
        self.assertEqual((self.root/'.mover-volume-id').read_text().strip(),value)
        with self.assertRaises(FileExistsError):label_volume(self.root)
        self.assertEqual((self.root/'.mover-volume-id').read_text().strip(),value)


class StorageStateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.roots = {name:base/name for name in ('source','target')}
        for root in self.roots.values():root.mkdir()
        folder = self.roots['source']/'Category/Folder'
        folder.mkdir(parents=True);(folder/'file').write_bytes(b'fixture')
        self.service = Service(self.roots,base/'state',False,start_worker=False)
        self.service.save_settings({**self.service.settings(),'margin_gb':0})
        self.request = dict(source='source',target='target',category='Category',name='Folder')

    def tearDown(self):
        self.tmp.cleanup()

    def test_failed_scan_preserves_previous_inventory_and_does_not_poll_disks(self):
        previous = self.service.state()
        self.roots['target'].rename(self.roots['target'].with_name('disconnected'))
        failed = self.service.state(refresh=True)
        self.assertEqual(failed['folders'],previous['folders'])
        self.assertEqual(failed['categories'],previous['categories'])
        self.assertTrue(failed['inventory_stale'])
        self.assertEqual(failed['inventory_status'],'unavailable')
        self.assertIn('unavailable',failed['error'])
        with patch.object(self.service.engine,'check_drives',side_effect=AssertionError('polling touched disk')):
            self.assertEqual(self.service.state()['inventory_status'],'unavailable')

    def test_successful_polling_does_not_rescan_or_check_media_capacity(self):
        self.service.state()
        with patch.object(self.service.engine,'categories',side_effect=AssertionError('poll scan')), \
                patch('shutil.disk_usage',side_effect=AssertionError('poll capacity')):
            self.assertFalse(self.service.state()['inventory_stale'])

    def test_false_empty_listing_does_not_erase_known_inventory(self):
        previous = self.service.state()
        with patch.object(self.service.engine,'inventory',return_value=[]):
            state = self.service.state(refresh=True)
        self.assertEqual(state['folders'],previous['folders'])
        self.assertTrue(state['inventory_stale'])
        self.assertIn('Incomplete scan',state['error'])

    def test_first_failed_scan_reports_unknown_contents_and_capacity(self):
        self.roots['target'].rmdir()
        state = self.service.state()
        self.assertTrue(state['inventory_stale'])
        self.assertIsNone(state['inventory_updated'])
        self.assertTrue(all(d['free'] is None for d in state['drives']))

    def test_poll_during_blocked_scan_returns_waking_without_second_scan(self):
        self.service.state()
        entered, release = threading.Event(), threading.Event()
        original = self.service.engine.inventory
        def inventory(*args):
            entered.set()
            if not release.wait(5):raise TimeoutError('test scan timeout')
            return original(*args)
        with patch.object(self.service.engine,'inventory',side_effect=inventory) as scan:
            worker = threading.Thread(target=lambda:self.service.state(refresh=True))
            worker.start()
            try:
                self.assertTrue(entered.wait(2))
                state = self.service.state()
                self.assertEqual(state['inventory_status'],'waking')
                self.assertTrue(state['inventory_stale'])
                self.assertEqual(scan.call_count,1)
                self.assertEqual(len(state['folders']),1)
            finally:
                release.set();worker.join(5)
            self.assertFalse(worker.is_alive())

    def test_cancellation_remains_available_while_review_waits_for_drive(self):
        job = self.service.enqueue(self.request)
        entered, release, cancelled = threading.Event(), threading.Event(), threading.Event()
        original = self.service.engine.plan
        def plan(request):
            entered.set()
            if not release.wait(5):raise TimeoutError('test review timeout')
            return original(request)
        def cancel():
            self.service.cancel(job['id']);cancelled.set()
        with patch.object(self.service.engine,'plan',side_effect=plan):
            reviewer = threading.Thread(target=lambda:self.service.review(self.request))
            reviewer.start()
            canceller = threading.Thread(target=cancel)
            try:
                self.assertTrue(entered.wait(2))
                canceller.start()
                self.assertTrue(cancelled.wait(2),'cancel waited for filesystem review')
                self.assertEqual(self.service.jobs()[0]['status'],'cancelled')
            finally:
                release.set();reviewer.join(5)
                if canceller.ident is not None:canceller.join(5)


if __name__=='__main__':
    unittest.main()
