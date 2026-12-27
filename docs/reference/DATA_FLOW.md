# Flux de Données - Guitar Hunter

> **État de ce fichier (passe « deepdocument », 2026-11-05)** : les tables, colonnes, canaux de notification et états réels sont dans **[`donnees.md`](donnees.md)** (référence à jour, vérifiée contre le code) et les formes d'objets dans [`STATE_MODELS.md`](STATE_MODELS.md). Ce fichier garde la logique métier et l'historique des décisions ; son vocabulaire (`Firestore`, `onSnapshot`, `deals_index` en 20 chunks, `firestoreService.js`, `repository.py`, `FirestoreHandler`) est **celui d'avant septembre 2026**.
>
> | Section | Statut | Où lire l'état réel |
> |---|---|---|
> | §1 Déclenchement, §2 Commande | Historique (Firestore) | `donnees.md` (`commands`), `apiService.js` |
> | §3 Interception par le Backend | Logique valable (dispatch, threads, `set_status`) ; **l'écoute n'est plus Firestore** | `donnees.md` (commandes), section 2 de la passe pour `main.py` |
> | §4 Résultats (`guitar_deals`) | Étapes de création valables ; format de document **remplacé** | `donnees.md` (« Cycle d'une annonce »), `STATE_MODELS.md` |
> | §5 `deals_index` en chunks | **Supprimé** : remplacé par `GET /deals/index` (colonnes allégées, ETag, cache IndexedDB) | `donnees.md` (« Index léger »), `plans/PERF_API_INDEX_PLAN.md` |
> | §5.1 Chat, §5.2 Plan de restauration | Contenu des champs valable ; chemins Firestore **remplacés** par les tables `deal_chat` et `restoration_plan_items` | `donnees.md` |
> | §6 Mise à jour et lazy loading | **Historique** : le client charge l'index complet puis le tient à jour par WebSocket + lecture incrémentale | section 7 de la passe (frontend) |
> | §6 Flux d'interactions UI | Valable dans l'esprit ; à revérifier | section 7 |
> | §7 Logs | Partiellement à jour (Postgres décrit) ; les passages `FirestoreHandler`/TTL sont historiques | `donnees.md` (rétention) |
> | §7.1 Santé des scrapers, §7.2 ID Facebook de ville | Valables (à revérifier avec le scraping) | section 3 |
>
> **Ancien avertissement (2026-10-03)** :
>
> ⚠️ **Document en partie historique (2026-10-03)** : depuis la bascule de septembre 2026, **la base n'est plus Firestore mais Postgres** (serveur du projet). Le Frontend appelle l'API FastAPI (`src/services/apiService.js` → `backend/api/`), qui lit et écrit Postgres ; les commandes (`REFRESH`, `ANALYZE_DEAL`…) sont des lignes de la table `commands`, exécutées par le bot ; un canal WebSocket signale au Frontend qu'il doit relire par REST (il n'y a plus d'`onSnapshot`). Les **noms de champs et de collections ont été conservés** (`guitar_deals`, `commands`, `botStatus`, `analysisConfig`…). Restent sur Firebase : **Auth** (connexion) et **Storage** (photos). Le Portier T1 tourne en local sur le Dell (Qwen3-VL) avec Qwen cloud en secours. Les sections ci-dessous décrivent le mécanisme **Firestore d'origine** ; elles restent valables pour la logique métier et les noms de champs, mais pas pour la couche de transport. **Réécriture à faire** (voir `TODO.md`, « Aligner `DATA_FLOW.md` et `ARCHITECTURE.md` sur Postgres/API »).

Ce document décrit l'architecture événementielle et le cycle de vie des données entre le Frontend (React/JS) et le Backend (Python) via Firebase Firestore (modèle d'origine).

## 1. Déclenchement de l'action depuis le Frontend
L'utilisateur interagit avec l'interface (ex: bouton "Refresh", ajout de ville, analyse forcée).
- **Service impliqué** : `src/services/firestoreService.js`
- **Méthode** : `addCommand(type, payload)` ou modification directe de la config utilisateur via `updateUserConfig`.
- **Exemple** : Un clic sur "Add City" (bouton "+" du champ de recherche principal) appelle `requestAddCity(cityName)`. Le backend utilise ensuite Playwright pour chercher cette ville sur Facebook Marketplace et extraire son ID interne et ses coordonnées mondiales.
- **Scan Manuel** : Le bouton "Lancer le scan" dans le `ConfigPanel` crée une commande `MANUAL_SCAN` qui force le bot à démarrer un cycle de scan complet des villes actives sans attendre le prochain intervalle.

- **Onboarding** : Lors d'un `signUp`, `signIn` ou au chargement d'une session existante dans `src/hooks/useAuth.js`, la fonction centralisée `ensureUserDoc` crée ou met à jour le document utilisateur dans `artifacts/{APP_ID}/users/{USER_ID}`. En cas d'erreur de permission Firestore, un signal visuel (`warning`) est envoyé au frontend. Ce document sert de signal au backend pour démarrer un bot dédié.

## 2. Structure de la commande (Collection `commands`)
Les actions asynchrones sont stockées dans la sous-collection `commands` pour être traitées par le bot.
- **Chemin** : `artifacts/{APP_ID}/users/{USER_ID}/commands/{COMMAND_ID}`
- **Structure type** :
  ```json
  {
    "type": "REFRESH" | "ADD_CITY" | "ANALYZE_DEAL" | "CLEAR_LOGS" | "STOP_BOT" | "STOP_SCAN" | "START_BOT",
    "payload": "Données spécifiques (ex: nom de ville, ID de l'annonce, null pour les arrêts)",
    "status": "pending",
    "createdAt": "Timestamp"
  }
  ```

