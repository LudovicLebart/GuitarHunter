# Plan — Boîtier de diagnostic Leaf « LeafSpy Maison » (télémétrie CAN et autonomie hivernale)

> **Origine** : rapatrié le 2026-12-13 du document Google Drive « Plan de projet — LeafSpy Maison (Télémétrie CAN & Autonomie Hivernale) » (rédigé le 2026-11-23, source historique). **Ce fichier est désormais la référence.**
> **Décision de l'utilisateur (2026-12-13)** : pas d'achat de LeafSpy. Le boîtier sert **d'abord à choisir la voiture** : on le branche pendant l'essai routier avant achat (section 0). L'usage permanent dans la voiture achetée vient ensuite.
> Dépôt public : aucune trace CAN réelle, aucun VIN, aucune annonce versionnés.

## 0. Usage prioritaire : l'essai routier avant achat

On branche le boîtier sur la prise de diagnostic (OBD-II) pendant l'essai routier chez le vendeur, puis on le débranche. Il remplace LeafSpy et mesure davantage.

**Qui sert à quoi :**
- **Le téléphone sert pendant l'essai.** Il se connecte au boîtier en Wi-Fi et affiche les résultats en direct, puis le rapport de l'essai. Aucun ordinateur chez le vendeur.
- **L'ordinateur sert seulement chez soi**, pour fabriquer et mettre au point le système (décodeur, programme du boîtier, tests).

**Mesures pendant l'essai :**
- À l'arrêt : santé de la batterie (SOH), capacité réelle (Ah), énergie disponible (GIDs → kWh), tension des 96 paires de cellules et écart max-min, températures du pack, tension de la batterie 12 V.
- En roulant, pendant une accélération franche (courant stable) : chute de tension de chaque cellule sous l'effort, pour repérer une cellule fatiguée.
- À la fin : rapport de l'essai sur le téléphone, à rattacher à l'annonce dans Leaf Hunter (checklist d'inspection).

**À construire en priorité :**
1. Décodeur Python sur l'ordinateur (phase 0 ci-dessous).
2. Boîtier « essai » : une carte toute faite **Waveshare ESP32-S3-CAN-2CH** (ESP32-S3 + deux ports CAN isolés + boîtier), un câble OBD-II mâle à fils nus, une batterie USB. Aucune soudure. Détail dans la liste d'achat (§0 bis).
3. Programme du boîtier : interrogation de la batterie en lecture seule (UDS 0x21, liste blanche) sur CAR-CAN + écoute passive du courant sur EV-CAN.
4. Page sur le téléphone (Wi-Fi / WebSocket) : résultats et rapport.

**Simplifications retenues pour l'essai (révision du 2026-12-13) :**
- **Carte toute faite au lieu d'un montage de modules.** La carte Waveshare a déjà l'ESP32-S3, deux ports CAN isolés avec protection TVS, des bornes à vis, une horloge (RTC PCF85063) et un boîtier. Plus de transceiver, de MCP2518FD ni de convertisseur à câbler.
- **Résistance de 120 ohms : rien à dessouder.** Sur cette carte, elle est **débranchée par défaut** (cavalier non posé). Dans la voiture : cavaliers **retirés**. Sur le banc à la maison (voir « Banc avec une seule carte ») : cavaliers **posés** sur les deux ports, sur le banc uniquement. Contrôle au multimètre avant chaque essai (voir « Vérifications »).
- **Alimentation par batterie USB (USB-C), pas par la voiture.** Pendant l'essai, le boîtier ne touche pas au 12 V du vendeur : seulement les fils CAN. Plus besoin de fusible, de TVS d'alimentation ni de protection inversion pour l'essai. Le fil de la broche 16 (+12 V) du câble OBD est **isolé** (gaine ou ruban), jamais laissé nu. L'alimentation par la broche 16 (avec fusible) est reportée à l'usage permanent.
- **Pas de microSD pour l'essai.** Le rapport est enregistré sur le téléphone.
- **Tension de la 12 V** : lue par le CAN (pas de pont diviseur).

**Quel bus pour quoi (prise OBD-II) :**
- **CAR-CAN (broches 6 H / 14 L)** : interrogation du BMS (0x79B → 0x7BB), comme LeafSpy. Fonctionne sur **toutes les années**, contact mis (la passerelle transmet la demande).
- **EV-CAN (broches 13 H / 12 L)** : écoute passive du courant (0x1DB, 100 Hz) pour la mesure sous effort. Disponible sur **AZE0 (2013-2017)**. Sur **ZE1 (2018+)**, la prise OBD passe par une passerelle (module « CAN gateway ») : l'EV-CAN n'y est pas visible directement et la prise ne répond que contact mis. Sur ZE1, le courant viendra donc des réponses du BMS (à confirmer en phase 0).
- **Masse** : broche 5 (masse signal). La carte n'a pas de borne de masse côté CAN dans sa documentation : vérifier le schéma Waveshare à la réception ; s'il y a un point de masse côté CAN, le relier à la broche 5.
- Le programme ne branche jamais l'EV-CAN en émission : **écoute seule** sur ce port. Les demandes au BMS passent uniquement par le CAR-CAN, avec la liste blanche.

**Banc avec une seule carte (décision du 2026-12-14) :** la 2e carte est émulée par la même carte. On relie ses deux ports entre eux avec deux fils torsadés (CAN_1 H ↔ CAN_2 H, CAN_1 L ↔ CAN_2 L) et on pose les deux cavaliers de 120 ohms. Un port joue la **fausse Leaf** : il répond aux demandes 0x79B par des réponses 0x7BB inventées (SOH, cellules) et envoie un faux courant 0x1DB. L'autre port joue le **boîtier** normal. On teste ainsi tout le chemin (demande, réponse en plusieurs trames, décodage, page du téléphone) sans voiture. Les trames de la fausse Leaf sont **inventées** (dépôt public : aucune trace réelle). Avant l'essai : enlever les deux fils du banc et **retirer les deux cavaliers**, puis faire la vérification 1. Complément : le mode « self-test » du contrôleur CAN (la carte reçoit ses propres trames, sans fil).

**Vérifications avant chaque essai (multimètre) :**
1. Boîtier débranché : entre CAN-H et CAN-L de chaque port de la carte → **circuit ouvert** (cavalier 120 ohms bien retiré).
2. Voiture éteinte, câble branché sur la prise OBD sans le boîtier : entre broches 6 et 14 → **environ 60 ohms** (le bus a déjà ses deux résistances). Même mesure entre 13 et 12 sur une AZE0.
3. Couleurs des fils du câble OBD : vérifier chaque fil utile avec le multimètre (bip) au lieu de se fier à une notice.

**Reporté après l'achat** : deep sleep < 1 mA (la consommation au repos de la carte Waveshare n'est pas publiée : à mesurer, un montage sur mesure sera peut-être nécessaire, §3), alimentation par la broche 16 avec fusible et TVS, microSD, GPS, synchronisation Wi-Fi à la maison et base Time-Series, modèle d'autonomie hivernale.

