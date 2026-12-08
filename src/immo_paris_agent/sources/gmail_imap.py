from __future__ import annotations

import email
import imaplib
import logging
import re
from datetime import datetime, timedelta, timezone
from email.header import decode_header
from email.message import Message
from email.utils import parseaddr
from urllib.parse import urlparse

from bs4 import BeautifulSoup

from ..config import GmailSourceConfig, SecretsConfig
from ..models import RawEmail

logger = logging.getLogger(__name__)

_URL_RE = re.compile(r"https?://[^\s<>\"')]+", re.IGNORECASE)

_IGNORED_URL_FRAGMENTS = (
    "unsubscribe",
    "desabon",
    "désabon",
    "optout",
    "privacy",
    "confidentialite",
    "mentions-legales",
    "cgu",
    "cgv",
    "facebook.com",
    "instagram.com",
    "twitter.com",
    "x.com",
    "linkedin.com",
    "youtube.com",
    "tiktok.com",
    "apple.com/app",
    "play.google.com",
    "apps.apple.com",
    "mailto:",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".svg",
    ".ico",
    "/help",
    "/aide",
    "/faq",
    "/contact",
    "manage-alerts",
    "parametres",
)

_SOURCE_HINTS = (
    ("seloger", ("seloger", "logic-immo")),
    ("gensdeconfiance", ("gensdeconfiance", "gens de confiance")),
    ("jinka", ("jinka", "loueragile")),
    ("leboncoin", ("leboncoin",)),
)


def decode_mime_header(value: str | None) -> str:
    if not value:
        return ""
    parts: list[str] = []
    for chunk, charset in decode_header(value):
        if isinstance(chunk, bytes):
            encoding = charset or "utf-8"
            try:
                parts.append(chunk.decode(encoding, errors="replace"))
            except LookupError:
                parts.append(chunk.decode("utf-8", errors="replace"))
        else:
            parts.append(chunk)
    return "".join(parts).strip()


def detect_source(sender: str, subject: str, body: str = "") -> str:
    haystack = f"{sender} {subject}".lower()
    for source_name, keywords in _SOURCE_HINTS:
        if any(k in haystack for k in keywords):
            return source_name
    body_low = body[:1000].lower()
    for source_name, keywords in _SOURCE_HINTS:
        if any(k in body_low for k in keywords):
            return source_name
    return "autre"


def sender_matches_domains(sender: str, allowed_domains: list[str]) -> bool:
    if not allowed_domains:
        return True
    _, addr = parseaddr(sender)
    addr_low = (addr or sender).lower()
    if "@" not in addr_low:
        return False
    domain = addr_low.split("@", 1)[1]
    for allowed in allowed_domains:
        a = allowed.lower().lstrip(".")
        if domain == a or domain.endswith(f".{a}"):
            return True
    return False


def html_to_text(html: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "head", "noscript"]):
        tag.decompose()
    text = soup.get_text(separator="\n")
    lines = [re.sub(r"\s+", " ", line).strip() for line in text.splitlines()]
    non_empty = [line for line in lines if line]
    return "\n".join(non_empty)


def extract_candidate_urls(html: str, text: str) -> list[str]:
    urls: list[str] = []
    seen: set[str] = set()

    if html:
        soup = BeautifulSoup(html, "html.parser")
        for a in soup.find_all("a", href=True):
            href = str(a["href"]).strip()
            if href.startswith(("http://", "https://")):
                urls.append(href)

    for match in _URL_RE.findall(text or ""):
        urls.append(match.rstrip(".,;:!?)]"))

    cleaned: list[str] = []
    for url in urls:
        low = url.lower()
        if any(bad in low for bad in _IGNORED_URL_FRAGMENTS):
            continue
        parsed = urlparse(url)
        if not parsed.netloc:
            continue
        # Évite les liens vers la racine pure d'un site (ex: https://www.seloger.com/)
        if parsed.path in ("", "/") and not parsed.query:
            continue
        if url not in seen:
            seen.add(url)
            cleaned.append(url)
    return cleaned[:25]


def _decode_part_payload(part: Message) -> str:
    payload = part.get_payload(decode=True)
    if payload is None:
        raw = part.get_payload()
        return raw if isinstance(raw, str) else ""
    charset = part.get_content_charset() or "utf-8"
    try:
        return payload.decode(charset, errors="replace")
    except LookupError:
        return payload.decode("utf-8", errors="replace")