## 3. Interception et traitement par le Backend Python
Le script `main.py` surveille Firestore et délègue les tâches à `backend/bot.py`.
- **Mécanisme d'écoute** : Boucle principale dans `main.py` qui appelle `bot.sync_and_apply_config()`. Le script scanne également la collection `users` toutes les 30s pour découvrir de nouveaux utilisateurs et démarrer leurs bots respectifs.
- **Dispatching** : `command_handlers` dans `main.py` associe le `type` de commande à une méthode de `GuitarHunterBot`.
- **Exécution Asynchrone** : Les commandes longues (ex: `REFRESH`, `REANALYZE_ALL`, `SCAN_URL`) sont lancées dans des threads `daemon` séparés (`threading.Thread`) pour ne pas bloquer les autres opérations ni le séquenceur principal (`scheduler`). Chaque exécution asynchrone appelant le scraper initialise son propre navigateur localement pour éviter les plantages `greenlet.error` de conflit de threads (Playwright n'étant pas thread-safe si instancié globalement). **Nouveau** : Ces instances utilisent des techniques de **Stealth/Anti-Bot** (User-Agent aléatoire, Viewport varié, flags Playwright).
- **Exécution Synchrone** : Les commandes immédiates ou vitales (ex: `STOP_BOT`, `CLEAR_LOGS`) sont exécutées directement dans la boucle.
- **Traitement** : Le bot exécute l'action (scan Facebook, appel API Gemini, nettoyage), puis :
  - Marque la commande comme complétée : `bot.repo.mark_command_completed(command_id)`.
  - Met à jour son statut de façon concurrente via une méthode verrouillée : `bot.set_status('scanning' | 'idle' | 'paused' | 'stopped', task_name='...')`, garantissant l'intégrité de l'affichage UI même avec de multiples threads actifs.

## 4. Structure des résultats (Collection `guitar_deals`)
*Note : Malgré le nom historique `guitar_deals`, cette collection stocke désormais tous les types d'équipements (Guitares, Amplis, Étuis).*
Lorsqu'une annonce est trouvée et analysée, elle est enregistrée dans Firestore.
- **Chemin** : `artifacts/{APP_ID}/users/{USER_ID}/guitar_deals/{DEAL_ID}`
- **Étapes de création** :
  1. `bot.handle_deal_found(listing_data)` — **(2026-07-09)** si `imageUrls` est vide ET prix à 0$ (scraping manifestement raté), la fonction s'arrête ici : rien n'est écrit dans `guitar_deals`, l'annonce sera retraitée comme nouvelle à la prochaine session.
  2. Pré-filtres : mot-clé d'exclusion (`verdict: REJECTED` → `status: rejected`, stocké) ou prix > `scanConfig.max_price` (**2026-07-27** : annonce ignorée, rien n'est écrit dans `guitar_deals` — hors budget = hors périmètre de recherche, pas un verdict `BAD_DEAL` comme avant cette date).
  3. `repo.upload_images_to_storage(image_urls, deal_id)` → retourne un tuple `(storageImageUrls, storageImageGsUris)` (2026-07-31) : URLs HTTPS publiques pérennes **et** URIs `gs://bucket/chemin` correspondantes (mêmes objets Storage, déjà publics via `blob.make_public()`) — ces dernières permettent au chat Gemini (Firebase AI Logic, frontend) de lire les images directement sur Cloud Storage sans les re-télécharger/encoder en base64.
  4. `analyzer.analyze_deal(listing_data)` -> Génère un verdict (Good Deal, Rejected, etc.).
  5. `repo.create_new_deal(...)` ou `repo.update_deal_analysis(...)` avec `storageImageUrls` injecté. **(2026-07-11)** `create_new_deal()` snapshotte en plus `initialVerdict`/`initialModelUsed` (verdict et chaîne `model_used` du tout premier passage) — ces champs ne sont plus jamais réécrits par une réanalyse ultérieure, contrairement à `aiAnalysis`.
- **Format de donnée type** :
  ```json
  {
    "title": "String",
    "price": "Number",
    "original_price": "Number (Optionnel, si baisse de prix)",
    "price_drop_amount": "Number (Optionnel, si baisse de prix)",
    "status": "analyzed" | "rejected" | "sold",
    "initialVerdict": "Verdict du tout premier passage IA (figé, jamais réécrit)",
    "initialModelUsed": "Chain of models du tout premier passage (ex: flash-lite seul si arrêté au Portier) - absent sur les annonces créées avant 2026-07-11",
    "(Postgres : initial_verdict / initial_model_used)": "Seule trace fiable du verdict T1 d'ORIGINE : une analyse forcée (force_expert) saute le Portier et écrase ai_analysis_raw.gatekeeperVerdict par 'MANUAL_RETRY'. Un verdict d'origine BAD_DEAL peut aussi venir de l'ancien pré-filtre de prix (avant 2026-07-27).",
    "(ai_analysis_raw.gatekeeperKnowledge)": "{version, fiches[], matched[]} — fiches de la base de connaissances injectées au Portier (seulement si T1_KNOWLEDGE_ENABLED, 2026-10-01, éteint par défaut)",
    "imageUrls": ["URL CDN Facebook (temporaire)"],
    "storageImageUrls": ["URL Firebase Storage HTTPS (pérenne) — alimenté par le backend à l'ingestion ET, depuis 2026-08-21, par le frontend (arrayUnion) via le bouton \"Ajouter à la galerie\" du chat Gemini, voir §5.1"],
    "storageImageGsUris": ["gs://bucket/deals/{id}/... — 2026-07-31, pour le chat Gemini (Firebase AI Logic)"],
    "aiAnalysis": { 
       "verdict": "PEPITE" | "FAST_FLIP" | "BAD_DEAL" | "REJECTED_ITEM" | ...,
       "classification": "Chemin complet en dot-notation, canonicalisé côté backend (2026-08-16) — null si l'IA a renvoyé une valeur ambiguë ou hors taxonomie",
       "classification_rejected": "Valeur brute écartée par la canonicalisation (présent uniquement dans ce cas, pour diagnostic)",
       "brand": "Marque (ex: Fender)",
       "model_name": "Modèle exact (ex: Stratocaster)",
       "production_year": "Année/Décennie",
       "country_of_origin": "Pays de fabrication",
       "color": "Couleur/finition (ex: Sunburst 3-tons) — ajouté 2026-07-31, affiché dans la Fiche Technique de DealAnalysisModal.jsx",
       "reasoning": "Markdown text",
       "deal_score": 0-10,
       "authenticity_score": 0-10,
       "condition_score": 0-10,
       "liquidity_score": 0-10,
       "restoration_interest_score": 0-10,
       "model_used": "Chain of models used (ex: flash-lite -> flash -> pro ; avec T3_PROVIDER=claude, le dernier maillon est le modèle Claude, ex: ... -> claude-sonnet-5-5 — 2026-10-13, non activé en prod)",
       "tier3_trigger": "Reason why Expert Pro was called (optional)",
       "brand_lookups": "Liste [{query, fiches:[{id, match, score, verified}]}] des requêtes de l'Expert Claude à la base de marques (2026-10-14, optionnel : seulement avec T3_PROVIDER=claude ET T3_KNOWLEDGE_ENABLED, non activé en prod)"
    },
    "link": "URL",
    "published_at_raw": "il y a X semaines (extraite par le scraper)",
    "manualClassification": "Chemin de taxonomie corrigé à la main par l'utilisateur (2026-08-16, optionnel) — prime sur aiAnalysis.classification et survit aux ré-analyses",
    "manualAnalysisOverrides": "Map {champ: valeur} des corrections manuelles sur les 13 autres champs d'aiAnalysis (verdict/scores/specs, 2026-08-27, optionnel) — voir ci-dessous",
    "soldAt": "Timestamp (Optionnel, présent uniquement si status=sold)",
    "timestamp": "ServerTimestamp"
  }
  ```

