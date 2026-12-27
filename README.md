# immo-paris-agent

Agent local de veille locative à **Paris intra-muros (75)** pour une recherche d'un appartement **4 pièces / 3 chambres minimum** en colocation à trois.

## Comment ça fonctionne (architecture hybride)

1. **Collecte structurée multi-sources :**
   - **SeLoger** via alertes e-mail Gmail IMAP (parseur pur sur `text/plain`, résolution sécurisée d'un seul lien `/annonce/location/.../<ID>` par bloc sans jamais suivre la redirection ni toucher aux liens de désinscription).
   - **Leboncoin** en direct via la bibliothèque **`lbc`** *(accès non officiel, intervalle ≥ 10 min et pause persistée de 30 min en cas de blocage DataDome)*.
   - **Jinka** via son API privée *(accès non officiel par jeton de session `LA_API_TOKEN`, intervalle ≥ 5 min ; couvre de nombreuses agences et Gens de Confiance)*.
   - **Gens de Confiance** via alertes e-mail Gmail IMAP *(mis en « plus tard » — voir `docs/actions-humaines.md`)*.
2. **Déduplication SQLite (`data/immo.db`) :** clé canonique `site:site_id` + détection d'empreinte inter-sites (code postal + loyer + surface).
3. **Règles dures avant IA :** rejet sans consommer de crédits IA si hors budget, hors bornes de pièces / chambres / surface, hors Paris (`75xxx`) ou si l'annonce écrit qu'elle refuse la colocation. Les champs inconnus sont transmis avec la mention **« à vérifier »**.
4. **Temps de trajet en transports à 8h30 (jour ouvré), un seuil par colocataire :** calcul automatique via **Île-de-France Mobilités (PRIM)** *(gratuit sans CB ; bascule possible sur Google Routes API via `provider = "google"` dans `config.toml`)*. Chaque destination a son `limit_minutes` (mention **« trajet limite »**) et son `reject_minutes` (rejet). Si l'annonce ne donne que le code postal, une marge de 10 min s'applique et la carte indique **« estimé, à vérifier »**.
5. **Notation IA par lots de 5 (`opencode run --archived`) :** utilise directement ton abonnement **GitHub Copilot** (`github-copilot/gpt-6-luna#low`), sans jamais écraser les données structurées. Reprise unitaire automatique si un lot échoue. Le code ajoute un bonus d'équipement (lave-linge +2, lave-vaisselle, cuisine complète, WC séparés +1, plafond +3) ; un lave-linge impossible à installer écarte l'annonce.
6. **Livraison Discord via Webhook :** cartes vers `#annonces` (score ≥ 6) et `#annonce-secondaire` (score 3–5), plus alertes de santé préfixées `⚠️` en cas de silence diurne (08h–22h), blocage DataDome ou **jeton Jinka expiré**.

---

## Pour continuer le projet

- Plans : `docs/plans/2026-12-27-coloc-a-trois.md` (critères actuels), `docs/plans/2026-12-08-sources-hybrides.md` (sources)
- Actions humaines (fait / à faire / plus tard) : `docs/actions-humaines.md`
- Idées futures (envoi automatique de candidatures, etc.) : `docs/ameliorations-futures.md`

---

## Prérequis avant de candidater (à faire ensemble)

1. **Créer un DossierFacile commun (gratuit, service officiel de l'État)** sur [dossierfacile.logement.gouv.fr](https://www.dossierfacile.logement.gouv.fr/) :
   - Chacun crée son compte et dépose ses justificatifs (pièce d'identité, justificatif de domicile, contrat / certificat de scolarité, 3 derniers bulletins de salaire, dernier avis d'imposition, garants ou **[Visale](https://www.visale.fr/)**).
   - L'un active le mode **« En colocation »** et invite les autres → **un seul lien sécurisé et filigrané** validé en ~24 h.
2. **Compléter `[applicants]` dans `config.toml`** : tant que des textes entre crochets `[...]` restent présents, les cartes Discord affichent *« Brouillon indisponible »* au lieu d'un texte à trous.

---

## Installation rapide (avec `uv`)

```powershell
cd C:\Users\DELL\Documents\Projet\ML-AI\immo-paris-agent
uv sync --extra dev
uv run immo-agent init
```

---

## Guide de configuration des 4 sources

1. **SeLoger (e-mail) :** crée une alerte sur `seloger.com` (Location, Paris, 1 800–3 300 €, 4 pièces et 3 chambres min, 60 m² min) en fréquence **« immédiate »** vers ton Gmail. Les newsletters d'agences (*« dernières exclusivités »*) sont ignorées automatiquement.
2. **Leboncoin (direct, non officiel) :** fais ta recherche sur `leboncoin.fr` (Location, Paris, 1 800–3 300 €, 3 à 4 chambres, tri *Plus récentes*) et colle l'URL dans `[sources.leboncoin_api].search_urls` dans `config.toml` (`enabled = true`). Désactivable à tout moment via `enabled = false`.
3. **Jinka (API privée, non officiel) :** crée ton alerte sur `jinka.fr`, puis récupère ton jeton de session (`F12 → Application → Cookies → https://www.jinka.fr → LA_API_TOKEN`) et colle-le dans `JINKA_ACCESS_TOKEN` dans `.env`.
   - **Sécurité :** ce jeton donne accès à tout ton compte Jinka — ne le colle jamais dans une conversation ou un ticket.
   - **Expiration :** si le jeton expire (HTTP 401/403), le bot envoie une alerte `⚠️` sur Discord avec les étapes pour le renouveler.
4. **Gens de Confiance (e-mail, en « plus tard ») :** quand vous serez prêts, crée une alerte e-mail gratuite sur `gensdeconfiance.com` vers ce même Gmail et passe `gensdeconfiance = 48` dans `[health.silence_hours]` dans `config.toml`.

---

## Configuration des secrets (`.env`)

- **Discord (Webhook) :** renseigne `DISCORD_WEBHOOK_URL` (salon principal) et optionnellement `DISCORD_SECONDARY_WEBHOOK_URL` (`annonce-secondaire`).
- **Gmail IMAP :** crée un mot de passe d'application sur [myaccount.google.com/apppasswords](https://myaccount.google.com/apppasswords) et renseigne `GMAIL_USER` + `GMAIL_APP_PASSWORD`.
- **Trajets (10h00) :** renseigne `IDFM_API_KEY` (gratuit sans CB sur [prim.iledefrance-mobilites.fr](https://prim.iledefrance-mobilites.fr/)) ou `GOOGLE_MAPS_API_KEY`.
- **Jinka :** renseigne `JINKA_ACCESS_TOKEN`.

---

## Commandes disponibles

```powershell
uv run immo-agent init                       # Crée config.toml et .env depuis les exemples
uv run immo-agent baseline                   # Marque l'existant (Gmail, Leboncoin, Jinka) comme vu sans envoi Discord
uv run immo-agent test-source seloger --include-seen  # Teste l'adaptateur SeLoger (sans IA ni écriture d'annonces)
uv run immo-agent test-source leboncoin      # Teste l'adaptateur Leboncoin (respecte les garde-fous)
uv run immo-agent test-source jinka          # Teste l'adaptateur Jinka (affiche les clés brutes + 5 annonces)
uv run immo-agent test-discord               # Envoie une carte fictive sur Discord
uv run immo-agent test-gmail                 # Vérifie la connexion IMAP Gmail
uv run immo-agent test-commute               # Teste les trajets à 10h00 (IDFM / Google)
uv run immo-agent test-ai                    # Teste la notation IA (OpenCode / GitHub Copilot)
uv run immo-agent once                       # Exécute un cycle complet
uv run immo-agent watch                      # Lance la veille en continu (idéal dans un pane Herdr)
uv run immo-agent stats                      # Affiche l'état par source, les compteurs du jour et les coûts IA
uv run immo-agent cost-report                # Génère le rapport HTML autonome des coûts IA (docs/couts-ia.html)
uv run immo-agent forget-rejected            # Purge uniquement les annonces rejetées (après changement de critères)
```