def parse_email_bytes(uid: str, raw_bytes: bytes) -> RawEmail:
    msg = email.message_from_bytes(raw_bytes)
    sender = decode_mime_header(msg.get("From"))
    subject = decode_mime_header(msg.get("Subject"))
    date = decode_mime_header(msg.get("Date"))
    message_id = (msg.get("Message-ID") or f"uid:{uid}").strip()

    text_parts: list[str] = []
    html_parts: list[str] = []

    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_maintype() == "multipart":
                continue
            disp = str(part.get("Content-Disposition") or "").lower()
            if "attachment" in disp:
                continue
            ctype = part.get_content_type().lower()
            if ctype == "text/plain":
                text_parts.append(_decode_part_payload(part))
            elif ctype == "text/html":
                html_parts.append(_decode_part_payload(part))
    else:
        ctype = msg.get_content_type().lower()
        content = _decode_part_payload(msg)
        if ctype == "text/html":
            html_parts.append(content)
        else:
            text_parts.append(content)

    html_joined = "\n".join(html_parts)
    text_joined = "\n".join(text_parts).strip()
    if html_joined and (not text_joined or len(text_joined) < 120):
        body = html_to_text(html_joined)
    else:
        body = text_joined

    # Garde une taille raisonnable pour le prompt LLM
    body = body[:12000]
    urls = extract_candidate_urls(html_joined, text_joined)
    source = detect_source(sender, subject, body)

    return RawEmail(
        uid=uid,
        message_id=message_id,
        sender=sender,
        subject=subject,
        date=date,
        source=source,
        text_body=body,
        candidate_urls=urls,
        text_plain=text_joined,
        html=html_joined,
    )


def build_imap_from_query(domains: list[str]) -> list[str]:
    """Construit une requête IMAP préfixe `OR FROM ...` pour filtrer côté serveur."""
    cleaned = [d.strip().lstrip(".") for d in domains if d and d.strip()]
    if not cleaned:
        return ["ALL"]
    if len(cleaned) == 1:
        return ["FROM", f'"{cleaned[0]}"']
    # IMAP OR est binaire préfixe : OR (FROM d0) (OR (FROM d1) (FROM d2))
    args: list[str] = []
    for d in cleaned[:-1]:
        args.extend(["OR", "FROM", f'"{d}"'])
    args.extend(["FROM", f'"{cleaned[-1]}"'])
    return args


def _extract_uid_from_fetch_meta(meta: bytes) -> str:
    m = re.search(rb"UID\s+(\d+)", meta)
    return m.group(1).decode("ascii") if m else ""


def _imap_since_date(lookback_days: int) -> str:
    # Format IMAP obligatoire en anglais : DD-Mon-YYYY
    months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
    dt = datetime.now(timezone.utc) - timedelta(days=max(1, lookback_days))
    return f"{dt.day:02d}-{months[dt.month - 1]}-{dt.year}"