## 5. Rôle de l'Index et Sharding (Collection `deals_index`)
Pour contourner la limite de taille et les coûts de lecture Firestore, le système maintient un index allégé des annonces.
- **Chemin** : `artifacts/{APP_ID}/users/{USER_ID}/deals_index/{CHUNK_ID}` (de `chunk_0` à `chunk_19`).
- **Principe** : Les annonces sont distribuées sur 20 chunks via un hachage MD5 déterministe sur le `deal_id`.
- **Maintenance (Backend)** : À chaque création/modification/suppression/vente, le backend met à jour la clé correspondante dans le chunk d'index via dot-notation (ex: `deals.deal_123.s = "sold"`), sans aucune lecture Firestore supplémentaire.
- **Propriétés indexées** : `s` (statut), `v` (verdict), `f` (isFavorite), `pu` (isPurchased, 2026-08-19 — voir ci-dessous), `t` (timestamp), `p` (prix), `c` (classification — **valeur corrigée manuellement si elle existe**, sinon celle de l'IA), `mc` (marqueur "classification corrigée à la main", 2026-08-16 — voir ci-dessous), `cs` (condition_score), `ap` (also_qualifies_pepite), `title` (titre), `is` (interest_score, moyenne des 5 scores), `i` (image_url), `l` (location), `la`/`lo` (latitude/longitude, 2026-07-27), `b`/`mn`/`co` (brand/model_name/color, 2026-07-31 — voir ci-dessous), `ds`/`as`/`ls`/`rs` (deal_score/authenticity_score/liquidity_score/restoration_interest_score, 2026-08-06 — voir ci-dessous).
- **Consommateur Backend (2026-07-27)** : `repository.py::get_deals_index_snapshot()` lit et fusionne les 20 chunks côté backend (pas seulement le Frontend) pour une recherche transverse bon marché — utilisé par `bot.py::_find_cross_platform_duplicate()` pour repérer une même annonce postée sur Facebook et Kijiji sans lire les documents complets de `guitar_deals`. `la`/`lo` (latitude/longitude) ajoutés à l'index pour cet usage précis : comparer deux annonces par distance GPS plutôt que par nom de ville (`l`), moins fiable pour Kijiji (voir `ARCHITECTURE.md` § kijiji/).
- **`b`/`mn`/`co` (brand/model_name/color, 2026-07-31)** : ajoutés pour que la recherche texte libre (`useDealsManager.js`) et les stats de distribution (`StatsView.jsx`) portent sur **toutes** les annonces via l'index temps réel, pas seulement celles chargées en cache (`loadedDeals`, lazy loading par paquets de 30). Avant cet ajout, `aiAnalysis.brand` n'existait que sur les annonces déjà ouvertes par l'utilisateur — le graphique "Distribution (Top Marques)" de `StatsView.jsx` était donc partiel silencieusement.
- **`ds`/`as`/`ls`/`rs` (2026-08-06)** : les 4 scores individuels restants (seule leur moyenne, `is`, était indexée jusque-là) — `deal_score` était même silencieusement substitué côté frontend par cette moyenne pour toute annonce non chargée en entier (`useDealsManager.js`, corrigé). Ajoutés pour que le Radar Chart et les croisements de `StatsView.jsx` (Sweet Spot, Véracité IA, Vitesse de vente vs Liquidité prédite) portent sur l'inventaire complet, sans dépendre du scroll/chargement des documents complets. **Backfill requis** : `backend/scripts/rebuild_index.py` (déjà multi-utilisateur, réutilise `_update_deal_index()` sans modification) doit être exécuté une fois en production pour peupler ces champs sur les annonces déjà analysées — seules les nouvelles analyses/ré-analyses les ont nativement.

- **`c`/`mc` et la correction manuelle (2026-08-16)** : `c` porte la classification **effective** — la correction manuelle de l'utilisateur si elle existe, sinon celle de l'IA — pour que filtres, compteurs et statistiques (qui ne lisent que l'index) en tiennent compte sans charger les documents complets. `mc: true` marque cette origine manuelle. Écrit par le frontend (`firestoreService.js::setDealClassification`, en même temps que `manualClassification` sur le document) **et préservé côté backend** : `repository.py::_update_deal_index()` relit `manualClassification` avant chaque réécriture d'index, sinon une simple ré-analyse ferait silencieusement revenir l'index à la valeur de l'IA alors que le document complet, lui, garderait la correction.

- **`manualAnalysisOverrides` et la requalification via le chat (2026-08-27)** : généralisation du mécanisme `manualClassification`/`mc` ci-dessus aux 13 autres champs corrigeables depuis le chat Gemini (verdict, 5 scores, identification — voir §5.1 `requalificationProposal`). Contrairement à `manualClassification` (champ séparé, fusionné à la lecture), `applyManualAnalysisOverrides()` (`firestoreService.js`) écrit DIRECTEMENT dans `aiAnalysis.<champ>` (+ le mirroir index correspondant, `interestScore` recalculé) — aucun site de lecture n'a besoin de connaître une "valeur effective" distincte puisque `aiAnalysis` porte déjà la bonne valeur. `manualAnalysisOverrides.<champ>` (même valeurs) sert uniquement à la **survie** : `repository.py::_get_manual_analysis_overrides()` le relit et le re-superpose sur `analysis_data` dans `update_deal_analysis`/`update_deal_data_and_analysis`, avant chaque écriture — sans ça, un "Ré-analyser" ou un scan ultérieur écraserait la correction (`aiAnalysis` étant toujours réécrit intégralement, jamais fusionné côté backend). Aucun appel Gemini n'est fait pour appliquer la correction : les valeurs sont déjà validées/bornées côté client (`validateDealRequalificationProposal()`) avant même l'affichage du bouton Appliquer.

- **`isPurchased`/`purchasedAt`/`purchasePrice` (2026-08-19)** : marqueur manuel "annonce réellement achetée par l'utilisateur", totalement indépendant de `status`/`sold` (qui ne signifie que "disparue du marketplace", par n'importe qui). Écrit **uniquement par le frontend** (`firestoreService.js::toggleDealPurchased`), même régime que `isFavorite` : `is_purchased` n'est **jamais** passé en paramètre à `repository.py::_update_deal_index()` lors d'une ré-analyse, donc la clé `pu` de l'index n'est jamais incluse dans l'`update_data` correspondant et survit par omission — contrairement à `c`/`mc`, pas besoin de relecture explicite côté backend (clé indépendante, aucun partage avec un champ réécrit par l'IA). Seul `pu` (booléen) est indexé ; `purchasedAt`/`purchasePrice` ne vivent que sur le document complet (`guitar_deals/{dealId}`), lus via `loadedDeals` à l'ouverture de la carte/modale.
- **Revente (2026-10-10)** : `userSalePrice`/`userSoldAt` (colonnes `user_sale_price`/`user_sold_at`, écrites par `PATCH /deals/{id}/user-sale`, acheteur seulement, effacées au désachat) et `restorationSpent` (somme des étapes de restauration `done`, calculée à la lecture pour les guitares achetées). Marge réalisée = revente − `purchasePrice` − `restorationSpent`.
- **Plan de restauration personnel (2026-10-11)** : `restoration_plan_items.user_id` ; accès = acheteur de l'annonce, ou utilisateur qui la voit et l'a mise en favori (`restoration_repo.has_plan_access`) ; le plan préparé avant l'achat devient le plan réel. `restoration_spent` et la marge réalisée ne lisent que le plan de l'utilisateur courant. Désachat : `PATCH /deals/{id}/purchased` exige `confirmUnpurchase: true` (428 sinon).

## 5.1 Chat Gemini (Collection `guitar_deals/{dealId}/chat`, 2026-07-31)
Historique de conversation persisté par annonce, écrit **directement par le frontend** (aucun aller-retour backend Python — le chat appelle Gemini via Firebase AI Logic, côté client).
- **Contexte envoyé au modèle (2026-11-01)** : l'annonce (contexte texte + photos) n'est jointe tant que **l'historique rejouable** (`sanitizeHistory(messages)`, tours appariés à une réponse) **ne contient pas son en-tête** (`DEAL_CONTEXT_HEADER`, `historyHasDealContext`), et non « au premier message » ni « fil vide » : après des échecs réseau, le fil contient des tours utilisateur sans réponse, et une conversation dont le premier tour est parti sans contexte le recevrait sinon jamais.
- **Fournisseur (2026-11-01)** : par défaut le chat passe par l'API (`POST /deals/{id}/chat/claude`, Claude Sonnet 5.6) ; les messages persistés restent au format `parts` de Gemini (texte, photos en `inlineData`) et sont convertis à l'envoi. Avec le réglage Gemini, le navigateur appelle Firebase AI Logic comme avant. Les tours Claude sont enregistrés par le serveur.
- **Coût** : chaque tour Gemini (réussi ou échoué) est posté à `POST /usage` → `llm_usage` (`source='chat'`) ; le modèle enregistré est celui réellement utilisé, y compris le défaut quand `analysisConfig.expertModel` est vide. Voir ARCHITECTURE « Instrument de coût du chat ».
- **Chemin** : `artifacts/{APP_ID}/users/{USER_ID}/guitar_deals/{DEAL_ID}/chat/{MSG_ID}`.
- **Couverte par les règles Firestore existantes** : `match /artifacts/{appId}/users/{userId}/{document=**}` (wildcard générique) — aucune règle dédiée nécessaire.
- **Format de donnée** :
  ```json
  {
    "role": "user" | "model",
    "parts": [{ "text": "..." }, { "fileData": { "fileUri": "gs://...", "mimeType": "image/jpeg" } }],
    "displayText": "Texte réellement affiché dans la bulle de chat",
    "createdAt": "Timestamp"
  }
  ```
  `parts` est le payload exact envoyé/reçu par l'API Gemini — sur le premier tour utilisateur, il inclut le contexte de l'annonce (titre/prix/analyse IA existante, texte injecté invisible) suivi des pièces image `gs://`. `displayText` est le texte "propre" (sans le contexte injecté) affiché dans l'UI. Rejouer `parts` dans `startChat({history})` après un rechargement de page reconstruit la session Gemini à l'identique, images comprises, sans re-upload.
  - **`attachedImagePartIndex`** (optionnel, 2026-08-01, **champ legacy** — voir `attachedImagePartIndices` ci-dessous) : index dans `parts` de la photo jointe par l'utilisateur depuis le chat — distingue cette photo des pièces image de contexte du premier message.
  - **`addedToGalleryUrl`** (optionnel, 2026-08-21, **champ legacy** — voir `addedToGalleryUrls` ci-dessous) : posé par `markChatMessageAddedToGallery` une fois qu'une photo jointe (`attachedImagePartIndex`) a été ajoutée à `storageImageUrls` de l'annonce via le bouton "Ajouter à la galerie" — état persisté (survit au reload, à un 2e client) servant à la fois d'affichage ("Ajoutée ✓") et de garde anti-doublon.
  - **`attachedImagePartIndices`** (optionnel, tableau, 2026-08-22) : remplace `attachedImagePartIndex` depuis le support de plusieurs photos jointes en un seul message — mêmes index dans `parts`, un par photo. Les messages écrits avant cette date ne portent que l'ancien champ singulier ; **aucune migration** n'a été faite, `getAttachedImagePartIndices()`/`getAddedToGalleryUrl()` (`src/hooks/useDealChat.js`) sont le seul endroit qui connaît l'équivalence singulier→pluriel et doivent rester la seule source de cette conversion (réutilisées par l'affichage et par les gardes anti-doublon — un oubli sur l'une des deux gardes lors de ce changement a été corrigé en revue de code avant merge).
  - **`addedToGalleryUrls`** (optionnel, map `{ "<partIndex>": url }`, 2026-08-22) : remplace `addedToGalleryUrl` pour le même motif — une entrée par photo du message ajoutée à la galerie, indépendante des autres photos du même message.
  - **`restorationProposals`** (optionnel, tableau, 2026-08-22, Lot B — voir §5.2 ; étendu 2026-08-23) : propositions faites par l'IA via function calling sur ce tour, déjà validées/normalisées côté forme (`geminiChatService.js`) — jamais les parts function-call/function-response brutes, qui ne sont jamais persistées ni rejouées dans l'historique (un tour function-call sans texte, s'il était rejoué via `startChat({history})`, risquerait un rejet définitif de la conversation par l'API). Discriminant `type` :
    - `'add'` (`propose_restoration_step`, `validateRestorationStepProposal()`) : `{ type: 'add', label, category, estimatedCost, justification, ficheSlug }` — `ficheSlug` (2026-10-29, fiches techniques) : slug d'une fiche réellement fournie au modèle sur ce tour ou dans l'historique, sinon `null` (un slug inventé est écarté) ; revérifié contre le catalogue à l'application.
    - `'reorder'` (`propose_restoration_reorder`, 2026-08-23) : `{ type: 'reorder', orderedItemRefs: [...], justification }` — `orderedItemRefs` porte des identifiants courts (`buildRestorationItemRefs()`, jamais l'id complet ni un numéro de position), validés seulement en forme à la réception (tableau non vide de chaînes) ; la résolution complète contre le plan réel (`resolveRestorationReorderProposal()`) est différée à l'aperçu/l'application, jamais figée dans le document.
  - **`restorationProposalStates`** (optionnel, map `{ "<index>": { status: 'applied'|'dismissed', itemId? } }`, 2026-08-22) : état Appliquer/Ignorer de chaque proposition de `restorationProposals`, posé par `markChatMessageRestorationProposalStatus` — persisté sur le message (pas en état React local) pour qu'un reload ne réactive jamais un bouton déjà cliqué. `itemId` référence le document créé dans `restorationPlan` (§5.2) quand `status === 'applied'`.
  - **`photoRecall`** (optionnel, `{ refs: string[], missing: string[] }`, 2026-08-23, Plan 1 tokens Lot D) : posé sur un message MODÈLE quand ce tour a nécessité un rappel de photo(s) élidée(s) via `request_photo_review` — `refs` = refs effectivement résolues et jointes à ce tour, `missing` = refs demandées mais introuvables/irrécupérables. Purement informatif (alimente le badge "🔍 Photo réexaminée" dans `DealChatPanel.jsx`), aucune logique ne dépend de sa présence.
  - **`requalificationProposal`** (optionnel, objet SINGULIER — pas un tableau comme `restorationProposals`, 2026-08-27, Lot 2 du plan Galerie/Requalification) : `{ fields: { <champ>: <nouvelle valeur>, ... }, justification }` — au plus une proposition par tour (`propose_deal_requalification`, `validateDealRequalificationProposal()`), `fields` ne porte QUE les champs que Gemini propose de corriger (verdict, un des 5 scores, ou un champ d'identification), jamais un instantané complet de `aiAnalysis`.
  - **`requalificationProposalState`** (optionnel, `{ status: 'applied'|'dismissed' }`, 2026-08-27) : état Appliquer/Ignorer de `requalificationProposal`, posé par `markChatMessageRequalificationProposalStatus` — même principe que `restorationProposalStates` mais champ singulier (une seule proposition possible par message), aucun `itemId` (rien n'est créé dans une sous-collection : "Appliquer" patche directement `aiAnalysis`/`manualAnalysisOverrides` sur le document de l'annonce via `applyManualAnalysisOverrides()`, voir §4 et `ARCHITECTURE.md`).
  - **Élision des photos rejouées (2026-08-23, Plan 1 tokens)** : les photos jointes par l'utilisateur (`parts` avec `inlineData`, indexées par `attachedImagePartIndices`) restent intégralement persistées ici — l'élision (`useDealChat.js::elideOldChatPhotos`) n'a lieu QU'À LA RELECTURE pour construire l'historique envoyé à l'API (`startChat({history})`), jamais à l'écriture. En revanche, les photos de l'ANNONCE (`buildDealImageParts`, envoyées au tout premier message) ne sont **jamais** persistées en `inlineData` ici depuis ce lot — remplacées à l'écriture par un placeholder texte portant leur ref courte et stable (`d-<hash>` = hash FNV-1a du pathname de l'URL Storage, jamais un index de position ; `c-<messageId>-<partIndex>` pour une photo de chat, voir `buildPhotoRefIndex()`/`geminiChatService.js`) : `parts` réellement envoyé à l'API sur ce tour précis diffère donc de `parts` persisté pour ce même message (`persistedParts` dans `useDealChat.js::sendMessage`), correctif motivé par un risque réel de dépassement de la limite Firestore de 1 Mo/document sur une annonce à beaucoup de photos. Ces refs, jamais indexées ni stockées séparément, sont recalculées à la volée à chaque tour depuis l'état courant (`deal.storageImageUrls` + `messages`) — un ref périmé/hallucination du modèle échoue proprement (`resolvePhotoRefs()`) plutôt que de résoudre silencieusement vers la mauvaise photo.

## 5.2 Plan de restauration (Collection `guitar_deals/{dealId}/restorationPlan`, 2026-08-22)
Checklist structurée des étapes de réparation/finition d'une annonce achetée, construite manuellement (panneau dédié) et/ou par proposition IA via le chat (Lot B, `propose_restoration_step`) — jamais un champ sur le document `deal` ni dans `aiAnalysis` : les deux chemins d'écriture backend qui remplacent des documents/champs entiers (`.set(data)` sans merge sur le deal complet dans `create_new_deal`, `.update()` qui remplace tout `aiAnalysis`) ne touchent jamais une sous-collection.
- **Chemin** : `artifacts/{APP_ID}/users/{USER_ID}/guitar_deals/{DEAL_ID}/restorationPlan/{ITEM_ID}`.
- **Couverte par les règles Firestore existantes** (même wildcard générique que `chat`) — aucune règle dédiée, aucun déploiement requis.
- **Réservée aux annonces `isPurchased === true`** (`useRestorationPlan.js` ne s'abonne pas sinon) ; aucun impact sur le pipeline IA backend, qui ne lit jamais cette sous-collection.
- **Format de donnée** :
  ```json
  {
    "label": "Recoller le binding décollé",
    "category": "evaluation | reglage | manche | structurel | finition | electronique | quincaillerie | lutherie-base | autre",
    "status": "pending | waiting | in_progress | done | skipped",
    "estimatedCost": 40,
    "actualCost": 45,
    "notes": "...",
    "source": "user | ai",
    "proposedByMessageId": "id du message de chat à l'origine (si source: 'ai')",
    "ficheSlug": "slug d'une fiche technique liée (2026-10-29, optionnel ; colonne Postgres fiche_slug, sans clé étrangère : la fiche peut être retirée, l'API ne renvoie alors plus le lien) — API /fiches, docs/fiches/",
    "order": "number, 2026-08-22 — position d'affichage (glisser-déposer), voir rattrapage ci-dessous",
    "photoUrls": ["URL Firebase Storage — 2026-08-22, upload direct (préfixe restoration_) ou photo déjà présente dans storageImageUrls du deal"],
    "createdAt": "Date() (pas serverTimestamp — voir raison ci-dessous)",
    "updatedAt": "serverTimestamp()",
    "completedAt": "serverTimestamp(), posé/effacé automatiquement au passage vers/hors du statut 'done'"
  }
  ```
  - **`createdAt` en `new Date()` plutôt que `serverTimestamp()`** : même choix que le chat (§5.1) — `orderBy('createdAt')` + un `serverTimestamp()` non résolu localement (compensation de latence) ferait apparaître un item tout juste ajouté au mauvais endroit puis sauter une fois le serveur confirmé.
  - **`estimatedCost`/`actualCost`/`notes`** : omis du document si absents (jamais `undefined`, jamais 0 par défaut qui fausserait les totaux), effacés via `deleteField()` sur une mise à jour qui les vide explicitement.
  - **`order`** (2026-08-22, réorganisation par glisser-déposer, `@dnd-kit`) : absent sur les items créés avant cette fonctionnalité — **aucune migration explicite**. `useRestorationPlan.js` détecte au chargement si au moins un item d'un plan n'a pas `order` et le rattrape pour TOUS les items d'un coup (`backfillRestorationOrder`, un seul `writeBatch`, selon l'ordre `createdAt` déjà renvoyé par la requête), pour ne jamais mélanger des items ordonnés et non-ordonnés dans la même liste. Le tri d'affichage bascule sur `order` seulement une fois tous les items pourvus ; entre-temps il reste sur `createdAt` (déjà l'ordre correct de la requête). **Assigné dès la création depuis le 2026-08-23** (`addRestorationItem`, sur `useRestorationPlan.js::addItem` ET `useDealChat.js::applyRestorationProposal` — correctif `afeca44` : sans lui, chaque ajout redéclenchait le rattrapage silencieux ci-dessus sur tout le plan, effaçant un ordre déjà mis en place manuellement). Un réordonnancement (glisser-déposer manuel ou proposition IA appliquée, `propose_restoration_reorder`, voir `restorationProposals` ci-dessus) écrit tous les `order` en un seul batch (`firestoreService.js::reorderRestorationItems`), jamais N écritures individuelles.
  - **`photoUrls`** (2026-08-22, tableau réel, `arrayUnion`/`arrayRemove` — pas un `ArrayUnion` posé sur un objet) : une photo par étape, deux sources possibles pour la même URL finale — upload direct (`storageService.js::uploadRestorationPhotoToDealStorage`, préfixe `restoration_` dans `storage.rules`) ou sélection d'une photo déjà existante dans `storageImageUrls` du deal (aucun nouvel upload). N'alimente jamais automatiquement `storageImageUrls` en retour : une photo de documentation de restauration n'est pas une photo de vente.
  - **Totaux** (calculés client-side, `useRestorationPlan.js`, jamais indexés) : `totalEstimatedCost` (tous sauf `skipped`), `remainingCost` (statuts non terminaux : `pending`/`waiting`/`in_progress`), `spentCost` (`actualCost ?? estimatedCost` des items `done`).
  - **Aucune clé `deals_index`** pour l'instant (pas de filtre/stat par état de restauration) — différé sans coût de migration futur : le jour venu, une clé dotted-path pourra s'ajouter sur le même modèle que `manualClassification`/`mc`.
  - **Limite assumée** : la sous-collection ne suit pas le cycle de vie du deal (`deleteDeal` ne supprime que le document parent ; une annonce supprimée puis re-scannée sous le même ID Facebook ressuscite l'ancien plan) — même limite déjà vraie pour `chat`.

## 6. Mise à jour automatique et Lazy Loading du Frontend
Le Frontend utilise les capacités temps-réel de l'index et charge les détails à la demande.
- **Abonnements temps réel** :
  - `onDealsIndexUpdate` : Écoute les 20 documents de `deals_index`. Fusionne localement les dictionnaires de métadonnées de toutes les annonces en un unique tableau léger en mémoire au démarrage (seulement 20 lectures Firestore au lieu de 2748+).
  - `onBotConfigUpdate` : Écoute les changements du document utilisateur (statut du bot, erreurs, config globale).
  - `onCitiesUpdate` : Écoute la liste des villes.
- **Lazy Loading des documents complets** :
  - Le hook `useDealsManager.js` filtre et trie localement les annonces légères à partir de l'index en mémoire.
  - Il identifie la tranche visible à l'écran (premières 30 annonces au départ, puis étendues de 50 en 50 automatiquement par défilement infini).
  - Un `IntersectionObserver` dans `Dashboard.jsx` surveille un trigger invisible en bas de liste et appelle `loadMore` dès qu'on s'en approche à moins de 300px.
  - Il déclenche `fetchDealsByIds(missingIds)` pour charger en une seule fois les documents complets (images, description, analyse IA reasoning) associés uniquement aux annonces visibles.
  - Les cartes d'annonces affichent un squelette animé (skeleton loader) durant la brève phase de chargement des détails complets (~150ms).
  - Si l'utilisateur clique sur un marqueur de carte ou ouvre un lien direct `?dealId=`, le document complet est également téléchargé à la volée s'il n'est pas déjà présent dans le cache React local.

## 6. Flux d'Interactions UI (Exemple : Cartographie)
1. **Survol/Clic Marqueur** → `MapView` déclenche l'affichage de l'InfoWindow locale (Data issues du `deal` associé).
2. **Clic InfoWindow** → `MapView` appelle `onSelectDeal(deal)`.
3. **Changement d'état** → `Dashboard` reçoit le nouveau `selectedDeal` et déclenche l'affichage (Overlay sur Mobile, Sidebar sur Desktop).
4. **Redirection par URL (`dealId`)** → Si l'URL contient un paramètre `dealId` (ex: `?dealId=123`), le `Dashboard` détecte ce paramètre au chargement, sélectionne l'annonce correspondante et ouvre la modale de détail, en forçant le mode d'affichage "Carte". L'URL est ensuite nettoyée.
5. **Partage d'Annonce (public)** → Le bouton de partage dans `DealCard.jsx` écrit un snapshot de l'annonce dans la collection Firestore publique `shared_deals/{dealId}`, puis génère un lien `?shareId={dealId}`. Lorsque ce lien est ouvert, `App.jsx` détecte `?shareId=` avant le mur d'auth et rend `SharedDealPage.jsx` directement, sans exiger de compte. Depuis le 2026-10-05 le snapshot contient l'analyse IA complète (`aiAnalysis`) et la page affiche le rapport entier, sans CTA d'inscription (les anciens partages doivent être refaits). La collection `shared_deals` est lisible publiquement (`allow read: if true` dans les règles Firestore).
## 7. Flux de Logs (Observabilité)
Le système de logging est désormais isolé par utilisateur pour garantir l'étanchéité des données en mode multi-tenant.
- **Backend** : `backend/logging_config.py` configure un logger nommé `bot.{user_id[:8]}` pour chaque bot.
- **Transmission** : Le `FirestoreHandler` capture les logs émis par ce logger et les envoie par lots (batches) vers la sous-collection `logs` de l'utilisateur.
- **⚠️ Depuis la migration Postgres (mis à jour 2026-10-02)** : le handler actif est `PostgresHandler` (`backend/logging_config.py`), qui insère dans la table `logs` (`user_id`, `message`, `level`, `created_at`) — même flush par lots de 3 s. **Lecture** : `LogViewer.jsx` n'écoute plus Firestore mais poll `GET /logs?limit=N` (`apiService.js::fetchLogs`, `backend/api/logs_repo.py`) toutes les 3 s ; l'ancien chemin Firestore ci-dessous est **historique**. Pas de WebSocket (choix volontaire, la cadence d'écriture est déjà de 3 s). **Rétention** : plus de TTL Firestore de 3 jours — `logs` garde une fenêtre glissante de **30 jours** ; le job quotidien de 03:20 (`log_retention.py::run_pg_log_archive_job`, `main.py`) déplace le reste, en une instruction atomique par lots de 10 000, vers la table **`logs_archive`** (mêmes colonnes, `id` repris tel quel, index `(user_id, created_at DESC)` et `(created_at)`), purgée au-delà de 12 mois. `logs_archive` n'est exposée par aucune API ni écran : elle s'interroge en SQL (ex: croisement avec `llm_usage`). « Vider (distant) » (`CLEAR_LOGS`) ne vide que `logs`. L'archive disque (`logs/*.log`, ci-dessous) reste indépendante.
- **Modules `backend/scraping/*`, `analyzer.py`, `notifications.py` (2026-07-09)** : Tous reçoivent désormais ce même logger par-utilisateur (injecté depuis `bot.py` via un paramètre `logger`, propagé jusqu'aux fonctions/méthodes utilitaires — ex: `FacebookScraper(..., logger=self.logger)`, `DealAnalyzer(logger=self.logger)`, `NotificationService.notify_deal(..., logger=self.logger)`). Avant ce correctif (appliqué module par module au fil de l'investigation), chacun loguait sur `logging.getLogger(__name__)` (logger de module, jamais raccordé au `FirestoreHandler`) — rien de ce qui s'y passait n'était visible dans le LogViewer. **Règle pour tout nouveau module** : accepter un paramètre `logger` optionnel (repli sur le logger de module) plutôt que de logger directement sur un logger de module — sinon ses logs resteront invisibles pour l'utilisateur.
- **`main.py` lui-même touché par le même piège (2026-08-29)** : le dispatch des commandes Firestore (`command_handlers`) dans `main_loop()` — réception, lancement en thread, erreurs synchrones/asynchrones/post-pause — loguait via `logging.getLogger(__name__)` au lieu du logger du bot concerné. Contrairement aux modules ci-dessus, `main.py` n'est pas un module auxiliaire injecté avec un `logger` : c'est l'orchestrateur, avec `bot` déjà disponible en paramètre de `main_loop(bot, ...)`. Corrigé en basculant ces logs sur `bot.logger` directement. Symptôme observé avant correctif : une commande (`SCAN_URL` notamment) qui échoue avant que le code métier de `bot.py` n'ait logué quoi que ce soit disparaissait silencieusement — aucune trace dans le LogViewer, alors que l'erreur existait bien côté serveur.
- **Chemin Firestore** : `artifacts/{APP_ID}/users/{USER_ID}/logs/{LOG_ID}`
- **TTL de 3 jours** (`FirestoreHandler`, champ `expireAt`) : les logs Firestore sont volontairement éphémères. Concrètement découvert le 2026-09-08 en voulant mesurer l'effet d'un correctif déployé la veille : les logs `[tokens]` "avant" avaient déjà expiré, comparaison perdue.
- **Archive locale sur le serveur (2026-09-08)** : en plus du `FirestoreHandler`, le logger per-utilisateur reçoit désormais un `TimedRotatingFileHandler` (`backend/logging_config.py`, dossier `logs/` du serveur, un fichier par utilisateur, rotation quotidienne UTC) — non soumis au TTL de 3 jours, actif même en mode offline. `backend/log_retention.py` (job quotidien, `main.py`, singleton comme `admin_stats`) compresse `.gz` au-delà de 30 jours et supprime au-delà d'un an. Ce canal est pensé pour l'investigation a posteriori (scripts `run_once.py`, accès SSH) — le LogViewer continue de lire exclusivement Firestore, sans changement.
- **Frontend** : Le composant `LogViewer.jsx` s'abonne à cette collection en temps réel pour afficher la console de débogage spécifique à l'utilisateur connecté.
- **Ordre d'affichage non garanti** : `FirestoreHandler` bufferise les logs et les envoie par lots toutes les 3s (thread séparé). Des logs émis à quelques centaines de ms d'écart (ex: juste avant/après un appel synchrone à `handle_deal_found`) peuvent recevoir un `timestamp` serveur identique ou très proche et s'afficher dans un ordre différent de leur ordre d'émission réel dans le code — ne pas déduire l'ordre d'exécution depuis l'ordre d'affichage du LogViewer sans vérifier le code source.
- **Nettoyage** : La commande `CLEAR_LOGS` permet à l'utilisateur de vider sa collection de logs sans affecter les autres utilisateurs.

### 7.1 Santé des scrapers (table `scrape_runs`, 2026-10-23)
Flux : `bot.py::_run_facebook_scan` / `_run_kijiji_scan` → résultat technique de chaque scan de ville → `scrape_health.classify_*` (`ok`, `no_results` — le site dit lui-même « aucune annonce », pas un échec —, `no_cards`, `geo_mismatch` — seulement s'il n'y a aucune carte de la ville cherchée —, `blocked`, `detail_degraded`, `error`) → `PostgresRepository.record_scrape_run()` (une ligne par scan : source, ville, requête, cartes vues / hors liste / gardées, durée — **jamais de titre ni d'URL**) → `recent_scrape_outcomes()` + `scrape_health.should_alert()` (3 échecs de suite ou ≥ 50 % sur 10 scans) → si l'alerte n'a pas déjà été envoyée dans les 6 h (`was_scrape_alerted_recently`) : `NotificationService.notify_scrape_health()` (ntfy + email, avec piste de réparation) puis `mark_scrape_run_alerted()`. Lecture humaine : `backend/scripts/scrape_health_report.py`. Rétention : 90 jours (`purge_scrape_runs`, fin de cycle). Aucun écran ni API ne l'expose pour l'instant.

### 7.2 ID Facebook de la ville d'ancrage (`cities.fb_location_id`, 2026-10-23)
`cities` (catalogue partagé) → `PostgresRepository.get_cities()` (`id`, `fbLocationId`, coordonnées…) → `compute_anchor_clusters` (rayon 80 km) → pour chaque ancrage, `city_mapping = {nom normalisé: fbLocationId or id}` → URL `/marketplace/<ID>/search/?query=…` du `FacebookScraper`. L'ID est écrit à l'ajout d'une ville (`add_city_auto` → `CityFinder` v2, vérifié par sonde) ou corrigé en lot par `repair_fb_city_ids.py` (rapport relu, puis `--apply`) ; il n'est jamais deviné ni écrit sans vérification de la géographie des cartes de la page.

## 8. Leaf Hunter (2026-11-23)

Flux d'un passage (`LeafHunter.run_scan`, boucle de fond par utilisateur ou commande `LEAF_REFRESH`) : `leafConfig` (`users.config`) → `collect_sources` (Kijiji Autos puis AutoHebdo, HTTP simple, ≥ 2 s entre requêtes, arrêt au 403/429) → `scrape_runs` (`leaf_<source>`, résultat `ok|no_cards|blocked|error`) → `pipeline.evaluate_listings` (normalisation, filtres, lecture des fiches, règles du Portier, scores, doublons) → pour chaque annonce retenue : `vehicle_deals` (upsert, `vehicle_price_history` si le prix change) + `user_vehicle_matches` → pour chaque annonce vue mais écartée : `touch_seen` + `withdrawn = true` pour cet utilisateur → ntfy (`LEAF_NTFY_TOPIC`) : nouvelle annonce, baisse de prix (résumé unique au-delà de 5), panne d'une source (3e échec consécutif).

Lecture : `GET /leaf/*` (jointure `user_vehicle_matches` → `vehicle_deals` → `user_vehicle_state`) → `apiService.js` → `LeafPage`. Écriture utilisateur : `PATCH /leaf/deals/{id}/state` → `user_vehicle_state`. Aucun passage par `guitar_deals`, `deal_changes` ni `NTFY_TOPIC`.

### 8.1 Analyse IA et Expert (2026-11-23)
Dans `LeafHunter._scan`, pour chaque annonce retenue et AVANT l'écriture : `price_fit` → `_enrich` : analyse stockée si l'empreinte (texte + prix) est inchangée (gratuit), sinon un appel `LeafAI.extract` dans la limite du plafond de 24 h (`llm_usage`, action `leaf_t2`) ; fiche illisible = réutilisation de l'analyse stockée, aucun appel → garde-fou des preuves → faits PROUVÉS appliqués → scores recalculés → `verdict.compute_verdict` (code) → `vehicle_deals.verdict` + `analysis.ai`. Expert : bouton → `POST /commands` `LEAF_ANALYZE` (liste blanche `input_guard`) → `LeafHunter.analyze_deal` (verrou, plafond sur les réponses obtenues, action `leaf_t3`) → `analysis.expert` → page (`watchLeafCommand` puis relecture). Photos : si l'IA est active, que le SOH reste inconnu après le texte et que la fiche est lue → `LeafAI.read_photos` (tri sur vignettes puis lecture des captures ; cache par empreinte des photos ; plafond `leaf_photo`) → `analysis.photos` (fait « lu sur photo », à confirmer) → verdict (alerte seulement). Facebook : `collect_facebook` → `deal_to_raw` → pipeline ; photos copiées vers le stockage avant l'écriture.

