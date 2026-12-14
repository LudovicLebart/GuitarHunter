# Plan — Boîtier de diagnostic Leaf « LeafSpy Maison » (matériel)

> **Origine** : rapatrié le 2026-12-13 du document Google Drive « Plan de projet — LeafSpy Maison (Télémétrie CAN & Autonomie Hivernale) » (rédigé le 2026-11-23, source historique). **Ce fichier est la référence pour le matériel.**
> **Révision complète du 2026-12-14** : matériel figé sur la carte **Waveshare ESP32-S3-CAN-2CH** seule (décision de l'utilisateur), banc d'essai avec cette seule carte, plan logiciel séparé : [`LEAF_BOITIER_LOGICIEL_PLAN.md`](LEAF_BOITIER_LOGICIEL_PLAN.md) (programme du boîtier, page du téléphone, lien avec Leaf Hunter).
> **Décisions de l'utilisateur** : pas d'achat de LeafSpy ni de dongle (2026-12-13). Le boîtier sert **d'abord à choisir la voiture** pendant l'essai routier avant achat ; l'usage permanent vient après l'achat (§1 à §5).
> Dépôt public : aucune trace CAN réelle, aucun VIN, aucune annonce, aucun rapport d'essai versionnés.

## 0. Usage prioritaire : l'essai routier avant achat

On branche le boîtier sur la prise de diagnostic (OBD-II) pendant l'essai routier chez le vendeur, puis on le débranche. Il fait ce que fait LeafSpy et mesure en plus chaque cellule pendant l'effort.

### 0.1 Qui sert à quoi
- **Le téléphone sert pendant l'essai.** Il se connecte au Wi-Fi du boîtier, affiche les mesures en direct, puis le rapport de l'essai. Aucun ordinateur chez le vendeur.
- **L'ordinateur sert seulement chez soi**, pour fabriquer et mettre au point le système (décodeur, programme du boîtier, tests sur le banc).
- **Leaf Hunter** (le site) reçoit le rapport après l'essai et l'ajoute à la fiche de l'annonce.

### 0.2 Ce que l'essai mesure
- **À l'arrêt, contact mis** : santé de la batterie (SOH), capacité réelle (Ah), Hx, énergie disponible (GIDs → kWh), tension des 96 paires de cellules et écart entre la plus haute et la plus basse, 4 températures du pack, tension de la batterie 12 V.
- **En roulant, pendant une accélération franche** : chute de tension de chaque cellule sous l'effort, pour repérer une cellule fatiguée (résistance interne).
- **À la fin** : rapport sur le téléphone, envoyé ensuite à Leaf Hunter.

### 0.3 Le matériel retenu : une seule carte
**Waveshare ESP32-S3-CAN-2CH** (version -U, antenne externe fournie). Ce qu'elle a déjà :
- un ESP32-S3 (Wi-Fi, 16 Mo de mémoire flash) ;
- **deux ports CAN isolés** avec protection TVS et bornes à vis : un port passe par le contrôleur CAN interne de l'ESP32-S3 (« TWAI », GPIO15/16), l'autre par un contrôleur XL2515 (compatible MCP2515, relié en SPI) ;
- une résistance de 120 ohms par port, **débranchée par défaut** (cavalier non posé) ;
- une horloge (RTC PCF85063), boutons BOOT et RESET, voyants CAN (vert = envoi, bleu = réception) ;
- alimentation par USB-C (5 V) ou par bornier 7-36 V ; boîtier pour rail DIN.

**Pas besoin** de transceiver séparé, de MCP2518FD, de convertisseur 12 V, ni de soudure.

### 0.4 Branchement sur la prise OBD

| Prise OBD (broche) | Bus | Va sur | Rôle pendant l'essai |
|---|---|---|---|
| 13 (H) / 12 (L) | EV-CAN | port **TWAI** de la carte | **Écoute seule** : courant et tension du pack (0x1DB, 100 Hz), GIDs (0x5BC). File de réception du TWAI, à l'aise sur ce bus chargé |
| 6 (H) / 14 (L) | CAR-CAN | port **XL2515** de la carte | **Questions au BMS** (0x79B → 0x7BB), comme LeafSpy. Peu de trafic utile : filtre matériel sur 0x7BB, réponses espacées par le boîtier (voir plan logiciel) |
| 5 | masse signal | point de masse côté CAN, **s'il existe** sur le schéma | Référence de masse. À vérifier sur le schéma Waveshare à la réception (la doc ne montre pas de borne de masse côté CAN) |
| 16 | +12 V permanent | **rien** (fil isolé) | Pas utilisé pendant l'essai |
| 4, autres | — | **rien** (fils isolés) | — |

- **Quel port est lequel** (CAN_1 ou CAN_2 = TWAI ?) : à confirmer avec le schéma et un test sur le banc à la réception (étape L1 du plan logiciel). Le tableau ci-dessus dit quel *contrôleur* va sur quel bus ; on écrit ensuite sur le boîtier les bonnes étiquettes.
- **Toutes les années** : les questions au BMS par le CAR-CAN marchent contact mis (la passerelle de la voiture transmet).
- **Leaf ZE1 (2018 et plus)** : la prise OBD passe par une passerelle (« CAN gateway ») ; l'EV-CAN n'y est pas visible et la prise ne répond que contact mis. Le port TWAI reste donc silencieux ; le courant viendra des réponses du BMS (à confirmer, plan logiciel). La mesure sous effort sera moins fine que sur une AZE0 (2013-2017).

### 0.5 Alimentation pendant l'essai
Par **batterie USB (USB-C)**. Le boîtier ne touche pas au 12 V de la voiture du vendeur : seulement les fils CAN (et la masse). Le fil de la broche 16 est isolé (gaine ou ruban), jamais laissé nu. L'alimentation par la broche 16 (avec fusible et TVS) est réservée à l'usage permanent, après l'achat.

### 0.6 Banc à la maison avec une seule carte
La 2e carte est émulée par la même carte (décision du 2026-12-14) :
1. Relier les deux ports entre eux avec deux fils torsadés (H avec H, L avec L).
2. Poser les **deux** cavaliers de 120 ohms (sur le banc seulement).
3. Charger le programme « banc » : un port joue la **fausse Leaf** (répond aux questions 0x79B par des réponses 0x7BB inventées, envoie un faux courant 0x1DB), l'autre joue le **boîtier**.
4. Le téléphone se connecte au boîtier comme dans la voiture : on teste tout le chemin sans voiture.

Les trames de la fausse Leaf sont **inventées** (dépôt public). Complément sans fil : le mode « self-test » du contrôleur TWAI (il reçoit ses propres trames).

**Avant d'aller chez un vendeur** : enlever les deux fils du banc, **retirer les deux cavaliers**, recharger le programme « essai », puis faire les vérifications du §0.7.

### 0.7 Vérifications avant chaque essai (multimètre)
1. Boîtier débranché : entre H et L de chaque port → **circuit ouvert** (cavaliers bien retirés).
2. Voiture éteinte, câble OBD branché sans le boîtier : entre broches 6 et 14 → **environ 60 ohms** (le bus a déjà ses deux résistances). Même mesure entre 13 et 12 sur une AZE0.
3. Couleurs des fils du câble OBD : vérifier chaque fil utile au multimètre (bip), ne pas se fier à une notice.
4. La page du téléphone affiche « programme essai » (jamais « banc »).

### 0.8 Chez le vendeur
- **Demander la permission** de brancher un outil de lecture sur la prise de diagnostic. Le boîtier ne fait que lire.
- Brancher voiture éteinte, puis mettre le contact. Débrancher voiture éteinte.
- Déroulé détaillé de l'essai (arrêt, effort, rapport) : plan logiciel, §« Déroulé ».

### 0.9 Points d'attention
- Le premier branchement réel risque d'être sur la voiture d'un vendeur : bien tester sur le banc avant ; si possible, premier essai sur une Leaf connue.
- Leaf 30 kWh (2016-2017) : vérifier la mise à jour BMS (bulletin Nissan **NTB18-039**) ; sans elle, le SOH, les Ah et les GIDs sont sous-estimés.
- Consommation au repos de la carte non publiée : sans importance pour l'essai (batterie USB, débranché après), à mesurer avant tout usage permanent.

## 0 bis. Liste d'achat (révisée le 2026-12-14)

Prix en dollars canadiens, approximatifs, avant taxes. « Vérifié » = prix vu sur le site du vendeur le 2026-12-13 ; « estimé » = le site n'a pas pu être lu, prix habituel du marché.

### À acheter maintenant (essai routier + banc à la maison)

| # | Pièce (modèle exact) | Qté | Pourquoi | Prix approx. | Où au Canada |
|---|---|---|---|---|---|
| 1 | **Waveshare ESP32-S3-CAN-2CH-U** (SKU 35882, version antenne externe ; la version à antenne intégrée SKU 35815 était en rupture) | 1 | Le boîtier de l'essai : ESP32-S3, deux ports CAN isolés (CAR-CAN + EV-CAN), bornes à vis, boîtier | ~31 $ (vérifié : 21,99 $ US) | waveshare.com (livraison depuis la Chine, 1 à 3 semaines, frais de port calculés à la commande, taxes à payer à la livraison) |
| 2 | *(Optionnel, retiré le 2026-12-14)* **Waveshare ESP32-S3-RS485-CAN** (SKU 32154) | 0 | Carte « fausse voiture » sur le banc. Pas nécessaire : la carte 2 bus l'émule (un port joue la fausse Leaf, l'autre le boîtier, voir §0.6). À acheter seulement si on veut simuler un vrai échange avec le BMS | ~27 $ (vérifié : 18,99 $ US) | waveshare.com |
| 3 | **Câble OBD-II (J1962) mâle 16 broches → fils nus, 16 fils**, environ 1 m (ex. XMSJSIY 1 m ou CERRXIAN 1,5 m) | 1 | Relie la prise OBD de la voiture aux bornes à vis | ~15-25 $ (estimé) | Amazon.ca |
| 4 | **Batterie externe USB** (celle du téléphone suffit) + **câble USB-C** qui transporte les données | 1 + 1 | Alimente le boîtier pendant l'essai ; le câble sert aussi à programmer la carte depuis l'ordinateur | 0 $ si déjà chez toi, sinon ~25 $ + ~10 $ (estimé) | Canadian Tire, Best Buy, Amazon.ca |
| 5 | **Multimètre avec pince à dénuder** (ex. Mastercraft trousse multimètre 5 fonctions, Canadian Tire n° 052-0064) | 1 | Contrôles avant chaque essai (120 ohms, 60 ohms, couleurs des fils) | ~25-35 $ (estimé), seulement si tu n'en as pas | Canadian Tire |
| 6 | **Gaine thermorétractable (assortiment) ou ruban électrique** | 1 | Isoler les fils inutilisés du câble OBD, surtout la broche 16 (+12 V) | ~8-12 $ (estimé) | Canadian Tire |

