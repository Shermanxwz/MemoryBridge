import json
from unittest.mock import AsyncMock, Mock

import pytest

from memorybridge import grounding
from memorybridge.config import Settings

EXAMPLE = {"fact_key": "infra.example.host", "domain": "infra", "statement": "Project Alpha runs on a workstation."}


@pytest.mark.asyncio
async def test_no_input_does_not_access_host_or_database(monkeypatch):
    monkeypatch.delenv("MEMORYBRIDGE_GROUNDING_FILE", raising=False)
    client = Mock()
    monkeypatch.setattr(grounding, "QdrantHTTP", client)
    assert (await grounding.run_reality_grounding(Settings()))["enabled"] is False
    client.assert_not_called()


@pytest.mark.asyncio
async def test_observation_sync_is_explicit_and_closes_store(monkeypatch, tmp_path):
    path = tmp_path / "observations.json"
    path.write_text(json.dumps([EXAMPLE]))
    path.chmod(0o600)
    monkeypatch.setenv("MEMORYBRIDGE_GROUNDING_FILE", str(path))
    client = AsyncMock()
    store = AsyncMock()
    store.upsert_fact.return_value = {"ok": True}
    store.render_and_store_brief.return_value = {"ok": True}
    monkeypatch.setattr(grounding, "QdrantHTTP", Mock(return_value=client))
    monkeypatch.setattr(grounding, "LivingTruthStore", Mock(return_value=store))
    result = await grounding.run_reality_grounding(Settings(), sync_local_files=False)
    assert result["ok"] and result["facts_processed"] == 1
    store.upsert_fact.assert_awaited_once_with(**EXAMPLE, source="local_observation", authority=4)
    store.render_and_store_brief.assert_awaited_once_with(live_facts_path=None, agents_md_path=None)
    client.close.assert_awaited_once()


@pytest.mark.parametrize("rows", [[EXAMPLE, EXAMPLE], [dict(EXAMPLE, domain="unknown")],
                                  [dict(EXAMPLE, extra=True)], [dict(EXAMPLE, statement="password=" + "x" * 40)],
                                  [dict(EXAMPLE, fact_key="")], {}, [None]])
def test_rejects_invalid_observations(tmp_path, rows):
    path = tmp_path / "input"
    path.write_text(json.dumps(rows))
    path.chmod(0o600)
    with pytest.raises(ValueError):
        grounding.read_observations(path)


def test_rejects_unsafe_source(tmp_path):
    path = tmp_path / "input"
    path.write_text(json.dumps([EXAMPLE]))
    path.chmod(0o666)
    with pytest.raises(ValueError):
        grounding.read_observations(path)
    path.chmod(0o600)
    link = tmp_path / "link"
    link.symlink_to(path)
    with pytest.raises(ValueError):
        grounding.read_observations(link)
