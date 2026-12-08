from pathlib import Path

from immo_paris_agent.models import RawEmail
from immo_paris_agent.sources.gmail_imap import parse_email_bytes
from immo_paris_agent.sources.seloger_mail import is_seloger_sender, parse_seloger_email

FIXTURES = Path(__file__).parent / "fixtures"


def test_parse_seloger_multi_listings_with_nbsp_and_location():
    mail = parse_email_bytes("1", (FIXTURES / "seloger_multi.eml").read_bytes())
    assert is_seloger_sender(mail.sender)
    res = parse_seloger_email(mail)
    assert not res.is_newsletter
    assert not res.parse_failed
    assert len(res.blocks) == 2

    b1, b2 = res.blocks
    assert b1.price == 2500
    assert "hors charges" in b1.charges_note
    assert b1.rooms == 3
    assert b1.surface == 57.5
    assert b1.zipcode == "75015"
    assert b1.neighborhood == "Dupleix-Motte Picquet"
    assert b1.tracking_url == "https://click.by.seloger.com/?qs=FAKE_AD_1"

    assert b2.price == 1750
    assert b2.rooms == 3
    assert b2.bedrooms == 2
    assert b2.surface == 47.0
    assert b2.zipcode == "75018"
    assert b2.neighborhood == "Clignancourt-Jules Joffrin"
    assert b2.tracking_url == "https://click.by.seloger.com/?qs=FAKE_AD_2"


def test_parse_seloger_different_location_and_baisse_prix():
    mail_diff = parse_email_bytes("2", (FIXTURES / "seloger_different_location.eml").read_bytes())
    res_diff = parse_seloger_email(mail_diff)
    assert len(res_diff.blocks) == 1
    b = res_diff.blocks[0]
    assert b.different_location is True
    assert b.price == 1362
    assert b.surface == 59.73
    assert b.zipcode == "94110"

    mail_baisse = parse_email_bytes("3", (FIXTURES / "seloger_baisse_prix.eml").read_bytes())
    res_baisse = parse_seloger_email(mail_baisse)
    assert len(res_baisse.blocks) == 1
    assert res_baisse.blocks[0].price == 2190
    assert res_baisse.blocks[0].zipcode == "75014"
    assert res_baisse.blocks[0].neighborhood == "Pernety"


def test_parse_seloger_newsletter_ignored_and_stub_triggers_parse_failed():
    nl = RawEmail(
        uid="4",
        message_id="<nl@seloger.com>",
        sender="SeLoger <alertes@mail.seloger.com>",
        subject="PARIS SEINE IMMOBILIER vous adresse ses dernières exclusivités",
        date="Tue, 08 Dec 2026 13:00:00 +0100",
        source="seloger",
        text_body="Exclusivités",
        text_plain="Exclusivités",
    )
    res_nl = parse_seloger_email(nl)
    assert res_nl.is_newsletter is True
    assert res_nl.parse_failed is False
    assert res_nl.blocks == []

    stub = RawEmail(
        uid="5",
        message_id="<stub@seloger.com>",
        sender="SeLoger <alertes@mail.seloger.com>",
        subject="1 nouvelle annonce : Paris",
        date="Tue, 08 Dec 2026 13:00:00 +0100",
        source="seloger",
        text_body="Voir cet e-mail dans votre navigateur",
        text_plain="Voir cet e-mail dans votre navigateur",
    )
    res_stub = parse_seloger_email(stub)
    assert res_stub.is_newsletter is False
    assert res_stub.parse_failed is True
    assert res_stub.blocks == []


def test_dispatch_uses_sender_domain_not_body_mention():
    assert is_seloger_sender("SeLoger <alertes@mail.seloger.com>") is True
    assert is_seloger_sender("Jinka <no-reply@jinka.fr>") is False
    assert is_seloger_sender("Gens de Confiance <bonjour@gensdeconfiance.com>") is False
    assert is_seloger_sender("seloger.com <promo@evil.org>") is False
