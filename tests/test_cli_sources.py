from pathlib import Path

from immo_paris_agent.cli import main
from immo_paris_agent.models import Listing, SourceBatch, SourceEvent
from immo_paris_agent.sources import SOURCE_REGISTRY, register_source
from immo_paris_agent.storage import Storage


class _FakeAdapter:
    name = "fake_test_src"

    def fetch(self, storage: Storage, *, include_seen: bool = False) -> SourceBatch:
        return SourceBatch(
            listings=[
                Listing(
                    site="fake_test_src",
                    site_id="42",
                    url="https://example.com/ad/42",
                    title="T3 Test",
                    price=2000,
                    surface=55.0,
                    rooms=3,
                    bedrooms=2,
                    zipcode="75014",
                    city="Paris",
                )
            ],
            events=[SourceEvent(source="fake_test_src", kind="ok", items_count=1)],
        )


def test_cli_test_source_updates_last_run_without_writing_listings_or_calling_ai(tmp_path: Path, capsys):
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(
        '[polling]\ndatabase_path = "immo.db"\n[ai]\nbackend = "invalid_must_not_be_called"\n',
        encoding="utf-8",
    )

    register_source("fake_test_src", lambda _cfg: _FakeAdapter())
    try:
        rc = main(["-c", str(cfg_file), "test-source", "fake_test_src"])
    finally:
        SOURCE_REGISTRY.pop("fake_test_src", None)

    assert rc == 0
    out = capsys.readouterr().out
    assert "fake_test_src:42" in out
    storage = Storage(tmp_path / "immo.db")
    state = storage.get_source_state("fake_test_src")
    assert state.get("last_run_at") is not None
    # Aucune annonce enregistrée par test-source
    assert storage.get_stats()["listings_seen"] == 0
