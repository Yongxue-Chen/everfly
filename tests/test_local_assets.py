import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class LocalAssetsTest(unittest.TestCase):
    """The installed app stayed blank while third-party hosts were slow or unreachable."""

    def test_pages_wait_for_no_other_host(self):
        for page in (ROOT / 'templates').glob('*.html'):
            tags = re.findall(r'<(?:link|script|img)\b[^>]*(?:href|src)="(?:https?:)?//[^"]*"', page.read_text())
            self.assertEqual(tags, [], page.name)

    def test_every_referenced_file_exists(self):
        for page in (ROOT / 'templates').glob('*.html'):
            for path in re.findall(r'(?:href|src)="(/static/[^"?{]+)', page.read_text()):
                self.assertTrue((ROOT / path[1:]).is_file(), f'{page.name}: {path}')
        for sheet in (ROOT / 'static/vendor').rglob('*.css'):
            for ref in re.findall(r'url\(["\']?([^)"\']+)', sheet.read_text()):
                if not ref.startswith(('data:', '#')) and not ref.endswith('.ttf'):
                    self.assertTrue((sheet.parent / ref.split('?')[0].split('#')[0]).is_file(), f'{sheet.name}: {ref}')


if __name__ == '__main__':
    unittest.main()
