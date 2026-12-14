import gzip,hashlib,json,sqlite3
from pathlib import Path
import pytest
from test_web import runtime as web_runtime
from research_crawler.adapters.cache_transfer import register
from research_crawler.web.legacy_cache import CONTENT,SCHEMA,decode_row

def runtime(path):
    paths,store,runner=web_runtime(path);register(runner);return paths,store,runner

def fixture(path,*,inline=False,count=2,gz=False):
    path.mkdir(parents=True,exist_ok=True);database=path/'crawl4ai.db'
    with sqlite3.connect(database) as db:
        db.execute(SCHEMA)
        for number in range(count):
            content={'html':f'<html><body>Original {number}</body></html>','cleaned_html':f'<p>Original {number}</p>',
                'markdown':json.dumps({'raw_markdown':f'Original {number}','markdown_with_citations':f'Original {number}'}),
                'extracted_content':'[]','screenshot':'cG5n'}
            values={}
            for field,text in content.items():
                if inline:values[field]=text;continue
                # Frozen loader treats its original xxh64 key as an opaque filename.
                key=hashlib.sha256(text.encode()).hexdigest()[:16];target=path/CONTENT[field]/key
                target.parent.mkdir(exist_ok=True);target.write_bytes(gzip.compress(text.encode()) if gz else text.encode());values[field]=key
            db.execute('INSERT INTO crawled_data(url,html,cleaned_html,markdown,extracted_content,screenshot,success,media,links,metadata,response_headers,downloaded_files,cached_at) VALUES(?,?,?,?,?,?,1,?,?,?,?,?,?)',
                (f'https://fixture.test/{number}',values['html'],values['cleaned_html'],values['markdown'],values['extracted_content'],values['screenshot'],
                 '{}','{"internal":[],"external":[]}','{}','{"ETag":"version","Set-Cookie":"SECRET"}','[]',1700000000 if number==0 else 0))
    return database

@pytest.mark.asyncio
async def test_plain_source_format_bounded_resume_identity_and_times(tmp_path):
    _,store,runner=runtime(tmp_path/'app');database=fixture(tmp_path/'cache',count=3)
    before=database.read_bytes();params={'database':str(database),'identity_scope':'research-owner','max_records':1}
    job=store.create_job('cache.import',params)
    for number in range(3):
        result=await runner.run(job['id'])
        assert result['status']==('complete' if number==2 else 'partial')
        assert store.counts(job['id'])['records']==number+1
        if number<2:store.transition(job['id'],'pending')
    rows=store.observations(job['id']);assert database.read_bytes()==before
    assert all(r['payload']['source_fetched_at'] is None for r in rows)
    first=next(r for r in rows if r['url'].endswith('/0'))
    assert first['payload']['cache_saved_at'].startswith('2023-11-14')
    assert first['payload']['response_headers']=={'ETag':'version'}
    assert not (tmp_path/'app/cache/web-pages').exists()
    other=store.create_job('cache.import',{**params,'identity_scope':'different-owner','max_records':3})
    assert (await runner.run(other['id']))['status']=='complete'
    assert {r['record_key'] for r in rows}.isdisjoint(r['record_key'] for r in store.observations(other['id']))

@pytest.mark.asyncio
async def test_inline_pause_commit_and_export_roundtrip(tmp_path,monkeypatch):
    _,store,runner=runtime(tmp_path/'app');database=fixture(tmp_path/'cache',inline=True)
    job=store.create_job('cache.import',{'database':str(database),'format':'inline','identity_scope':'archive'})
    original=store.commit_page;paused=False
    def commit(*args,**kwargs):
        nonlocal paused
        result=original(*args,**kwargs)
        if args[2] and not paused:paused=True;store.request_action(job['id'],'pause')
        return result
    monkeypatch.setattr(store,'commit_page',commit)
    assert (await runner.run(job['id']))['status']=='paused'
    store.transition(job['id'],'pending');assert (await runner.run(job['id']))['status']=='complete'
    assert store.counts(job['id'])=={'records':2,'versions':2}
    export=store.create_job('cache.export',{'source_job_id':job['id']})
    result=await runner.run(export['id']);assert result['status']=='complete',result
    receipt=result['summary'];newdb=Path(receipt['database'])
    with sqlite3.connect(newdb) as db:
        db.row_factory=sqlite3.Row;row=dict(db.execute('SELECT * FROM crawled_data ORDER BY url').fetchone())
    decoded,errors=decode_row(row,newdb.parent,'files',4_000_000)
    assert not errors and decoded['markdown']=='Original 0' and decoded['screenshot']=='cG5n'
    for file in receipt['files']:assert hashlib.sha256(Path(file['path']).read_bytes()).hexdigest()==file['sha256']
    imported=store.create_job('cache.import',{'database':str(newdb),'identity_scope':'export-copy'})
    assert (await runner.run(imported['id']))['status']=='complete'

@pytest.mark.asyncio
async def test_missing_blob_is_partial_and_repaired_blob_retry_is_idempotent(tmp_path):
    _,store,runner=runtime(tmp_path/'app');database=fixture(tmp_path/'cache',count=1)
    file=next((database.parent/'html_content').iterdir());data=file.read_bytes();file.unlink()
    job=store.create_job('cache.import',{'database':str(database),'identity_scope':'archive'})
    assert (await runner.run(job['id']))['status']=='partial'
    assert not store.observations(job['id'])[0]['coverage']['complete']
    file.write_bytes(data);store.transition(job['id'],'pending')
    assert (await runner.run(job['id']))['status']=='complete'
    assert store.counts(job['id'])=={'records':1,'versions':2}

@pytest.mark.asyncio
async def test_changed_database_rejected_after_checkpoint(tmp_path):
    _,store,runner=runtime(tmp_path/'app');database=fixture(tmp_path/'cache')
    job=store.create_job('cache.import',{'database':str(database),'identity_scope':'archive','max_records':1})
    assert (await runner.run(job['id']))['status']=='partial'
    with sqlite3.connect(database) as db:db.execute("UPDATE crawled_data SET metadata='{} ' WHERE url LIKE '%/1'")
    store.transition(job['id'],'pending');assert (await runner.run(job['id']))['status']=='failed'
    assert store.counts(job['id'])['records']==1

@pytest.mark.asyncio
async def test_gzip_is_explicit_extension_and_reference_paths_do_not_escape(tmp_path):
    _,store,runner=runtime(tmp_path/'app');database=fixture(tmp_path/'cache',count=1,gz=True)
    for allow,expected in [(False,'partial'),(True,'complete')]:
        job=store.create_job('cache.import',{'database':str(database),'identity_scope':'archive','allow_gzip':allow})
        assert (await runner.run(job['id']))['status']==expected
    row={'html':'../../outside-secret','markdown':'','success':1}
    value,errors=decode_row(row,database.parent,'files',1000)
    assert value['html']=='' and 'html_invalid_reference' in errors
