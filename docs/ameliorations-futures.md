# Améliorations futures

Idées hors du périmètre actuel (`docs/plans/2026-12-08-sources-hybrides.md`). Rien ici n'est planifié.

## Envoi automatique des candidatures

Envoyer le message de candidature à la place des colocataires au lieu d'afficher un brouillon à copier.

Ce que l'on sait :
- **E-mail direct** : faisable depuis Gmail (le mot de passe d'application existe déjà), mais seulement quand l'annonce expose une adresse. Un projet de référence trouvé sur GitHub (`chessoren/prems-agent`) indique 10 à 18 % d'annonces avec une adresse d'agence joignable, sur la seule source Bien'ici.
- **SeLoger, Leboncoin, Gens de Confiance** : le contact passe par un formulaire ou une messagerie du site, avec connexion. Automatiser cela revient à piloter les comptes des utilisateurs : risque de bannissement (Leboncoin est protégé par DataDome) et usage contraire aux conditions des sites.
- **Risques de qualité** : un message envoyé à votre nom, avec vos revenus, sur une annonce non relue ; sur Gens de Confiance, les propriétaires attendent un ton humain.
- **Gain de vitesse** : modeste, copier un message prêt prend une trentaine de secondes.

Pistes, de la plus prudente à la plus risquée :
1. Un lien `mailto:` prérempli sur la carte Discord quand l'annonce expose une adresse.
2. Envoi par Gmail après validation explicite de l'utilisateur (une approbation par annonce).
3. Envoi entièrement automatique : déconseillé tant que le dossier et la qualité du filtrage ne sont pas éprouvés.

## Autres idées

- Parseur e-mail pour Gens de Confiance, quand au moins trois vrais mails d'alerte existent.
- Extension à la proche banlieue (actuellement Paris uniquement).
- Hébergement 24/7 hors du PC (le programme s'arrête quand le PC dort).
- Comparaison avec un agrégateur payant si la complétude des alertes déçoit.
