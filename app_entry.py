"""Loopback entry point for the public trial edition."""

import argparse
import json
import re
import sys
import webbrowser
from pathlib import Path
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / 'higgsfield-workbench'))
from server import WorkbenchHandler, WorkbenchServer


RELEASE = '0.3.7-beta.1'
SITE = ROOT / 'public_site'
PAGES = {'/': ('index.html', 'text/html'), '/app.js': ('app.js', 'text/javascript'),
         '/style.css': ('style.css', 'text/css'), '/workbench/settings.js': ('settings.js', 'text/javascript'),
         '/sample.mp4': ('sample.mp4', 'video/mp4')}
READ = {'/api/library', '/api/generation/capabilities', '/api/generation/jobs', '/api/workbench/settings',
        '/api/workbench/session', '/api/workbench/integrations'}
WRITE = {'/api/media-upload', '/api/generation/jobs', '/api/workbench/settings', '/api/workbench/key', '/api/workbench/check'}
JOB = r'/api/generation/jobs/[a-f0-9]{32}'
REQUEST = r'/api/generation/requests/[A-Za-z0-9_-]{16,100}'
MEDIA = r'/media/[a-f0-9]{64}'


class PublicHandler(WorkbenchHandler):
    def do_GET(self):
        path = urlsplit(self.path).path
        if path == '/api/workbench/info' or path in PAGES:
            try:
                self.check_host()
            except Exception as error:
                return self.json({'error': str(error)}, 403)
            if path == '/api/workbench/info':
                return self.json({'app': 'local-creative-workbench', 'edition': 'public-beta', 'version': RELEASE,
                                  'access': 'local-direct'})
            filename, mime = PAGES[path]
            file = ROOT / 'higgsfield-workbench' / filename if path.startswith('/workbench/') else SITE / filename
            if mime.startswith('text/'):
                return self.bytes(file.read_bytes(), mime + '; charset=utf-8')
            return self.file(file)
        if path in READ or re.fullmatch(f'(?:{JOB}(?:/export)?|{REQUEST}|{MEDIA})', path):
            return super().do_GET()
        self.json({'error': 'Route not found.'}, 404)

    def do_POST(self):
        path = urlsplit(self.path).path
        if path in WRITE or re.fullmatch(f'{JOB}/(?:cancel|check)', path):
            return super().do_POST()
        self.json({'error': 'Route not found.'}, 404)

    def do_HEAD(self):
        self.send_error(405)


class PublicServer(WorkbenchServer):
    def finish_request(self, request, address):
        PublicHandler(request, address, self)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=19467)
    parser.add_argument('--no-open', action='store_true')
    parser.add_argument('--data', type=Path, default=ROOT / 'runtime/public-beta')
    args = parser.parse_args()
    with PublicServer(args.data, args.port) as server:
        url = f'http://127.0.0.1:{server.server_port}/'
        print(f'Local Film Workbench {RELEASE}: {url}', flush=True)
        if not args.no_open:
            webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == '__main__':
    main()
