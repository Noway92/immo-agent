# Plan : veille pour une coloc à trois (colocataires A, B, C)

Convention : fichiers de plan existants dans `docs/plans/` (règle 4 de `planning-conventions`). Pas d'`AGENTS.md`, pas d'issues.

## Objectif

Remplacer la recherche « T3 à deux » par « 3 à 4 chambres à trois, dans Paris », avec une limite de trajet propre à chacun et un bonus pour l'équipement.

Non-objectifs : banlieue, nouvelles sources, envoi automatique de candidatures, hébergement 24/7.

## Critères validés

| Sujet | Règle |
|---|---|
| Zone | Paris intra-muros uniquement |
| Loyer total | rejet hors 1 800 à 3 300 €, sans tolérance ; bonus si ≤ 2 700 € |
| Taille | 4 à 7 pièces, 3 à 4 chambres, rejet sous 60 m², bonus dès 70 m² |
| Trajet A | 75 min, strict |
| Trajet B | 40 min, « limite » jusqu'à 45 |
| Trajet C | 60 min, « limite » jusqu'à 65 |
| Logement | meublé ou vide ; longue durée ; colocation à trois acceptée |
| Lave-linge | machine présente = bonus ; branchement seul accepté ; impossibilité explicite = écarté |
| Autres équipements | lave-vaisselle, four + plaques + plan de travail, WC séparés : bonus |
| Confort (note IA) | chambres pour lit + bureau + armoire, grande pièce de vie, lumière, métro/RER/tram proche ; DPE F/G signalé |
| Entrée | au plus tôt, idéalement dès février 2027 |

Une information absente donne « à vérifier », jamais un rejet.

## Faits établis (2026-12-27)

- IDFM, mardi 12/01/2027 à 8h30, un à six points par arrondissement, les trois limites réunies :
  - passent : 1, 6, 7, 8, 14, 15, 16 ;
  - en marge : 13 (C 61 à 65, A 74 à 75) ;
  - ne passent pas aux points testés : 2 à 5 (A 77 à 94), 9 à 12, 17 à 20.
- A est le critère serré : 60 à 75 min dans la zone qui passe.
- Code postal seul : le géocodage BAN renvoie une rue arbitraire de l'arrondissement, donc trajet imprécis.
- Le code a un seul seuil de trajet, un budget ±10 %, aucun maximum de pièces/chambres, et « à deux / 2 chambres » écrit en dur.
- `data/immo.db` contient des annonces `baseline`, `posted` et `rejected` de l'ancienne recherche ; `forget-rejected` ne purge que les rejets.
- La fenêtre Gmail repart du dernier passage réussi : sans précaution, l'arriéré de l'ancienne alerte serait traité.
- Jinka : le programme lit **toutes** les alertes du compte. Les e-mails Jinka et Leboncoin passent par le chemin IA de secours (doublons, coût).
- `rg` n'est pas installé sur ce poste. Aucune veille en cours.
- Marché : d'après les grilles d'encadrement 2026, un 4 pièces de 70 à 90 m² peut tenir dans le budget ; le volume d'offres n'a pas été mesuré.

## Décisions du planificateur

- Limites par destination (`limit_minutes`, `reject_minutes` sur `[[commute.destinations]]`), repli sur les valeurs de `[commute]`.
- Départ à 8h30 au lieu de 10h00 : heure réelle d'aller au travail, base des mesures ci-dessus.
- Localisation « imprécise » = code postal seul (ni quartier, ni coordonnées) : rejet seulement au-delà de `reject_minutes + 10`. Au-delà de la limite dans cette marge, statut « ESTIMÉ, à vérifier » (jamais « TROP LOIN » sur une carte postée). C'est une marge d'incertitude, pas un assouplissement des limites.
- Coordonnées de l'annonce utilisées quand la source les fournit ; un centroïde de zone (Leboncoin : contrôler `location.source` et `is_shape`) compte comme imprécis.
- Ni code postal ni quartier : aucun trajet calculé, « à vérifier ».
- Bonus d'équipement calculé par le code, pas par l'IA (testable) : lave-linge +2, lave-vaisselle +1, cuisine complète +1, WC séparés +1 ; bonus plafonné à +3, note plafonnée à 10. L'IA extrait les équipements et ne les compte pas dans sa note.
- Lave-linge explicitement impossible : note plafonnée à 2 (non posté).
- Bonus loyer ≤ 2 700 € et surface ≥ 70 m² : consignes de la note IA.
- `two_real_bedrooms` renommé `real_bedrooms_ok` (non persisté en base).
- Maisons et appartements acceptés.
- `target_areas` = 75001, 75006, 75007, 75008, 75013 à 75016 (préférence) ; le trajet calculé reste le seul filtre géographique dans Paris.
- La nouvelle alerte SeLoger a été créée par l'utilisateur le 27/12, avant la bascule. Donc pas de `baseline` (il marquerait aussi ses e-mails comme vus) : seuls les e-mails **antérieurs au 27/12** sont marqués vus. Ceux du 27/12 issus de l'ancienne alerte seront rejetés par les règles.
- Vidage de `seen_listings` : les annonces Jinka/Leboncoin en ligne sont réévaluées. `ai_usage` est conservé.

