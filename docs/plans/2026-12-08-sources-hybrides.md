# Plan : sources d'annonces hybrides et fiabilisées

Convention de planification : aucune (pas d'`AGENTS.md`, pas d'`openspec/`, pas d'ADR, pas de `docs/plans/` préexistant) → fichier de plan simple, règle 5 de `planning-conventions`. Dépôt local sans remote ni issues.

## Objectif

Rendre la collecte d'annonces fiable et complète sur SeLoger, Gens de Confiance (GDC), Jinka et Leboncoin : des adaptateurs de source produisent des annonces normalisées, des règles dures éliminent le hors-critères, et l'IA ne fait plus que noter ce qui reste. Détecter les sources qui se taisent.

Non-objectifs :
- Scraping direct de SeLoger (anti-bot, base de données protégée : décisions de justice contre Jinka).
- Agrégateur payant (MoteurImmo, Regroupe Immo) dans le code ; essai éventuel côté utilisateur.
- Mode d'essai à blanc (`--dry-run`) : refusé par l'utilisateur, les premières cartes vont directement sur Discord.
- Envoi automatique de candidatures (voir `docs/ameliorations-futures.md`), hébergement 24/7, DossierFacile.
- Parseur e-mail GDC : repoussé tant qu'aucun vrai mail d'alerte GDC n'existe.
- MCP dans la boucle de veille : simple enveloppe des mêmes API, du Python direct est plus simple.

## Faits établis (2026-12-08)

- Gmail : 60 mails SeLoger en 27 h, de 06h12 à 22h, aucun la nuit ; plus grand trou diurne observé : 2 h 10. Une dizaine de newsletters « exclusivités » d'agences. Des blocs « pourraient vous intéresser / Localisation différente » hors critères.
- Les mails SeLoger ont une partie `text/plain` où l'URL de tracking de chaque annonce précède la ligne de prix (`1 639 €/mois charges comprises`), suivie de `3 pièces . 70,8 m²`. Tous les liens sont des trackers `click.by.seloger.com/?qs=…` (302). Test sur 25 mails : 35 annonces, 35 résolutions réussies vers `www.seloger.com/annonce/location/.../<ID>`, zéro échec. Les autres liens du mail mènent à l'accueil, `/mes-alertes`, `/mes-alertes/desinscription`, CGU, appli.
- GDC : un seul mail reçu, la sélection générique du matin, pas une alerte. Jinka et Leboncoin : aucune alerte créée.
- Jinka n'a plus SeLoger ni Leboncoin (décisions de justice : SeLoger 16/12/2025, Leboncoin 14/04/2026). Il garde GDC, LocService et des sites d'agences.
- `lbc` fonctionne depuis l'IP de l'utilisateur (5 annonces, aucun blocage). `Ad.attributes` est un `dict[str, Attribute]` avec `rooms`, `bedrooms`, `square`, `furnished`, `energy_rate`, `charges_included`, `monthly_charges`.
- Code actuel :
  - `sources/leboncoin_api.py` itère `ad.attributes` comme une liste : surface, pièces et chambres toujours `None`. Intervalle plancher et pause 30 min existent, mais en mémoire seulement (perdus à chaque lancement de commande).
  - `sources/jinka_api.py` lit déjà `rent, area, room, bedroom, postal_code, city, created_at, furnished` ; seul le lien est faux (`url`/`source_url` n'existent pas ; l'URL de repli est fabriquée). Authentification : en-tête `Authorization: Bearer`.
  - `storage.py` déduplique par hash d'URL : deux trackers SeLoger différents pour la même annonce donnent deux identifiants.
  - `gmail_imap.py` : `RawEmail` ne garde que `text_body` (12 000 caractères) et `candidate_urls` filtré, dédupliqué, plafonné à 25 ; la récupération est bornée (`max_emails_per_run`, `lookback_days`, `uids[-200:]`) et télécharge les corps.
  - `pipeline.py` n'enregistre une annonce qu'après envoi ou filtrage par score ; `analyzer.py` laisse le LLM fixer prix, surface et code postal.
  - Aucune base `data/immo.db` n'existe encore ; le dépôt n'a aucun commit.
- API privée Jinka (d'après `falcononrails/jinka-mcp` et `kajin`, non vérifiée en direct) : `GET /apiv2/alert`, `GET /apiv2/alert/{id}/dashboard?filter&page` → `ads[]` avec en plus `source`, `source_label`, `webview_link`, `expired_at`, `deleted`. Le jeton se lit dans le cookie `LA_API_TOKEN` et s'envoie en Bearer.

## Décisions

Choix de l'utilisateur :
- Stratégie hybride : e-mail pour SeLoger et GDC, API privée Jinka, Leboncoin direct via `lbc`.
- Accès non officiels acceptés avec garde-fous.
- Pas de mode d'essai : on valide en postant directement sur Discord.
- `baseline` : tout mail existant des domaines autorisés (boîte `INBOX`) est marqué vu, sans analyse.
- Trajet > 70 min vers l'une des deux destinations : annonce rejetée ; 60 à 70 min : postée avec la mention « trajet limite ». Seuils configurables (`limit_minutes = 60`, `reject_minutes = 70`) ; ils remplacent `max_minutes`, `reject_over_max` et la pénalité de score actuelle.
- Paris uniquement (précisé par l'utilisateur après Q4, ce qui remplace « pas de rejet sur code postal » pour la banlieue) : `search.paris_only = true` ; code postal connu et hors `75xxx` → rejet « hors Paris » ; code postal inconnu → transmis et marqué « à vérifier » ; `target_areas` ramené aux arrondissements 75001 à 75020. Le trajet reste le critère de jugement à l'intérieur de Paris.
- Lien SeLoger non résolu : 3 essais sur 3 cycles, puis abandon journalisé et compté, jamais de carte sans lien.
- Notation IA par lot de 5 annonces au maximum par appel ; si le lot échoue (réponse invalide, délai), reprise annonce par annonce.
- Rattrapage après un arrêt : la fenêtre de lecture des mails part du dernier passage réussi (au moins `lookback_days`) ; si l'arrêt dépasse 6 h, Leboncoin et Jinka lisent jusqu'à 3 pages au lieu d'une.
- Modèle : `github-copilot/gpt-6-luna#low`, comparé à `github-copilot/claude-haiku-5.5` sur environ 10 vraies annonces en T7 avant de trancher.

Tranchées par le planificateur :
- SeLoger uniquement par e-mail, seul canal sanctionné.
- Identité d'une annonce = `(site, id du site)` avec `site` ∈ `seloger`, `leboncoin`, `jinka` ; pour le chemin IA de secours (mails GDC/Jinka), hash de l'URL canonique comme aujourd'hui. Empreinte inter-sites (CP + loyer + surface) : signale « doublon possible », ne bloque jamais.
- `Listing` remplace `RawListing` partout (migration des adaptateurs et de `analyzer.analyze_listing` en T1a).
- Règles dures avant l'IA pour les adaptateurs structurés. Sur le chemin IA de secours, l'IA extrait d'abord (aucun gain de quota), puis les mêmes règles s'appliquent. Champs structurés jamais écrasés par la réponse de l'IA.
- Une annonce vue (postée ou rejetée) compte comme « élément vu » pour la surveillance des silences ; un rejet enregistré n'est pas ré-évalué tant que `forget-rejected` n'est pas lancé (utile après un changement de budget ou de secteurs).
- Plafond de sécurité `max_cards_per_cycle` (défaut 10) : au-delà, les annonces restantes ne sont pas marquées et repartent au cycle suivant.
- Routage par note : `min_score_primary` (6) → salon principal ; note entre `min_score_secondary` (3) et 5 → salon secondaire s'il est configuré ; sans salon secondaire, une annonce « à vérifier » (champ inconnu) de note ≥ 3 part sur le salon principal avec la mention « à vérifier » plutôt que d'être abandonnée en silence ; note < 3 : abandonnée et comptée.
- Règles dérivées de la config : chambres connues < `min_bedrooms` → rejet ; sinon pièces connues < `min_bedrooms + 1` → rejet ; sinon inconnu = transmis et marqué « à vérifier ». Budget : rejet au-dessus de `budget_max × 1,10` ou sous `budget_min × 0,90` (sémantique charges comprises/hors charges variable selon la source).
- Ordre du pipeline : règles → trajet (rejet > 70 min) → IA (notation) → Discord. Un trajet impossible (localisation inconnue, API en échec ou quota atteint, aucune clé configurée) donne « à vérifier », jamais un rejet ; un avertissement s'affiche au démarrage si aucun fournisseur de trajet n'est actif. L'origine du trajet est « code postal + ville » (centroïde du secteur, la marge de 10 min couvre l'imprécision), avec repli sur la ville lue dans l'URL SeLoger résolue ; les destinations sont géocodées une fois (cache).
- Intervalles : Leboncoin ≥ 10 min, Jinka ≥ 5 min, par source dans `config.toml`, mémorisés en base ; `watch` bat toutes les `polling.interval_seconds` et n'interroge une source que si son intervalle est écoulé.
- Alertes de silence sur le même webhook, préfixées « ⚠️ », au plus une par source et par 24 h.
- Pas de migration SQLite : si une ancienne base est détectée, elle est copiée par l'API de sauvegarde SQLite sous un nom horodaté et une base neuve est créée.
- Chemin IA de secours conservé pour les expéditeurs sans adaptateur.

## Consignes d'exécution

- Aucun « go » implicite : l'agent de build attend que l'utilisateur dise explicitement de lancer. Avant ce « go », seuls sont autorisés la lecture du code, l'écriture de code et de tests, `uv run pytest`, `ocr` et `git`.
- Avant le « go », le build commence par une analyse en lecture seule du code existant face à ce plan (modules touchés, hypothèses du plan à confirmer, écarts), qu'il restitue à l'utilisateur ; il ne code qu'après ce retour.
- Interdits tant que l'utilisateur n'a pas dit « go » : `uv run immo-agent once`, `watch`, `baseline` et `test-source` en réel, tout appel qui poste sur Discord, marque des mails comme vus ou écrit dans la vraie base `data/immo.db`.
- Toute action humaine non encore faite est consignée dans `docs/actions-humaines.md` (créé par le planificateur) ; le build le tient à jour (statut de chaque ligne) et y ajoute toute nouvelle dépendance découverte en route.
- Les idées hors périmètre vont dans `docs/ameliorations-futures.md`.

## Tâches

Ordre : T0 → T1a → T1b → (T2a → T2b, T3, T4) → T5 → T6 → T7. Les tâches partagent `pipeline.py` et `storage.py` : un seul agent, en séquence. Commit après chaque tâche.

### T0. Fondations
- Depends on : rien.
- Files : `cli.py`, `sources/gmail_imap.py`, `storage.py`, `tests/test_baseline.py`.
- Shared resources : boîte Gmail (lecture seule), `data/immo.db`.
- Faire :
  - Commit initial du dépôt, `docs/` inclus, `.archify/` ajouté à `.gitignore`, hors `.env`, `data/`, `.venv` : référence de diff.
  - Sortie console forcée en UTF-8.
  - `baseline` : recherche IMAP côté serveur par domaine expéditeur (`OR FROM …`), sans borne de date, `INBOX` seulement, en-têtes seulement par lots d'UID ; post-filtre par `sender_matches_domains` (le `FROM` de Gmail est une recherche de sous-chaîne) ; marquage « vu » en masse (`executemany`) avec la même clé que le pipeline (`Message-ID`, repli `uid:{uid}`).
- Acceptation : `uv run pytest tests/test_baseline.py` couvre : un mail baseliné n'est plus renvoyé par `fetch_recent_emails(already_seen_check=…)` ; un expéditeur hors domaine dont le nom d'affichage contient « seloger.com » est ignoré. En réel, `uv run immo-agent baseline` affiche un nombre égal à celui d'une recherche IMAP indépendante utilisant le même filtre de domaines, puis `uv run immo-agent once` annonce 0 nouveau mail. L'extension de `baseline` à Leboncoin et Jinka se fait en T3 et T4.

### T1a. Modèle normalisé, stockage v2, événements de source, `test-source`
- Depends on : T0.
- Files : `models.py` (`Listing` remplace `RawListing`, `SourceEvent`), `storage.py`, `sources/__init__.py` (registre `nom → fabrique d'adaptateur`), `sources/base.py` (protocole), `sources/gmail_imap.py` (fenêtre de lecture), `sources/jinka_api.py` et `sources/leboncoin_api.py` (adaptation minimale à `Listing`), `analyzer.py` (prend `Listing`), `pipeline.py`, `cli.py`, `tests/test_storage_v2.py`, `tests/test_cli_sources.py`.
- Shared resources : `data/immo.db`.
- Faire :
  - `seen_listings` v2 : clé unique `(site, site_id)`, `status` (`posted`, `filtered_score`, `rejected`, `baseline`, `abandoned_unresolved`) et `reason`, empreinte ; un rejet n'est compté et journalisé qu'une fois ; `seen_emails` conservé tel quel dans le schéma v2.
  - `source_state` : dernier passage, fin de pause, dernier élément, dernier succès, erreurs consécutives ; consommé par les adaptateurs pour que intervalles et pauses survivent aux redémarrages.
  - Interface `SourceEvent` typée (`ok`, `blocked`, `auth_expired`, `error`, `parse_failed`), avec compteurs optionnels, émise par les adaptateurs et consommée par le pipeline.
  - `test-source <nom>` : met à jour `last_run` (intervalle respecté), n'écrit aucune annonce, n'appelle pas l'IA ; option `--include-seen` pour inclure les mails déjà baselinés ; les adaptateurs s'enregistrent dans `sources/__init__.py`.
  - `forget-rejected` : supprime les lignes `status = rejected`.
  - Fenêtre de lecture Gmail = max(`lookback_days`, temps écoulé depuis le dernier passage réussi + 1 jour), pour qu'un week-end éteint ne perde aucun mail ; l'ordre de traitement et le plafond de 20 mails par cycle restent.
- Acceptation : `uv run pytest tests/test_storage_v2.py tests/test_cli_sources.py` couvre : rejet enregistré une seule fois sur deux cycles ; ancienne base détectée → copie horodatée et base neuve ; nouvelle instance d'adaptateur pendant une pause → aucune requête ; événement `blocked` persisté ; `test-source` avec adaptateur factice met à jour `last_run`, n'écrit aucune annonce et n'appelle pas l'IA ; `forget-rejected` ne touche que les rejets ; dernier passage 3 jours plus tôt → la fenêtre IMAP remonte à 4 jours.

### T1b. Règles dures, trajet en amont, IA en notation seule
- Depends on : T1a.
- Files : `rules.py` (nouveau), `commute.py` (cache par origine, seuils 60/70), `analyzer.py` (entrée structurée en lot, sortie : note, résumé, brouillon par annonce ; reprise unitaire si le lot échoue ; pas de brouillon tant que `[applicants]` contient des textes entre crochets), `models.py` (`needs_check`), `discord.py` (rendu « à vérifier » et « trajet limite », routage par note, message « brouillon indisponible »), `config.py`, `config.example.toml` (`ai.model = "github-copilot/gpt-6-luna#low"`, `ai.batch_size = 5`, `search.paris_only = true`), `config.toml` local (`target_areas` = arrondissements de Paris), `pipeline.py`, `tests/test_rules.py`, `tests/test_batching.py`.
- Acceptation : `uv run pytest tests/test_rules.py` couvre : hors budget rejeté sans appel IA (analyseur factice qui échoue s'il est appelé) ; code postal connu hors Paris rejeté (`paris_only`), inconnu transmis ; règle chambres/pièces dérivée de `min_bedrooms` ; valeur inconnue = transmise et marquée « à vérifier » ; `[applicants]` encore à crochets → la carte indique « brouillon indisponible » au lieu d'un texte à trous ; la réponse IA ne peut pas modifier prix, surface ni code postal ; trajet > 70 min rejeté, 60 à 70 min posté avec mention « trajet limite » ; trajet impossible (échec API, 429, aucune clé) = « à vérifier », jamais rejeté ; deux annonces d'un même secteur → un seul appel de trajet (cache) ; destinations géocodées une seule fois ; rendu Discord des mentions « à vérifier » et « trajet limite » ; doublon inter-sites posté avec « doublon possible » ; chemin IA de secours soumis aux mêmes règles après extraction ; plafond `max_cards_per_cycle` respecté, reliquat repris au cycle suivant. `uv run pytest tests/test_batching.py` couvre : 7 annonces survivantes = 2 appels IA (5 + 2) ; lot invalide ou en délai → reprise annonce par annonce sans perdre ni dupliquer d'annonce ; routage par note (principal, secondaire, « à vérifier » sans salon secondaire, abandon sous 3).

### T2a. SeLoger e-mail : parseur
- Depends on : T1a.
- Files : `models.py` (`RawEmail` garde `text_plain` et `html` bruts, issus de `text_joined` et non du corps tronqué), `sources/gmail_imap.py`, `sources/seloger_mail.py` (nouveau), `config.py` et `config.example.toml` (motif d'objet des newsletters), `tests/fixtures/seloger_*.eml`, `tests/test_seloger_parser.py`.
- Faire : parseur pur sur le `text/plain` ordonné : par bloc, lien de tracking, loyer (CC), pièces, surface, localisation si présente ; ignorer les newsletters « exclusivités » (motif d'objet configurable) ; aiguillage sur le domaine de l'expéditeur et non sur `detect_source` ; le filtre et le plafond de 25 liens ne servent plus que le chemin IA de secours ; zéro bloc sur un mail non-newsletter → événement `parse_failed` et repli sur le chemin IA de secours, jamais de perte silencieuse. Fixtures anonymisées : jetons `qs` factices distincts, destinataire et adresse effacés. Espaces U+00A0 et U+202F reconnus.
- Acceptation : `uv run pytest tests/test_seloger_parser.py` couvre mails « 1/2/3 nouvelles annonces », « Baisse de prix », « Localisation différente », prix avec espace insécable fin, `text/plain` réduit à un stub (repli IA + `parse_failed`), mail Jinka ou GDC citant SeLoger non aiguillé vers le parseur SeLoger.

### T2b. SeLoger e-mail : résolution des liens et intégration
- Depends on : T1b, T2a.
- Files : `sources/seloger_mail.py`, `sources/gmail_imap.py`, `sources/__init__.py` (enregistrement), `cli.py`, `storage.py` (`pending_resolutions`), `pipeline.py`, `config.py`, `config.example.toml`, `tests/test_seloger_resolver.py`.
- Shared resources : trafic vers `click.by.seloger.com` (un clic enregistré au nom de l'utilisateur par annonce).
- Faire : un seul lien par annonce, requête GET sans suivre la redirection, délai 5 s ; accepter seulement un `Location` sur `www.seloger.com` de forme `/annonce/location/.../<ID>` ; cache par hash du tracker, plafond de résolutions par cycle ; les URL de tracking n'apparaissent ni dans les journaux ni en base ; un compteur d'URL interdites (`/mes-alertes`, `désinscription`) est tenu par le résolveur ; échec : 3 essais sur 3 cycles (`pending_resolutions`), puis `abandoned_unresolved` ; un mail est marqué vu quand tous ses blocs sont résolus ou abandonnés, les annonces résolues étant postées sans doublon aux essais suivants ; `test-source seloger` utilise un cache en mémoire et le plafond de résolutions pour ne pas multiplier les clics.
- Acceptation : `uv run pytest tests/test_seloger_resolver.py` avec HTTP simulé : seules les URL des blocs sont requêtées, jamais `/mes-alertes` ni `désinscription` (compteur d'URL interdites = 0) ; échec simulé aux essais 1 et 2 puis abandon au 3e ; aucune URL de tracking dans les journaux capturés. En réel : `uv run immo-agent test-source seloger --include-seen` liste annonces et ID.

### T3. Leboncoin direct
- Depends on : T1b.
- Files : `sources/leboncoin_api.py` (réécriture), `sources/__init__.py` (enregistrement), `cli.py` (`baseline` étendu), `config.py`, `config.example.toml`, `pyproject.toml` (`lbc` en dépendance par défaut), `tests/test_leboncoin.py`.
- Shared resources : IP de l'utilisateur vis-à-vis de Leboncoin (DataDome).
- Préconditions pour l'acceptation en réel : au moins une URL de recherche Leboncoin dans `config.toml` (fournie par l'utilisateur) et `lbc` installé (`uv sync`).
- Faire : lire `attributes` comme dict → `Listing` (id, prix, pièces, chambres, surface, CP, ville, date ; le DPE n'est pas repris faute de consommateur) ; recherche triée plus récentes d'abord, page 1, jusqu'à 35 annonces, toutes passées au contrôle « déjà vu » en base (pas d'arrêt anticipé : les annonces mises en avant ne sont pas chronologiques) ; si le dernier passage date de plus de 6 h, lecture de 3 pages au lieu d'une ; recherches fournies par URL copiée du site ; intervalle ≥ 10 min et pause 30 min sur 403/DataDome, persistés via `source_state` ; message d'installation mis à jour ; `baseline` marque l'existant Leboncoin `status = baseline` pour éviter le flot d'anciennes annonces au premier cycle.
- Acceptation : `uv run pytest tests/test_leboncoin.py` couvre `Ad` factices à `attributes` dict (chambres et surface non nulles), un 403 simulé puis une nouvelle instance : aucune requête pendant 30 min, `baseline` Leboncoin n'envoie rien sur Discord ; en réel : `uv run immo-agent test-source leboncoin` affiche 5 annonces avec chambres et surface renseignées.

### T4. Jinka (API privée)
- Depends on : T1b ; la partie « en réel » exige le jeton de l'utilisateur.
- Files : `sources/jinka_api.py`, `sources/__init__.py` (enregistrement), `cli.py` (`baseline` étendu), `config.py`, `.env.example`, `tests/test_jinka.py`.
- Shared resources : compte Jinka (jeton dans `.env`).
- Faire : lien = `webview_link` uniquement ; sans lien l'annonce est abandonnée et journalisée, jamais d'URL fabriquée ; `site = jinka` pour l'identité, `source_label` conservé pour l'affichage ; ignorer expirées et supprimées ; page 1, filtre `all` (3 pages si le dernier passage date de plus de 6 h), dédup par id (l'état « lu » dépend de l'appli) ; intervalle ≥ 5 min persisté ; 401/403 → `auth_expired` ; `api_base_url` validé (HTTPS, domaine `jinka.fr`) ; jeton masqué dans journaux et messages d'erreur ; `baseline` marque l'existant Jinka `status = baseline`.
- Acceptation : `uv run pytest tests/test_jinka.py` couvre réponses simulées, annonce sans `webview_link` abandonnée, 401, base URL refusée, jeton absent d'un journal capturé en DEBUG, `baseline` Jinka sans envoi Discord ; en réel (avec jeton) : `uv run immo-agent test-source jinka` affiche les clés brutes de la première annonce (valeurs masquées) puis 5 annonces normalisées.

### T5. Surveillance des silences et statistiques
- Depends on : T1a (les adaptateurs émettent déjà leurs événements).
- Files : `storage.py` (`daily_counters`), `pipeline.py` (compte les appels IA, rejets et vus à partir des événements et de ses propres étapes), `discord.py`, `cli.py` (`stats`), `config.py` (`[health]`), `tests/test_health.py`.
- Faire : deux signaux distincts : « aucune nouvelle annonce depuis N h » (évalué entre 08h et 22h heure de Paris ; défauts SeLoger 6 h, GDC 48 h, Jinka 12 h, Leboncoin 12 h) et « source en erreur ou en pause » (blocage, jeton expiré, IMAP en échec, 3 erreurs consécutives) ; une alerte par épisode, au plus une par 24 h et par source ; compteurs quotidiens persistés : annonces vues par source, rejets par raison, appels IA, résolutions de trackers.
- Acceptation : `uv run pytest tests/test_health.py` avec horloge simulée (silence → 1 alerte, pas de répétition, reprise → épisode clos, aucune alerte la nuit) ; `uv run immo-agent stats` affiche l'état et les compteurs par source.

### T6. Documentation
- Depends on : T2b, T3, T4, T5.
- Files : `README.md`, `docs/actions-humaines.md`, `config.example.toml`, `.env.example`, message de `init` dans `cli.py`.
- Faire : guide de création des alertes par site (SeLoger fréquence « immédiate », alerte GDC filtrée, alerte Jinka et extraction du jeton, URL de recherche Leboncoin) ; accès Leboncoin et Jinka signalés non officiels ; le jeton Jinka donne accès complet au compte et expire, ne jamais le coller dans un ticket ou une conversation ; commandes `baseline`, `test-source`, `stats`, `forget-rejected` ; lien vers `docs/actions-humaines.md` et `docs/ameliorations-futures.md` depuis le README ; mise à jour des statuts dans `docs/actions-humaines.md`.
- Acceptation : relecture du README par commande (chaque commande citée existe : `uv run immo-agent --help`).

### T7. Validation de bout en bout
- Depends on : T6.
- Faire : `uv run immo-agent baseline` (mails, Leboncoin, Jinka), puis `uv run immo-agent once` en réel (les cartes partent sur Discord) ; rapport tiré de `uv run immo-agent stats` : annonces par source, rejets par raison, appels IA (comptés par appel, lots de 5 inclus), résolutions de trackers, abandons ; comparaison de `gpt-6-luna#low` et `claude-haiku-5.5` sur environ 10 annonces réelles (mêmes entrées, tableau : note, drapeau « 2 vraies chambres », longueur et pertinence du brouillon, jetons) puis choix du modèle dans `config.toml` ; revue OCR en mode délégation sur le diff depuis le commit initial (`ocr delegate preview`, puis règles et revue fichier par fichier).
- Acceptation : rapport produit ; compteur d'URL interdites = 0 ; `stats` : erreurs = 0 hors blocages attendus ; une observation de 24 h avec `watch` reste une étape de l'utilisateur, hors acceptation.

## Coupes de livraison

Aucune : dépôt local, une seule branche, commit initial en T0 puis un commit par tâche.

## Risques et retour arrière

- Blocage DataDome ou IP signalée : pause persistée (T3), `enabled = false` dans `config.toml`, retour aux alertes e-mail Leboncoin.
- Jeton Jinka : jeton de session donnant accès complet au compte, donc uniquement dans `.env`, masqué dans les journaux (test), hôte d'API validé ; notre usage reste en lecture mais le jeton ne l'est pas ; usage non officiel (suspension de compte possible, probabilité faible) ; désactivable en une ligne.
- Clics de tracking SeLoger : un lien par annonce, redirection jamais suivie, destination validée, plafond par cycle, aucune URL de tracking journalisée (testé).
- Faux rejets (prix mal lu) : rejets enregistrés avec raison, comptés dans `stats`, tolérance ±10 %, valeur inconnue = transmise.
- Premier lancement sans mode d'essai : les premières cartes sont réelles ; `baseline` (mails, Leboncoin, Jinka) évite le flot d'anciennes annonces et `max_cards_per_cycle` borne le reste ; si la qualité déçoit, retour à `enabled = false` sur la source fautive.
- Rejets figés : un rejet enregistré n'est pas ré-évalué ; après un changement de budget ou de secteurs, lancer `forget-rejected`.
- Ancienne base : copie par l'API de sauvegarde SQLite, nom horodaté, test sur ancien schéma ; `seen_emails` est conservé.
- Quota IA : le plafond visé (moins de ~15 appels/jour) est mesuré en T7 par `stats`, pas supposé.
- Quota IDFM (1 000 requêtes/jour d'après la page « Notre offre » de PRIM, non revérifié) : environ 2 appels de trajet par annonce non rejetée, plus le géocodage BAN qui est hors quota IDFM ; cache par origine.
- `baseline` ne couvre que `INBOX` : les mails archivés ou en spam ne sont pas marqués.
- Alertes de santé et annonces sur le même webhook : la limite de débit Discord est déjà gérée (429).

## Questions non résolues

1. Les mails SeLoger contiennent-ils une ligne de localisation (arrondissement ou quartier) ? Elle conditionne le trajet et le filtre ; vérifié sur les fixtures en T2a, sinon « à vérifier ».
2. Noms de champ Jinka issus de clients tiers : à confirmer en T4 avec le jeton.
3. Durée de vie du jeton Jinka : inconnue.
4. Code `furnished` de Leboncoin (`2` observé) non confirmé ; sans effet tant que le meublé n'est pas une priorité.
5. Format des mails d'alerte GDC : à traiter quand trois vrais mails existent.

Hors périmètre, côté utilisateur : voir la section « Actions de l'utilisateur » ci-dessous.

## Informations fournies par l'utilisateur (2026-12-08)

- Recherche Leboncoin à mettre dans `[sources.leboncoin_api].search_urls` (avec `enabled = true`) :
  `https://www.leboncoin.fr/recherche?category=10&locations=Paris__48.86017419624389_2.337177366534126_9370&price=1500-2500&bedrooms=2-2&real_estate_type=2,1,3,4,5&sort=time&order=desc`
  Trois points à signaler à l'utilisateur dans `docs/actions-humaines.md`, sans modifier son URL de sa propre initiative : `bedrooms=2-2` ne retient que les logements à exactement 2 chambres (le critère exprimé est « au moins 2 », l'exemple de la documentation de `lbc` utilise une plage du type `bedrooms=3-6`, donc `2-6` serait l'équivalent) ; `real_estate_type=2,1,3,4,5` inclut maisons, terrains, parkings et autres en plus des appartements (valeur `2` observée sur des appartements lors du test `lbc`) ; la zone « Paris » de Leboncoin est un disque de 9,37 km, qui déborde sur la proche banlieue (la règle `paris_only` filtre).
- Salon Discord secondaire : `DISCORD_SECONDARY_WEBHOOK_URL` est déjà renseigné dans `.env` (salon `annonce-secondaire`).
- Paris uniquement : l'alerte SeLoger actuelle (« Paris ») correspond déjà ; aucune alerte de banlieue à créer.
- Hors budget GitHub : l'utilisateur ne veut pas du plafond à 0 $ (retiré).
- Le reste des actions humaines est repoussé (« plus tard ») : voir `docs/actions-humaines.md`, qui fait foi pour leur statut.

## Actions de l'utilisateur

Voir `docs/actions-humaines.md`.
