# Plan — Boîtier de diagnostic Leaf : logiciel (boîtier, téléphone, Leaf Hunter)

> **Créé le 2026-12-14** avec la révision complète du plan matériel : [`LEAF_BOITIER_CAN_PLAN.md`](LEAF_BOITIER_CAN_PLAN.md) (carte Waveshare ESP32-S3-CAN-2CH seule, branchement, banc, liste d'achat).
> **Usage visé** : l'essai routier avant achat. L'usage permanent (enregistrement de chaque trajet, modèle d'hiver) vient après l'achat et n'est pas détaillé ici.
> Dépôt public : aucune trace CAN réelle, aucun VIN, aucun rapport d'essai versionnés. Les tests utilisent des trames **inventées**.

## 1. Les quatre morceaux

| Morceau | Où il tourne | Quand | Rôle |
|---|---|---|---|
| **Décodeur Python** | Ordinateur, chez soi | Développement | Référence : sait lire chaque trame et calculer chaque mesure. Sert à vérifier le programme du boîtier (mêmes résultats sur les mêmes trames) |
| **Programme du boîtier** | Carte Waveshare | Pendant l'essai (et sur le banc) | Écoute l'EV-CAN, pose les questions au BMS, calcule les mesures, sert la page du téléphone, garde les rapports |
| **Page du téléphone** | Téléphone, servie par le boîtier en Wi-Fi | Pendant l'essai | Guide l'essai pas à pas, affiche les mesures en direct, montre et garde le rapport |
| **Leaf Hunter** | Le site existant | Après l'essai | Reçoit le rapport, l'attache à l'annonce, met à jour le score batterie, les drapeaux et la checklist |

Règle : **le téléphone pendant l'essai, l'ordinateur seulement chez soi.** Aucun morceau n'a besoin de l'ordinateur chez le vendeur, ni d'Internet pendant l'essai.

## 2. Où mettre le code (recommandation, à décider)

- **Recommandé : un dépôt séparé pour le boîtier** (décodeur Python + programme du boîtier + page du téléphone), par exemple `leaf-box`. Raison : chaque envoi sur `dev` de GuitarHunter lance le déploiement de production ; le programme du boîtier changera souvent et n'a rien à faire sur le serveur.
- **Dans GuitarHunter** : seulement la partie Leaf Hunter (§6), qui suit le protocole habituel du dépôt (plan validé, tests dans `deploy.yml`, `leaf_repo.py` autonome).
- **Le lien entre les deux** : le format du rapport (§5), écrit à l'identique dans les deux dépôts, avec un numéro de version.

## 3. Programme du boîtier (ESP32-S3)

### 3.1 Outils
- **PlatformIO** sur l'ordinateur, cadre Arduino-ESP32 3.x (il donne accès au pilote TWAI d'ESP-IDF 5).
- XL2515 (compatible MCP2515) : bibliothèque **ACAN2515** (filtres matériels, mode écoute seule, mode boucle).
- Page web : **ESPAsyncWebServer** + WebSocket ; fichiers de la page et rapports dans **LittleFS** (mémoire flash de la carte).
- Tests sur l'ordinateur : `pio test -e native` pour la partie calcul (sans la carte).

### 3.2 Deux programmes, jamais mélangés
- **Programme « essai »** : celui qu'on emporte chez le vendeur.
- **Programme « banc »** : ajoute la fausse Leaf sur un des deux ports. Il ne doit jamais aller dans une vraie voiture : bandeau rouge « BANC » sur la page, et la fausse Leaf **se tait** dès qu'elle entend une trame qu'elle n'a pas prévue (signe qu'elle est sur un vrai bus).

### 3.3 Les modules du programme « essai »

