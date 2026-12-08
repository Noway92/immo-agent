from pathlib import Path

from immo_paris_agent.config import AppConfig, DiscordConfig, SecretsConfig
from immo_paris_agent.discord import DiscordNotifier, build_discord_payload
from immo_paris_agent.models import AnalyzedListing


def test_build_discord_payload_blocks_accidental_mentions(tmp_path: Path):
    cfg = AppConfig(base_dir=tmp_path)
    listing = AnalyzedListing(
        source="leboncoin",
        title="@everyone Super T3 Paris 11e",
        url="https://www.leboncoin.fr/ad/locations/12345",
        price=2150,
        surface=60.0,
        rooms=3,
        bedrooms=2,
        zipcode="75011",
        neighborhood="Voltaire",
        two_real_bedrooms="oui",
        colocation_ok="oui",
        score=8,
        summary="Très bel appart calme sur cour.",
        pros=["2 vraies chambres", "Calme"],
        red_flags=["4e sans ascenseur"],
        draft_message="Bonjour, nous sommes intéressés.",
    )
    payload = build_discord_payload(listing, cfg)
    assert payload["allowed_mentions"] == {"parse": []}
    assert "content" not in payload
    embed = payload["embeds"][0]
    assert embed["color"] == 0x2ECC71
    assert embed["url"] == listing.url
    assert "[Leboncoin]" in embed["title"]


def test_discord_ping_scopes_allowed_mentions(tmp_path: Path):
    cfg = AppConfig(
        base_dir=tmp_path,
        discord=DiscordConfig(ping_on_top_score="<@123456789>", top_score_threshold=8),
    )
    listing = AnalyzedListing(
        source="seloger",
        title="@everyone Pépite 2 chambres",
        url="https://www.seloger.com/annonces/1.htm",
        score=9,
    )
    payload = build_discord_payload(listing, cfg)
    assert payload["content"] == "<@123456789>"
    assert payload["allowed_mentions"] == {"parse": [], "users": ["123456789"]}


def test_discord_routing_primary_secondary_and_drop(tmp_path: Path):
    cfg = AppConfig(
        base_dir=tmp_path,
        discord=DiscordConfig(min_score_primary=6, min_score_secondary=3),
        secrets=SecretsConfig(
            discord_bot_token="tok",
            discord_channel_id="111",
            discord_secondary_channel_id="222",
        ),
    )
    notifier = DiscordNotifier(cfg)
    assert notifier.route_target(8) == "primary"
    assert notifier.route_target(6) == "primary"
    assert notifier.route_target(4) == "secondary"
    assert notifier.route_target(2) is None