class GmailIMAPSource:
    """Lit les alertes immobilières depuis Gmail via IMAP."""

    def __init__(self, cfg: GmailSourceConfig, secrets: SecretsConfig) -> None:
        self.cfg = cfg
        self.secrets = secrets

    def _open_connection(self, force_readonly: bool = False) -> imaplib.IMAP4_SSL:
        if not self.secrets.gmail_user or not self.secrets.gmail_app_password:
            raise ValueError(
                "GMAIL_USER et GMAIL_APP_PASSWORD doivent être définis dans .env "
                "(utilise un Mot de passe d'application Google)."
            )
        conn = imaplib.IMAP4_SSL(self.cfg.imap_host, self.cfg.imap_port, timeout=30)
        try:
            conn.login(self.secrets.gmail_user, self.secrets.gmail_app_password)
            mailbox = self.cfg.mailbox
            if " " in mailbox and not (mailbox.startswith('"') and mailbox.endswith('"')):
                mailbox = f'"{mailbox}"'
            readonly = True if force_readonly else (not self.cfg.mark_as_read)
            status, _ = conn.select(mailbox, readonly=readonly)
            if status != "OK":
                raise RuntimeError(f"Impossible de sélectionner la boîte IMAP '{self.cfg.mailbox}'.")
            return conn
        except Exception:
            try:
                conn.logout()
            except Exception:
                pass
            raise

    def fetch_all_matching_headers(self, batch_size: int = 200) -> list[tuple[str, str, str, str]]:
        """Récupère les en-têtes de tous les mails des domaines autorisés (pour `baseline`), sans borne de date."""
        conn = self._open_connection(force_readonly=True)
        matched: list[tuple[str, str, str, str]] = []
        try:
            query_args = build_imap_from_query(self.cfg.allowed_domains)
            status, data = conn.uid("SEARCH", None, *query_args)
            if status != "OK" or not data or not data[0]:
                return []

            uids = data[0].decode("ascii", errors="ignore").split()
            for start in range(0, len(uids), batch_size):
                chunk = uids[start : start + batch_size]
                uid_set = ",".join(chunk)
                f_status, f_data = conn.uid(
                    "FETCH", uid_set, "(UID BODY.PEEK[HEADER.FIELDS (FROM SUBJECT MESSAGE-ID)])"
                )
                if f_status != "OK" or not f_data:
                    continue
                for idx_item, item in enumerate(f_data):
                    if not isinstance(item, tuple) or len(item) < 2:
                        continue
                    meta_bytes, hdr_bytes = item[0], item[1]
                    if not isinstance(hdr_bytes, (bytes, bytearray)):
                        continue
                    uid = _extract_uid_from_fetch_meta(meta_bytes if isinstance(meta_bytes, bytes) else b"")
                    if not uid and idx_item + 1 < len(f_data) and isinstance(f_data[idx_item + 1], bytes):
                        uid = _extract_uid_from_fetch_meta(f_data[idx_item + 1])
                    hdr_msg = email.message_from_bytes(hdr_bytes)
                    sender = decode_mime_header(hdr_msg.get("From"))
                    if not sender_matches_domains(sender, self.cfg.allowed_domains):
                        continue
                    subject = decode_mime_header(hdr_msg.get("Subject"))
                    msg_id = (hdr_msg.get("Message-ID") or f"uid:{uid}").strip()
                    source = detect_source(sender, subject)
                    matched.append((msg_id, source, sender, subject))
        finally:
            try:
                conn.logout()
            except Exception:
                pass
        return matched

    def fetch_recent_emails(
        self,
        already_seen_check=None,
        lookback_days: int | None = None,
    ) -> list[RawEmail]:
        conn = self._open_connection()
        results: list[RawEmail] = []
        try:
            since = _imap_since_date(lookback_days if lookback_days is not None else self.cfg.lookback_days)
            status, data = conn.uid("SEARCH", None, "SINCE", since)
            if status != "OK" or not data or not data[0]:
                return []

            uids = data[0].decode("ascii", errors="ignore").split()
            # Plus récents en premier, dans la limite configurée
            for uid in reversed(uids[-200:]):
                if len(results) >= self.cfg.max_emails_per_run:
                    break
                # Pré-filtre léger sur l'en-tête From + Message-ID sans marquer comme lu
                hdr_status, hdr_data = conn.uid(
                    "FETCH", uid, "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT MESSAGE-ID)])"
                )
                if hdr_status != "OK" or not hdr_data or not isinstance(hdr_data[0], tuple):
                    continue
                hdr_msg = email.message_from_bytes(hdr_data[0][1])
                sender = decode_mime_header(hdr_msg.get("From"))
                msg_id = (hdr_msg.get("Message-ID") or f"uid:{uid}").strip()

                if already_seen_check and already_seen_check(msg_id):
                    continue
                if not sender_matches_domains(sender, self.cfg.allowed_domains):
                    continue

                body_status, body_data = conn.uid("FETCH", uid, "(BODY.PEEK[])")
                if body_status != "OK" or not body_data or not isinstance(body_data[0], tuple):
                    continue
                raw_email = parse_email_bytes(uid, body_data[0][1])
                results.append(raw_email)
        finally:
            try:
                conn.logout()
            except Exception:
                pass
        # Renvoie du plus ancien au plus récent pour un flux Discord chronologique
        return list(reversed(results))

    def mark_as_read(self, uids: list[str]) -> None:
        if not uids or not self.cfg.mark_as_read:
            return
        conn = self._open_connection()
        try:
            for uid in uids:
                conn.uid("STORE", uid, "+FLAGS", r"(\Seen)")
        finally:
            try:
                conn.logout()
            except Exception:
                pass
