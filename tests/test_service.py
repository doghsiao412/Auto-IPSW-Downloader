import hashlib
import http.client
import io
import json
from pathlib import Path
import tempfile
import threading
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import server as s


class Planning(unittest.TestCase):
    def setUp(self):
        # Free space on the test machine must not matter; capacity scenarios are explicit fixtures.
        self.space = patch.object(s.shutil, 'disk_usage', return_value=SimpleNamespace(free=64*1024**3))
        self.space.start()
        self.addCleanup(self.space.stop)

    def item(self, **kw):
        return {'identifier':'iPhone16,1', 'version':'27.0.1', 'buildid':'A', 'signed':True,
                'url':'https://updates.cdn-apple.com/a/Test_Restore.ipsw', 'filesize':4,
                'sha1sum':hashlib.sha1(b'test').hexdigest(), **kw}

    def test_latest_excludes_beta_ota_and_older_branch(self):
        timeline = [{'releases':[{'name':n,'type':t} for n,t in [
            ('iOS 26.7.1 (B)','iOS'),('iOS 27.0.1 (A)','iOS'),
            ('iOS 28.0 beta (X)','iOS'),('iOS OTA 99.0 (X)','iOS OTA')]]}]
        self.assertEqual(s.versions(timeline), {'iOS':'27.0.1'})

    def test_dedupe_filter_and_only_latest_signed(self):
        items = [self.item(), self.item(identifier='iPhone16,2'), self.item(version='26.0'), self.item(signed=False)]
        plan = s.plan_firmwares(items, s.DEFAULT, {'iOS':'27.0.1'})
        self.assertEqual(len(plan), 1)
        self.assertEqual(plan[0]['devices'], ['iPhone16,1','iPhone16,2'])
        config = {**s.DEFAULT,'models':['iPhone16,2']}
        self.assertEqual(s.plan_firmwares(items,config,{'iOS':'27.0.1'})[0]['devices'],['iPhone16,2'])

    def test_untrusted_urls_and_filenames(self):
        for url in ['https://apple.com.evil.test/a.ipsw','https://user@apple.com/a.ipsw','http://apple.com/a.ipsw','file:///tmp/a']:
            self.assertFalse(s.apple_url(url))
        with self.assertRaises(ValueError):
            s.plan_firmwares([self.item(url='https://apple.com/a%2Fbad.ipsw')],s.DEFAULT,{'iOS':'27.0.1'})
        for name in ['../a.ipsw','/tmp/a.ipsw','a/b.ipsw']:
            self.assertFalse(s.mac_backend.valid_name(name))

    def test_absent_disk_never_downloads(self):
        with tempfile.TemporaryDirectory() as folder:
            service = s.Service(Path(folder))
            service.config['enabled'] = True
            with patch.object(s,'versions',return_value={'iOS':'27.0.1'}), patch.object(s,'get_json',return_value=[self.item()]), patch.object(s,'export_call',side_effect=ValueError('disk absent')), patch.object(service,'download') as download:
                with self.assertRaises(ValueError): service.check()
                download.assert_not_called()

    def test_export_failure_keeps_staging(self):
        with tempfile.TemporaryDirectory() as folder:
            service = s.Service(Path(folder)); service.config['enabled'] = True
            path = service.staging/'Test_Restore.ipsw'; path.write_bytes(b'test')
            def export(request):
                if request['action']=='status': return {'connected':True}
                if request['action']=='has': return {'present':False}
                raise ValueError('removed during copy')
            with patch.object(s,'versions',return_value={'iOS':'27.0.1'}), patch.object(s,'get_json',return_value=[self.item()]), patch.object(s,'export_call',side_effect=export):
                with self.assertRaises(ValueError): service.check()
            self.assertEqual(path.read_bytes(), b'test')

    def test_oversized_plan_stops_before_download(self):
        with tempfile.TemporaryDirectory() as folder:
            service=s.Service(Path(folder));service.config['enabled']=True
            with patch.object(s,'versions',return_value={'iOS':'27.0.1'}),patch.object(s,'get_json',return_value=[self.item()]),patch.object(s,'export_call',return_value={'total':2}),patch.object(service,'download') as download:
                with self.assertRaisesRegex(ValueError,'總容量'):service.check()
                download.assert_not_called()

    def test_resume_validates_content_range_and_checksum(self):
        class Response(io.BytesIO):
            status=206
            url='https://updates.cdn-apple.com/a/Test_Restore.ipsw'
            headers={'Content-Range':'bytes 2-3/4'}
        with tempfile.TemporaryDirectory() as folder:
            service=s.Service(Path(folder));service.config['enabled']=True
            partial=service.staging/'Test_Restore.ipsw.partial';partial.write_bytes(b'te')
            with patch.object(s,'build_opener') as opener, patch.object(s.shutil,'disk_usage',return_value=SimpleNamespace(free=20*1024**3)):
                opener.return_value.open.return_value=Response(b'st')
                planned=s.plan_firmwares([self.item()],s.DEFAULT,{'iOS':'27.0.1'})[0]
                self.assertEqual(service.download(planned),hashlib.sha256(b'test').hexdigest())
                request=opener.return_value.open.call_args[0][0]
                self.assertEqual(request.headers['Range'],'bytes=2-')
            self.assertFalse(partial.exists())
            self.assertEqual((service.staging/'Test_Restore.ipsw').read_bytes(),b'test')

    def test_corrupt_staged_file_is_removed_for_redownload(self):
        with tempfile.TemporaryDirectory() as folder:
            service=s.Service(Path(folder));service.config['enabled']=True
            target=service.staging/'Test_Restore.ipsw';target.write_bytes(b'tesX')
            planned=s.plan_firmwares([self.item()],s.DEFAULT,{'iOS':'27.0.1'})[0]
            with self.assertRaisesRegex(ValueError,'重新下載'):service.download(planned)
            self.assertFalse(target.exists())

    def test_wrong_size_staged_file_is_replaced(self):
        class Response(io.BytesIO):
            status=200
            url='https://updates.cdn-apple.com/a/Test_Restore.ipsw'
            headers={}
        with tempfile.TemporaryDirectory() as folder:
            service=s.Service(Path(folder));service.config['enabled']=True
            target=service.staging/'Test_Restore.ipsw';target.write_bytes(b'te')
            planned=s.plan_firmwares([self.item()],s.DEFAULT,{'iOS':'27.0.1'})[0]
            with patch.object(s,'build_opener') as opener:
                opener.return_value.open.return_value=Response(b'test')
                self.assertEqual(service.download(planned),hashlib.sha256(b'test').hexdigest())
            self.assertEqual(target.read_bytes(),b'test')

    def test_version_change_mid_batch_reports_rebuild_not_paused(self):
        with tempfile.TemporaryDirectory() as folder:
            service=s.Service(Path(folder));service.config['enabled']=True
            items=[self.item(),self.item(identifier='iPhone16,2',url='https://apple.com/Other_Restore.ipsw')]
            service.records['Test_Restore.ipsw']={'url':items[0]['url'],'sha256':'x','devices':['iPhone16,1']}
            def submit(request):
                if request['action']=='status':return {'connected':True}
                if request['action']=='prune':return {'removed':[]}
                if request['action']=='has':
                    service.refresh_needed=True  # Scheduler saw a new release while this batch ran.
                    return {'present':True}
                raise AssertionError('no further work expected')
            with patch.object(s,'versions',return_value={'iOS':'27.0.1'}),patch.object(s,'get_json',return_value=items),patch.object(s,'export_call',side_effect=submit):
                service.check()
            self.assertEqual(service.state['message'],'版本或範圍已變更，正在重建下載清單')

    def test_existing_files_keep_sync_time_and_only_new_ones_count_as_added(self):
        with tempfile.TemporaryDirectory() as folder:
            service=s.Service(Path(folder));service.config['enabled']=True
            items=[self.item(),self.item(identifier='iPhone16,2',url='https://apple.com/Other_Restore.ipsw')]
            # An older record whose time was overwritten by a later check; the disk mtime is the truth.
            service.records['Test_Restore.ipsw']={'url':items[0]['url'],'sha256':'x','devices':['iPhone16,1'],'status':'exported','time':9999}
            (service.staging/'Other_Restore.ipsw').write_bytes(b'test')
            def submit(request):
                if request['action']=='status':return {'connected':True}
                if request['action']=='prune':return {'removed':[]}
                if request['action']=='has':
                    return {'present':True,'mtime':1234} if request['name']=='Test_Restore.ipsw' else {'present':False}
                return {'exported':True}
            with patch.object(s,'versions',return_value={'iOS':'27.0.1'}),patch.object(s,'get_json',return_value=items),patch.object(s,'export_call',side_effect=submit),patch.object(service.notifications,'completed') as completed:
                service.check()
            existing,new=service.records['Test_Restore.ipsw'],service.records['Other_Restore.ipsw']
            self.assertEqual((existing['synced_at'],existing['time']),(1234,1234))
            self.assertGreater(new['synced_at'],9999)
            self.assertEqual(service.state['added'],['Other_Restore.ipsw'])
            self.assertEqual(service.state['message'],'目前最新版已同步至 iTunes 資料夾：本次新增 1 個，1 個原本已存在')
            self.assertEqual(completed.call_args[0][1],['Other_Restore.ipsw'])
            # A later check where everything is already present downloads nothing and keeps sync times.
            service.records['Other_Restore.ipsw']['synced_at']=5678
            with patch.object(s,'versions',return_value={'iOS':'27.0.1'}),patch.object(s,'get_json',return_value=items),patch.object(s,'export_call',side_effect=lambda r:{'connected':True} if r['action']=='status' else {'removed':[]} if r['action']=='prune' else {'present':True}),patch.object(service,'download') as download:
                service.check()
                download.assert_not_called()
            self.assertEqual(service.records['Other_Restore.ipsw']['time'],5678)
            self.assertEqual(service.state['added'],[])
            self.assertEqual(service.state['message'],'目前最新版都已在 iTunes 資料夾，這次不需要下載')

    def test_half_hour_config_and_busy_schedule(self):
        with tempfile.TemporaryDirectory() as folder:
            service=s.Service(Path(folder))
            service.save_config({**s.DEFAULT,'enabled':True,'interval_hours':0.5})
            service.wake.clear()
            service.update(phase='downloading', next_check=1, latest={'iOS':'27.0'})
            with patch.object(s,'get_json') as query, patch.object(s,'versions',return_value={'iOS':'27.0.1'}),patch.object(s.time,'time',return_value=2000):
                service.schedule_tick()
                query.assert_called_once_with('/releases')
            self.assertEqual(service.state['next_check'],3800)
            self.assertEqual(service.state['phase'],'downloading')
            self.assertTrue(service.refresh_needed)
            self.assertTrue(service.wake.is_set())
            for invalid in (True,0,-1):
                with self.assertRaises(ValueError): service.save_config({**s.DEFAULT,'interval_hours':invalid})

    def test_completion_only_after_entire_export_plan_succeeds(self):
        with tempfile.TemporaryDirectory() as folder:
            service=s.Service(Path(folder));service.config['enabled']=True
            items=[self.item(),self.item(identifier='iPhone16,2',url='https://apple.com/Other_Restore.ipsw')]
            for name in ('Test_Restore.ipsw','Other_Restore.ipsw'):(service.staging/name).write_bytes(b'test')
            def submit(request):
                if request['action']=='status':return {'connected':True}
                if request['action']=='has':return {'present':False}
                if request['action']=='prune':return {'removed':[]}
                if request['name']=='Other_Restore.ipsw':raise ValueError('disk removed')
                return {'exported':True}
            with patch.object(s,'versions',return_value={'iOS':'27.0.1'}),patch.object(s,'get_json',return_value=items),patch.object(s,'export_call',side_effect=submit),patch.object(service.notifications,'completed') as completed:
                with self.assertRaises(ValueError):service.check()
                completed.assert_not_called()
                def success(request):
                    if request['action']=='status':return {'connected':True}
                    if request['action']=='has':return {'present':True}
                    if request['action']=='prune':return {'removed':[]}
                    return {'exported':True}
                service.records['Other_Restore.ipsw']['sha256']='x'
                with patch.object(s,'export_call',side_effect=success):service.check()
                completed.assert_called_once()


