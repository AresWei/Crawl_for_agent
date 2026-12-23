from helpers.jobs import running_context
from helpers.loopback import loopback_server
import asyncio
import hashlib
import json
import time
from contextlib import AsyncExitStack
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import pytest

from test_web import runtime
from research_crawler.core.jobs import JobContext, JobControl
from research_crawler.core.sessions import open_browser
from research_crawler.web.c4a import C4ACompiler, compile, compile_file, validate
from research_crawler.web.c4a.runtime import execute_c4a


@pytest.mark.upstream_source
def test_c4a_source_hashes():
    root = Path(__file__).resolve().parents[1]
    manifest = json.loads((root / 'src/research_crawler/web/c4a/source-manifest.json').read_text())
    for item in manifest['files']:
        assert hashlib.sha256((root / item['source']).read_bytes()).hexdigest() == item['source_sha256']
        assert hashlib.sha256((root / item['destination']).read_bytes()).hexdigest() == item['destination_sha256']


def test_c4a_original_grammar_results_and_diagnostics(tmp_path):
    script = '''SETVAR name = "research"
PROC fill
SET `#name` $name
ENDPROC
fill
WAIT `#ready` 2
WAIT "Done" 2
IF (NOT EXISTS `#missing`) THEN CLICK `#go` ELSE CLEAR `#name`
REPEAT(SCROLL DOWN 20, 2)
DOUBLE_CLICK 12 34
RIGHT_CLICK `#go`
MOVE 1 2
DRAG 1 2 3 4
TYPE "text"
PRESS Enter
KEY_DOWN Shift
KEY_UP Shift
EVAL `document.title='ready'`
GO https://example.test/
BACK
FORWARD
RELOAD'''
    compiled = compile(script)
    assert compiled.success and compiled.metadata['statementCount'] == 18
    assert 'research' in compiled.js_code[0]
    assert json.loads(compiled.to_json())['success']
    assert validate(script).valid
    error = compile('IF (EXISTS `#x`) CLICK `#y`').first_error
    assert error.code == 'E001' and error.line == 1 and error.column > 1
    assert error.to_dict()['suggestions'] and '^' in error.formatted_message
    assert compile('unknown_proc').first_error.code == 'E005'
    assert not compile('PROC a a ENDPROC a').success
    assert not compile('PROC a IF (`true`) THEN a ENDPROC a').success
    assert not compile('USE "anything.c4a"').success
    (tmp_path / 'helper.c4a').write_text('PROC helper WAIT 0.001 ENDPROC', encoding='utf-8')
    (tmp_path / 'main.c4a').write_text('USE "helper.c4a"\nhelper', encoding='utf-8')
    assert compile_file(tmp_path / 'main.c4a').success
    assert not compile('USE "../outside.c4a"', root=tmp_path).success
    assert compile_file(tmp_path / 'absent.c4a').first_error.code == 'E100'


@pytest.fixture
def c4a_site():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = b'''<html><title>Before C4A</title><body><input id="name"><button id="go"
onclick="document.querySelector('#result').textContent=document.querySelector('#name').value">Go</button>
<p id="result">Before</p><script>setTimeout(()=>document.body.insertAdjacentHTML('beforeend','<p id="ready">Ready</p>'),80)</script></body></html>'''
            self.send_response(200)
            self.send_header('Content-Type', 'text/html')
            self.end_headers()
            self.wfile.write(body)
        def log_message(self, *args):
            pass
    with loopback_server(Handler) as server:
        yield f'http://127.0.0.1:{server.server_port}'