**Points d'attention :**
- Le premier branchement réel risque d'être sur la voiture d'un vendeur : le banc avec une seule carte (§0) permet de tester le programme à la maison avant ; si possible, faire aussi un premier essai sur une Leaf connue.
- Leaf ZE1 (2018+) : interrogation du BMS possible par la prise OBD contact mis ; écoute passive de l'EV-CAN impossible par la prise (il faudrait un câble de dérivation derrière le tableau de bord, seulement après l'achat).
- Leaf 30 kWh (2016-2017) : vérifier la mise à jour BMS (bulletin Nissan **NTB18-039**) ; sans elle, le SOH, les Ah et les GIDs sont sous-estimés.

## 0 bis. Liste d'achat (révisée le 2026-12-13)

Prix en dollars canadiens, approximatifs, avant taxes. « Vérifié » = prix vu sur le site du vendeur le 2026-12-13 ; « estimé » = le site n'a pas pu être lu, prix habituel du marché.

### À acheter maintenant (essai routier + banc à la maison)

| # | Pièce (modèle exact) | Qté | Pourquoi | Prix approx. | Où au Canada |
|---|---|---|---|---|---|
| 1 | **Waveshare ESP32-S3-CAN-2CH-U** (SKU 35882, version antenne externe ; la version à antenne intégrée SKU 35815 était en rupture) | 1 | Le boîtier de l'essai : ESP32-S3, deux ports CAN isolés (CAR-CAN + EV-CAN), bornes à vis, boîtier | ~31 $ (vérifié : 21,99 $ US) | waveshare.com (livraison depuis la Chine, 1 à 3 semaines, frais de port calculés à la commande, taxes à payer à la livraison) |
| 2 | *(Optionnel, retiré le 2026-12-14)* **Waveshare ESP32-S3-RS485-CAN** (SKU 32154) | 0 | Carte « fausse voiture » sur le banc. Pas nécessaire : la carte 2 bus l'émule (un port joue la fausse Leaf, l'autre le boîtier, voir « Banc avec une seule carte » au §0). À acheter seulement si on veut simuler un vrai échange avec le BMS | ~27 $ (vérifié : 18,99 $ US) | waveshare.com |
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

