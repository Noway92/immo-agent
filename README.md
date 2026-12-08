# immo-paris-agent

Agent IA local de veille locative à Paris pour votre recherche d'un appartement **2 chambres (T3 / colocation à deux)** sur :
- **SeLoger**
- **Jinka**
- **Gens de Confiance**
- **Leboncoin**

Le principe :
1. Les 4 sites envoient leurs alertes sur ton **Gmail** (zéro blocage anti-bot DataDome, zéro risque sur ton compte Gens de Confiance). *(Tu peux aussi activer en option les connecteurs API directs Jinka et Leboncoin.)*
2. Le script déduplique les mails et annonces dans une base locale **SQLite** (y compris les doublons entre deux sites au même loyer/surface/CP).
3. L'IA analyse chaque annonce via **OpenCode** (`opencode run --archived` → utilise directement ton abonnement **GitHub Copilot**, sans clé API supplémentaire) :
   - vérifie s'il y a **2 vraies chambres indépendantes** et si la **colocation** est acceptée ;
   - attribue un **score /10** + points forts + points de vigilance ;
   - rédige un **message de candidature personnalisé** adapté au site (pro pour SeLoger, plus chaleureux pour Gens de Confiance).
4. Calcul automatique des **temps de trajet en transports à 10h00** vers vos 2 destinations (max 1h chacun) via l'API **Île-de-France Mobilités (PRIM)** *(gratuit, sans CB ; si les résultats ne s'avèrent pas assez précis à l'usage, on peut basculer en une ligne sur **Google Routes API** via `provider = "google"` dans `config.toml`)*.
5. Envoi immédiat sur votre **salon Discord partagé** via un **Webhook Discord** (pas besoin de bot Discord dédié).

---

## Pour continuer le projet

- Plan de travail : `docs/plans/2026-12-08-sources-hybrides.md`.
- Actions que les humains doivent faire : `docs/actions-humaines.md`.
- Idées futures (envoi automatique des candidatures, etc.) : `docs/ameliorations-futures.md`.

---

## Prérequis avant de candidater (à faire ensemble à deux)

Avant d'envoyer des candidatures aux propriétaires/agences, préparez votre dossier commun pour pouvoir répondre en moins d'une minute dès qu'une alerte tombe sur Discord :

1. **Créer un DossierFacile commun (gratuit, service officiel de l'État)** sur [dossierfacile.logement.gouv.fr](https://www.dossierfacile.logement.gouv.fr/) :
   - Chacun crée son compte et dépose ses justificatifs (pièce d'identité, justificatif de domicile / attestation d'hébergement, contrat de travail ou certificat de scolarité/alternance, 3 derniers bulletins de salaire si salariés, dernier avis d'imposition, pièces des garants).
   - **Garantie Visale (optionnel, gratuit pour 18–30 ans) :** si besoin de garant, faites une demande commune en colocation sur [visale.fr](https://www.visale.fr/) (un même visa peut couvrir 2 colocataires).
   - L'un de vous active le mode **« En colocation »** sur DossierFacile et invite l'autre par e-mail → vous obtenez **un seul lien sécurisé et filigrané** validé par l'État (~24h).
2. **Renseigner vos infos dans `config.toml` (section `[applicants]`) :**
   - Vos deux prénoms, statuts, revenus cumulés, garants, date d'entrée souhaitée et votre lien `dossier_facile_url`.
   - L'IA s'en servira automatiquement pour pré-rédiger des messages personnalisés prêts à copier-coller sur Discord.

---

## Installation rapide (avec `uv`)

```powershell
cd C:\Users\DELL\Documents\Projet\ML-AI\immo-paris-agent
uv sync --extra dev
uv run immo-agent init
```

*(Optionnel, uniquement si tu veux aussi interroger l'API mobile Leboncoin directement : `uv sync --extra dev --extra leboncoin`.)*

---

## Configuration (5 minutes)

### 1. Discord via Webhook (`.env`)
Le projet utilise directement un **Webhook Discord** (simple, cloisonné sur un seul salon, pas de bot à inviter) :
- Sur votre serveur Discord : **Paramètres du salon → Intégrations → Webhooks → Nouveau webhook → Copier l'URL**.
- Colle l'URL dans **`DISCORD_WEBHOOK_URL`** dans `.env`.
- **Optionnel :** renseigne **`DISCORD_SECONDARY_WEBHOOK_URL`** pour envoyer les annonces moyennes (score 3 à 5) dans un second salon `#a-verifier` afin de garder le salon principal ultra propre.

### 2. Gmail IMAP (`.env`)
1. Active tes alertes e-mail sur **SeLoger**, **Jinka**, **Gens de Confiance** et **Leboncoin**.
2. Crée un **Mot de passe d'application** dans ton compte Google ([myaccount.google.com/apppasswords](https://myaccount.google.com/apppasswords)).
3. Renseigne `GMAIL_USER` et `GMAIL_APP_PASSWORD` dans `.env`.
4. *(Optionnel)* Crée un filtre Gmail qui pose le label `Immo` sur ces alertes et passe `mailbox = "Immo"` dans `config.toml` pour des vérifications encore plus rapides.

### 3. Calcul automatique des temps de trajet (`.env`, optionnel mais recommandé)
- **Recommandé (100 % gratuit sans CB) :** crée un compte sur [prim.iledefrance-mobilites.fr](https://prim.iledefrance-mobilites.fr/) (*Mes jetons d'authentification → Générer mon jeton*, 1 000 req/jour) et renseigne **`IDFM_API_KEY`** dans `.env`.
- **Alternative Google :** active *Routes API* sur Google Cloud (10 000 req/mois gratuites, CB requise) et renseigne **`GOOGLE_MAPS_API_KEY`**.

### 4. Vos critères (`config.toml`)
Modifie `[search]` (budget min/max, surface min, secteurs, préférences), `[commute]` (destinations, horaire 10h00, plafond 60 min) et `[applicants]` (vos prénoms, situation, revenus, garants, lien DossierFacile) dans `config.toml`.

---

## Tester avant de lancer

```powershell
uv run immo-agent test-discord   # Envoie une carte fictive sur votre Discord
uv run immo-agent test-gmail     # Vérifie l'accès IMAP et liste les alertes récentes
uv run immo-agent test-ai        # Teste l'analyse IA (OpenCode / GitHub Copilot)
uv run immo-agent test-commute   # Teste le calcul des temps de trajet à 10h00
uv run immo-agent once           # Lance un seul cycle complet
```

---

## Lancer en continu dans Herdr

Ouvre un pane dédié dans Herdr puis lance :

```powershell
uv run immo-agent watch
```

Tu peux arrêter proprement à tout moment avec `Ctrl+C`, et voir tes stats avec `uv run immo-agent stats`.


