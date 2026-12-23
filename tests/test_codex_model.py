"""Transport fixtures only: no Codex account request, browser, or GPU use."""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from research_crawler.intelligence import codex_model as module
from research_crawler.intelligence.codex_model import CodexModelClient
from research_crawler.intelligence.model_types import LocalModelUnavailable


@pytest.fixture
def client(tmp_path):
    exe=tmp_path/'codex.exe';exe.write_bytes(b'fixture-not-executable')
    return CodexModelClient(tmp_path,executable=exe)


def install_account(monkeypatch,client,*,status=b'Logged in using ChatGPT',answer='{"ok":true}',events=None):
    calls=[]
    async def run(args,**kwargs):
        calls.append((args,kwargs))
        if args==['--version']:return 0,b'codex-cli fixture',b'',[]
        if args==['login','status']:return 0,b'',status,[]
        kwargs['final_path'].write_text(answer,encoding='utf-8')
        return 0,b'',b'',events if events is not None else [{'type':'turn.completed','usage':{'input_tokens':20,'cached_input_tokens':3,'output_tokens':7}}]
    monkeypatch.setattr(client,'_run',run)
    return calls


def test_child_environment_retains_account_without_key_overrides(monkeypatch,tmp_path):
    for name in ('OPENAI_API_KEY','CODEX_API_KEY','OPENAI_BASE_URL','AZURE_OPENAI_ENDPOINT','CODEX_MODEL_PROVIDER'):
        monkeypatch.setenv(name,'fixture-secret')
    monkeypatch.setenv('CODEX_HOME','F:/existing-account')
    env=module.child_environment(tmp_path)
    assert env['CODEX_HOME']=='F:/existing-account'
    assert env['TEMP']==str(tmp_path/'temp')
    assert not any(k.startswith(('OPENAI_','CODEX_API_','AZURE_OPENAI_')) for k in env)
    assert 'CODEX_MODEL_PROVIDER' not in env
    assert module.os.environ['OPENAI_API_KEY']=='fixture-secret'


@pytest.mark.asyncio
@pytest.mark.parametrize('status',[b'Logged in using an API key',b'Not logged in',b'Logged in using ChatGPT\nUnexpected account warning'])
async def test_only_exact_chatgpt_identity_allowed(client,monkeypatch,status):
    calls=install_account(monkeypatch,client,status=status)
    health=await client.health()
    assert health['available'] is False and health['api_fallback'] is False
    assert client.cache_identity is None
    with pytest.raises(LocalModelUnavailable):await client.complete([{'role':'user','content':'answer'}])
    assert all(args in (['--version'],['login','status']) for args,_ in calls)
    assert not (client.root/'runs').exists()


@pytest.mark.asyncio
async def test_pure_answer_schema_and_honest_identity_receipt(client,monkeypatch):
    calls=install_account(monkeypatch,client)
    assert client.cache_identity is None
    health=await client.health()
    assert health['available'] and health['model_id']=='gpt-6.3-astra'
    assert not health['network_validated'] and not health['quota_checked']
    schema={'type':'object','properties':{'ok':{'type':'boolean'}},'required':['ok'],'additionalProperties':False}
    result=await client.complete([{'role':'system','content':'Answer from the quoted source.'},{'role':'user','content':'data'}],
        temperature=0,max_tokens=128,response_format={'type':'json_schema','json_schema':{'name':'answer','schema':schema}})
    args,options=calls[-1]
    assert args[0]=='exec' and args[-1]=='-'
    assert args[args.index('--model')+1]=='gpt-6.3-astra'
    assert 'model_reasoning_effort="max"' in args
    assert result.usage['requested_reasoning_effort']=='max'
    assert result.served_model is None
    for flag in ('--ignore-user-config','--ephemeral','--skip-git-repo-check','--json','--output-schema'):
        assert flag in args
    assert '--ignore-rules' not in args
    for feature in module.DISABLED_FEATURES:assert args[args.index(feature)-1]=='--disable'
    assert 'daemon_auto_start' in args
    for setting in ('forced_login_method="chatgpt"','web_search="disabled"','project_doc_max_bytes=0','mcp_servers={}'):
        assert setting in args
    assert args[args.index('--sandbox')+1]=='read-only'
    assert args[args.index('-C')+1]==str(options['cwd'])
    assert options['cwd'].is_relative_to(client.root/'runs') and list(options['cwd'].iterdir())==[]
    assert json.loads(Path(args[args.index('--output-schema')+1]).read_text())==schema
    assert b'"messages"' in options['stdin'] and b'soft length request' in options['stdin']
    assert result.model=='gpt-6.3-astra' and result.finish_reason=='completed'
    assert result.usage['prompt_tokens']==20 and result.usage['completion_tokens']==7
    assert result.usage['total_tokens']==27 and result.usage['cached_input_tokens']==3
    assert result.usage['token_limit_enforcement']=='soft_prompt_only'
    receipt=json.loads(Path(result.usage['receipt']).read_text())
    assert receipt['temperature_enforcement']=='not_forwarded_no_verified_cli_control'
    assert receipt['offline'] is False and receipt['gpu_used'] is False and receipt['api_key_used'] is False
    assert receipt['input_chars']==len('Answer from the quoted source.')+len('data')
    assert receipt['max_input_chars']==200000 and receipt['input_character_unit']=='unicode_code_points'
    assert receipt['identity']['actual_server_model']=='not_reported'
    assert receipt['identity']['requested_reasoning_effort']=='max'
    client.executable.write_bytes(b'changed')
    assert client.cache_identity is None


