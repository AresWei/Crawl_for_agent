from pathlib import Path
import pytest
from research_crawler.web.nlp_chunking import source_ranges
from research_crawler.web.semantic_processing import CosineStrategy


def test_source_ranges_preserve_normalized_whitespace_and_overlap():
    text = 'alpha\n beta\t gamma  delta'
    result = source_ranges(text, ['alpha beta gamma', 'beta gamma delta'])
    assert all(item['mapped'] for item in result)
    assert result[0]['exact_match'] is False
    assert text[result[1]['start']:result[1]['end']] == 'beta\t gamma  delta'
    assert result[1]['start'] < result[0]['end']


def test_source_ranges_disambiguate_repeated_sentences():
    text = 'Same. Same. Last.'
    result = source_ranges(text, ['Same.', 'Same.', 'Last.'])
    assert [item['start'] for item in result] == [0,6,12]


def test_source_ranges_preserve_identity_whitespace_and_regex_substrings():
    text=' \nalpha\t beta \n'
    assert source_ranges(text,[text])[0]['end']==len(text)
    result=source_ranges('prefix中间suffix other',['中间','suffix','other'])
    assert [item['start'] for item in result]==[6,8,15]
    assert all(item['exact_match'] for item in result)
    assert source_ranges('prefixINSIDEsuffix INSIDE',['INSIDE'])[0]['start']==6


def test_normalized_repeated_source_uses_earliest_sequence():
    result=source_ranges('same\t words same words',['same words','same words'])
    assert [item['start'] for item in result]==[0,12]
    assert [item['exact_match'] for item in result]==[False,True]


def test_large_normalized_source_maps_overlapping_windows():
    words=['word'+str(i) for i in range(20000)]
    text='\t\n'.join(words)
    chunks=[' '.join(words[i:i+100]) for i in range(0,len(words),80)]
    result=source_ranges(text,chunks)
    assert len(result)==250
    for chunk,item in zip(chunks,result,strict=True):
        assert item['mapped']
        assert text[item['start']:item['end']].split()==chunk.split()


def test_cluster_budget_rejects_before_loading_model():
    class NoModel:
        def encode(self,*args,**kwargs):
            raise AssertionError('must not load model')
    strategy = CosineStrategy(embedder=NoModel(),max_sections=1)
    with pytest.raises(ValueError, match='budget'):
        strategy.run('', ['a','b'])


def test_empty_cluster_never_invokes_model():
    class NoModel:
        def encode(self,*args,**kwargs):
            raise AssertionError('must not load model')
    assert CosineStrategy(embedder=NoModel()).run('', []) == []


def test_local_model_hashes_detect_changed_bytes(tmp_path):
    import hashlib
    from research_crawler.web.semantic_embeddings import verify_files
    path = tmp_path/'model.onnx'
    path.write_bytes(b'original')
    manifest = {'files':[{'path':'model.onnx','bytes':8,'sha256':hashlib.sha256(b'original').hexdigest()}]}
    verify_files(tmp_path,manifest)
    path.write_bytes(b'changed!')
    with pytest.raises(ValueError,match='identity mismatch'):
        verify_files(tmp_path,manifest)


def test_raw_extraction_preserves_section_boundaries():
    strategy = CosineStrategy(embedder=None)
    strategy.run = lambda url,sections,**kwargs: sections
    assert strategy.extract('', 'alpha\n\nbeta') == ['alpha','beta']
    assert strategy.extract('', 'alpha<|DEL|>beta') == ['alpha','beta']


@pytest.mark.asyncio
@pytest.mark.parametrize('cancel',[True,False])
async def test_async_worker_cancel_and_timeout_settle_real_process(tmp_path,cancel):
    import asyncio
    import os
    import sys
    import psutil
    from research_crawler.web.semantic_runtime import SemanticRuntime
    pid_file = tmp_path/'worker.pid'
    runtime = SemanticRuntime(tmp_path)
    code = 'import os,time,pathlib; pathlib.Path('+repr(str(pid_file))+').write_text(str(os.getpid())); time.sleep(30)'
    runtime._launch = lambda: ([sys.executable,'-c',code],dict(os.environ))
    task = asyncio.create_task(runtime.arun({},timeout=30 if cancel else 1))
    for _ in range(100):
        if pid_file.exists():
            break
        await asyncio.sleep(0.02)
    assert pid_file.exists()
    pid = int(pid_file.read_text())
    if cancel:
        task.cancel()
    with pytest.raises(asyncio.CancelledError if cancel else asyncio.TimeoutError):
        await task
    assert not psutil.pid_exists(pid)
