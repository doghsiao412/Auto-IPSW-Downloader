"""Devices connected over USB. Simulated ioreg output and API answers; no real device or network."""
import json
from pathlib import Path
import plistlib
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import mac_backend as m
import server as s

SECRET = '000A1B2C3D4E5F'


def usb(product, location=1, vendor=0x05ac, **kw):
    return {'idVendor': vendor, 'USB Product Name': product, 'locationID': location, **kw}


def recovery(cpid, bdid, pid=0x1281, **kw):
    serial = 'SDOM:01 CPID:%04X CPRV:11 CPFM:03 SCEP:01 BDID:%02X ECID:%s IBFL:3D SRNM:[%s]' % (cpid, bdid, SECRET, SECRET)
    return usb('Apple Mobile Device (Recovery Mode)', idProduct=pid, **{'USB Serial Number': serial}, **kw)


CATALOG = [{'identifier': 'iPhone17,1', 'name': 'iPhone 16 Pro', 'boards': [{'cpid': 0x8140, 'bdid': 0x0C}]},
           {'identifier': 'iPad13,16', 'name': 'iPad Air 5', 'boards': [{'cpid': 0x8103, 'bdid': 0x08}]},
           {'identifier': 'Mac14,2', 'name': 'MacBook Air (M2, 2022)', 'boards': [{'cpid': 0x8112, 'bdid': 0x28}]},
           {'identifier': 'AppleTV11,1', 'name': 'Apple TV', 'boards': [{'cpid': 0x8020, 'bdid': 0x08}]}]
FIRMWARE = {'name': 'iPhone17,1_27.3.1_Restore.ipsw', 'version': '27.3.1', 'build': '24C101', 'size': 4}


class ConnectedDevices(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.service = s.Service(base / 'data')
        for p in (patch.object(m, 'DATA', base / 'data'), patch.object(m, 'ROOT', base / 'iTunes'),
                  patch.object(s, 'get_json', side_effect=self.api),
                  patch.object(s, 'plan_models', side_effect=lambda models: ([dict(FIRMWARE, url='x')], [])),
                  # Run lookups at once instead of in a thread.
                  patch.object(s.threading, 'Thread', side_effect=lambda target, args, daemon: SimpleNamespace(start=lambda: target(*args)))):
            p.start(); self.addCleanup(p.stop)

    def api(self, path):
        self.assertEqual(path, '/devices')
        return CATALOG

    def plug(self, *entries):
        output = plistlib.dumps(list(entries)) if entries else b''
        p = patch.object(m.subprocess, 'run', return_value=SimpleNamespace(stdout=output)); p.start(); self.addCleanup(p.stop)

    def models(self):
        return [(d['identifier'], d['mode']) for d in self.service.connected()]

    def test_started_devices_carry_their_model_in_the_usb_version(self):
        self.plug(usb('iPhone', 1, idProduct=0x12a8, bcdDevice=0x1701), usb('iPad', 2, idProduct=0x12ab, bcdDevice=0x1316))
        self.assertEqual(self.models(), [('iPhone17,1', 'normal'), ('iPad13,16', 'normal')])

    def test_recovery_and_dfu_are_matched_by_chip_and_board(self):
        self.plug(recovery(0x8140, 0x0C, location=1), recovery(0x8112, 0x28, pid=0x1227, location=2))
        self.assertEqual(self.models(), [('iPhone17,1', 'recovery'), ('Mac14,2', 'dfu')])

    def test_other_usb_devices_are_ignored(self):
        self.plug(usb('USB2 Hub', bcdDevice=0x5615), usb('iPhone', vendor=0x1234, bcdDevice=0x1701), usb('Magic Keyboard'))
        self.assertEqual(self.models(), [])

    def test_nothing_connected_needs_no_network(self):
        self.plug()
        with patch.object(s, 'get_json', side_effect=AssertionError('no request expected')):
            self.assertEqual(self.service.connected(), [])

    def test_unknown_or_unsupported_model_is_shown_without_a_guess(self):
        self.plug(usb('iPhone', 1, bcdDevice=0x9901), usb('iPhone', 2, bcdDevice=0x1a01), recovery(0x8020, 0x08, location=3))
        self.assertEqual([d['identifier'] for d in self.service.connected()], [None, None, None])

    def test_serial_numbers_never_leave_the_backend(self):
        self.plug(recovery(0x8140, 0x0C), usb('iPhone', 2, bcdDevice=0x1701, **{'USB Serial Number': SECRET}))
        self.assertNotIn(SECRET, json.dumps(self.service.connected()))

    def test_needed_firmware_is_reported_and_ready_once_stored(self):
        self.plug(usb('iPhone', bcdDevice=0x1701))
        self.service.connected()
        firmware = self.service.connected()[0]['firmware']
        self.assertEqual((firmware['version'], firmware['size'], firmware['ready']), ('27.3.1', 4, False))
        folder = m.ROOT / m.FOLDERS['iPhone']; folder.mkdir(parents=True)
        (folder / FIRMWARE['name']).write_bytes(b'test')
        self.assertFalse(self.service.connected()[0]['firmware']['ready'])  # not verified by this tool yet
        m.save({FIRMWARE['name']: {'verified': True}})
        self.assertTrue(self.service.connected()[0]['firmware']['ready'])

    def test_lookup_runs_once_until_it_expires_and_errors_retry_sooner(self):
        self.plug(usb('iPhone', bcdDevice=0x1701))
        with patch.object(s, 'plan_models', side_effect=OSError('offline')) as query:
            self.service.connected(); self.service.connected()
            self.assertEqual(query.call_count, 1)
        self.assertIn('暫時查不到', self.service.connected()[0]['firmware']['error'])
        self.assertLess(self.service.firmware['iPhone17,1']['until'] - s.time.time(), 61)
        self.service.firmware['iPhone17,1']['until'] = 0
        self.service.connected()
        self.assertEqual(self.service.connected()[0]['firmware']['version'], '27.3.1')

    def test_old_model_list_is_used_when_the_api_is_down(self):
        s.atomic_json(self.service.data / 'devices.json', {'time': 1, 'devices': CATALOG[:1]})
        with patch.object(s, 'get_json', side_effect=OSError('offline')):
            self.assertEqual(len(self.service.catalog()['devices']), 1)


if __name__ == '__main__':
    unittest.main()