@pytest.mark.asyncio
async def test_context_identity_ready_before_cache_lookup_and_health_reuses_check(client,monkeypatch):
    calls=install_account(monkeypatch,client)
    async with client:
        assert client.cache_identity['model_id']=='gpt-6.3-astra'
        assert len(calls)==2
        assert (await client.health())['available']
        assert len(calls)==2
        await client.complete([{'role':'user','content':'a'}])
        assert [args for args,_ in calls].count(['login','status'])==2


@pytest.mark.asyncio
async def test_input_budgets_before_cli(client,monkeypatch):
    async def unexpected(*args,**kwargs):pytest.fail('Must reject before starting CLI')
    monkeypatch.setattr(client,'_run',unexpected)
    for kwargs in ({'max_tokens':1025},{'temperature':float('nan')},{'response_format':{'type':'json_object'}}):
        with pytest.raises(ValueError):await client.complete([{'role':'user','content':'a'}],**kwargs)
    with pytest.raises(ValueError):await client.complete([{'role':'user','content':'a'*200001}])


@pytest.mark.parametrize('limit',[0,300001,True,1.5])
def test_input_character_configuration_hard_ceiling(tmp_path,limit):
    with pytest.raises(ValueError,match='character limit'):
        CodexModelClient(tmp_path,max_input_chars=limit)


@pytest.mark.asyncio
async def test_long_collected_source_and_configured_boundary(tmp_path,monkeypatch):
    exe=tmp_path/'codex.exe';exe.write_bytes(b'fixture')
    client=CodexModelClient(tmp_path,executable=exe,max_input_chars=300000)
    calls=install_account(monkeypatch,client)
    result=await client.complete([{'role':'user','content':'源'*300000}])
    receipt=json.loads(Path(result.usage['receipt']).read_text())
    assert receipt['input_chars']==300000 and receipt['max_input_chars']==300000
    assert receipt['token_limit_enforcement']=='soft_prompt_only'
    before=len(calls)
    with pytest.raises(ValueError,match='character budget'):
        await client.complete([{'role':'user','content':'源'*300001}])
    assert len(calls)==before


@pytest.mark.asyncio
@pytest.mark.parametrize('failure',['schema','size','missing_turn'])
async def test_final_contract_failures_have_owned_receipt(client,monkeypatch,failure):
    client.max_output_bytes=1024
    install_account(monkeypatch,client,answer='x'*1025 if failure=='size' else '{"ok":"wrong"}',
        events=[] if failure=='missing_turn' else None)
    schema={'type':'object','properties':{'ok':{'type':'boolean'}},'required':['ok']}
    with pytest.raises(LocalModelUnavailable):
        await client.complete([{'role':'user','content':'a'}],response_format={'type':'json_schema','json_schema':{'schema':schema}})
    receipts=list((client.root/'runs').glob('codex-*/receipt.json'))
    assert len(receipts)==1 and json.loads(receipts[0].read_text())['status']=='failed'
    assert receipts[0].with_name('final.txt').exists()


@pytest.mark.parametrize('item_type',['command_execution','mcp_tool_call','web_search','browser','file_change','todo_list'])
def test_tool_events_fail_closed(item_type):
    with pytest.raises(LocalModelUnavailable,match='tool or command'):
        module._event({'type':'item.completed','item':{'type':item_type}})


class FakeProcess:
    def __init__(self,stdout=b'',*,done=False):
        self.pid=44123;self.returncode=0 if done else None
        self.stdout=asyncio.StreamReader();self.stderr=asyncio.StreamReader()
        self.stdout.feed_data(stdout)
        self.stdin=SimpleNamespace(write=lambda data:None,drain=self.drain,close=lambda:None)
        self.finished=asyncio.Event()
        if done:self.finish(0)
    async def drain(self):pass
    def finish(self,code):
        self.returncode=code;self.stdout.feed_eof();self.stderr.feed_eof();self.finished.set()
    async def wait(self):
        await self.finished.wait();return self.returncode


def fake_lifecycle(monkeypatch,process):
    stopped=[];started=asyncio.Event()
    async def launch(*args,**kwargs):started.set();return process
    monkeypatch.setattr(module.asyncio,'create_subprocess_exec',launch)
    monkeypatch.setattr(module,'_identity',lambda pid:{'pid':pid,'create_time':123.5,'exe':'fixture.exe'})
    monkeypatch.setattr(module,'_observe_owned',lambda owner,seen:None)
    loop=asyncio.get_running_loop()
    def stop(owner,seen):
        stopped.append((owner,dict(seen)));loop.call_soon_threadsafe(process.finish,-1)
    monkeypatch.setattr(module,'_stop_owned',stop)
    return stopped,started