| Module | Rôle |
|---|---|
| `bus_ev` | Port TWAI branché sur l'EV-CAN, **mode écoute seule** (le contrôleur ne peut pas émettre). Garde le dernier courant et la dernière tension du pack (0x1DB), les GIDs (0x5BC), avec l'heure de réception |
| `bus_car` | Port XL2515 branché sur le CAR-CAN. Filtre matériel : n'accepte que 0x7BB (réponses du BMS) |
| `isotp` | Questions-réponses en plusieurs trames (ISO-TP). Envoie la trame de contrôle de flux avec un **écart de 5 ms** entre trames (STmin) pour que les 2 tampons du XL2515 ne débordent pas. Délai d'attente, contrôle des numéros de séquence |
| `liste_blanche` | **Seules trames que le boîtier a le droit d'émettre** : vers 0x79B, `02 21 01`, `02 21 02`, `02 21 04` et la trame de contrôle de flux `30 00 05`. Tout le reste est refusé dans le code, avant l'envoi. Une seule question à la fois, au moins 100 ms entre deux questions |
| `leaf` | Décode les réponses : groupe 1 (SOH, Ah, Hx, et le courant si présent, à confirmer), groupe 2 (96 tensions de cellules en mV), groupe 4 (4 températures). Mêmes formules que le décodeur Python |
| `mesure` | Machine à états de l'essai (§3.4) |
| `rapport` | Construit le rapport (§5), le garde dans LittleFS (20 derniers), le donne à la page |
| `web` | Wi-Fi en point d'accès `LeafBox-XXXX` (mot de passe WPA2 écrit sur l'étiquette du boîtier), page sur `http://192.168.4.1`, ouverture automatique de la page (portail captif), WebSocket à 5 mises à jour par seconde |

