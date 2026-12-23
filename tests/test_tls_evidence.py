import base64
from datetime import datetime,timedelta,timezone
import hashlib
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
import ipaddress
import json
from pathlib import Path
import ssl
import threading

from cryptography import x509
from cryptography.hazmat.primitives import hashes,serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
import httpx
import pytest

from research_crawler.web.tls import SSLCertificate
from test_web import runtime


@pytest.fixture
def tls_site(tmp_path):
    key=rsa.generate_private_key(public_exponent=65537,key_size=2048)
    subject=x509.Name([x509.NameAttribute(NameOID.COMMON_NAME,'Research fixture')])
    cert=(x509.CertificateBuilder().subject_name(subject).issuer_name(subject).public_key(key.public_key())
        .serial_number(x509.random_serial_number()).not_valid_before(datetime.now(timezone.utc)-timedelta(minutes=1))
        .not_valid_after(datetime.now(timezone.utc)+timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address('127.0.0.1'))]),critical=False)
        .add_extension(x509.BasicConstraints(ca=True,path_length=None),critical=True).sign(key,hashes.SHA256()))
    pem=tmp_path/'fixture.pem'; private=tmp_path/'fixture-key.pem'
    pem.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    private.write_bytes(key.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,serialization.NoEncryption()))
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            data=b'<html><title>TLS fixture</title><body><p>Verified fixture source over a TLS connection.</p></body></html>'
            self.send_response(200);self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data)
        def log_message(self,*args):pass
    server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
    context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER);context.load_cert_chain(pem,private)
    server.socket=context.wrap_socket(server.socket,server_side=True)
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    yield f'https://127.0.0.1:{server.server_port}',pem,cert.public_bytes(serialization.Encoding.DER)
    server.shutdown();server.server_close();thread.join(timeout=2)


@pytest.mark.asyncio
async def test_shared_http_tls_certificate_exports_exact_connection(tmp_path,tls_site,monkeypatch):
    url,pem,der=tls_site
    import research_crawler.web.runtime as module
    from research_crawler.core.sessions import open_http
    async def trusted_fixture(context,**kwargs):
        return await open_http(context,transport=httpx.AsyncHTTPTransport(verify=ssl.create_default_context(cafile=str(pem))),**kwargs)
    monkeypatch.setattr(module,'open_http',trusted_fixture)
    _,store,runner=runtime(tmp_path)
    job=store.create_job('web.collect',{'urls':[url],'render':'http','fetch_ssl_certificate':True,'max_pages':1})
    result=await runner.run(job['id'])
    assert result['status']=='complete',result
    payload=store.observations(job['id'])[0]['payload']
    assert payload['render_mode']=='http' and result['summary']['requests']==1
    evidence=payload['tls'];cert=SSLCertificate(evidence['certificate'])
    assert cert.to_der()==der and cert.fingerprint==hashlib.sha256(der).hexdigest()
    assert x509.load_pem_x509_certificate(cert.to_pem().encode()).public_bytes(serialization.Encoding.DER)==der
    for kind,item in evidence['exports'].items():
        assert hashlib.sha256(Path(item['path']).read_bytes()).hexdigest()==item['sha256']
    assert json.loads(cert.to_json())['raw_cert']==base64.b64encode(der).decode()
    assert 'Verified fixture source' in payload['markdown']


@pytest.mark.browser
@pytest.mark.asyncio
async def test_owned_browser_tls_actual_leaf_and_explicit_verification_limit(tmp_path,tls_site):
    url,pem,der=tls_site
    _,store,runner=runtime(tmp_path)
    job=store.create_job('web.collect',{'urls':[url],'render':'browser','fetch_ssl_certificate':True,
        'browser_options':{'ignore_https_errors':True},'max_pages':1})
    result=await runner.run(job['id'])
    assert result['status']=='complete',result
    payload=store.observations(job['id'])[0]['payload']
    evidence=payload['browser_evidence']['tls']
    assert evidence['status']=='observed' and evidence['verification']=='browser errors explicitly ignored'
    assert evidence['certificate']['fingerprint']==hashlib.sha256(der).hexdigest()
    assert Path(evidence['exports']['der']['path']).read_bytes()==der
    assert evidence['chain_complete'] is False
