from pathlib import Path
from unittest.mock import MagicMock

from immo_paris_agent.config import GmailSourceConfig, SecretsConfig
from immo_paris_agent.sources.gmail_imap import GmailIMAPSource, build_imap_from_query
from immo_paris_agent.storage import Storage


def test_build_imap_from_query():
    assert build_imap_from_query([]) == ["ALL"]
    assert build_imap_from_query(["seloger.com"]) == ["FROM", '"seloger.com"']
    assert build_imap_from_query(["seloger.com", "jinka.fr", "leboncoin.fr"]) == [
        "OR",
        "FROM",
        '"seloger.com"',
        "OR",
        "FROM",
        '"jinka.fr"',
        "FROM",
        '"leboncoin.fr"',
    ]


def test_baseline_ignores_spoofed_display_name_and_skips_in_fetch(tmp_path: Path):
    cfg = GmailSourceConfig(allowed_domains=["seloger.com", "jinka.fr"])
    secrets = SecretsConfig(gmail_user="u@gmail.com", gmail_app_password="abcdefghijklmnop")
    source = GmailIMAPSource(cfg, secrets)
    storage = Storage(tmp_path / "immo.db")

    # Simule une réponse IMAP contenant 1 vrai mail SeLoger + 1 spam dont le nom d'affichage contient seloger.com
    fake_conn = MagicMock()
    hdr_real = (
        b"From: SeLoger <alertes@mail.seloger.com>\r\n"
        b"Subject: 1 nouvelle annonce : Paris\r\n"
        b"Message-ID: <real-1@seloger.com>\r\n\r\n"
    )
    hdr_spoof = (
        b"From: seloger.com <promo@spam.org>\r\n"
        b"Subject: Offre promo\r\n"
        b"Message-ID: <spoof-2@spam.org>\r\n\r\n"
    )
    full_real = hdr_real + b"Appartement 3 pieces Paris 75011 - 2000 EUR\r\n"

    def fake_uid(cmd, *args):
        if cmd == "SEARCH":
            return ("OK", [b"101 102"])
        if cmd == "FETCH":
            uid_arg, spec = args[0], args[1]
            if "101,102" in uid_arg:
                return (
                    "OK",
                    [
                        (b"1 (UID 101 BODY[HEADER.FIELDS (FROM SUBJECT MESSAGE-ID)] {120}", hdr_real),
                        b")",
                        (b"2 (UID 102 BODY[HEADER.FIELDS (FROM SUBJECT MESSAGE-ID)] {110}", hdr_spoof),
                        b")",
                    ],
                )
            if uid_arg == "101" and "HEADER" in spec:
                return ("OK", [(b"1 (BODY[HEADER]", hdr_real)])
            if uid_arg == "102" and "HEADER" in spec:
                return ("OK", [(b"2 (BODY[HEADER]", hdr_spoof)])
            if uid_arg == "101" and "BODY.PEEK[]" in spec:
                return ("OK", [(b"1 (BODY[]", full_real)])
        return ("OK", [])

    fake_conn.uid.side_effect = fake_uid
    source._open_connection = MagicMock(return_value=fake_conn)

    headers = source.fetch_all_matching_headers()
    assert len(headers) == 1
    assert headers[0][0] == "<real-1@seloger.com>"
    assert headers[0][1] == "seloger"

    added = storage.mark_emails_seen_bulk(headers)
    assert added == 1
    assert storage.is_email_seen("<real-1@seloger.com>")
    assert not storage.is_email_seen("<spoof-2@spam.org>")

    # Après baseline, fetch_recent_emails ne doit plus retourner le mail baseliné
    recent = source.fetch_recent_emails(already_seen_check=storage.is_email_seen)
    assert recent == []