## Tâches

### T1 — Règles dures

- Depends on : aucune
- Files : `config.py`, `rules.py`, `pipeline.py` (appel), `tests/test_rules.py`
- Shared resources : aucune
- Faire : `min_rooms`, `max_rooms`, `max_bedrooms`, `budget_tolerance_pct` (défaut 10, ici 0, aussi utilisé par l'heuristique), `budget_comfort`, nombre de colocataires ; pièces **et** chambres vérifiées quand connues ; retirer les textes « à deux / T3 » de `config.py`.
- Acceptation : tests pour 1 799 / 3 301 € rejetés, 1 800 / 3 300 acceptés ; 3 pièces (même avec 3 chambres), 8 pièces, 2 et 5 chambres, 59 m² rejetés ; champs inconnus acceptés avec « à vérifier ».
- Preuve : `uv run pytest -q`

### T2 — Trajets par personne

- Depends on : T1
- Files : `config.py`, `commute.py`, `models.py`, `discord.py`, `cli.py`, `sources/leboncoin_api.py`, `sources/jinka_api.py`, `tests/test_commute.py`
- Shared resources : quota IDFM PRIM (1 000 req/jour)
- Faire : seuils par destination (rejet, mention, statut sur la carte, `test-commute`) ; marge et statut « estimé » ; `lat`/`lon` sur `Listing` si la source les donne (vérifier sur une vraie réponse, sinon laisser le géocodage).
- Acceptation : tests B 40 = OK, 43 = limite, 46 = rejet ; A 75 = OK, 76 = rejet ; C 63 = limite ; code postal seul, A 80 = posté « estimé », 86 = rejet ; quartier connu, A 76 = rejet.
- Preuve : `uv run pytest -q`

### T3 — Notation à trois et équipements

- Depends on : T2
- Files : `analyzer.py`, `models.py`, `discord.py`, `cli.py`, `tests/`
- Shared resources : crédits IA (un appel `test-ai`)
- Faire :
  - consignes IA tirées de la config (colocataires, chambres, seuils de trajet par personne) ;
  - champ équipements (`oui` / `branchement` / `non` / `inconnu`), sur le chemin par lot **et** sur le chemin e-mail de secours ; description envoyée portée de 2 500 à 4 000 caractères ;
  - bonus dans le code ; sans IA (heuristique), « équipements non vérifiés » dans `needs_check` ;
  - carte : ligne « Équipements », « 3 vraies chambres » ; brouillons à trois ; annonce de `test-ai` mise à jour (4 pièces, 3 chambres, 80 m²).
- Acceptation : tests du barème, des plafonds et du cas « impossible » sur les deux chemins ; aucune mention de l'ancienne recherche dans `src/`.
- Preuve : `uv run pytest -q` ; `git grep -n -i -E "à deux|deux (amis|colocataires)|T3|2 (vraies )?chambres|les 2|ton pote" -- src` vide ; `uv run immo-agent test-ai` (résumé différent de « Extraction heuristique », équipements renseignés : la commande affiche « OK » même si l'IA échoue)

### T4 — Bascule et vérification réelle

- Depends on : T1, T2, T3
- Files : `config.toml` (non versionné), `config.example.toml`, `README.md`, `docs/actions-humaines.md`
- Shared resources : `data/immo.db`, salon Discord, Leboncoin (intervalle ≥ 10 min)
- Faire, `watch` arrêté :
  1. Copier `config.toml` et `data/immo.db*` dans `data/backup-coloc/`.
  2. `config.toml` et `config.example.toml`, toutes ces clés :
     - `[search]` : `budget_min/max`, `budget_tolerance_pct`, `budget_comfort`, `surface_min = 60`, `min/max_rooms`, `min/max_bedrooms`, colocataires, `target_areas`, `extra_preferences` réécrit (ligne « Confort » du tableau, entrée dès février 2027, plus aucune ancienne destination) ;
     - `[commute]` : `departure_hour = 8`, `departure_minute = 30`, trois destinations avec leurs seuils ;
     - `[applicants]` : `names`, `situation`, `move_in_date` ;
     - URL Leboncoin : `price=1800-3300&rooms=4-7&bedrooms=3-4&square=60-max&real_estate_type=1,2`.
  3. `uv run immo-agent test-commute` avec la nouvelle config.
  4. Script ponctuel (non versionné) : recherche IMAP en lecture seule `BEFORE 27-Dec-2026` sur les domaines autorisés, puis `Storage.mark_emails_seen_bulk` sur ces seuls e-mails. **Ne pas lancer `baseline`.**
  5. `uv run python -c "import sqlite3; c=sqlite3.connect('data/immo.db'); c.execute('DELETE FROM seen_listings'); c.commit()"`.
  6. Actions humaines restantes ci-dessous.
  7. `uv run immo-agent test-source seloger` (sans `--include-seen`) : au moins un e-mail de la nouvelle alerte (4 pièces et plus, Paris) doit être parsé. Puis, au moins 10 min après tout `test-source`, demander le « go » de l'utilisateur (des cartes partent sur Discord) et lancer `uv run immo-agent once`.
- Acceptation : `once` sans erreur, `direct` > 0 et aucune source « ignorée » ; cartes avec trois trajets et dans les critères ; SeLoger parsé.
- Preuve : sorties de `test-commute`, `test-source seloger`, `once`, puis `uv run immo-agent stats`

### Actions humaines (étape 6 de T4)

- SeLoger : **fait** le 27/12 (selon l'utilisateur). Attendu : alerte e-mail immédiate (Paris 1, 6, 7, 8, 13 à 16 ; 1 800 à 3 300 € ; 4 pièces et plus ; 3 chambres et plus ; 60 m²), ancienne alerte supprimée.
- DossierFacile à trois : en cours.
- Jinka : mêmes critères ; supprimer les anciennes alertes ; couper ses e-mails.
- Leboncoin : couper les alertes e-mail.
- Discord : ajouter les colocataires ; `#annonces` sur « Tous les messages ».
- Ensuite : `uv run immo-agent watch`, PC allumé.
- Garants ou Visale (entrée visée en février).

## Livraison

Une seule livraison : rien ne dépend d'un déploiement intermédiaire, et des critères à moitié basculés n'ont pas d'usage.

## Risques et retour arrière

- Offre de 4 pièces probablement rare. Après deux semaines : regarder `immo-agent stats` (motifs de rejet) avant de desserrer un critère.
- A proche de 75 min dans plusieurs arrondissements : une estimation imprécise peut écarter ou garder à tort.
- Au 27/12 à 18h30, aucun e-mail SeLoger ne correspond encore aux nouveaux critères (dernier à 17h34 : 3 pièces, banlieue). Si cela persiste le 28/12, vérifier l'alerte et son adresse de réception.
- Les filtres des alertes et de l'URL Leboncoin peuvent écarter à la source des annonces où chambres ou surface manquent.
- Descriptions SeLoger très courtes : équipements souvent « à vérifier », donc sans bonus. Lire ces cartes même avec une note moyenne.
- Retour arrière : arrêter `watch` ; `git revert` du code ; supprimer `data/immo.db*` et restaurer depuis `data/backup-coloc/`, ainsi que `config.toml`.

## Questions ouvertes (non bloquantes)

- Situation, revenus et garants de chacun : sans eux, les cartes affichent « Brouillon indisponible ».
- Marges « limite » (B 45, C 65, A aucune) : lecture du « oui » à la question des dépassements ; à corriger si les trois limites devaient être strictes.

## Écarts constatés à l'implémentation (27/12)

- Ajout d'une règle dure « colocation refusée par écrit » : l'IA seule laissait passer ces annonces.
- Ajout d'un barème dans les consignes IA : une information absente ne fait plus descendre la note sous 5.
- Leboncoin : le blocage venait d'un bug de `lbc` (branche iOS sans User-Agent), contourné le 27/12. Recherche limitée au département 75 (`locations=d_75`) au lieu d'un disque qui ramenait surtout la banlieue. L'alerte e-mail Leboncoin n'est plus qu'un secours.
- Silences de santé portés à 48 h (critères étroits, annonces rares).
- Premier cycle lancé avec un plafond de 40 cartes, une seule fois, pour ne pas perdre les pages 2 et 3 de Jinka.