> Ce tableau est le montage **sur mesure** de l'usage permanent (basse consommation). Pour l'essai routier, la carte Waveshare de la liste d'achat (§0 bis) le remplace.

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

- **Phase 0 — Prototype logiciel (ordinateur, chez soi)** : schéma canonique et interface `VehicleDriver` (premier driver `NissanLeafAZE0`) ; DBC Leaf et facteurs d'échelle ; librairie Python de décodage (passif + ISO-TP UDS) avec tests ; option : traces de référence avec un dongle STN.
- **Phase 1 — Boîtier d'acquisition** : assemblage (voir §3) ; firmware C++ (ESP-IDF ou PlatformIO) en mode passif 500 kbps ; enregistrement horodaté sur microSD par trajet ; validation énergie sur banc (silence CAN, coupure < 12,0 V, < 1 mA sur 48 h). *Pour l'essai routier, la partie énergie et microSD est reportée (§0).*
- **Phase 2 — Diagnostic cellulaire** : pile ISO-TP complète, UDS 0x21/0x22 lecture seule ; relevés de référence à courant quasi nul (|I| < 5 A) ; lecture des cellules en régime stable (> 60 A, ±10 % pendant 1,5 à 2 s) ; résistance interne par régression V(I). *Prioritaire pour l'essai routier.*
- **Phase 3 — Time-Series à la maison** : synchronisation Wi-Fi au retour (NTP + envoi des logs), QuestDB/InfluxDB en Docker, tableaux de bord (SOH, énergie utile, résistance par cellule, recharges, 12 V).
- **Phase 4 — Modèle d'autonomie hivernale** : courbe d'énergie utile réelle, trajets enrichis (vitesse, altitude, températures, HVAC), modèle physique Wh/km (objectif < 5 % d'erreur), marge à destination et vitesse conseillée.
- **Phase 5 — Interface sur le téléphone (PWA)** : Wi-Fi / WebSocket (Web Bluetooth absent d'iOS Safari) ; écran de conduite à 4 indicateurs (énergie restante, consommation traction vs HVAC, écart des cellules, marge à destination) ; vue diagnostic à l'arrêt. *Une version réduite (résultats + rapport d'essai) est prioritaire pour l'essai routier.*

## 7. Risques et validation

| Risque | Mitigation | Critère |
|---|---|---|
| Résistance 120 ohms en trop | Cavalier retiré (carte Waveshare) ou résistance dessoudée (montage sur mesure) | Circuit ouvert au multimètre ; ~60 ohms entre 6 et 14 côté voiture |
| Décharge de la 12 V | Standby, buck Iq faible, SD coupée, veille sur silence CAN, coupure < 12,0 V | < 1 mA sur 48 h |
| Perturbation du bus | Pas de bascule de mode, liste blanche UDS, passif en phase 1 | Zéro code défaut après 500 km |
| Bruit de la mesure sous charge | Courant stable ±10 % sur 1,5-2 s, régression V(I) | < 10 % d'écart entre 2 trajets similaires |
| Températures extrêmes | Carte Industrial, pas de Li-Po, flush avant coupure, PETG/ASA | Fichiers intègres après nuits sous -15 °C |
| Erreurs ISO-TP | Timeout, numéros de séquence, somme des cellules vs tension pack | Somme cohérente à ±0,5 V |

## 8. Démarrage

- [ ] Choisir l'emplacement du code (dossier dans ce dépôt ou dépôt séparé ; le plan d'origine prévoyait `/firmware`, `/decoder-python`, `/drivers`, `/backend-timeseries`, `/pwa-dashboard`, `/docs-dbc`).
- [ ] Récupérer les DBC Leaf (EV-CAN, CAR-CAN) et documenter les facteurs d'échelle.
- [ ] Figer le schéma canonique.
- [ ] Commander le kit « essai routier » (liste d'achat §0 bis) : Waveshare ESP32-S3-CAN-2CH-U seule, validée le 2026-12-14.
- [ ] Banc avec une seule carte : CAN_1 relié à CAN_2, cavaliers posés, un port en fausse Leaf ; pour la voiture, fils du banc enlevés et cavaliers retirés ; schéma de câblage OBD → bornes.
- [ ] Premiers tests Python du décodeur (passif + ISO-TP).

## Liens
- Recherche d'annonces : [`LEAF_HUNTER_PLAN.md`](LEAF_HUNTER_PLAN.md) ; suivi : `../TODO.md`, section Leaf Hunter.
