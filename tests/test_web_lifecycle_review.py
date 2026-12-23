"""Independent review regressions: optional enrichment must not erase sources."""
from pathlib import Path
import ssl

import httpx
import pytest

from test_tls_evidence import tls_site
from test_web import runtime


@pytest.mark.asyncio
async def test_tls_export_failure_keeps_http_source_and_parsed_certificate(tmp_path, tls_site, monkeypatch):
    url, pem, _ = tls_site
    import research_crawler.web.runtime as module
    from research_crawler.core.sessions import open_http
    async def trusted_fixture(context, **kwargs):
        return await open_http(context, transport=httpx.AsyncHTTPTransport(
            verify=ssl.create_default_context(cafile=str(pem))), **kwargs)
    monkeypatch.setattr(module, "open_http", trusted_fixture)
    original_write = Path.write_bytes
    def fail_one_export(path, data):
        # Let JSON and DER succeed; a single optional PEM export is unwritable.
        if ".tls.pem" in path.name:
            raise PermissionError("fixture TLS export failure")
        return original_write(path, data)
    monkeypatch.setattr(Path, "write_bytes", fail_one_export)
    paths, store, runner = runtime(tmp_path)
    job = store.create_job("web.collect", {"urls": [url], "render": "http",
        "fetch_ssl_certificate": True, "max_pages": 1})
    result = await runner.run(job["id"])
    assert result["status"] == "partial", result
    observations = store.observations(job["id"])
    assert len(observations) == 1, "Optional TLS export failure discarded the captured page"
    payload = observations[0]["payload"]
    assert "Verified fixture source" in payload["markdown"]
    evidence = payload["tls"]
    assert evidence["status"] == "unavailable" and evidence["reason"] == "certificate_export_failed"
    assert evidence["certificate"]["fingerprint"]
    assert set(evidence["exports"]) == {"json", "der"}
    assert evidence["failed_exports"] == ["pem"]
    assert not list(paths.run(job["id"]).glob("*.tmp"))


@pytest.mark.asyncio
@pytest.mark.parametrize("option", ["llm_content_filter", "llm_extraction", "schema_inference", "llm_tables"])
async def test_local_model_options_are_rejected_not_silently_ignored(tmp_path, option):
    _, store, runner = runtime(tmp_path)
    job = store.create_job("web.collect", {"raw_html": "<article><p>Original evidence.</p></article>",
        option: {}, "max_pages": 1})
    result = await runner.run(job["id"])
    assert result["status"] == "failed", result
    assert store.observations(job["id"]) == []