class FolderPolling(unittest.TestCase):
    def test_service_continues_when_the_folder_is_available_again(self):
        with tempfile.TemporaryDirectory() as folder:
            service = s.Service(Path(folder)); service.config['enabled'] = True; service.wake.clear()
            with patch.object(s, 'export_call', side_effect=ValueError('無法讀取')):
                service.poll_disk()
            self.assertFalse(service.disk['connected']); self.assertFalse(service.wake.is_set())
            with patch.object(s, 'export_call', return_value={'connected': True}):
                service.poll_disk()
            self.assertTrue(service.disk['connected']); self.assertTrue(service.wake.is_set())


class LocalApi(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.service = s.Service(Path(self.tmp.name))
        self.server = s.ThreadingHTTPServer(('127.0.0.1', 0), s.make_handler(self.service))
        self.host = '127.0.0.1:%d' % self.server.server_port
        p = patch.dict('os.environ', {'PUBLIC_HOST': self.host}); p.start(); self.addCleanup(p.stop)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close); self.addCleanup(self.server.shutdown)

    def call(self, method, path, body=None, **headers):
        connection = http.client.HTTPConnection(self.host, timeout=5)
        try:
            connection.request(method, path, None if body is None else json.dumps(body), headers)
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def test_status_and_one_off_download_requests(self):
        status, value = self.call('GET', '/api/status')
        self.assertEqual((status, value['platform'], value['manual']['status']), (200, 'mac', 'none'))
        token = {'X-CSRF-Token': value['token']}
        self.assertEqual(self.call('POST', '/api/manual', {'models': ['iPhone17,1']})[0], 403)
        self.assertEqual(self.call('POST', '/api/manual', {'models': []}, **token)[0], 400)
        self.assertEqual(self.call('POST', '/api/manual', {'models': ['iPhone17,1']}, **token)[0], 200)
        self.assertEqual(self.call('GET', '/api/status')[1]['manual']['status'], 'queued')
        self.assertEqual(self.call('POST', '/api/manual/cancel', {}, **token)[0], 200)
        self.assertEqual(self.service.manual['status'], 'cancelled')

    def test_there_is_no_web_page_and_other_hosts_are_refused(self):
        for path in ('/', '/app.js', '/style.css'):
            self.assertEqual(self.call('GET', path)[0], 404)
        self.assertEqual(self.call('GET', '/api/status', Host='evil.test')[0], 403)