@pytest.mark.browser
@pytest.mark.asyncio
async def test_c4a_actual_shared_chromium_commands_and_navigation(tmp_path, c4a_site):
    paths, store, _ = runtime(tmp_path)
    job = store.create_job('web.collect', {})
    async with AsyncExitStack() as resources:
        ctx = running_context(job['id'], {}, store, paths, resources)
        session = await open_browser(ctx)
        page = await session.context.new_page()
        script = f'''GO {c4a_site}/
WAIT `#ready` 2
SETVAR name = "C4A evidence"
PROC submit
SET `#name` $name
CLICK `#go`
ENDPROC
submit
WAIT "C4A evidence" 2
REPEAT(WAIT 0.001, `2`)
IF (EXISTS `#result`) THEN EVAL `document.title = document.querySelector('#result').textContent`
RELOAD
WAIT `#ready` 2
EVAL `document.title = 'After reload'`'''
        result = await execute_c4a(page, {'c4a_script': script}, ctx)
        assert result['success'] and result['completed_statements'] == result['statement_count']
        assert await page.title() == 'After reload'
        assert 'script' not in result and 'jsCode' not in result


@pytest.mark.browser
@pytest.mark.asyncio
async def test_c4a_wait_timeout_eval_error_and_cancel(tmp_path):
    paths, store, _ = runtime(tmp_path)
    job = store.create_job('web.collect', {})
    async with AsyncExitStack() as resources:
        ctx = running_context(job['id'], {}, store, paths, resources)
        session = await open_browser(ctx)
        page = await session.context.new_page()
        await page.set_content('<title>fixture</title>')
        result = await execute_c4a(page, {'c4a_script': 'EVAL `throw new Error("private-value")`'}, ctx)
        assert result['status'] == 'execution_error' and 'private-value' not in json.dumps(result)
        result = await execute_c4a(page, {'c4a_script': 'WAIT `#missing` 1'}, ctx)
        assert result['status'] == 'execution_error' and not page.is_closed()
        result = await execute_c4a(page, {'c4a_script': 'WAIT 10', 'c4a_timeout_seconds': .2}, ctx)
        assert result['status'] == 'timeout' and page.is_closed()
        page = await session.context.new_page()
        pending = asyncio.create_task(execute_c4a(page, {'c4a_script': 'WAIT 30'}, ctx))
        await asyncio.sleep(.1)
        started = time.monotonic()
        store.request_action(job['id'], 'cancel')
        with pytest.raises(JobControl):
            await asyncio.wait_for(pending, 3)
        assert page.is_closed() and time.monotonic() - started < 3


@pytest.mark.browser
@pytest.mark.asyncio
async def test_c4a_collect_records_and_cache_bypass(tmp_path, c4a_site):
    _, store, runner = runtime(tmp_path)
    params = {'urls': [c4a_site], 'render': 'http', 'cache_mode': 'enabled', 'max_depth': 0,
              'c4a_script': 'WAIT `#ready` 2\nSET `#name` "Unified result"\nCLICK `#go`\nEVAL `document.title="C4A collected"`'}
    for _ in range(2):
        job = store.create_job('web.collect', params)
        result = await runner.run(job['id'])
        assert result['status'] == 'complete', result
        record = store.observations(job['id'])[0]
        assert record['payload']['c4a_result']['success']
        assert record['payload']['title'] == 'C4A collected'
        assert 'Unified result' in record['payload']['html']
        assert record['payload']['render_mode'] == 'browser'
        assert not record['coverage']['cached']


@pytest.mark.asyncio
@pytest.mark.parametrize('script,extra,status', [
    ('CLICK no_backtick', {}, 'compilation_error'),
    ('EVAL `throw new Error("secret")`', {}, 'execution_error'),
    ('WAIT 10', {'c4a_timeout_seconds': .2}, 'timeout'),
])
@pytest.mark.browser
async def test_c4a_collect_partial_evidence(tmp_path, c4a_site, script, extra, status):
    _, store, runner = runtime(tmp_path)
    job = store.create_job('web.collect', {'urls': [c4a_site], 'max_depth': 0, 'c4a_script': script, **extra})
    result = await runner.run(job['id'])
    assert result['status'] == 'partial', result
    evidence = store.observations(job['id'])[0]
    assert evidence['payload']['c4a_result']['status'] == status
    assert not evidence['coverage']['complete']