**Total « maintenant » : environ 60 $** (carte + câble + gaine), plus les frais de port Waveshare, plus le multimètre si tu n'en as pas.

### Variante en pièces détachées (comparée le 2026-12-14, non retenue)

| Pièce | Prix approx. | Où |
|---|---|---|
| Espressif **ESP32-S3-DevKitC-1U-N8R8** | ~24 $ (vérifié) | Digi-Key Canada |
| Waveshare **SN65HVD230 CAN Board** (1 seul bus) | ~7 $ (vérifié) | RobotShop Canada |
| Fils Dupont, plaque d'essai, petit boîtier | ~10-15 $ (estimé) | Amazon.ca |
| (Clones ESP32-S3 + SN65HVD230 en Chine) | ~15 $ les deux (estimé), 2 à 4 semaines | AliExpress |

Comparaison : la variante en pièces coûte **à peu près le même prix** au Canada (~40 $ contre ~31 $), un peu moins en Chine (~15 $). Mais elle demande de **souder** des broches, de **couper la résistance de 120 ohms** soudée sur le module, n'a **qu'un seul bus CAN**, aucune protection ni isolation, et pas de boîtier. La carte Waveshare 2 bus reste le meilleur choix pour brancher sur la voiture d'un vendeur.

### Plus tard (après l'achat de la Leaf)

