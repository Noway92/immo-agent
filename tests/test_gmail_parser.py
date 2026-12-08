from email.message import EmailMessage

from immo_paris_agent.sources.gmail_imap import (
    detect_source,
    extract_candidate_urls,
    parse_email_bytes,
    sender_matches_domains,
)


def test_detect_source():
    assert detect_source("alertes@seloger.com", "Nouveau bien à Paris 11") == "seloger"
    assert detect_source("bonjour@gensdeconfiance.com", "Nouvelle location") == "gensdeconfiance"
    assert detect_source("no-reply@jinka.fr", "3 nouvelles annonces") == "jinka"
    assert detect_source("alerte@leboncoin.fr", "Appartement T3") == "leboncoin"
    assert detect_source("news@autre.org", "Bonjour") == "autre"


def test_sender_matches_domains():
    allowed = ["seloger.com", "gensdeconfiance.com", "jinka.fr", "leboncoin.fr"]
    assert sender_matches_domains("SeLoger <alertes@mail.seloger.com>", allowed)
    assert sender_matches_domains("Gens de Confiance <noreply@gensdeconfiance.com>", allowed)
    assert not sender_matches_domains("Promo <promo@spam.com>", allowed)
    assert not sender_matches_domains("fakeseloger.com@evil.com", allowed)


def test_extract_candidate_urls_filters_noise():
    html = """
    <html><body>
      <a href="https://www.seloger.com/annonces/locations/appartement/paris-11/12345.htm">Voir l'annonce</a>
      <a href="https://www.seloger.com/unsubscribe?id=99">Se désabonner</a>
      <a href="https://www.facebook.com/seloger">Facebook</a>
      <a href="https://www.seloger.com/">Accueil</a>
      <img src="https://cdn.seloger.com/photo.jpg" />
    </body></html>
    """
    urls = extract_candidate_urls(html, "")
    assert urls == ["https://www.seloger.com/annonces/locations/appartement/paris-11/12345.htm"]


def test_parse_email_bytes_multipart_html():
    msg = EmailMessage()
    msg["From"] = "Gens de Confiance <alertes@gensdeconfiance.com>"
    msg["Subject"] = "Nouvelle location Paris 11e - 2 chambres"
    msg["Message-ID"] = "<abc123@gensdeconfiance.com>"
    msg["Date"] = "Fri, 04 Dec 2026 09:00:00 +0100"
    msg.set_content("Version texte courte")
    msg.add_alternative(
        """
        <html><body>
          <h1>Appartement 3 pièces 58 m² - 2 100 € CC</h1>
          <p>Paris 75011, 2 vraies chambres indépendantes, idéal colocation.</p>
          <a href="https://gensdeconfiance.com/fr/annonce/appartement-paris-11-98765">Voir le bien</a>
          <a href="https://gensdeconfiance.com/unsubscribe">Me désinscrire</a>
        </body></html>
        """,
        subtype="html",
    )

    parsed = parse_email_bytes("42", msg.as_bytes())
    assert parsed.uid == "42"
    assert parsed.source == "gensdeconfiance"
    assert parsed.message_id == "<abc123@gensdeconfiance.com>"
    assert "58 m²" in parsed.text_body
    assert parsed.candidate_urls == ["https://gensdeconfiance.com/fr/annonce/appartement-paris-11-98765"]
