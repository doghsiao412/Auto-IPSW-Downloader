"""One-off downloads of chosen models. Fake API answers and tiny files; no firmware or network traffic."""
import hashlib
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import server as s


def firmware(name, version, build='24C101', **kw):
    return {'version': version, 'buildid': build, 'signed': True, 'filesize': 4, 'releasedate': '2026-12-01T00:00:00Z',
            'url': 'https://updates.cdn-apple.com/a/%s_Restore.ipsw' % name, 'sha1sum': hashlib.sha1(b'test').hexdigest(), **kw}


OLD = firmware('iPhoneX_16.7.16', '16.7.16', '20H392')
NEW = firmware('iPhone17_27.3.1', '27.3.1')
API = {
    '/releases': [{'releases': [{'type': 'iOS', 'name': 'iOS 27.3.1 (24C101)'}]}],
    # The iPhone X stays on an old branch that never is the newest iOS.
    '/device/iPhone10,3?type=ipsw': {'firmwares': [firmware('iPhoneX_16.7.15', '16.7.15', '20H380', signed=False), OLD]},
    '/device/iPhone17,1?type=ipsw': {'firmwares': [firmware('iPhone17_27.3', '27.3', '24C69'), NEW]},
    '/device/iPhone3,1?type=ipsw': {'firmwares': [firmware('iPhone4', '7.1.2', '11D257', signed=False)]},
    '/ipsw/16.7.16': [{**OLD, 'identifier': 'iPhone10,3'}, {**OLD, 'identifier': 'iPhone10,6'}],
    '/ipsw/27.3.1': [{**NEW, 'identifier': 'iPhone17,1'}, {**firmware('Other_27.3.1', '27.3.1'), 'identifier': 'iPhone17,2'}],
}


