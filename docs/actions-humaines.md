# Actions humaines à réaliser

Ce que les humains doivent faire eux-mêmes. Mis à jour au fil du projet (statuts à tenir à jour par celui qui construit). Références : `docs/plans/2026-12-27-coloc-a-trois.md` et `docs/plans/2026-12-08-sources-hybrides.md`.

Statuts : ✅ fait · ⏳ à faire · 🕓 plus tard (choisi par l'utilisateur).

## Déjà fait

- ✅ Mot de passe d'application Gmail, `GMAIL_USER` et `GMAIL_APP_PASSWORD` dans `.env`.
- ✅ Webhook Discord principal (`DISCORD_WEBHOOK_URL`) et salon secondaire `annonce-secondaire` (`DISCORD_SECONDARY_WEBHOOK_URL`).
- ✅ Clé IDFM PRIM (`IDFM_API_KEY`) pour les temps de trajet.
- ✅ Alerte SeLoger mise à jour le 27/12 pour la colocation à trois.
- ✅ Alerte Jinka mise à jour (lue directement par le programme).
- ✅ Colocataires ajoutés au salon Discord.
- ✅ URL de recherche Leboncoin intégrée dans `config.toml` (`enabled = true`).
- ✅ Jeton Jinka (`LA_API_TOKEN` récupéré dans les cookies) renseigné dans `.env` (`JINKA_ACCESS_TOKEN`).
- ✅ Choix « Paris uniquement » : `search.paris_only = true` activé dans `config.toml`.
- ✅ Budget GitHub à 0 $ : non retenu, pas nécessaire.

## À faire avant ou après lancement

- ⏳ Lancer `uv run immo-agent watch` (PC allumé) : la veille ne tourne pas toute seule.
- ⏳ SeLoger : vérifier qu'un e-mail de la nouvelle alerte (4 pièces et plus) arrive bien.
- ✅ Leboncoin : accès direct rétabli le 27/12 (bug de la bibliothèque `lbc` contourné). Si un blocage revient, en secours : créer une alerte e-mail vers le même Gmail, depuis le site web (Mes recherches → icône enveloppe). Ce chemin n'a pas encore été essayé sur un vrai mail.

## Plus tard

- 🕓 **Compléter `[applicants]` dans `config.toml`** : revenus et garants de chacun, lien DossierFacile. Tant que les crochets restent, les cartes Discord affichent « Brouillon indisponible » au lieu d'un message prêt à envoyer.
- 🕓 **Gens de Confiance (mis à plus tard)** : créer une recherche enregistrée avec alerte e-mail (location, Paris, mêmes critères que SeLoger), puis passer `gensdeconfiance = 48` dans `[health.silence_hours]` de `config.toml` (actuellement à `0` pour éviter toute fausse alerte de silence). Le « pack locataire prioritaire » (annonces 72 h avant mise en ligne publique) est optionnel et payant.
- ⏳ **DossierFacile à trois** (en cours) et Visale.
- 🕓 **Essai MoteurImmo de 10 jours** pour comparer la complétude des alertes (optionnel).
- 🕓 **Après le premier lancement réel** : laisser `uv run immo-agent watch` tourner dans un pane Herdr (PC allumé) et regarder Discord pendant 24 h.
- 🕓 SeLoger : vérifier que l'alerte est en fréquence « immédiate ».

## Jinka : récupérer le jeton, pas à pas

Source : documentation du projet communautaire `falcononrails/jinka-mcp` ; les intitulés exacts dépendent de ton navigateur et de la version du site Jinka, et je n'ai pas vérifié sur ton compte.

Pourquoi : le programme interroge Jinka comme le fait son site web, avec un jeton de session. Ce jeton donne accès à tout ton compte Jinka : tu ne le colles ni dans une conversation, ni dans un ticket, ni dans un message.

1. **Crée une alerte sur Jinka** (site web jinka.fr, connecté) : location, Paris, loyer 1 800 à 3 300 €, 4 pièces et 3 chambres minimum. Sans alerte, il n'y a rien à lire.
2. **Reste connecté sur jinka.fr** dans Chrome ou Edge, sur la page de tes alertes.
3. Ouvre les outils développeur : touche **F12** (ou Ctrl+Maj+I).
4. **Première méthode (la plus simple)** : onglet **Application** (Chrome/Edge ; l'onglet s'appelle « Stockage » dans Firefox) → **Cookies** → clique sur `https://www.jinka.fr` → cherche la ligne **`LA_API_TOKEN`** → double-clique sa colonne **Valeur** et copie-la (Ctrl+C). Ne copie pas l'ensemble des cookies, seulement cette valeur.
5. **Deuxième méthode** si le cookie n'apparaît pas : onglet **Réseau** → filtre **Fetch/XHR** → recharge la page (F5) → clique sur une requête dont l'adresse contient `api.jinka.fr` (par exemple `alert`) → onglet **En-têtes** → section **En-têtes de requête** → ligne **`Authorization: Bearer …`** → copie la valeur après `Bearer `.
6. Ouvre le fichier `.env` du projet (`ML-AI\immo-paris-agent\.env`) et ajoute la ligne : `JINKA_ACCESS_TOKEN=` suivie de la valeur copiée, sans guillemets ni espace.
7. Enregistre. Le jeton expire à une date inconnue : si Jinka cesse de répondre un jour, le programme t'enverra un message « jeton Jinka expiré » sur Discord ; reprends alors les étapes 3 à 6.