| Pièce (modèle exact) | Pourquoi | Prix approx. | Où au Canada |
|---|---|---|---|
| **Porte-fusible en ligne ATO** (Littelfuse, Canadian Tire n° 020-0003) + **fusible ATO 1 A** | Alimenter le boîtier par la broche 16 en permanence | ~10 $ (estimé) | Canadian Tire |
| **Diode TVS SMBJ18A** (Littelfuse) | Protection contre les surtensions du 12 V en usage permanent | ~2 $ (estimé) | Digi-Key Canada |
| **Pile pour l'horloge de la carte** (connecteur SH1.0, rechargeable, voir la doc Waveshare) | Garder l'heure quand le boîtier est débranché | ~5 $ (estimé) | waveshare.com |
| **Module microSD SPI + carte SanDisk High Endurance 32 Go** | Enregistrer chaque trajet (froid -25 °C) | ~25 $ (estimé) | Amazon.ca, Best Buy |
| **Module GPS u-blox NEO-M9N** (ex. carte SparkFun NEO-M9N) | Vitesse et altitude pour le modèle d'hiver | ~70-100 $ (estimé) | Digi-Key Canada, RobotShop |
| **Câble de dérivation CAN pour ZE1** (seulement si tu achètes une 2018+) | Écoute passive de l'EV-CAN derrière le tableau de bord | à voir | openenergymonitor (fabricant OVMS) |
| Composants du montage basse consommation (§3 : buck faible Iq, transceivers à Standby) | Seulement si la carte Waveshare consomme trop au repos pour rester branchée | ~30-50 $ (estimé) | Digi-Key Canada |

