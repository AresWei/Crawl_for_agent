import hashlib,json
from pathlib import Path

from research_crawler.core import doctor


def digest(data):return hashlib.sha256(data).hexdigest()


def source_fixture(root):
    def write(name,data):
        path=root/name;path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(data)
    for label in ('crawl4ai','mediacrawler'):
        archive=b'archive-'+label.encode();license=b'license-'+label.encode()
        write('upstream/'+label+'.zip',archive);write('licenses/'+label+'/LICENSE',license)
        data={'archive_path':'upstream/'+label+'.zip','archive_sha256':digest(archive),'commit':'abc','repository':'https://example.com/'+label}
        if label=='crawl4ai':data['license']={'path':'licenses/'+label+'/LICENSE','sha256':digest(license)}
        else:data['files']=[{'path':'LICENSE','sha256':digest(license)}]
        write('source-freeze-'+label+'.json',json.dumps(data).encode())
    write('src/research_crawler/web/a.py',b'original')
    write('src/research_crawler/web/source-manifest.json',json.dumps({'files':[{'target':'a.py','target_sha256':digest(b'original')}]}).encode())


def test_source_hashes_detect_target_and_license_changes(tmp_path):
    source_fixture(tmp_path)
    assert all(x['status']=='pass' for x in doctor.source_checks(tmp_path))
    (tmp_path/'src/research_crawler/web/a.py').write_bytes(b'tampered')
    (tmp_path/'licenses/mediacrawler/LICENSE').write_bytes(b'relicensed')
    failures=[x['path'] for x in doctor.source_checks(tmp_path) if x['status']=='error']
    assert failures==['licenses/mediacrawler/LICENSE','src/research_crawler/web/a.py']


def test_source_manifest_cannot_hash_external_file(tmp_path):
    source_fixture(tmp_path)
    target=tmp_path/'src/research_crawler/web/source-manifest.json'
    target.write_text(json.dumps({'files':[{'target':'../../../../outside.txt','target_sha256':'0'*64}]}))
    assert doctor.source_checks(tmp_path)[-1]['reason']=='path_outside_project'


def test_asset_inventory_never_verifies_large_weight_hash(tmp_path,monkeypatch):
    path=tmp_path/'models/weights.bin';path.parent.mkdir();path.write_bytes(b'damaged')
    manifest=tmp_path/'runtime/media-model-manifest.json';manifest.parent.mkdir()
    manifest.write_text(json.dumps({'files':[{'path':'models/weights.bin','sha256':digest(b'original'),'bytes':8}]}))
    original_hash=doctor._hash
    def guard(path):
        assert path.name!='weights.bin'
        return original_hash(path)
    monkeypatch.setattr(doctor,'_hash',guard)
    item=doctor.asset_inventory(tmp_path)['manifests'][0]['files'][0]
    assert item['present'] and not item['hash_verified_now'] and not item['size_matches']


def test_dependency_check_missing_incompatible_and_markers(tmp_path):
    (tmp_path/'pyproject.toml').write_text('[project]\ndependencies=["httpx[http2]>=0.28", "absent"]')
    packages=[{'environment':'venv','name':'httpx','version':'0.28.1','requires':['dep>=2','winonly;sys_platform == "impossible"']},
              {'environment':'venv','name':'dep','version':'1','requires':[]}]
    result=doctor.dependency_checks(tmp_path,packages)
    assert {(x['reason'],x['package']) for x in result}=={('version_mismatch','httpx'),('application_requirement_unsatisfied','absent')}


def test_sbom_preserves_environment_identity_and_unknown_licenses(tmp_path,monkeypatch):
    source_fixture(tmp_path)
    data=[{'environment':env,'name':'Example_Package','version':'1.0','requires':[],
           'license_expression':None,'license_name':None,'license_status':'unknown','metadata_sha256':'a'*64}
          for env in ['venv','media-model-venv']]
    monkeypatch.setattr(doctor,'installed_inventory',lambda root:data)
    result=doctor.build_sbom(tmp_path)
    assert result['bomFormat']=='CycloneDX'
    components=[x for x in result['components'] if x['name']=='Example_Package']
    assert len({x['bom-ref'] for x in components})==2
    assert all('licenses' not in x for x in components)
    known={x['bom-ref'] for x in result['components']}|{'research-crawler'}
    assert all(edge in known for item in result['dependencies'] for edge in item['dependsOn'])


def test_doctor_does_not_read_secret_stores(tmp_path,monkeypatch):
    source_fixture(tmp_path)
    (tmp_path/'pyproject.toml').write_text('[project]\ndependencies=[]')
    state=tmp_path/'state';state.mkdir();(state/'api-token').write_text('never-output-this-secret')
    original=Path.read_text
    def guard(path,*args,**kwargs):
        assert not path.resolve().is_relative_to(state)
        return original(path,*args,**kwargs)
    monkeypatch.setattr(Path,'read_text',guard)
    result=doctor.diagnose(tmp_path)
    assert 'never-output-this-secret' not in json.dumps(result)
    assert not result['interpreter']['project_owned']