class ManualDownload(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.service = s.Service(Path(self.tmp.name))
        self.service.config['cleanup'] = False
        self.stored, self.requests = set(), []
        for p in (patch.object(s, 'get_json', side_effect=API.__getitem__), patch.object(s, 'export_call', side_effect=self.backend),
                  patch.object(s.shutil, 'disk_usage', return_value=SimpleNamespace(free=64 * 1024 ** 3))):
            p.start(); self.addCleanup(p.stop)

    def backend(self, request):
        self.requests.append(request)
        if request['action'] == 'status': return {'connected': True}
        if request['action'] == 'has': return {'present': request['name'] in self.stored, 'sha256': 'x', 'mtime': 1}
        if request['action'] == 'prune': return {'removed': []}
        self.stored.add(request['name']); return {'exported': True}

    def download(self, item):
        (self.service.staging / item['name']).write_bytes(b'test')
        return hashlib.sha256(b'test').hexdigest()

    def test_newest_signed_ignores_betas_unsigned_and_other_hosts(self):
        firmwares = [firmware('a', '27.2'), firmware('b', '27.10'), firmware('c', '28.0', signed=False),
                     firmware('d', '28.1', '25A5055c'), firmware('e', '29.0', url='https://example.com/e_Restore.ipsw')]
        self.assertEqual(s.newest_signed(firmwares)['version'], '27.10')
        self.assertIsNone(s.newest_signed([]))

    def test_plan_uses_each_models_own_branch_and_lists_every_covered_model(self):
        plan, missing = s.plan_models(['iPhone10,3', 'iPhone17,1', 'iPhone3,1'])
        self.assertEqual([(p['label'], p['devices']) for p in plan],
                         [('iPhone 16.7.16', ['iPhone10,3', 'iPhone10,6']), ('iPhone 27.3.1', ['iPhone17,1'])])
        self.assertEqual(missing, ['iPhone3,1'])

    def test_downloads_while_automatic_is_off_and_leaves_its_settings_alone(self):
        before = dict(self.service.config)
        self.assertFalse(before['enabled'])
        self.service.start_manual(['iPhone10,3'])
        with patch.object(self.service, 'download', side_effect=self.download), patch.object(self.service.notifications, 'completed') as completed:
            self.service.run_manual()
        self.assertEqual(self.service.manual['status'], 'done')
        self.assertEqual(self.stored, {'iPhoneX_16.7.16_Restore.ipsw'})
        self.assertEqual(self.service.config, before)
        completed.assert_called_once()
        self.assertFalse(self.service.batch_allowed())  # automatic download is still off

    def test_file_already_present_is_not_downloaded_or_announced(self):
        self.stored.add('iPhone17_27.3.1_Restore.ipsw')
        self.service.start_manual(['iPhone17,1'])
        with patch.object(self.service, 'download') as download, patch.object(self.service.notifications, 'completed') as completed:
            self.service.run_manual()
            download.assert_not_called(); completed.assert_not_called()
        self.assertEqual(self.service.manual['status'], 'done')
        self.assertIn('1 個原本已存在', self.service.manual['message'])

    def test_early_cleanup_never_applies(self):
        self.service.config.update(cleanup=True, cleanup_early=True)
        self.service.start_manual(['iPhone17,1'])
        with patch.object(self.service, 'download', side_effect=self.download):
            self.service.run_manual()
        actions = [r['action'] for r in self.requests]
        self.assertLess(actions.index('export'), actions.index('prune'))

    def test_model_without_signed_firmware_fails_clearly(self):
        self.service.start_manual(['iPhone3,1'])
        self.service.run_manual()
        self.assertEqual(self.service.manual['status'], 'failed')
        self.assertIn('iPhone3,1 目前沒有', self.service.manual['message'])

    def test_failure_keeps_partial_and_giving_up_removes_it(self):
        partial = self.service.staging / 'iPhone17_27.3.1_Restore.ipsw.partial'
        def broken(item):
            partial.write_bytes(b'te'); raise ValueError('網路中斷')
        self.service.start_manual(['iPhone17,1'])
        with patch.object(self.service, 'download', side_effect=broken):
            self.service.run_manual()
        self.assertEqual((self.service.manual['status'], self.service.manual['message']), ('failed', '網路中斷'))
        self.assertTrue(partial.exists())
        self.service.cancel_manual()
        self.assertFalse(partial.exists())
        with self.assertRaises(ValueError): self.service.cancel_manual()

    def running(self, target, wait):
        """Runs target in a thread whose downloads block until the service tells them to stop."""
        started = threading.Event()
        def download(item):
            (self.service.staging / (item['name'] + '.partial')).write_bytes(b'te')
            started.set()
            deadline = time.time() + 5
            while time.time() < deadline:
                self.service.download_allowed(); time.sleep(0.01)
            raise AssertionError('download was never interrupted')
        with patch.object(self.service, 'download', side_effect=download):
            worker = threading.Thread(target=target); worker.start()
            self.assertTrue(started.wait(5))
            wait()
            worker.join(10)
        self.assertFalse(worker.is_alive())

    def test_cancel_stops_the_download_and_clears_staging(self):
        self.service.start_manual(['iPhone17,1'])
        self.running(self.service.run_manual, self.service.cancel_manual)
        self.assertEqual(self.service.manual['status'], 'cancelled')
        self.assertEqual(list(self.service.staging.iterdir()), [])
        self.assertEqual(self.stored, set())

    def test_adding_a_model_restarts_with_both_and_keeps_partial(self):
        self.service.start_manual(['iPhone17,1'])
        self.running(self.service.run_manual, lambda: self.service.start_manual(['iPhone10,3']))
        self.assertEqual((self.service.manual['status'], self.service.manual['models']), ('queued', ['iPhone17,1', 'iPhone10,3']))
        self.assertTrue((self.service.staging / 'iPhone17_27.3.1_Restore.ipsw.partial').exists())
        with patch.object(self.service, 'download', side_effect=self.download):
            self.service.run_manual()
        self.assertEqual(self.service.manual['status'], 'done')
        self.assertEqual(len(self.stored), 2)

    def test_goes_ahead_of_a_running_automatic_batch(self):
        self.service.config['enabled'] = True
        def check():
            try: self.service.check()
            except ValueError: pass  # an interrupted batch is retried by the service loop
        self.running(check, lambda: self.service.start_manual(['iPhone10,3']))
        self.assertTrue(self.service.wake.is_set())
        self.assertTrue((self.service.staging / 'iPhone17_27.3.1_Restore.ipsw.partial').exists())
        with patch.object(self.service, 'download', side_effect=self.download):
            self.service.run_manual()
            self.assertEqual(self.stored, {'iPhoneX_16.7.16_Restore.ipsw'})
            self.service.check()  # the automatic batch then continues
        self.assertEqual(len(self.stored), 3)

    def test_unfinished_download_resumes_after_a_restart(self):
        self.service.start_manual(['iPhone17,1'])
        restarted = s.Service(Path(self.tmp.name))
        self.assertTrue(restarted.manual_pending)
        self.assertEqual(restarted.manual['models'], ['iPhone17,1'])

    def test_cancelled_leftovers_are_cleared_after_a_restart(self):
        partial = self.service.staging / 'iPhone17_27.3.1_Restore.ipsw.partial'; partial.write_bytes(b'te')
        self.service.update_manual(status='cancelled', files=[{'name': 'iPhone17_27.3.1_Restore.ipsw', 'size': 4}])
        s.Service(Path(self.tmp.name))
        self.assertFalse(partial.exists())

    def test_bad_requests_are_refused(self):
        for bad in (None, [], 'iPhone17,1', ['../x'], [5], ['iPhone17,%d' % i for i in range(s.MAX_MANUAL_MODELS + 1)]):
            with self.assertRaises(ValueError): self.service.start_manual(bad)
        self.assertFalse(self.service.manual_pending)


if __name__ == '__main__':
    unittest.main()