@pytest.mark.asyncio
async def test_timeout_closes_exact_owned_process(client,monkeypatch):
    process=FakeProcess();stopped,_=fake_lifecycle(monkeypatch,process)
    with pytest.raises(LocalModelUnavailable,match='timed out'):
        await client._run(['exec'],cwd=client.root,timeout=.02)
    assert stopped[0][0]=={'pid':44123,'create_time':123.5,'exe':'fixture.exe'}
    assert process.returncode==-1 and not client._active


@pytest.mark.asyncio
async def test_aclose_cancels_and_reaps_active_owned_process(client,monkeypatch):
    process=FakeProcess();stopped,started=fake_lifecycle(monkeypatch,process)
    task=asyncio.create_task(client._run(['exec'],cwd=client.root,timeout=20))
    await started.wait();await asyncio.sleep(0)
    await client.aclose()
    with pytest.raises(asyncio.CancelledError):await task
    assert len(stopped)==1 and process.returncode==-1 and not client._active
    with pytest.raises(LocalModelUnavailable,match='closed'):await client._run([],cwd=client.root)


@pytest.mark.asyncio
async def test_tool_jsonl_rejected_and_receipt_retained(client,monkeypatch,tmp_path):
    event=b'{"type":"item.started","item":{"type":"command_execution","command":"never executed by this fixture"}}\n'
    process=FakeProcess(event);stopped,_=fake_lifecycle(monkeypatch,process)
    folder=tmp_path/'receipt';folder.mkdir()
    with pytest.raises(LocalModelUnavailable,match='tool or command'):
        await client._run(['exec'],cwd=tmp_path,folder=folder,timeout=1)
    assert stopped and (folder/'events.jsonl').read_bytes()==event
    assert json.loads((folder/'owned-cleanup.json').read_text())['returncode']==-1


@pytest.mark.asyncio
async def test_jsonl_byte_budget_stops_worker(client,monkeypatch,tmp_path):
    process=FakeProcess(b'x'*5000);stopped,_=fake_lifecycle(monkeypatch,process)
    client.max_event_bytes=4096
    folder=tmp_path/'receipt';folder.mkdir()
    with pytest.raises(LocalModelUnavailable,match='byte limit'):
        await client._run(['exec'],cwd=tmp_path,folder=folder,timeout=1)
    assert stopped and (folder/'events.jsonl').stat().st_size<=4096


def test_cleanup_rejects_reused_pid(monkeypatch):
    calls=[]
    class Process:
        def __init__(self,pid):self.pid=pid
        def create_time(self):return 222.0
        def terminate(self):calls.append(self.pid)
        def children(self,recursive=False):pytest.fail('Wrong identity must not be traversed')
    monkeypatch.setattr(module.psutil,'Process',Process)
    monkeypatch.setattr(module.psutil,'wait_procs',lambda values,timeout:([],[]))
    module._stop_owned({'pid':123,'create_time':111.0},{456:{'pid':456,'create_time':111.0}})
    assert not calls


@pytest.mark.asyncio
async def test_actual_reader_parses_turn_usage(client,monkeypatch,tmp_path):
    events=[{'type':'thread.started','thread_id':'fixture'},{'type':'item.completed','item':{'type':'agent_message','text':'ok'}},
        {'type':'turn.completed','usage':{'input_tokens':4,'output_tokens':1}}]
    process=FakeProcess(('\n'.join(json.dumps(e) for e in events)+'\n').encode(),done=True)
    stopped,_=fake_lifecycle(monkeypatch,process)
    folder=tmp_path/'receipt';folder.mkdir()
    code,_,_,parsed=await client._run(['exec'],cwd=tmp_path,folder=folder)
    assert code==0 and parsed==events and not stopped

def test_desktop_discovery_keeps_up_with_versioned_installation(tmp_path):
    import os

    root = tmp_path / 'OpenAI' / 'Codex' / 'bin'
    for name in ('1abc000000000001', '2abc000000000002', 'diagnostic-unrelated'):
        exe = root / name / 'codex.exe'
        exe.parent.mkdir(parents=True)
        exe.touch()
    legacy = root / 'codex.exe'
    legacy.touch()
    older, newer = (root / name / 'codex.exe' for name in ('1abc000000000001', '2abc000000000002'))
    os.utime(older, (1000, 1000))
    os.utime(newer, (2000, 2000))
    assert module.desktop_executable(tmp_path) == newer.resolve()
    newer.unlink()
    assert module.desktop_executable(tmp_path) == older.resolve()
    older.unlink()
    assert module.desktop_executable(tmp_path) == legacy.resolve()


@pytest.mark.asyncio
async def test_missing_cli_reports_unavailable_without_attempting_fallback(tmp_path, monkeypatch):
    monkeypatch.setattr(module, 'resolve_codex_executable', lambda _explicit: None)
    client = CodexModelClient(tmp_path)
    result = await client.health()
    assert not result['available'] and result['api_fallback'] is False
    assert 'not found' in result['reason']
    assert client.cache_identity is None
