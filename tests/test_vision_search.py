from research_crawler.core.records import Record, canonical_json
from research_crawler.core.store import Store
from research_crawler.search.local import LocalSearch


def test_generated_visual_claims_and_creation_are_purged_but_ocr_asr_remain(tmp_path):
    store=Store(tmp_path/'search.db')
    job=store.create_job('fixture',{})
    store.transition(job['id'],'running')
    records=[
        Record('local_media','visual_claim','vision','',{'text':'needle invented visual claim'}),
        Record('local_creation','generated_image','creation','',{'text':'needle generated content'}),
        Record('local_media','ocr','ocr','',{'text':'needle recognized source text'}),
        Record('local_media','transcript','asr','',{'text':'needle transcribed source speech'}),
        Record('web','page','page','https://example.test',{'text':'needle original page'}),
    ]
    store.commit_page(job['id'],'records',records,next_cursor=None,exhausted=True)
    store.transition(job['id'],'complete')
    search=LocalSearch(store)
    search.search('needle')
    # Simulate an existing index built by the older permissive release. Refresh
    # must remove already-indexed generated text, not just skip future inserts.
    with store.connection() as db:
        db.execute('DROP TABLE search_local_docs')
        db.execute('DROP TABLE search_local_fts')
        db.execute("""CREATE VIRTUAL TABLE search_local_fts USING fts5(
            record_key UNINDEXED, content_hash UNINDEXED, fields_json UNINDEXED,
            title, body, tokenize='unicode61')""")
        for record in records[:2]:
            db.execute('INSERT INTO search_local_fts VALUES(?,?,?,?,?)',
                (record.key,record.content_hash,canonical_json(record.payload),'',record.payload['text']))
    result=search.search('needle')
    assert {item['record_key'] for item in result['results']}=={record.key for record in records[2:]}
    with store.connection() as db:
        keys={row['record_key'] for row in db.execute('SELECT record_key FROM search_local_fts')}
    assert not keys.intersection(record.key for record in records[:2])