Retirés de la liste par rapport au plan d'origine : MCP2518FD et seconds transceivers (déjà sur la carte), RTC DS3231 (déjà sur la carte), convertisseur 12 V → 5 V (la carte accepte 7 à 36 V), dongle STN (refusé), 2e carte de banc (optionnelle).

## 1. Vision (usage permanent, après l'achat)

Plateforme embarquée open-source qui remplace et dépasse LeafSpy. Nissan Leaf (AZE0 2013-2017, notamment 30 kWh, extensible ZE1 2018+) comme véhicule de référence, mais conçue multi-VÉ (environ 80 % du matériel, du pipeline, du modèle hivernal et de l'interface sont indépendants du constructeur). Cinq capacités :
- Télémétrie continue autonome (chaque trajet enregistré sans lancer d'application).
- Détection précoce de cellule faible (chute de tension sous charge, résistance interne par cellule).
- Prédiction d'autonomie hivernale réaliste (température, chauffage, vitesse, dénivelé).
- Historique à long terme du vieillissement de la batterie HT et des recharges.
- Sentinelle de la batterie 12 V.

## 2. Architecture

ESP32-S3 et découplage strict en deux couches :
1. **Driver Véhicule** (propre au constructeur) : traduit les trames CAN/UDS vers un schéma canonique.
2. **Cœur de la plateforme** (stockage, synchronisation, Time-Series, résistance interne, modèle hivernal, interface) : ne consomme que le schéma canonique.

**Modes CAN** (jamais de bascule en roulant, le profil véhicule choisit au démarrage) :
- 100 % passif (`TWAI_MODE_LISTEN_ONLY`) : aucune émission.
- Normal en lecture seule (`TWAI_MODE_NORMAL`) : nécessaire pour interroger le BMS (UDS 0x21/0x22) ; émission limitée par liste blanche (lecture seulement, aucune écriture ni commande).

| Couche | Composants | Rôle |
|---|---|---|
| Interface véhicule | Prise OBD-II, CAN-1 500 kbps + CAN-2 optionnel (CAN-FD) | Trames batterie/onduleur et habitacle/vitesse/HVAC + mesure 12 V |
| Module embarqué | ESP32-S3 + transceiver à Standby + microSD coupée par MOSFET + RTC/GPS | Capture, décodage canonique, tampon horodaté, deep sleep < 1 mA |
| Stockage et analyse | Serveur local (Docker) + QuestDB ou InfluxDB + Python | Ingestion Wi-Fi à la maison, résistance interne, calibration hivernale |
| Interface conducteur | PWA React/Vite via Wi-Fi / WebSocket | Écran de conduite + vue diagnostic (Android et iOS Safari) |

## 3. Matériel (BOM) et sécurité

> Ce tableau est le montage **sur mesure** de l'usage permanent (basse consommation), seulement si la carte Waveshare consomme trop au repos. Pour l'essai routier, la carte Waveshare (§0.3) le remplace.

| Composant | Référence | Notes |
|---|---|---|
| Microcontrôleur | ESP32-S3 (double cœur, PSRAM) | Remplace l'ESP32-C3 (trop juste) |
| Transceiver CAN bus 1 | TJA1044T/3, TJA1042T/3 ou TCAN1044A (3,3 V, Standby) | ~10-15 µA en veille, réveil sur RXD ; éviter TJA1051T/3 et clones SN65HVD230 |
| Contrôleur CAN bus 2 | MCP2518FD (SPI) + second transceiver Standby | EV-CAN (12/13) et CAR-CAN (6/14) simultanés, compatible CAN-FD |
| Alimentation 12 V → 5 V | Buck automobile Iq < 100 µA (TPS62933, LM53600, Pololu D36V6F5) + fusible 1 A + TVS SMBJ18A + protection inversion | Budget veille et transitoires (load dump) sur la broche 16 |
| Stockage | Lecteur microSD SPI + carte Industrial/High Endurance + MOSFET canal P | Coupe la SD en veille (évite 2 à 20 mA) ; -30 °C à +60 °C |
| Horodatage / position | RTC DS3231 et/ou GPS UART (u-blox NEO-M8N/M9N) | Heure UTC fiable hors ligne ; vitesse/altitude |
| Connectique | OBD-II mâle 16 broches, paires torsadées blindées, boîtier PETG/ASA | Simple bus : cavalier 12/13 ↔ 6/14 ; double bus : les deux paires câblées |
| Prototypage (optionnel) | Dongle OBD-II à puce STN (OBDLink CX/LX, vLinker MC+) | Capturer des traces de référence avant le circuit final |

**Brochage OBD-II Leaf** : EV-CAN broches 13 (H) / 12 (L) — BMS/LBC et onduleur ; CAR-CAN broches 6 (H) / 14 (L) — vitesse, odomètre, température extérieure, HVAC, passerelle UDS ; +12 V permanent broche 16, masses 4/5. Les broches 6/14 sont la norme sur la plupart des autres VÉ ; Tesla 3/Y via un harnais en Y interne.

**Règles de sécurité impératives :**
- **Retirer la résistance de 120 ohms** des modules CAN (le bus est déjà terminé ; une troisième résistance provoque des erreurs). Vérifier au multimètre : circuit ouvert entre CAN-H et CAN-L, module hors tension.
- **Aucune écriture dangereuse** : jamais de trame arbitraire, jamais de bascule de mode en roulant ; en mode Normal, liste blanche UDS lecture seule (0x21/0x22).
- **Protéger la batterie 12 V** : deep sleep déclenché par 30 à 60 s de silence CAN, réveil sur RXD. **Ne jamais utiliser 13,0 V comme seuil de veille** (la Leaf descend à 12,8-13,0 V en roulant) ; seuil de tension réservé à une coupure d'urgence sous 12,0 V.
- **Aucune batterie Li-Po** dans le boîtier (froid -30 °C, chaleur en plein soleil).

## 4. Protocole CAN (Nissan Leaf)

Décodage d'après les fichiers DBC communautaires (Dala's EV Repair, OVMS).

| Bus | ID | Fréquence | Données | Utilité |
|---|---|---|---|---|
| EV-CAN | 0x1DB | 100 Hz | Courant et tension du pack | Puissance traction, régimes de charge |
| EV-CAN | 0x5BC | ~10 Hz | GIDs (1 GID ≈ 77,5-80 Wh) | Énergie utile (kWh) |
| EV-CAN | 0x5C0 | ~2 Hz | Températures batterie HT | Suivi thermique |
| EV-CAN | 0x1DA | 100 Hz | Régime et couple moteur | Rendement |
| CAR-CAN | 0x284 / 0x355 | ~20-50 Hz | Vitesse, roues | Wh/km sans GPS |
| CAR-CAN | 0x54B / 0x54C / 0x510 | ~1-10 Hz | Chauffage PTC / thermopompe, température extérieure | Séparer traction et HVAC |

En simple bus sur CAR-CAN seul, certaines métriques (0x5B3) restent accessibles en passif ; le détail BMS passe par UDS 0x79B/0x7BB, comme LeafSpy.

**Requêtes UDS / ISO-TP vers le BMS (LBC 0x79B → 0x7BB)** :
- Groupe 1 (`21 01`) : capacité (Ah), SOH, Hx.
- Groupe 2 (`21 02`) : tensions des 96 paires de cellules en mV (multi-trames ISO-TP, ~28 trames).
- Groupe 4 (`21 04`) : 4 sondes de température du pack.

## 5. Portabilité multi-VÉ

Points de variation : brochage ; écoute passive (Leaf, Tesla) ou requêtes actives imposées par une passerelle (la plupart des autres) ; dictionnaires PIDs/DBC (OVMS, Torque Pro, Car Scanner, WiCAN) ; CAN 2.0B ou CAN-FD (MCP2518FD), hors SGW chiffrés.

| Famille | Accès | Lecture | Portabilité |
|---|---|---|---|
| Nissan Leaf (AZE0 / ZE1) | OBD 12/13 + 6/14 | Passif + UDS 0x21 | Référence |
| Hyundai / Kia | OBD 6/14 | UDS 0x21/0x22 | Très facile |
| GM Bolt / Spark EV | OBD 6/14 | UDS 0x22 | Très facile |
| VW e-Golf / BMW i3 | OBD 6/14 | UDS 0x22 | Facile |
| Tesla 3 / Y | Harnais Y (~20 $) | Passif | Facile |
| VÉ récents CAN-FD (hors SGW chiffré) | OBD 6/14 | UDS sur CAN-FD | Moyenne |

**Schéma canonique** (aucun concept Nissan comme GIDs, LBW ou Hx hors du driver) : `timestamp_utc_ms`, `pack_current_a` (positif en décharge), `usable_energy_kwh`, `soc_real_pct`, `soh_pct`, `cell_voltages_mv[]`, `battery_temps_c[]`, `vehicle_speed_kmh`, `ambient_temp_c`, `hvac_power_w`, `aux_12v_v`, `vehicle_extras` (JSON d'archivage, jamais utilisé par le cœur).

## 6. Phases

Le détail des étapes logicielles (L0 à L6) et leurs critères de fin est dans [`LEAF_BOITIER_LOGICIEL_PLAN.md`](LEAF_BOITIER_LOGICIEL_PLAN.md). Côté matériel :

- **M1 — Commande** : Waveshare ESP32-S3-CAN-2CH-U, câble OBD 16 fils, gaine (§0 bis). Livraison 1 à 3 semaines : le décodeur Python (L0) avance pendant ce temps.
- **M2 — Réception** : lire le schéma Waveshare (quel port est le TWAI, point de masse côté CAN, cristal du XL2515), noter les réponses ici, étiqueter les ports.
- **M3 — Câble OBD** : repérer au multimètre les fils des broches 5, 6, 12, 13, 14, 16 ; isoler tous les autres ; brancher 6/14 et 13/12 sur les bons ports.
- **M4 — Banc** : deux fils entre les ports, cavaliers posés (§0.6). Sert aux étapes L1 à L4.
- **M5 — Prêt pour l'essai** : fils du banc enlevés, cavaliers retirés, vérifications §0.7.
- **Après l'achat** : usage permanent (§1 à §5), liste « plus tard » (§0 bis).

## 7. Risques et validation

| Risque | Mitigation | Critère |
|---|---|---|
| Résistance 120 ohms en trop | Cavaliers retirés (carte Waveshare) ; contrôle §0.7 | Circuit ouvert au multimètre ; ~60 ohms entre 6 et 14 côté voiture |
| Programme « banc » chargé dans la voiture (la fausse Leaf émettrait sur le vrai bus) | Deux programmes séparés ; la fausse Leaf se tait dès qu'elle entend une trame qu'elle n'a pas prévue ; bandeau « BANC » sur le téléphone | Contrôle §0.7 point 4 |
| Perturbation du bus du vendeur | EV-CAN en écoute seule (matériel) ; CAR-CAN : liste blanche des seules trames de lecture, une question à la fois | Zéro code défaut au tableau de bord après l'essai |
| Décharge de la 12 V | Essai : aucune (batterie USB). Permanent : Standby, buck Iq faible, veille sur silence CAN, coupure < 12,0 V | Permanent : < 1 mA sur 48 h |
| Bruit de la mesure sous charge | Courant stable ±10 % sur 1,5-2 s, régression V(I) | < 10 % d'écart entre 2 accélérations |
| Erreurs ISO-TP | Délai d'attente, numéros de séquence, somme des cellules vs tension pack | Somme cohérente à ±0,5 V |
| Températures extrêmes (permanent) | Carte Industrial, pas de Li-Po, PETG/ASA | Fichiers intègres après nuits sous -15 °C |

## 8. Démarrage

- [x] Choisir le matériel : Waveshare ESP32-S3-CAN-2CH seule (2026-12-14).
- [ ] Choisir l'emplacement du code du boîtier (recommandation dans le plan logiciel : dépôt séparé).
- [ ] Commander le kit « essai routier » (§0 bis).
- [ ] Décodeur Python et vecteurs de test (L0) pendant la livraison.
- [ ] Réception : schéma, ports, masse (M2) ; câble OBD (M3) ; banc (M4).

## 9. Comparaison avec les autres solutions (vérifiée le 2026-12-14)

Ce que chaque solution mesure **pour un essai avant achat**. « Vérifié » = vu sur le site le 2026-12-14 ; « estimé » = prix habituel, non lu en ligne.

| Solution | Ce qu'elle mesure | Cellules sous effort | Lien avec Leaf Hunter | Coût approx. |
|---|---|---|---|---|
| **Ton boîtier** | SOH, Ah, Hx, GIDs, 96 cellules, écart, 4 températures, 12 V | **Oui** : chaque cellule, résistance calculée, 3 captures à courant stable, cellule faible signalée | **Oui** : rapport attaché à l'annonce, score et drapeaux mis à jour | ~60 $ + le temps de développement (plusieurs semaines) |
| **LeafSpy Pro** + dongle Bluetooth | SOH, Ah, Hx, GIDs, 96 cellules, températures, compteurs de charges rapides | On peut regarder les cellules en roulant, **sans analyse automatique** | Non (capture d'écran à la main) | 24,99 $ sur l'App Store Canada (vérifié) + dongle ~35-50 $ (estimé) |
| **Leaf Pro** (Android, GK Micro, mise à jour d'octobre 2026) + dongle ELM327 | SOH, Ah, Hx/GIDs, 96 cellules, équilibre | **Oui** : « Full Assessment » pendant un court essai (selon le vendeur de l'appli, non vérifié de façon indépendante) | Non (export CSV) | Achat unique (prix non affiché) + dongle ~35-50 $ (estimé) |
| **Rapport NAPA AUTOPRO (NexDrive, avec VoltScore)** | SOH, capacité utile, autonomie estimée, équilibre des cellules, écarts de température | Non (au garage, voiture à l'arrêt) | Non (rapport papier ou PDF) | 59,99 $ par voiture (vérifié, annonce du 2 décembre 2026) ; certains garages au Québec ; Leaf non citée nommément |
| **Aviloo Flash Test** | Test de 3 min à l'arrêt, SOH comparé à sa base, anomalies du BMS ; reconnu par Nissan en Europe (novembre 2026) | Non | Non | Prix non publié ; Canada non mentionné |
| **Concessionnaire Nissan** (rapport batterie) | SOH et état du BMS avec l'outil Nissan | Non | Non | Prix à demander (non vérifié) |
| **Barres de capacité du tableau de bord** | 12 barres, très grossier (8 barres ou moins = moins de 70 %) | Non | Non | Gratuit |
| **Inspection générale en garage** | Freins, suspension, pneus, carrosserie ; pas le détail de la batterie | Non | Non | ~100-200 $ (estimé) ; **complément utile** au boîtier, pas un concurrent |

« Dr. Leaf » : aucune appli de ce nom trouvée en décembre 2026 ; la plus proche est **Leaf Pro**.

**Ce que le boîtier apporte de plus** : le rapport va tout seul dans Leaf Hunter (score, drapeaux, argument de négociation si le SOH annoncé est faux) ; une méthode sous effort contrôlée (courant stable, médiane de 3 captures) ; les données brutes restent à toi ; il ne dépend d'aucune appli ni d'aucun dongle ; après l'achat, il devient la télémétrie permanente (§1).
**Ce qu'il ne fait pas mieux** : la lecture à l'arrêt (SOH, cellules) est la même que LeafSpy ou Leaf Pro ; Leaf Pro fait déjà une mesure sous effort ; il demande plusieurs semaines de travail avant le premier essai.

## Liens
- Plan logiciel : [`LEAF_BOITIER_LOGICIEL_PLAN.md`](LEAF_BOITIER_LOGICIEL_PLAN.md).
- Recherche d'annonces : [`LEAF_HUNTER_PLAN.md`](LEAF_HUNTER_PLAN.md) ; suivi : `../TODO.md`, section Leaf Hunter.
