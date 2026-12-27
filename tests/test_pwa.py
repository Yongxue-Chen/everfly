import json
import os
import struct
import unittest

from cryptography.fernet import Fernet

os.environ.setdefault('MASTER_SECRET_KEY', Fernet.generate_key().decode())
os.environ.setdefault('FLASK_SECRET_KEY', 'test-only')

from app import app


class WebAppTests(unittest.TestCase):
    def test_public_worker_can_control_app_routes(self):
        with app.test_client().get('/service-worker.js') as response:
            self.assertEqual(response.status_code, 200)
            self.assertIn('javascript', response.mimetype)
            self.assertTrue(response.cache_control.no_cache)
            # The browser test checks that only app files are ever stored.
            self.assertNotIn(b'/api/', response.data)

    def test_manifest_and_icons(self):
        client = app.test_client()
        with client.get('/static/manifest.webmanifest') as response:
            self.assertEqual(response.mimetype, 'application/manifest+json')
            manifest = json.loads(response.data)
        self.assertEqual(manifest['display'], 'standalone')
        self.assertEqual(manifest['start_url'], '/profile')
        for path in [manifest['start_url'], *(item['url'] for item in manifest['shortcuts'])]:
            self.assertEqual(app.url_map.bind('localhost').match(path)[0], 'index')
        icons = manifest['icons'] + [dict(src='/static/images/app-180.png', sizes='180x180')]
        for icon in icons:
            with client.get(icon['src']) as image:
                self.assertEqual(image.mimetype, 'image/png')
                width, height = struct.unpack('>II', image.data[16:24])
                self.assertEqual(icon['sizes'], f'{width}x{height}')