### 3.4 Déroulé de la mesure (machine à états)
1. **Branchement** : le CAR-CAN répond-il à la question groupe 1 ? L'EV-CAN est-il entendu ? → « AZE0 » (les deux) ou « ZE1 probable » (seulement le CAR-CAN).
2. **À l'arrêt** (voiture en READY, ne roule pas, chauffage éteint, environ 1 min) : 3 lectures des groupes 1, 2 et 4 ; on garde la médiane. Contrôle : somme des 96 cellules ≈ tension du pack à ±0,5 V.
3. **En roulant** : le boîtier attend une **fenêtre stable** : courant > 60 A et stable à ±10 % pendant 1,5 à 2 s. À ce moment il demande le groupe 2 et note le courant avant et après la réponse. Si le courant a bougé de plus de 10 %, la capture est jetée.
   - Chute de chaque cellule : ΔV = V au repos − V sous effort ; résistance R = ΔV ÷ courant.
   - **Cellule faible** si sa résistance dépasse 1,3 fois la médiane des 96, ou si sa chute dépasse la médiane de plus de 20 mV (**seuils provisoires**, à calibrer sur les premières voitures).
   - Objectif : **3 captures valables** ; on garde la médiane par cellule.
   - Sur ZE1 (pas d'EV-CAN) : le courant vient du groupe 1, demandé juste avant et juste après le groupe 2 (à confirmer, §8).
4. **Fin** : rapport construit, gardé, montré.

## 4. Page du téléphone

### 4.1 Technique
- HTML + JavaScript simple, **sans aucune ressource sur Internet** (pas de CDN), compressée, moins de 100 Ko, servie par le boîtier.
- Marche sur Android (Chrome) et iPhone (Safari). Pas de Web Bluetooth (absent de Safari) : tout passe par le Wi-Fi du boîtier.
- Le téléphone peut dire « pas d'Internet sur ce Wi-Fi » : rester connecté quand même.

### 4.2 Les écrans

| Écran | Ce qu'on voit | Ce qu'on fait |
|---|---|---|
| **1. Branchement** | Voyants : CAR-CAN répond, EV-CAN entendu, type de Leaf détecté, « programme essai » | Rien, si tout est vert |
| **2. À l'arrêt** | Barre de progression (environ 1 min), puis SOH, Ah, Hx, kWh disponibles, écart des cellules, températures, 12 V | Mettre en READY, ne pas rouler |
| **3. En roulant** | « Accélère franchement quand c'est sûr », compteur de captures (0/3), courant en direct | **Le passager tient le téléphone** ; le conducteur ne le regarde pas |
| **4. Rapport** | Résumé en couleurs (vert / orange / rouge), graphique des 96 cellules (repos et effort), cellules faibles signalées | « Envoyer à Leaf Hunter », « Télécharger le fichier » |

Les couleurs du boîtier sont **indicatives**. Le verdict officiel est calculé par Leaf Hunter (le code calcule, comme pour le reste de Leaf Hunter).

### 4.3 Envoyer le rapport à Leaf Hunter
Pendant l'essai, le téléphone est sur le Wi-Fi du boîtier, donc sans Internet. Deux façons, au choix :
- **Lien « Envoyer à Leaf Hunter »** : la page fabrique un lien vers Leaf Hunter qui contient le rapport (compressé, après le `#` de l'adresse : il n'est jamais envoyé à un serveur par le lien lui-même). On l'ouvre une fois revenu sur Internet ; Leaf Hunter montre le rapport et demande à quelle annonce l'attacher.
- **Fichier** : la page télécharge `essai-AAAA-MM-JJ.json` ; dans Leaf Hunter, bouton « Importer un rapport d'essai » sur la fiche de l'annonce.

Les 20 derniers rapports restent aussi dans le boîtier (copie de secours).

## 5. Format du rapport (version 1)

Un objet JSON. Seul ce format relie le boîtier et Leaf Hunter : toute modification change la `version`.

```json
{
  "version": 1,
  "measured_at": "2026-12-20T15:42:00Z",
  "firmware": "essai-0.1.0",
  "model": "AZE0",
  "ev_can_heard": true,
  "rest": {
    "soh_pct": 87.4, "ah": 69.1, "hx_pct": 91.2, "gids": 312, "usable_kwh": 24.2,
    "pack_v": 389.5, "cells_mv": [4051, 4049, "... 96 valeurs"],
    "cell_min_mv": 4041, "cell_max_mv": 4058, "cell_spread_mv": 17,
    "temps_c": [8.1, 8.4, 8.0, 8.3], "aux_12v_v": 14.1
  },
  "load": {
    "captures": 3, "current_a": 142.0,
    "cells_drop_mv": [61, 63, "... 96 valeurs"],
    "cells_r_mohm": [0.43, 0.44, "... 96 valeurs"],
    "weak_cells": [{"index": 37, "r_mohm": 0.71, "drop_mv": 101}]
  },
  "checks": { "sum_matches_pack": true, "notes": [] },
  "vin": null
}
```

- Valeurs absentes = `null`, jamais inventées (ex. `gids` sur ZE1 si non trouvé, `load` à `null` si aucune capture valable).
- Le `vin` n'est rempli que si on trouve comment le lire sans risque (§8). Il ne sort jamais du boîtier ni de Leaf Hunter (pas de dépôt public).
- Le décodeur Python contient un **validateur** de ce format ; le même schéma est vérifié par l'API de Leaf Hunter.

## 6. Leaf Hunter (dans GuitarHunter)

À faire selon le protocole du dépôt (plan validé avant le code). Esquisse :

| Partie | Changement |
|---|---|
| **Base** | Nouvelle table `vehicle_road_tests` (`id`, `user_id`, `deal_id`, `measured_at`, `report` jsonb, `version`, `created_at`). Plusieurs essais possibles par annonce. Isolation par utilisateur comme le reste |
| **API** | `POST /leaf/deals/{id}/road-tests` (valide le format v1, taille limitée), essais renvoyés avec `GET /leaf/deals/{id}`. Code dans `backend/api/leaf_repo.py`, qui doit rester **autonome** (`test_prod_sync.py`) |
| **Score batterie** | Le **SOH mesuré** remplace le SOH annoncé dans `battery_score` (`backend/leaf/scoring.py`), avec sa source affichée (« mesuré au boîtier le … » ou « annoncé ») |
| **Nouveaux drapeaux** | `soh_mismatch` (annoncé et mesuré diffèrent de plus de 3 points : argument de négociation), `cell_spread_high` (écart au repos > 50 mV), `weak_cell_under_load` (au moins une cellule faible). Seuils provisoires, regroupés dans `config.py` |
| **Expert (Sonnet)** | Reçoit les mesures comme des **faits** ; ne pose plus la question « LeafSpy » quand un essai existe |
| **Fiche de l'annonce** | Bloc « Mesures de l'essai » : chiffres clés, graphique des cellules, cellules faibles, date. Bouton « Importer un rapport d'essai » |
| **Lien d'import** | Route `#leaf/essai=…` : lit le rapport dans l'adresse, le montre, demande l'annonce (favoris d'abord ; proposée d'office si le VIN correspond) |
| **Checklist** | La case `leafspy` garde sa clé (pour ne pas perdre les cases déjà cochées) mais devient « Mesure au boîtier : SOH et cellules », cochée d'office quand un rapport est attaché |
| **Tests** | Données inventées uniquement ; nouveaux fichiers de test ajoutés au job `tests` de `deploy.yml` ; parité Python↔JS si un seuil est dupliqué côté page |

## 7. Étapes et critères de fin

| Étape | Où | Contenu | Fini quand |
|---|---|---|---|
| **L0 — Décodeur Python** | Ordinateur | ISO-TP, groupes 1/2/4, 0x1DB, 0x5BC, calcul sous effort, validateur du rapport ; **vecteurs de test** inventés (trames + résultats attendus, en JSON) | Tous les tests passent ; somme des cellules cohérente sur les vecteurs. **Peut commencer avant la livraison de la carte** |
| **L1 — Prise en main de la carte** | Banc | Programme minimal : Wi-Fi, page « bonjour », voyants ; trouver quel port est le TWAI ; mode self-test du TWAI ; mode boucle du XL2515 | Les deux ports émettent et reçoivent sur le banc |
| **L2 — Fausse Leaf et lecture à l'arrêt** | Banc | Programme « banc » (fausse Leaf) ; le boîtier pose les questions, décode, la page affiche | Les valeurs affichées = valeurs inventées ; mêmes résultats que le décodeur Python sur les vecteurs |
| **L3 — Mesure sous effort** | Banc | La fausse Leaf simule une accélération (courant qui monte, une cellule faible exprès) | La cellule faible est trouvée ; une capture au courant instable est jetée |
| **L4 — Rapport** | Banc | Rapport v1, 20 rapports gardés, lien et fichier | Le validateur Python accepte le rapport ; le lien s'ouvre sur le téléphone |
| **L5 — Leaf Hunter** | GuitarHunter | §6 | Tests verts ; un rapport inventé s'importe et change le score |
| **L6 — Premier vrai branchement** | Une Leaf (connue si possible) | Programme « essai », vérifications du plan matériel §0.7 | Rapport cohérent (somme ±0,5 V, SOH proche des barres de capacité du tableau de bord), aucun code défaut après ; points du §8 notés |

L5 peut avancer en parallèle de L1 à L4 (il ne dépend que du format du rapport).

## 8. Points à confirmer (avec les sources communautaires puis la première vraie voiture)
- Quel port de la carte est le TWAI (schéma Waveshare) ; existe-t-il une masse côté CAN.
- Fréquence du cristal du XL2515 (réglage de la vitesse 500 kbit/s).
- Octets exacts du groupe 1 : SOH, Ah, Hx, **courant** (indispensable sur ZE1).
- **GIDs sur ZE1** (0x5BC n'est pas visible par la prise) : présents dans une réponse du BMS ?
- Source de la **tension 12 V** (réponse du BMS ou autre calculateur).
- Compteurs de charges rapides et lentes (affichés par LeafSpy) : quelle question, quel calculateur ; à ajouter à la liste blanche seulement s'ils sont en lecture seule.
- Lecture du **VIN** sans risque (pour proposer l'annonce d'office).
- Délai entre la mesure des cellules par le BMS et sa réponse (précision de la mesure sous effort).

## Liens
- Matériel : [`LEAF_BOITIER_CAN_PLAN.md`](LEAF_BOITIER_CAN_PLAN.md) ; protocole CAN : §4 de ce fichier.
- Leaf Hunter : [`LEAF_HUNTER_PLAN.md`](LEAF_HUNTER_PLAN.md) ; suivi : `../TODO.md`, section Leaf Hunter.
