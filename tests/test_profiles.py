"""Per-profile spot storage through the MCP tools."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fake_provider import FakeProvider
from mcp.server.mcpserver.exceptions import ToolError

import surf_pal.server as server


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeProvider:
    provider = FakeProvider()
    monkeypatch.setattr(server, "_provider", provider)
    return provider


@pytest.fixture
def profiles(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "profiles"
    monkeypatch.setenv("SURF_PAL_PROFILES_DIR", str(root))
    return root


async def test_all_tools_accept_optional_profile_id() -> None:
    tools = await server.mcp.list_tools()
    assert len(tools) == 13
    for tool in tools:
        props = tool.input_schema["properties"]
        assert "profile_id" in props, f"{tool.name} is missing profile_id"
        assert "profile_id" not in tool.input_schema.get("required", [])
        schema = props["profile_id"]
        variants = schema.get("anyOf", [schema])
        assert any(item.get("type") == "string" for item in variants)
        assert any(item.get("type") == "null" for item in variants)


async def test_profiles_isolate_spots_and_defaults(fake: FakeProvider, profiles: Path) -> None:
    saved_a = await server.mcp.call_tool(
        "save_spot",
        {
            "name": "Home A",
            "aliases": ["a"],
            "lat": -27.158,
            "lng": -48.492,
            "facing_degrees": 90,
            "profile_id": "111",
        },
    )
    assert saved_a.structured_content is not None
    assert saved_a.structured_content["file"] == str(profiles / "111" / "spots.json")

    saved_b = await server.mcp.call_tool(
        "save_spot",
        {
            "name": "Home B",
            "lat": 38.72,
            "lng": -9.14,
            "profile_id": "222",
        },
    )
    assert saved_b.structured_content is not None
    assert saved_b.structured_content["file"] == str(profiles / "222" / "spots.json")

    list_a = await server.mcp.call_tool("list_spots", {"profile_id": "111"})
    list_b = await server.mcp.call_tool("list_spots", {"profile_id": "222"})
    payload_a, payload_b = list_a.structured_content, list_b.structured_content
    assert payload_a is not None and payload_b is not None
    assert [spot["name"] for spot in payload_a["spots"]] == ["Home A"]
    assert [spot["name"] for spot in payload_b["spots"]] == ["Home B"]
    assert payload_a["default"] == "home-a"
    assert payload_b["default"] == "home-b"
    assert payload_a["default_source"] == "spots.json"
    assert payload_b["default_source"] == "spots.json"
    assert payload_a["file"] == str(profiles / "111" / "spots.json")
    assert payload_b["file"] == str(profiles / "222" / "spots.json")

    # Default-spot resolution in the forecast/tide/elevation tools is profile-scoped.
    elevation_a = await server.mcp.call_tool("get_elevation", {"profile_id": "111"})
    elevation_b = await server.mcp.call_tool("get_elevation", {"profile_id": "222"})
    assert elevation_a.structured_content is not None and elevation_b.structured_content is not None
    elevation_calls = [call[1] for call in fake.calls if call[0] == "fetch_elevation"]
    assert elevation_calls == [(-27.158, -48.492), (38.72, -9.14)]

    forecast = await server.mcp.call_tool(
        "surf_forecast",
        {
            "profile_id": "111",
            "start": "2026-12-08T00:00",
            "hours": 1,
            "interval_hours": 1,
            "timezone": "UTC",
        },
    )
    assert forecast.structured_content is not None
    assert forecast.structured_content["spot"]["name"] == "Home A"
    assert forecast.structured_content["spot"]["lat"] == -27.158

    # A spot saved by one profile is not visible to another profile.
    with pytest.raises(ToolError, match="Unknown spot"):
        await server.mcp.call_tool(
            "surf_forecast",
            {
                "spot": "home-a",
                "profile_id": "222",
                "start": "2026-12-08T00:00",
                "hours": 1,
                "timezone": "UTC",
            },
        )


async def test_same_spot_key_is_independent_per_profile(fake: FakeProvider, profiles: Path) -> None:
    for profile_id, lat in (("111", -27.158), ("222", 38.72)):
        result = await server.mcp.call_tool(
            "save_spot",
            {
                "name": "Home",
                "lat": lat,
                "lng": -48.492 if profile_id == "111" else -9.14,
                "profile_id": profile_id,
            },
        )
        assert result.structured_content is not None

    for profile_id, lat in (("111", -27.158), ("222", 38.72)):
        listing = await server.mcp.call_tool("list_spots", {"profile_id": profile_id})
        payload = listing.structured_content
        assert payload is not None
        assert payload["default"] == "home"
        assert len(payload["spots"]) == 1
        assert payload["spots"][0]["lat"] == lat
        assert payload["spots"][0]["name"] == "Home"


async def test_profile_set_default_and_alias_are_scoped(fake: FakeProvider, profiles: Path) -> None:
    for profile_id, name in (("111", "Praia A"), ("222", "Praia B")):
        await server.mcp.call_tool(
            "save_spot",
            {
                "name": name,
                "aliases": ["home"],
                "lat": -27.0 if profile_id == "111" else 38.0,
                "lng": -48.0 if profile_id == "111" else -9.0,
                "profile_id": profile_id,
            },
        )

    set_default = await server.mcp.call_tool(
        "set_default_spot", {"name": "home", "profile_id": "222"}
    )
    payload = set_default.structured_content
    assert payload is not None
    assert payload["default"] == "praia-b"
    assert payload["key"] == "praia-b"
    assert payload["file"] == str(profiles / "222" / "spots.json")

    listing_a = await server.mcp.call_tool("list_spots", {"profile_id": "111"})
    assert listing_a.structured_content is not None
    assert listing_a.structured_content["default"] == "praia-a"
    listing_b = await server.mcp.call_tool("list_spots", {"profile_id": "222"})
    assert listing_b.structured_content is not None
    assert listing_b.structured_content["default"] == "praia-b"


async def test_find_spot_saved_match_is_profile_scoped(
    fake: FakeProvider, profiles: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SURF_PAL_DISABLE_GEOCODER", "1")
    await server.mcp.call_tool(
        "save_spot",
        {"name": "Mariscal", "lat": -27.158, "lng": -48.492, "profile_id": "111"},
    )

    found = await server.mcp.call_tool("find_spot", {"query": "Mariscal", "profile_id": "111"})
    found_payload = found.structured_content
    assert found_payload is not None
    assert found_payload["found"] is True
    assert found_payload["source"] == "spots.json"
    assert found_payload["candidates"][0]["saved_as"] == "mariscal"

    missing = await server.mcp.call_tool("find_spot", {"query": "Mariscal", "profile_id": "222"})
    missing_payload = missing.structured_content
    assert missing_payload is not None
    assert missing_payload["found"] is False
    assert missing_payload["source"] is None


async def test_global_default_spot_env_does_not_leak_into_profiles(
    fake: FakeProvider, profiles: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SURF_PAL_DEFAULT_SPOT", "home-a")
    await server.mcp.call_tool(
        "save_spot",
        {"name": "Home A", "lat": -27.158, "lng": -48.492, "profile_id": "111"},
    )

    listing = await server.mcp.call_tool("list_spots", {"profile_id": "333"})
    payload = listing.structured_content
    assert payload is not None
    assert payload["spots"] == []
    assert payload["default"] is None
    assert payload["default_source"] is None

    with pytest.raises(ToolError, match="Provide `lat` and `lng`"):
        await server.mcp.call_tool(
            "surf_forecast", {"profile_id": "333", "start": "2026-12-08T00:00", "hours": 1}
        )


async def test_legacy_storage_still_works_with_profiles_dir_set(
    fake: FakeProvider, profiles: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    legacy_file = tmp_path / "legacy-spots.json"
    monkeypatch.setenv("SURF_PAL_SPOTS_FILE", str(legacy_file))

    saved = await server.mcp.call_tool(
        "save_spot", {"name": "Legacy", "lat": -27.158, "lng": -48.492}
    )
    payload = saved.structured_content
    assert payload is not None
    assert payload["file"] == str(legacy_file)
    assert legacy_file.is_file()
    assert not profiles.exists() or not any(profiles.iterdir())

    listing = await server.mcp.call_tool("list_spots", {})
    listing_payload = listing.structured_content
    assert listing_payload is not None
    assert [spot["name"] for spot in listing_payload["spots"]] == ["Legacy"]
    assert listing_payload["default"] == "legacy"


@pytest.mark.parametrize(
    "bad_id",
    ["../evil", "12/34", "abc", "123 456", "", "-1", "1" * 21],
)
async def test_invalid_profile_id_is_rejected(
    fake: FakeProvider, profiles: Path, bad_id: str
) -> None:
    with pytest.raises(ToolError, match="Invalid profile_id"):
        await server.mcp.call_tool("list_spots", {"profile_id": bad_id})
    with pytest.raises(ToolError, match="Invalid profile_id"):
        await server.mcp.call_tool(
            "save_spot",
            {
                "name": "Bad",
                "lat": 0.0,
                "lng": 0.0,
                "profile_id": bad_id,
            },
        )
    assert not profiles.exists() or not list(profiles.rglob("spots.json"))


async def test_profile_id_requires_profiles_dir(
    fake: FakeProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SURF_PAL_PROFILES_DIR", raising=False)
    with pytest.raises(ToolError, match="SURF_PAL_PROFILES_DIR is not set"):
        await server.mcp.call_tool("list_spots", {"profile_id": "111"})


async def test_profile_tools_without_spots_do_not_touch_legacy_storage(
    fake: FakeProvider, profiles: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    legacy_file = tmp_path / "legacy.json"
    monkeypatch.setenv("SURF_PAL_SPOTS_FILE", str(legacy_file))
    legacy_file.write_text('{"spots": {}, "default": "ghost"}', encoding="utf-8")

    class _Osm:
        async def reverse(self, lat: float, lng: float) -> Any:
            return None

        async def coastline(self, lat: float, lng: float) -> Any:
            from surf_pal.osm import Coastline

            return Coastline()

    monkeypatch.setattr(server, "_osm", _Osm())
    described = await server.mcp.call_tool(
        "describe_spot", {"lat": -27.17, "lng": -48.50, "profile_id": "111"}
    )
    assert described.structured_content is not None
    assert described.structured_content["proposal"] == {"lat": -27.17, "lng": -48.5}

    check = await server.mcp.call_tool("check_api_key", {"profile_id": "111"})
    assert check.structured_content is not None
    assert check.structured_content["ok"] is True