class SlowReconnect(unittest.TestCase):
    URL = 'https://updates.cdn-apple.com/a/Test_Restore.ipsw'

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.service = s.Service(Path(self.tmp.name)); self.service.config['enabled'] = True
        self.item = s.plan_firmwares([{'identifier':'iPhone16,1','version':'27.0.1','buildid':'A','signed':True,
            'url':self.URL,'filesize':4,'sha1sum':hashlib.sha1(b'test').hexdigest()}], s.DEFAULT, {'iOS':'27.0.1'})[0]
        for p in (patch.object(s.shutil,'disk_usage',return_value=SimpleNamespace(free=64*1024**3)), patch.object(s.time,'sleep')):
            p.start(); self.addCleanup(p.stop)
        clock = {'t': 0.0}
        def monotonic():
            clock['t'] += 100  # every call is 100 s later, so a 1-byte read looks very slow
            return clock['t']
        p = patch.object(s.time, 'monotonic', side_effect=monotonic); p.start(); self.addCleanup(p.stop)

    def response(self, data, start=None):
        class Response:
            url = self.URL
            status = 206 if start else 200
            headers = {'Content-Range': 'bytes %d-3/4' % start} if start else {}
            def __init__(self): self.left = data
            def read(self, n):
                chunk, self.left = self.left[:1], self.left[1:]  # one byte per read
                return chunk
            def __enter__(self): return self
            def __exit__(self, *a): return False
        return Response()

    def test_slow_connection_reconnects_and_resumes(self):
        def serve(req, timeout):
            start = int(req.headers['Range'][6:-1]) if 'Range' in req.headers else 0
            return self.response(b'test'[start:], start=start or None)
        with patch.object(s, 'build_opener') as opener:
            opener.return_value.open.side_effect = serve
            self.assertEqual(self.service.download(self.item), hashlib.sha256(b'test').hexdigest())
            requests = [c[0][0] for c in opener.return_value.open.call_args_list]
        self.assertNotIn('Range', requests[0].headers)
        # The slow connection was dropped mid-file and resumed from where it stopped.
        self.assertGreaterEqual(len(requests), 2)
        self.assertRegex(requests[1].headers['Range'], r'^bytes=[123]-$')
        self.assertEqual(self.service.reconnects['Test_Restore.ipsw'], len(requests) - 1)
        self.assertEqual((self.service.staging/'Test_Restore.ipsw').read_bytes(), b'test')

    def test_zero_threshold_never_reconnects(self):
        self.service.config['min_speed_mbps'] = 0
        with patch.object(s, 'build_opener') as opener:
            opener.return_value.open.side_effect = [self.response(b'test')]
            self.service.download(self.item)
        self.assertEqual(self.service.reconnects, {})

    def test_network_error_retries_same_file(self):
        with patch.object(s, 'build_opener') as opener:
            opener.return_value.open.side_effect = [OSError('connection reset'), self.response(b'test')]
            self.service.config['min_speed_mbps'] = 0
            self.assertEqual(self.service.download(self.item), hashlib.sha256(b'test').hexdigest())
        self.assertEqual(self.service.reconnects['Test_Restore.ipsw'], 1)

    def test_repeated_network_errors_without_progress_stop(self):
        with patch.object(s, 'build_opener') as opener:
            opener.return_value.open.side_effect = OSError('offline')
            with self.assertRaisesRegex(ValueError, '多次失敗'): self.service.download(self.item)
            self.assertEqual(opener.return_value.open.call_count, s.MAX_NETWORK_RETRIES)

    def test_speed_setting_validated_and_optional(self):
        base = {k: v for k, v in s.DEFAULT.items() if k != 'min_speed_mbps'}
        self.service.save_config(base)  # older clients omit the field and keep the current value
        self.assertEqual(self.service.config['min_speed_mbps'], 2)
        self.service.save_config({**base, 'min_speed_mbps': 5})
        self.assertEqual(self.service.config['min_speed_mbps'], 5)
        for bad in (-1, 1001, '2', True):
            with self.assertRaises(ValueError): self.service.save_config({**base, 'min_speed_mbps': bad})


if __name__ == '__main__': unittest.main()
