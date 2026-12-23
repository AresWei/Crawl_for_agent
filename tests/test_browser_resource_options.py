from contextlib import AsyncExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import psutil
import pytest

from helpers.loopback import loopback_server
from research_crawler.core.browser_providers import browser_error_types
from research_crawler.core.errors import BlockedAddress
from research_crawler.web.configs import normalize_params
from research_crawler.web.runtime import WebSession
from test_content_viewport import context


@pytest.mark.browser
@pytest.mark.asyncio
async def test_actual_resource_modes_keep_shared_budget_and_source_memory_flags(tmp_path):
    paths = []
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args): pass
        def do_GET(self):
            paths.append(self.path)
            if '.CSS' in self.path:
                body, mime = b'p{color:rgb(255,0,0)}', 'text/css'
            else:
                body, mime = b'window.loaded=(window.loaded||0)+1;', 'text/javascript'
            self.send_response(200)
            self.send_header('Content-Type', mime)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
    with loopback_server(Handler) as server:
        url = f'http://127.0.0.1:{server.server_port}'
        html = f'<link rel="stylesheet" href="{url}/style.CSS?v=1"><p>source</p><script src="{url}/google-analytics.com/track.js"></script><script src="{url}/app.js"></script>'
        async with AsyncExitStack() as stack:
            params = normalize_params({'browser_config': {'avoid_css':True, 'avoid_ads':True,
                                                         'memory_saving_mode':True}})
            ctx = context(tmp_path, stack, **params, settle_ms=20, session_id='resource')
            web = WebSession(ctx)
            await web.browse('https://fixture.invalid/', html)
            page = web.pages['resource']
            assert await page.evaluate('loaded') == 1
            assert await page.locator('p').evaluate('e=>getComputedStyle(e).color') == 'rgb(0, 0, 0)'
            # --aggressive-cache-discard drops preloaded files, so Chromium fetches them again; without it, see the next test.
            assert set(paths) == {'/app.js'}
            assert web.requests == len(paths)
            receipt = web.details['https://fixture.invalid/']['browser_modes']
            assert receipt['blocked_requests'] >= 2  # The style sheet and the advert script.
            child_commands = []
            for child in psutil.Process().children(recursive=True):
                try:
                    child_commands.append(child.cmdline())
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass
            assert any('--aggressive-cache-discard' in command and '--js-flags=--max-old-space-size=512' in command
                       for command in child_commands)


@pytest.mark.browser
@pytest.mark.asyncio
async def test_each_file_of_a_page_is_requested_once(tmp_path):
    paths = []
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args): pass
        def do_GET(self):
            paths.append(self.path)
            body = b'window.loaded=(window.loaded||0)+1;'
            self.send_response(200)
            self.send_header('Content-Type', 'text/javascript')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
    with loopback_server(Handler) as server:
        html = f'<p>source</p><script src="http://127.0.0.1:{server.server_port}/app.js"></script>'
        async with AsyncExitStack() as stack:
            ctx = context(tmp_path, stack, **normalize_params({'browser_config': {'avoid_ads': True}}),
                          settle_ms=20, session_id='once')
            web = WebSession(ctx)
            await web.browse('https://fixture.invalid/', html)
            assert paths == ['/app.js'] and web.requests == 1


@pytest.mark.browser
@pytest.mark.asyncio
async def test_a_browser_redirect_into_a_private_network_is_not_kept(tmp_path):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args): pass
        def do_GET(self):
            self.send_response(302 if self.path == '/' else 200)
            if self.path == '/':
                self.send_header('Location', f'http://127.0.0.2:{self.server.server_port}/inside')
            self.end_headers()
            if self.path != '/':
                self.wfile.write(b'<p>INTERNAL</p>')
    server = ThreadingHTTPServer(('0.0.0.0', 0), Handler)  # 127.0.0.2 is an address the task did not name.
    Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = f'http://127.0.0.1:{server.server_port}/'
        async with AsyncExitStack() as stack:
            web = WebSession(context(tmp_path, stack, urls=[url], settle_ms=20))
            # Either the check refuses the address, or the watcher has already closed the page.
            with pytest.raises((BlockedAddress, *browser_error_types())):
                await web.browse(url)
            assert url not in web.details
    finally:
        server.shutdown()
        server.server_close()
