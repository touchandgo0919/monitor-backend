import importlib.util
import json
import os
import tempfile
import time
import unittest
from pathlib import Path


class SessionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        config = Path(cls.temp.name) / 'config.json'
        config.write_text(json.dumps({'nodes': []}))
        os.environ['VPS_MONITOR_CONFIG'] = str(config)
        os.environ['VPS_MONITOR_DB'] = str(Path(cls.temp.name) / 'test.db')
        spec = importlib.util.spec_from_file_location('monitor_server_test', Path(__file__).with_name('server.py'))
        cls.server = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.server)

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def setUp(self):
        self.server.SESSIONS.clear()
        self.handler = self.server.Handler.__new__(self.server.Handler)
        self.handler.headers = {'Cookie': 'vps_session=test-cookie'}
        self.key = self.server.session_hash('test-cookie')
        self.server.SESSIONS[self.key] = {
            'home_token': 'home-token', 'expires': time.time() + 3600,
            'checked': time.time() - 60, 'last_ok': time.time() - 60,
        }

    def test_temporary_home_outage_keeps_recently_verified_admin(self):
        self.server.home_admin = lambda token: 'unavailable'
        self.assertTrue(self.handler.signed_in())

    def test_revoked_home_admin_loses_access(self):
        self.server.home_admin = lambda token: 'denied'
        self.assertFalse(self.handler.signed_in())
        self.assertNotIn(self.key, self.server.SESSIONS)

    def test_long_home_outage_ends_access(self):
        self.server.home_admin = lambda token: 'unavailable'
        self.server.SESSIONS[self.key]['last_ok'] = time.time() - 901
        self.assertFalse(self.handler.signed_in())


if __name__ == '__main__':
    unittest.main()
