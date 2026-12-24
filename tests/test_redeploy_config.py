from scripts.redeploy_preserving_config import replacement_body


def test_image_rollout_preserves_auth_and_all_host_options():
    original = {"Config": {"Image": "old", "Env": ["TOKEN=secret", "OAUTH=unchanged"],
                           "User": "memorybridge", "Cmd": ["memorybridge-server"]},
                "HostConfig": {"NetworkMode": "host", "ReadonlyRootfs": True,
                               "Mounts": [{"Source": "/source", "Target": "/target", "ReadOnly": True}]}}
    body = replacement_body(original, "new")
    assert body["Env"][:2] == original["Config"]["Env"]
    assert body["HostConfig"] == original["HostConfig"]
    assert body["User"] == "memorybridge"
    assert body["Cmd"] == ["memorybridge-server"]
    assert original["Config"]["Image"] == "old"


def test_search_v2_override_is_explicit_and_other_environment_is_preserved():
    original = {
        "Config": {"Image": "old", "Env": ["TOKEN=secret", "MEMORY_SEARCH_V2=false"]},
        "HostConfig": {"NetworkMode": "host"},
    }
    body = replacement_body(original, "new", search_v2=True)
    assert "MEMORY_SEARCH_V2=true" in body["Env"]
    assert "MEMORY_SEARCH_V2=false" not in body["Env"]
    assert "TOKEN=secret" in body["Env"]
    assert original["Config"]["Env"][-1] == "MEMORY_SEARCH_V2=false"


def test_search_dimension_and_vector_reuse_are_explicit_environment_overrides():
    original = {
        "Config": {"Image": "old", "Env": ["TOKEN=secret", "MEMORYBRIDGE_SEARCH_INDEX_DIM=1024"]},
        "HostConfig": {"NetworkMode": "host"},
    }
    body = replacement_body(
        original,
        "new",
        search_index_dim="768",
        search_reuse_vector_collections="legacy_memory",
        search_min_vector_score="0.60",
    )
    assert "MEMORYBRIDGE_SEARCH_INDEX_DIM=768" in body["Env"]
    assert "MEMORYBRIDGE_SEARCH_INDEX_DIM=1024" not in body["Env"]
    assert "MEMORYBRIDGE_SEARCH_REUSE_VECTOR_COLLECTIONS=legacy_memory" in body["Env"]
    assert "MEMORYBRIDGE_SEARCH_MIN_VECTOR_SCORE=0.60" in body["Env"]
    assert "TOKEN=secret" in body["Env"]
