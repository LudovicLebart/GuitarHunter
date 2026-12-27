-- Schéma Postgres — remplace les collections Firestore (voir
-- docs/management/plans/FIRESTORE_MIGRATION_PLAN.md §2 pour le mapping complet).
--
-- Toutes les instructions sont idempotentes (CREATE TABLE/INDEX IF NOT EXISTS) pour pouvoir
-- être rejouées sans risque au démarrage du service API (backend/api/db.py::init_db()).
--
-- Isolation multi-tenant : chaque table métier porte un `user_id` (uid Firebase) et
-- l'application filtre systématiquement dessus (remplace les Firestore Security Rules,
-- voir FIRESTORE_MIGRATION_PLAN.md §1 "Auth inchangée").

-- Verrou de démarrage (2026-12-22) : le bot (backend/pg_db.py) et les API (backend/api/db.py)
-- jouent ce fichier à chaque démarrage, et le déploiement les redémarre à la même seconde.
-- Deux exécutions simultanées font échouer l'une d'elles sur les CREATE OR REPLACE FUNCTION /
-- CREATE TRIGGER (« tuple concurrently updated ») : le 20 et le 21 déc., le bot a planté au
-- démarrage, systemd l'a relancé 10 s plus tard et le contrôle final du déploiement a échoué.
-- Ce verrou consultatif met les exécutions en file : la seconde attend que la première ait
-- validé, puis rejoue des instructions idempotentes. `_xact_` = libéré automatiquement à la fin
-- de la transaction, jamais de verrou orphelin. Il ne vaut que si TOUT le fichier tourne dans
-- UNE transaction : c'est le cas des deux pilotes (psycopg hors autocommit dans pg_db.py ;
-- asyncpg sans paramètres = protocole simple, une transaction implicite pour le script entier).
-- Donc : doit rester la première instruction, et pas de BEGIN/COMMIT dans ce fichier
-- (garde-fou : backend/api/test_schema_lock.py). Clé arbitraire, propre à ce schéma.
SELECT pg_advisory_xact_lock(482193001);

CREATE TABLE IF NOT EXISTS users (
    uid              TEXT PRIMARY KEY,
    bot_status       TEXT NOT NULL DEFAULT 'idle',
    config           JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Temps réel (remplace `onBotConfigUpdate`, Phase A.2) : même principe que `notify_deal_change`
-- ci-dessous — un seul canal partagé, filtré par `user_id` côté serveur WS, pas un canal par uid.
CREATE OR REPLACE FUNCTION notify_user_config_change() RETURNS trigger AS $$
BEGIN
    PERFORM pg_notify('user_config_changes', json_build_object('user_id', NEW.uid)::text);
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS users_notify ON users;
CREATE TRIGGER users_notify
    AFTER INSERT OR UPDATE ON users
    FOR EACH ROW EXECUTE FUNCTION notify_user_config_change();

-- 2026-09-19 : `guitar_deals` est un CATALOGUE PARTAGÉ, pas une table par utilisateur — une
-- annonce réelle (id Facebook/Kijiji) n'a qu'une seule ligne, scrapée et analysée UNE FOIS,
-- quel que soit le nombre d'utilisateurs dont la recherche la recoupe (décision explicite de
-- l'utilisateur, suite au bug cross-tenant trouvé le même jour : `user_id` en clé unique était
-- une erreur d'architecture, pas juste un bug d'upsert — voir JOURNAL.md). "Qui voit quoi" et
-- "préférences personnelles" vivent dans `user_deal_matches`/`user_deal_state` ci-dessous ;
-- "qui a acheté" reste sur cette table (fait global : une guitare vendue l'est pour tout le
-- monde), voir `purchased_by_user_id`.
CREATE TABLE IF NOT EXISTS guitar_deals (
    id                          TEXT PRIMARY KEY,
    title                       TEXT,
    price                       NUMERIC,
    original_price              NUMERIC,
    price_drop_amount           NUMERIC,
    status                      TEXT NOT NULL DEFAULT 'analyzed',
    verdict                     TEXT,
    classification              TEXT,
    classification_rejected     TEXT,
    brand                       TEXT,
    model_name                  TEXT,
    production_year             TEXT,
    country_of_origin           TEXT,
    color                       TEXT,
    finish_application          TEXT,
    finish_texture              TEXT,
    deal_score                  SMALLINT,
    authenticity_score          SMALLINT,
    condition_score             SMALLINT,
    liquidity_score             SMALLINT,
    restoration_interest_score  SMALLINT,
    model_used                  TEXT,
    tier3_trigger               TEXT,
    initial_verdict             TEXT,
    initial_model_used          TEXT,
    is_purchased                BOOLEAN NOT NULL DEFAULT false,
    purchased_by_user_id        TEXT REFERENCES users(uid) ON DELETE SET NULL,
    manual_classification       TEXT,
    manual_analysis_overrides   JSONB,
    link                        TEXT,
    location                    TEXT,
    latitude                    DOUBLE PRECISION,
    longitude                   DOUBLE PRECISION,
    published_at_raw            TEXT,
    image_urls                  JSONB,
    storage_image_urls          JSONB,
    storage_image_gs_uris       JSONB,
    ai_analysis_raw             JSONB,      -- reasoning + tout champ non promu en colonne
    sold_at                     TIMESTAMPTZ,
    "timestamp"                 TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- `user_deal_matches` : remplace le rôle que jouait `user_id` sur `guitar_deals` pour la
-- VISIBILITÉ — quand le scan d'un utilisateur retrouve une annonce déjà analysée globalement
-- (même id), on n'analyse rien de plus, on enregistre juste que ce scan l'a "matchée" pour lui,
-- pour qu'elle apparaisse dans son fil. Pas de colonnes de préférence ici (voir
-- `user_deal_state` pour favori/rejet) : une seule ligne veut juste dire "visible pour cet
-- utilisateur", jamais mise à jour ensuite.
CREATE TABLE IF NOT EXISTS user_deal_matches (
    user_id     TEXT NOT NULL REFERENCES users(uid) ON DELETE CASCADE,
    deal_id     TEXT NOT NULL REFERENCES guitar_deals(id) ON DELETE CASCADE,
    matched_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, deal_id)
);

CREATE INDEX IF NOT EXISTS idx_user_deal_matches_user ON user_deal_matches(user_id, matched_at DESC);

-- `user_deal_state` : préférences PERSONNELLES sur une annonce partagée — favori et rejet manuel
-- ("pas intéressé", décidé PAR UTILISATEUR : un rejet par A ne doit pas cacher l'annonce pour B,
-- contrairement au rejet AUTOMATIQUE par verdict IA qui reste sur `guitar_deals.status`, un fait
-- sur l'annonce elle-même). Absence de ligne == ni favori, ni rejeté (mêmes valeurs par défaut
-- que les anciennes colonnes `guitar_deals.is_favorite`/manuellement rejeté).
CREATE TABLE IF NOT EXISTS user_deal_state (
    user_id      TEXT NOT NULL REFERENCES users(uid) ON DELETE CASCADE,
    deal_id      TEXT NOT NULL REFERENCES guitar_deals(id) ON DELETE CASCADE,
    is_favorite  BOOLEAN NOT NULL DEFAULT false,
    is_rejected  BOOLEAN NOT NULL DEFAULT false,
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, deal_id)
);

CREATE INDEX IF NOT EXISTS idx_user_deal_state_favorite ON user_deal_state(user_id) WHERE is_favorite;
CREATE INDEX IF NOT EXISTS idx_user_deal_state_rejected ON user_deal_state(user_id) WHERE is_rejected;

-- Correctif 2026-09-20 (revue de code) : le favori/rejet manuel ne touche plus `guitar_deals`
-- (colonnes déplacées ici), donc ne déclenchait plus AUCUNE notification WS — le frontend ne
-- voyait plus la bascule en temps réel sur un second onglet/appareil. Réutilise le même canal
-- `deal_changes` que `notify_deal_change` (même payload `{"id": deal_id}`, le consommateur WS
-- ne distingue pas la table d'origine, seulement la visibilité du deal_id pour l'utilisateur
-- connecté — voir main.py::ws_deals::_push_if_visible).
CREATE OR REPLACE FUNCTION notify_user_deal_state_change() RETURNS trigger AS $$
BEGIN
    PERFORM pg_notify('deal_changes', json_build_object('id', COALESCE(NEW.deal_id, OLD.deal_id))::text);
    RETURN COALESCE(NEW, OLD);
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS user_deal_state_notify ON user_deal_state;
CREATE TRIGGER user_deal_state_notify
    AFTER INSERT OR UPDATE ON user_deal_state
    FOR EACH ROW EXECUTE FUNCTION notify_user_deal_state_change();

-- 2026-10-13 : une annonce NEUVE n'était jamais poussée au client. `create_new_deal` commit
-- l'upsert `guitar_deals` (donc le NOTIFY) AVANT que `record_deal_match` n'écrive le lien
-- utilisateur-annonce, dans une autre transaction : `ws_deals::_push_if_visible` ne trouvait alors
-- aucune ligne `user_deal_matches` et ne poussait rien. Même chose pour une annonce déjà connue
-- qui entre dans le fil d'un autre utilisateur (aucune écriture sur `guitar_deals`). Notifier à
-- l'INSERT du lien lui-même ferme les deux cas (même fonction/canal que `user_deal_state`).
DROP TRIGGER IF EXISTS user_deal_matches_notify ON user_deal_matches;
CREATE TRIGGER user_deal_matches_notify
    AFTER INSERT OR DELETE ON user_deal_matches
    FOR EACH ROW EXECUTE FUNCTION notify_user_deal_state_change();

-- `purchased_by_user_id` : absente d'une base déjà initialisée avant le 2026-09-19 (comme
-- toute colonne ajoutée après la création initiale, voir l'avertissement plus bas) — ajoutée ici
-- en ALTER explicite avant les index qui la référencent.
ALTER TABLE guitar_deals ADD COLUMN IF NOT EXISTS purchased_by_user_id TEXT REFERENCES users(uid) ON DELETE SET NULL;

-- Colonnes indexées natives : remplacent le sharding manuel de `deals_index` (20 chunks
-- Firestore) — un index SQL fait ce travail sans bricolage applicatif. Plus de `user_id` ici
-- (catalogue partagé, voir commentaire au-dessus de `CREATE TABLE guitar_deals`) — les index
-- filtrés PAR utilisateur vivent désormais sur `user_deal_matches`/`user_deal_state`.
--
-- ATTENTION piège réel (trouvé en revue de code, 2026-09-20) : ces 4 index reprennent le MÊME
-- NOM que les anciens index à 2 colonnes `(user_id, ...)` qu'ils remplacent. Sur une base déjà
-- initialisée, à ce stade du script `user_id` existe ENCORE (le bloc de backfill/DROP COLUMN
-- plus bas n'a pas encore tourné) — le `CREATE INDEX IF NOT EXISTS` ci-dessous serait alors un
-- no-op silencieux (nom déjà pris par l'ancien index 2-colonnes), et le `DROP COLUMN user_id`
-- plus bas dropperait ensuite cet ancien index par cascade SANS que le nouveau (1 colonne)
-- n'ait jamais été créé — la table se retrouverait sans AUCUN index sur ces 4 colonnes jusqu'au
-- prochain redémarrage/ré-exécution de ce fichier. `DROP INDEX IF EXISTS` explicite ci-dessous
-- avant chaque `CREATE INDEX` pour garantir un résultat correct dès la PREMIÈRE exécution,
-- quel que soit l'état de la base (idempotent : sans effet sur une base déjà à jour).
DROP INDEX IF EXISTS idx_guitar_deals_status;
DROP INDEX IF EXISTS idx_guitar_deals_verdict;
DROP INDEX IF EXISTS idx_guitar_deals_timestamp;
DROP INDEX IF EXISTS idx_guitar_deals_classification;
CREATE INDEX IF NOT EXISTS idx_guitar_deals_status      ON guitar_deals(status);
CREATE INDEX IF NOT EXISTS idx_guitar_deals_verdict     ON guitar_deals(verdict);
CREATE INDEX IF NOT EXISTS idx_guitar_deals_timestamp   ON guitar_deals("timestamp" DESC);
CREATE INDEX IF NOT EXISTS idx_guitar_deals_classification ON guitar_deals(classification);
CREATE INDEX IF NOT EXISTS idx_guitar_deals_purchased_by ON guitar_deals(purchased_by_user_id) WHERE purchased_by_user_id IS NOT NULL;

-- Migration d'une base déjà initialisée avec l'ANCIEN schéma (`user_id` par ligne, un
-- "propriétaire" unique par annonce) : `CREATE TABLE IF NOT EXISTS` ci-dessus est un no-op sur
-- une table déjà créée, donc `user_id` (et l'ancien `is_favorite`) y sont encore présents tant
-- que ce bloc n'a pas tourné. Backfill AVANT toute suppression de colonne — perdre `user_id` en
-- premier perdrait aussi l'information "qui voyait déjà cette annonce" / "qui l'avait mise en
-- favori" sans espoir de la reconstruire.
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_name = 'guitar_deals' AND column_name = 'user_id'
    ) THEN
        INSERT INTO user_deal_matches (user_id, deal_id)
        SELECT user_id, id FROM guitar_deals
        ON CONFLICT (user_id, deal_id) DO NOTHING;

        INSERT INTO user_deal_state (user_id, deal_id, is_favorite)
        SELECT user_id, id, is_favorite FROM guitar_deals WHERE is_favorite
        ON CONFLICT (user_id, deal_id) DO UPDATE SET is_favorite = true;

        UPDATE guitar_deals SET purchased_by_user_id = user_id
        WHERE is_purchased AND purchased_by_user_id IS NULL;

        DROP INDEX IF EXISTS idx_guitar_deals_user_id;
        DROP INDEX IF EXISTS idx_guitar_deals_favorite;
        ALTER TABLE guitar_deals DROP COLUMN user_id;
        ALTER TABLE guitar_deals DROP COLUMN IF EXISTS is_favorite;
    END IF;
END $$;

-- `purchase_price`/`purchased_at` manquaient du tout premier jet de ce schéma alors que
-- deals_repo.py::toggle_purchased les référence depuis la tranche 2 — bug latent jamais
-- détecté faute de test de correction fonctionnelle sur cet endpoint (trouvé en écrivant un
-- tel test lors d'une revue de code). Ajoutées ici en ALTER TABLE (voir l'avertissement
-- juste en dessous : `guitar_deals` est déjà créée sur toute base ayant déjà joué ce fichier).
ALTER TABLE guitar_deals ADD COLUMN IF NOT EXISTS purchase_price NUMERIC;
ALTER TABLE guitar_deals ADD COLUMN IF NOT EXISTS purchased_at   TIMESTAMPTZ;

-- Revente par l'ACHETEUR (2026-10-10) : distincte de `sold_at`/`status = 'sold'`, qui disent que
-- l'annonce d'origine n'est plus disponible. Posée sur la ligne partagée comme l'achat (même
-- propriétaire : `purchased_by_user_id`), effacée si l'achat est annulé.
ALTER TABLE guitar_deals ADD COLUMN IF NOT EXISTS user_sale_price NUMERIC;
ALTER TABLE guitar_deals ADD COLUMN IF NOT EXISTS user_sold_at    TIMESTAMPTZ;

-- `description` : présente dans `listing_data` du scraper (parser.py, jusqu'à 3000 caractères)
-- et spread dans le document Firestore par `create_new_deal`/`update_deal_data_and_analysis`,
-- mais jamais promue en colonne ici — trouvé en traçant le vrai besoin de lecture du bot
-- (`analyze_single_deal`/`bot.py`) pour la Phase A.1 (bascule bot -> Postgres, voir
-- docs/management/plans/FIRESTORE_MIGRATION_PLAN.md §5.3), pas par l'export ponctuel (qui
-- l'aurait silencieusement rangée dans `ai_analysis_raw['_unmapped']` sans le signaler comme
-- un manque — seule une relecture attentive du CODE CONSOMMATEUR, pas des données migrées,
-- pouvait le révéler).
ALTER TABLE guitar_deals ADD COLUMN IF NOT EXISTS description TEXT;

-- `sold_notes` : équivalent du champ Firestore `soldNotes` (tableau `[{info, timestamp}, ...]`,
-- alimenté par `mark_deal_as_sold(reason=...)`) — trouvé manquant en même temps que
-- `description`, en traçant les besoins réels du bot pour la Phase A.1. L'export ponctuel le
-- rangeait jusqu'ici dans `ai_analysis_raw['_unmapped']` (garde-fou générique) faute de colonne
-- dédiée ; devient un champ mappé normalement désormais.
ALTER TABLE guitar_deals ADD COLUMN IF NOT EXISTS sold_notes JSONB;

-- `published_at_ts` : timestamp de publication de l'annonce (epoch secondes), parsé une fois au
-- scraping depuis `published_at_raw` (voir `backend/scraping/parser.py::parse_french_date`) —
-- jamais promu en colonne sur le document Firestore complet, seulement injecté dans l'index en
-- chunks (`repository.py::_update_deal_index`, clé `pt`). Trouvé manquant en traçant les besoins
-- réels du FRONTEND (Phase A.2, tri "date de publication" et statistiques de délai de vente dans
-- StatsView.jsx/DealsExplorer.jsx) plutôt que ceux du bot — sans lui, ces deux fonctionnalités
-- retomberaient silencieusement sur 0 (pas un crash, mais un tri/calcul faux). BIGINT (epoch
-- secondes brut) plutôt que TIMESTAMPTZ : évite un aller-retour de conversion, la seule
-- consommation frontend attendue est une comparaison numérique directe.
ALTER TABLE guitar_deals ADD COLUMN IF NOT EXISTS published_at_ts BIGINT;

-- `gatekeeper_brand`/`gatekeeper_classification`/`gatekeeper_verdict` : rattrapage Chantier G
-- (routage par recherche active, `activeSearchFamilies`) — ajouté sur `dev` après le fork de
-- cette branche (2026-09-09), jamais porté ici jusqu'au 2026-09-19. Verdict/marque/classification
-- BRUTS du Portier (Tier 1), toujours attachés par `analyzer.py::_attach_gatekeeper_metadata`
-- quel que soit le sort de l'annonce ensuite (contrairement à `verdict`/`brand`/`classification`,
-- qui reflètent la DERNIÈRE étape ayant tourné) — nécessaires pour retrouver, sans rappeler le
-- Portier, la classification d'une annonce `NOT_PROMOTED` quand le filtre change
-- (`bot.py::reevaluate_not_promoted`).
ALTER TABLE guitar_deals ADD COLUMN IF NOT EXISTS gatekeeper_brand TEXT;
ALTER TABLE guitar_deals ADD COLUMN IF NOT EXISTS gatekeeper_classification TEXT;
ALTER TABLE guitar_deals ADD COLUMN IF NOT EXISTS gatekeeper_verdict TEXT;

-- `also_qualifies_pepite`/`estimated_gross_margin` (2026-09-26) : promotion depuis `ai_analysis_raw`
-- (jusque-là seuls champs de `aiAnalysis` consommés par le filtre "Pépites" (`useDealsManager.js`)
-- et par `StatsView.jsx` — Sweet Spot, marges par catégorie/ville — à ne PAS vivre uniquement dans
-- le JSONB lourd. Nécessaire pour qu'un futur index allégé de `GET /deals` (qui exclut
-- `ai_analysis_raw`/`image_urls`/`storage_image_*`/`description`, voir `deals_repo.py`) reste
-- correct pour ces deux usages sans devoir charger le document complet de chaque annonce.
-- Backfill des lignes déjà analysées (idempotent : ne touche que les colonnes encore NULL).
ALTER TABLE guitar_deals ADD COLUMN IF NOT EXISTS also_qualifies_pepite BOOLEAN;
ALTER TABLE guitar_deals ADD COLUMN IF NOT EXISTS estimated_gross_margin NUMERIC;

-- Ce script est rejoué EN ENTIER à chaque démarrage du service (backend/api/db.py::init_pool(),
-- backend/pg_db.py::init_pool()) — une seule ligne dont la valeur JSON ne correspond pas au type
-- attendu (champ IA libre, jamais validé par un `response_schema`, voir CLAUDE.md § Piège
-- classification) ferait échouer le `::boolean`/`::numeric` et donc TOUT le script, empêchant le
-- service de redémarrer indéfiniment (le WHERE continue de matcher la même ligne à chaque essai).
-- Filtre de forme avant le cast plutôt qu'un cast nu : une valeur qui ne correspond pas reste
-- simplement NULL (rattrapable manuellement) au lieu de bloquer tout le démarrage.
UPDATE guitar_deals
SET also_qualifies_pepite = (ai_analysis_raw->>'also_qualifies_pepite')::boolean
WHERE also_qualifies_pepite IS NULL AND ai_analysis_raw ? 'also_qualifies_pepite'
  AND lower(ai_analysis_raw->>'also_qualifies_pepite') IN ('true', 'false', 't', 'f', 'yes', 'no', '1', '0');

UPDATE guitar_deals
SET estimated_gross_margin = (ai_analysis_raw->>'estimated_gross_margin')::numeric
WHERE estimated_gross_margin IS NULL AND ai_analysis_raw ? 'estimated_gross_margin'
  AND ai_analysis_raw->>'estimated_gross_margin' ~ '^-?[0-9]+(\.[0-9]+)?$';

-- Chantier redondance Dell (préparation, voir backend/ha/) : quelle machine (config.HA_NODE_ID,
-- "lenovo"/"dell") a scrapé cette occurrence de l'annonce — traçabilité/diagnostic en cas de
-- doublon si les deux nœuds tournaient par erreur en même temps. Le bail Firestore
-- (backend/ha/lease.py) est le mécanisme censé empêcher ce cas, pas cette colonne.
ALTER TABLE guitar_deals ADD COLUMN IF NOT EXISTS scraped_by_node TEXT;

-- ATTENTION migrations : `CREATE TABLE IF NOT EXISTS` ne modifie JAMAIS une table déjà
-- existante — toute colonne ajoutée après la création initiale d'une table DOIT passer par
-- un `ALTER TABLE ... ADD COLUMN IF NOT EXISTS` séparé (comme ci-dessous), sinon elle
-- n'est silencieusement jamais appliquée sur une base déjà initialisée par une tranche
-- précédente (piège réel rencontré en écrivant la tranche 3 — chat).
CREATE TABLE IF NOT EXISTS deal_chat (
    id            BIGSERIAL PRIMARY KEY,
    deal_id       TEXT NOT NULL REFERENCES guitar_deals(id) ON DELETE CASCADE,
    role          TEXT NOT NULL,
    parts         JSONB NOT NULL DEFAULT '[]'::jsonb,
    display_text  TEXT,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

ALTER TABLE deal_chat ADD COLUMN IF NOT EXISTS attached_image_part_indices JSONB;       -- tableau d'index dans `parts`
ALTER TABLE deal_chat ADD COLUMN IF NOT EXISTS restoration_proposals       JSONB;       -- tableau de propositions (statut inclus par item)
ALTER TABLE deal_chat ADD COLUMN IF NOT EXISTS added_to_gallery_urls       JSONB;       -- map {"<partIndex>": url}
ALTER TABLE deal_chat ADD COLUMN IF NOT EXISTS photo_recall                JSONB;
ALTER TABLE deal_chat ADD COLUMN IF NOT EXISTS is_error                    BOOLEAN NOT NULL DEFAULT false;
ALTER TABLE deal_chat ADD COLUMN IF NOT EXISTS requalification_proposal    JSONB;

CREATE INDEX IF NOT EXISTS idx_deal_chat_deal_id ON deal_chat(deal_id, created_at);

-- 2026-11-06 (revue R-6-5) : fil de chat PAR UTILISATEUR. Avant, le fil d'une annonce était commun à tous ceux qui la
-- voient (lecture, écriture et faux messages de rôle `model`). `user_id` NULL = message d'avant la colonne, gardé COMMUN
-- (décision de l'utilisateur) : lisible et modifiable par quiconque voit l'annonce ; tout nouveau message porte son auteur.
ALTER TABLE deal_chat ADD COLUMN IF NOT EXISTS user_id TEXT REFERENCES users(uid) ON DELETE CASCADE;
CREATE INDEX IF NOT EXISTS idx_deal_chat_deal_user ON deal_chat(deal_id, user_id, created_at);

-- Temps réel du chat (remplace onDealChatUpdate) : canal séparé de deal_changes, filtré par
-- deal_id côté serveur WS (pas par user_id — la propriété du deal est vérifiée une fois à la
-- connexion, voir main.py::ws_deal_chat).
CREATE OR REPLACE FUNCTION notify_chat_change() RETURNS trigger AS $$
BEGIN
    PERFORM pg_notify('chat_changes', json_build_object('deal_id', NEW.deal_id, 'id', NEW.id, 'user_id', NEW.user_id)::text);
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS deal_chat_notify ON deal_chat;
CREATE TRIGGER deal_chat_notify
    AFTER INSERT OR UPDATE ON deal_chat
    FOR EACH ROW EXECUTE FUNCTION notify_chat_change();

-- Colonnes cost_low/cost_high de la première version de ce schéma (avant lecture complète du
-- contrat réel dans firestoreService.js) jamais utilisées par aucun code — remplacées ici
-- avant toute tranche 4 par les vrais champs (estimated_cost/actual_cost/source/...), voir
-- addRestorationItem/updateRestorationItem. Retirées explicitement plutôt que laissées mortes.
-- `status` inclus dès le CREATE TABLE (nullable ici) : sur une base fraîche, un simple
-- ADD COLUMN IF NOT EXISTS status ... plus bas serait un no-op silencieux si la colonne
-- existe déjà (voir le piège documenté juste après), mais s'il ne l'était PAS déjà présente,
-- les ALTER COLUMN suivants échoueraient avec "column status does not exist" — la colonne
-- doit donc exister dès la création, quelle que soit l'histoire de la base cible.
CREATE TABLE IF NOT EXISTS restoration_plan_items (
    id           BIGSERIAL PRIMARY KEY,
    deal_id      TEXT NOT NULL REFERENCES guitar_deals(id) ON DELETE CASCADE,
    label        TEXT,
    category     TEXT,
    status       TEXT,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

ALTER TABLE restoration_plan_items DROP COLUMN IF EXISTS cost_low;
ALTER TABLE restoration_plan_items DROP COLUMN IF EXISTS cost_high;
-- `status` existait déjà (sans défaut) dans la toute première version de ce schéma : un simple
-- ADD COLUMN IF NOT EXISTS est alors un no-op qui n'applique JAMAIS le nouveau défaut/contrainte
-- (même piège que documenté plus haut, mais sur une colonne existante plutôt qu'absente) — d'où
-- les 3 lignes explicites ci-dessous plutôt qu'un simple ADD COLUMN.
ALTER TABLE restoration_plan_items ALTER COLUMN status SET DEFAULT 'pending';
UPDATE restoration_plan_items SET status = 'pending' WHERE status IS NULL;
ALTER TABLE restoration_plan_items ALTER COLUMN status SET NOT NULL;
ALTER TABLE restoration_plan_items ADD COLUMN IF NOT EXISTS estimated_cost          NUMERIC;
ALTER TABLE restoration_plan_items ADD COLUMN IF NOT EXISTS actual_cost             NUMERIC;
ALTER TABLE restoration_plan_items ADD COLUMN IF NOT EXISTS notes                   TEXT;
ALTER TABLE restoration_plan_items ADD COLUMN IF NOT EXISTS source                  TEXT NOT NULL DEFAULT 'user';   -- 'user' | 'ai' (proposition Gemini appliquée)
ALTER TABLE restoration_plan_items ADD COLUMN IF NOT EXISTS proposed_by_message_id  BIGINT REFERENCES deal_chat(id) ON DELETE SET NULL;
ALTER TABLE restoration_plan_items ADD COLUMN IF NOT EXISTS item_order              INTEGER;
ALTER TABLE restoration_plan_items ADD COLUMN IF NOT EXISTS photo_urls              JSONB;
ALTER TABLE restoration_plan_items ADD COLUMN IF NOT EXISTS updated_at              TIMESTAMPTZ NOT NULL DEFAULT now();
ALTER TABLE restoration_plan_items ADD COLUMN IF NOT EXISTS completed_at            TIMESTAMPTZ;

CREATE INDEX IF NOT EXISTS idx_restoration_plan_deal_id ON restoration_plan_items(deal_id, item_order);

-- Plan de restauration PERSONNEL (2026-10-11) : un plan peut être préparé avant l'achat (guitare
-- aimée) pour évaluer l'affaire et négocier ; il devient le plan réel à l'achat. Chaque étape
-- appartient donc à un utilisateur (avant : plan unique de l'acheteur). Rattrapage des lignes
-- existantes : l'acheteur de l'annonce, sinon le PREMIER utilisateur qui l'a vue (les plans étaient
-- réservés à l'acheteur, donc cet utilisateur est le plus probable) ; sans aucun match, user_id reste
-- NULL (ligne invisible, jamais supprimée).
ALTER TABLE restoration_plan_items ADD COLUMN IF NOT EXISTS user_id TEXT;
UPDATE restoration_plan_items r
SET user_id = COALESCE(
    g.purchased_by_user_id,
    (SELECT m.user_id FROM user_deal_matches m WHERE m.deal_id = r.deal_id
       ORDER BY m.matched_at ASC, m.user_id ASC LIMIT 1)
)
FROM guitar_deals g
WHERE g.id = r.deal_id AND r.user_id IS NULL;
CREATE INDEX IF NOT EXISTS idx_restoration_plan_user_deal ON restoration_plan_items(user_id, deal_id);

-- Temps réel (remplace onRestorationPlanUpdate) : canal séparé, filtré par deal_id comme
-- chat_changes. Couvre aussi DELETE (contrairement à deal_changes/chat_changes, qui n'en ont
-- pas besoin dans leurs flux actuels) car la suppression d'étape est une action réelle exposée
-- ici (deleteRestorationItem) — un client resterait sinon en désaccord avec la base jusqu'au
-- prochain reload.
CREATE OR REPLACE FUNCTION notify_restoration_plan_change() RETURNS trigger AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        PERFORM pg_notify('restoration_plan_changes', json_build_object('deal_id', OLD.deal_id, 'user_id', OLD.user_id, 'id', OLD.id, 'deleted', true)::text);
        RETURN OLD;
    END IF;
    PERFORM pg_notify('restoration_plan_changes', json_build_object('deal_id', NEW.deal_id, 'user_id', NEW.user_id, 'id', NEW.id)::text);
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS restoration_plan_items_notify ON restoration_plan_items;
CREATE TRIGGER restoration_plan_items_notify
    AFTER INSERT OR UPDATE OR DELETE ON restoration_plan_items
    FOR EACH ROW EXECUTE FUNCTION notify_restoration_plan_change();

-- Temps réel (remplace `onDealsIndexUpdate`, voir FIRESTORE_MIGRATION_PLAN.md §1) : un
-- trigger au niveau base notifie sur TOUTE écriture, quelle que soit son origine (bot en SQL
-- direct comme cette API) — plus fiable qu'un NOTIFY manuel à dupliquer dans chaque site
-- d'écriture applicatif. Canal unique `deal_changes` ; le filtrage par utilisateur se fait
-- côté serveur WS (backend/api/main.py), pas par un canal dédié par uid (échelle du projet
-- trop restreinte pour que ça vaille la complexité).
-- 2026-09-19 : ne pousse plus `user_id` (catalogue partagé, `guitar_deals` n'en a plus) — un
-- changement sur une annonce concerne potentiellement PLUSIEURS utilisateurs (tous ceux avec une
-- ligne dans `user_deal_matches` pour cet id) ; c'est à la couche WS (backend/api/main.py) de
-- déterminer qui est concerné en interrogeant cette table, pas au trigger de le décider.
-- 2026-11-04 : couvre aussi DELETE (ETag de GET /deals/index, voir index_version.py : sans cela une suppression
-- laissait un 304 valide). `ws_deals` ignore l'id d'une annonce devenue invisible, donc aucun effet côté WebSocket.
CREATE OR REPLACE FUNCTION notify_deal_change() RETURNS trigger AS $$
BEGIN
    PERFORM pg_notify('deal_changes', json_build_object('id', COALESCE(NEW.id, OLD.id))::text);
    RETURN COALESCE(NEW, OLD);
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS guitar_deals_notify ON guitar_deals;
CREATE TRIGGER guitar_deals_notify
    AFTER INSERT OR UPDATE OR DELETE ON guitar_deals
    FOR EACH ROW EXECUTE FUNCTION notify_deal_change();

-- Bus de commandes Frontend -> Backend (première tranche migrée, voir §3 du plan).
-- `status` : pending | completed | failed. Le bot lit directement cette table (accès SQL
-- direct, pas via l'API HTTP) ; seul le frontend passe par POST /commands.
CREATE TABLE IF NOT EXISTS commands (
    id            BIGSERIAL PRIMARY KEY,
    user_id       TEXT NOT NULL REFERENCES users(uid) ON DELETE CASCADE,
    type          TEXT NOT NULL,
    payload       JSONB,
    status        TEXT NOT NULL DEFAULT 'pending',
    error_message TEXT,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    completed_at  TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS idx_commands_pending ON commands(user_id, status, created_at) WHERE status = 'pending';

CREATE TABLE IF NOT EXISTS logs (
    id          BIGSERIAL PRIMARY KEY,
    user_id     TEXT NOT NULL REFERENCES users(uid) ON DELETE CASCADE,
    message     TEXT NOT NULL,
    level       TEXT NOT NULL DEFAULT 'INFO',
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_logs_user_created ON logs(user_id, created_at DESC);
-- Sert au déplacement quotidien vers `logs_archive` (filtre sur created_at seul, sans user_id).
CREATE INDEX IF NOT EXISTS idx_logs_created ON logs(created_at);

-- Fenêtre glissante (2026-10-02) : `logs` ne garde que 30 jours (ce que lit le LogViewer) ; le
-- job quotidien `backend/log_retention.py::run_pg_log_archive_job` déplace le reste ici, puis
-- purge cette archive après 12 mois. Même forme que `logs`, `id` repris tel quel (pas de
-- séquence), pour s'interroger en SQL sur l'historique (ex: croiser avec `llm_usage`).
CREATE TABLE IF NOT EXISTS logs_archive (
    id          BIGINT PRIMARY KEY,
    user_id     TEXT NOT NULL REFERENCES users(uid) ON DELETE CASCADE,
    message     TEXT NOT NULL,
    level       TEXT NOT NULL DEFAULT 'INFO',
    created_at  TIMESTAMPTZ NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_logs_archive_user_created ON logs_archive(user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_logs_archive_created ON logs_archive(created_at);

-- Santé des scrapers (2026-10-23) : UNE ligne par scan de ville (ancrage) Facebook / Kijiji, pour
-- quantifier ce qui casse et alerter à seuil — voir backend/scrape_health.py. `outcome` : ok |
-- no_results | no_cards | geo_mismatch | blocked | detail_degraded | error. `alerted_at` : posé sur la ligne qui a
-- déclenché une alerte (délai minimal entre deux alertes, résistant aux redémarrages du bot). Jamais
-- de titre ni d'URL d'annonce ici (dépôt public / simple suivi technique). Purge : 90 jours.
CREATE TABLE IF NOT EXISTS scrape_runs (
    id            BIGSERIAL PRIMARY KEY,
    user_id       TEXT NOT NULL REFERENCES users(uid) ON DELETE CASCADE,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    source        TEXT NOT NULL,            -- 'facebook' | 'kijiji'
    city_id       TEXT,
    city_name     TEXT,
    query         TEXT,
    outcome       TEXT NOT NULL,
    detail        TEXT,
    cards_seen    INTEGER,
    out_of_list   INTEGER,
    kept          INTEGER,
    duration_ms   INTEGER,
    alerted_at    TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS idx_scrape_runs_lookup ON scrape_runs(user_id, source, city_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_scrape_runs_created ON scrape_runs(created_at);

-- Catalogue partagé (remplace `artifacts/{APP_ID}/cities`, écrit par bot.py::add_city_auto()
-- avec un `.set(merge=True)` — hors périmètre ici : cette tranche ne construit que la surface
-- consommée par le frontend, le bot restant sur Firestore jusqu'à la bascule, voir §5.1).
CREATE TABLE IF NOT EXISTS cities (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    latitude    DOUBLE PRECISION,
    longitude   DOUBLE PRECISION,
    needs_review BOOLEAN NOT NULL DEFAULT false,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

ALTER TABLE cities ADD COLUMN IF NOT EXISTS created_by TEXT;   -- uid, voir add_city_auto()

-- ID Facebook Marketplace RÉEL de la ville (2026-10-23). NULL = `id` est l'ID Facebook (convention
-- historique : `cities.id` = ID Facebook de la ville). Renseigné quand `id` ne l'est pas ou plus :
-- ID texte hérité de la migration (« edmonton », chaînes Firestore), ID qui pointait sur un homonyme
-- étranger (Bromont -> Bromont-Lamothe, France), ou ville servie par l'ID d'une ville voisine
-- (Saint-Hubert -> Longueuil). Plusieurs villes peuvent partager le même `fb_location_id`. Le scraper
-- Facebook utilise `COALESCE(fb_location_id, id)`. Voir docs/management/plans/FB_CITY_IDS_AND_SCRAPER_HEALTH_PLAN.md.
ALTER TABLE cities ADD COLUMN IF NOT EXISTS fb_location_id TEXT;

-- Préférences par utilisateur (remplace `users/{uid}/cities`, architecture actuelle). L'absence
-- de ligne pour un (user_id, city_id) donné == "non scannable" côté Firestore (`isScannable ??
-- false`, `onCitiesUpdate`) — d'où `active DEFAULT false` : une ligne créée UNIQUEMENT pour y
-- poser `kijiji_radius_km` (setCityKijijiRadius, `merge: true` côté Firestore, jamais
-- `isScannable` en même temps) ne doit jamais activer implicitement le scan de la ville.
CREATE TABLE IF NOT EXISTS user_city_prefs (
    user_id     TEXT NOT NULL REFERENCES users(uid) ON DELETE CASCADE,
    city_id     TEXT NOT NULL REFERENCES cities(id) ON DELETE CASCADE,
    active      BOOLEAN NOT NULL DEFAULT false,
    PRIMARY KEY (user_id, city_id)
);

ALTER TABLE user_city_prefs ALTER COLUMN active SET DEFAULT false;   -- voir commentaire ci-dessus (corrige le défaut d'un tout premier jet, jamais utilisé jusqu'ici)
ALTER TABLE user_city_prefs ADD COLUMN IF NOT EXISTS kijiji_radius_km NUMERIC;

-- Temps réel (remplace les deux onSnapshot d'onCitiesUpdate) : contrairement à deal_changes/
-- chat_changes/restoration_plan_changes, on ne pousse ici qu'un signal léger (deal_id/city_id
-- concerné) plutôt que la ligne fusionnée — le calcul du merge catalogue+prefs vit côté requête
-- SQL (cities_repo.py::list_cities_for_user), pas dans le trigger ; le client réagit en
-- rafraîchissant l'entrée concernée. `user_city_prefs` est filtré par user_id (propre à chaque
-- utilisateur) ; `cities` (catalogue partagé) ne l'est pas, broadcast à tous les clients connectés.
CREATE OR REPLACE FUNCTION notify_city_pref_change() RETURNS trigger AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        PERFORM pg_notify('city_prefs_changes', json_build_object('user_id', OLD.user_id, 'city_id', OLD.city_id)::text);
        RETURN OLD;
    END IF;
    PERFORM pg_notify('city_prefs_changes', json_build_object('user_id', NEW.user_id, 'city_id', NEW.city_id)::text);
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS user_city_prefs_notify ON user_city_prefs;
CREATE TRIGGER user_city_prefs_notify
    AFTER INSERT OR UPDATE OR DELETE ON user_city_prefs
    FOR EACH ROW EXECUTE FUNCTION notify_city_pref_change();

CREATE OR REPLACE FUNCTION notify_catalog_change() RETURNS trigger AS $$
BEGIN
    PERFORM pg_notify('cities_catalog_changes', json_build_object('city_id', NEW.id)::text);
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS cities_notify ON cities;
CREATE TRIGGER cities_notify
    AFTER INSERT OR UPDATE ON cities
    FOR EACH ROW EXECUTE FUNCTION notify_catalog_change();

-- Table publique (partage d'annonce) : exposée sans auth en LECTURE côté API, équivalent
-- `allow read: if true` / `allow write: if request.auth != null` des règles Firestore actuelles
-- (écriture par n'importe quel utilisateur authentifié, PAS réservée au propriétaire du deal —
-- vérifié dans firestore.rules, pas une supposition). `deal_id`/`user_id` de la première version
-- de ce schéma retirées : `createSharedDeal` (firestoreService.js) écrit `doc(db, 'shared_deals',
-- deal.id)` — l'id du document EST l'id du deal, jamais un id de partage séparé — et ne stocke
-- aucun `user_id` dans le document (write ouvert à tout utilisateur authentifié).
CREATE TABLE IF NOT EXISTS shared_deals (
    id          TEXT PRIMARY KEY,   -- = id du deal (guitar_deals.id), pas un id de partage séparé
    snapshot    JSONB NOT NULL,     -- payload exact écrit par createSharedDeal, opaque ici
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

ALTER TABLE shared_deals DROP COLUMN IF EXISTS deal_id;
ALTER TABLE shared_deals DROP COLUMN IF EXISTS user_id;

-- Chantier C-0 (tableau de bord de coût) : une ligne par appel LLM, backend ET chat, pour
-- connaître les tokens par modèle et par action. Écrite en best-effort (un échec d'insertion ne
-- bloque jamais une analyse ni un message de chat). `deal_id` sans FK : les scripts d'audit et de
-- rejeu touchent aussi des annonces supprimées depuis. `thoughts_tokens` = raisonnement, facturé
-- comme de la sortie mais compté à part par les fournisseurs. `cached_tokens` est INCLUS dans
-- `input_tokens` (même convention que Gemini `promptTokenCount` et OpenAI `prompt_tokens`).
CREATE TABLE IF NOT EXISTS llm_usage (
    id               BIGSERIAL PRIMARY KEY,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    source           TEXT NOT NULL,            -- 'backend' | 'chat'
    provider         TEXT NOT NULL,            -- 'gemini' | 'tokenrouter' | 'ollama' | ...
    model            TEXT NOT NULL,
    action           TEXT NOT NULL,            -- ex. 't1_gatekeeper', 't2_analyst', 'chat_turn'
    deal_id          TEXT,
    user_ref         TEXT,                     -- uid (chat) ou e-mail (bot), pour filtrer par utilisateur
    images           INTEGER NOT NULL DEFAULT 0,
    input_tokens     INTEGER NOT NULL DEFAULT 0,
    cached_tokens    INTEGER NOT NULL DEFAULT 0,
    output_tokens    INTEGER NOT NULL DEFAULT 0,
    thoughts_tokens  INTEGER NOT NULL DEFAULT 0,
    latency_ms       INTEGER,
    ok               BOOLEAN NOT NULL DEFAULT TRUE
);
CREATE INDEX IF NOT EXISTS llm_usage_created_idx ON llm_usage (created_at);
CREATE INDEX IF NOT EXISTS llm_usage_model_action_idx ON llm_usage (model, action, created_at);
-- 2026-09-28/29 : les ÉCHECS sont enregistrés aussi (`ok=false`) — jusque-là seul le chemin de succès
-- écrivait une ligne, ce qui rendait `ok` toujours vrai et le taux d'échec invisible. `error_type` :
-- 'timeout' | 'connection' | 'model_unavailable' | 'http' | 'json' | 'no_key' | 'other' (voir
-- llm_usage.classify_error ; 'model_unavailable' = modèle retiré/introuvable, à ne pas confondre avec une panne).
-- Les tokens d'un appel qui a répondu mais dont le JSON était invalide sont conservés : ils ont été
-- facturés. Fournisseur local (Dell/Ollama) étiqueté `local`.
ALTER TABLE llm_usage ADD COLUMN IF NOT EXISTS error_type TEXT;
-- 2026-11-01 : tokens ÉCRITS dans le cache de prompt (Anthropic, facturés 1,25 × ou 2 × l'entrée), inclus dans input_tokens.
ALTER TABLE llm_usage ADD COLUMN IF NOT EXISTS cache_write_tokens INTEGER NOT NULL DEFAULT 0;

-- ============================================================================================
-- Base de connaissances « univers des guitares » (2026-09-28) — voir docs/management/plans/
-- STRATEGIE_IA.md §3. Une fiche par entité : marque, sous-marque, série de modèles, usine.
-- Deux familles de colonnes, qui ne se mélangent JAMAIS :
--   * colonnes IMPORTÉES (name, description, parent_id, countries, active_from/to, aliases de
--     source 'wikidata'/'wikipedia', raw) : réécrites à chaque import ;
--   * colonnes CURÉES par l'utilisateur (tier, hunt_notes, made_by, curated, aliases de source
--     'manual') : l'import ne les touche jamais. C'est là qu'entre la connaissance de lutherie.
-- `kb_version` : numéro de la version de la base qui a créé ou modifié la fiche en dernier ;
-- chaque version est tracée dans `guitar_knowledge_versions` pour rejouer les tests de
-- non-régression du Portier (§3.6 de la stratégie) avant de l'utiliser en prod.
-- ============================================================================================
CREATE TABLE IF NOT EXISTS guitar_knowledge (
    id              TEXT PRIMARY KEY,          -- 'wd:Q844871' | 'manual:<slug>'
    kind            TEXT NOT NULL,             -- 'company' | 'brand' | 'line' | 'factory'
    name            TEXT NOT NULL,
    description     TEXT,
    parent_id       TEXT,                      -- maison mère, ou fabricant pour une série
    countries       TEXT[],
    active_from     SMALLINT,
    active_to       SMALLINT,
    relevance       TEXT NOT NULL DEFAULT 'unknown',  -- 'guitars' | 'accessories' | 'unknown'
    tier            TEXT,                      -- CURÉ : 'entry' | 'mid' | 'high' | 'boutique'
    hunt_notes      TEXT,                      -- CURÉ : séries recherchées, pièges, repères
    made_by         TEXT[],                    -- CURÉ : ids des usines (ex. Matsumoku)
    curated         BOOLEAN NOT NULL DEFAULT false,
    source          TEXT NOT NULL,             -- 'wikidata' | 'manual'
    wikidata_qid    TEXT,
    wikipedia_url   TEXT,
    raw             JSONB,
    kb_version      INTEGER NOT NULL,
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS guitar_knowledge_parent_idx ON guitar_knowledge (parent_id);

CREATE TABLE IF NOT EXISTS guitar_knowledge_alias (
    alias_norm      TEXT NOT NULL,             -- minuscules, sans accents ni ponctuation
    knowledge_id    TEXT NOT NULL REFERENCES guitar_knowledge(id) ON DELETE CASCADE,
    alias           TEXT NOT NULL,
    source          TEXT NOT NULL,             -- 'wikidata' | 'wikipedia' | 'manual'
    PRIMARY KEY (alias_norm, knowledge_id)
);
CREATE INDEX IF NOT EXISTS guitar_knowledge_alias_norm_idx ON guitar_knowledge_alias (alias_norm);

CREATE TABLE IF NOT EXISTS guitar_knowledge_versions (
    version         INTEGER PRIMARY KEY,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    source          TEXT NOT NULL,
    notes           TEXT,
    counts          JSONB,
    validated       BOOLEAN NOT NULL DEFAULT false   -- vrai après le rejeu de non-régression
);

-- Sources d'une fiche (2026-09-30) : PLUSIEURS par fiche (page Wikipédia dans chaque langue, entité
-- Wikidata, site de collectionneur, page du fabricant...). Sert à la traçabilité (d'où vient ce qu'on
-- injecte), à l'attribution des licences (CC BY-SA de Wikipédia) et au niveau de confiance (« sourcé » =
-- au moins 2 sources indépendantes concordantes). Jamais injectées dans le prompt du Portier.
-- Même règle que les alias : `origin='import'` est réécrit à chaque import, `origin='manual'` (ajouté à la
-- main) n'est JAMAIS touché.
CREATE TABLE IF NOT EXISTS guitar_knowledge_source (
    id              BIGSERIAL PRIMARY KEY,
    knowledge_id    TEXT NOT NULL REFERENCES guitar_knowledge(id) ON DELETE CASCADE,
    url             TEXT NOT NULL,
    kind            TEXT NOT NULL,             -- 'wikidata' | 'wikipedia' | 'wikipedia_list' | 'collector' | 'manufacturer' | 'forum' | 'other'
    title           TEXT,
    publisher       TEXT,                      -- site ou auteur (ex. 'Wikipédia', nom du site de collectionneur)
    lang            TEXT,
    license         TEXT,                      -- 'CC0' | 'CC BY-SA 4.0' | 'copyright' (citation courte seulement) | NULL
    excerpt         TEXT,                      -- courte citation qui appuie la fiche (jamais l'article entier)
    origin          TEXT NOT NULL DEFAULT 'manual',   -- 'import' (réécrit) | 'manual' (jamais touché)
    retrieved_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (knowledge_id, url)
);
CREATE INDEX IF NOT EXISTS guitar_knowledge_source_kid_idx ON guitar_knowledge_source (knowledge_id);

-- Niveau de confiance d'une fiche AJOUTÉE À LA MAIN (2026-09-30), calculé par seed_guitar_knowledge.py d'après
-- ses sources : 'sourced' = au moins 2 éditeurs (sites) distincts ; 'single_source' = un seul → conservée mais
-- JAMAIS injectée dans le prompt (une fiche fausse est pire que pas de fiche). NULL = fiche de l'import
-- Wikidata/Wikipédia ou fiche écrite à la main par l'utilisateur : injectable. Colonne CURÉE : l'import n'y touche pas.
ALTER TABLE guitar_knowledge ADD COLUMN IF NOT EXISTS confidence TEXT;

-- Surcharge CURÉE de la pertinence (2026-09-30) : l'import réécrit `relevance` d'après les descriptions
-- Wikidata, ce qui classe à tort en « accessories » une marque d'amplis qui a AUSSI fait des guitares (Vox,
-- Supro). `relevance_override` ('guitars' | 'accessories' | 'unknown') prime sur `relevance` à la recherche et
-- dans la carte des trous ; l'import n'y touche JAMAIS. À poser via seed_guitar_knowledge.py (entrée « patch »
-- avec au moins 2 sources), pas à la main.
ALTER TABLE guitar_knowledge ADD COLUMN IF NOT EXISTS relevance_override TEXT;

-- ============================================================================================
-- Fiches techniques de restauration (2026-10-15) : MÊME base que les marques (une fiche = une ligne
-- `guitar_knowledge` de kind 'fiche', id 'fiche:<slug>'), pour partager alias, sources et calcul de
-- confiance sans dupliquer le code. Deux protections, voir guitar_knowledge.py (BRAND_KINDS) :
--   * toute lecture ne voit que les types qu'elle demande (liste blanche) : le Portier ne lit JAMAIS
--     une fiche technique ;
--   * une fiche prend kb_version = 0 et ne crée AUCUNE ligne de `guitar_knowledge_versions` (sinon une
--     version « validée » pourrait faire entrer au Portier une amorce de marques non rejouée) ; son
--     historique est dans git et dans `revision` / `content_hash`.
-- Les colonnes propres aux fiches sont dans une table satellite pour ne pas élargir celle des marques.
-- ============================================================================================
CREATE TABLE IF NOT EXISTS guitar_knowledge_fiche (
    knowledge_id    TEXT PRIMARY KEY REFERENCES guitar_knowledge(id) ON DELETE CASCADE,
    body_md         TEXT NOT NULL,
    categorie       TEXT NOT NULL,             -- evaluation|reglage|manche|structurel|finition|electronique|quincaillerie|lutherie-base|autre (RESTORATION_CATEGORIES)
    difficulte      SMALLINT,
    duree           TEXT,
    statut          TEXT NOT NULL DEFAULT 'brouillon',   -- 'brouillon' | 'en_revision' | 'validee'
    revision        DATE,
    content_hash    TEXT NOT NULL              -- saute les fiches inchangées au rechargement
);

-- `guitar_knowledge_link` (relation marque/série → fiche, créée le 2026-10-15) RETIRÉE le 2026-10-30 : jamais lue ni écrite
-- (aucune fiche ne déclarait de marque concernée). Idempotent ; la table est vide.
DROP TABLE IF EXISTS guitar_knowledge_link;

-- Lien entre une étape du plan de restauration et sa fiche technique (slug sans le préfixe 'fiche:').
-- Pas de clé étrangère : une fiche retirée de la base ne doit pas bloquer l'étape ; l'API valide le slug
-- à l'écriture et l'interface ignore un slug devenu inconnu.
ALTER TABLE restoration_plan_items ADD COLUMN IF NOT EXISTS fiche_slug TEXT;

-- Porte de qualité des fiches (2026-10-14) : relecture HUMAINE d'une fiche. Colonnes CURÉES (l'import ne les touche
-- jamais). `review_status` : NULL (non relue) | 'approved' | 'rejected'. `reviewed_digest` = empreinte du contenu au moment
-- de la relecture (nom, description, années, parent, type) : si un réimport change la fiche, l'approbation ne vaut plus
-- (voir `guitar_knowledge.py::review_state`). Posées par `backend/scripts/knowledge_review_apply.py`.
ALTER TABLE guitar_knowledge ADD COLUMN IF NOT EXISTS review_status TEXT;
ALTER TABLE guitar_knowledge ADD COLUMN IF NOT EXISTS review_note TEXT;
ALTER TABLE guitar_knowledge ADD COLUMN IF NOT EXISTS reviewed_digest TEXT;
ALTER TABLE guitar_knowledge ADD COLUMN IF NOT EXISTS reviewed_at TIMESTAMPTZ;

-- ============================================================================================
-- Leaf Hunter (2026-11-22, phase 2) : annonces de Nissan Leaf d'occasion. Tables DÉDIÉES, aucune colonne ajoutée aux
-- tables guitares (voir docs/management/plans/LEAF_HUNTER_PLAN.md §1 : option B). Ajouts idempotents uniquement ;
-- retour arrière = DROP des 4 tables. Aucune donnée réelle dans le dépôt (public) : seulement ce schéma.
-- ============================================================================================
-- `vehicle_deals` : fait GLOBAL sur l'annonce (comme `guitar_deals`) ; qui la voit et ce que l'utilisateur en pense
-- vivent dans `user_vehicle_matches` / `user_vehicle_state`. `id` = `leaf_<source>_<id source>`. `status` (fait
-- GLOBAL) : 'active' | 'sold' — jamais « rejetée » : ce que les filtres d'UN utilisateur écartent est propre à lui
-- (`user_vehicle_matches.withdrawn`), sinon les réglages d'un utilisateur retireraient l'annonce des autres. Les champs dérivés par le code (scores, drapeaux, mentions) sont dans `analysis` (JSONB).
CREATE TABLE IF NOT EXISTS vehicle_deals (
    id                TEXT PRIMARY KEY,
    source            TEXT NOT NULL,
    source_id         TEXT,
    link              TEXT,
    title             TEXT,
    description       TEXT,
    price             NUMERIC,
    original_price    NUMERIC,
    price_drop_amount NUMERIC,
    year              SMALLINT,
    trim              TEXT,
    km                INTEGER,
    battery_kwh_low   SMALLINT,
    battery_kwh_high  SMALLINT,
    battery_source    TEXT,
    soh_announced     NUMERIC,
    soh_evidence      TEXT,
    capacity_bars     SMALLINT,
    vin               TEXT,
    seller_type       TEXT,
    location          TEXT,
    latitude          DOUBLE PRECISION,
    longitude         DOUBLE PRECISION,
    distance_km       DOUBLE PRECISION,
    image_urls        JSONB,
    flags             JSONB,
    analysis          JSONB,
    verdict           TEXT,
    duplicate_of      TEXT,
    status            TEXT NOT NULL DEFAULT 'active',
    first_seen_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    sold_at           TIMESTAMPTZ,
    "timestamp"       TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_vehicle_deals_status ON vehicle_deals(status, price);
CREATE INDEX IF NOT EXISTS idx_vehicle_deals_vin ON vehicle_deals(vin) WHERE vin IS NOT NULL;

CREATE TABLE IF NOT EXISTS user_vehicle_matches (
    user_id     TEXT NOT NULL REFERENCES users(uid) ON DELETE CASCADE,
    deal_id     TEXT NOT NULL REFERENCES vehicle_deals(id) ON DELETE CASCADE,
    matched_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, deal_id)
);
CREATE INDEX IF NOT EXISTS idx_user_vehicle_matches_user ON user_vehicle_matches(user_id, matched_at DESC);
-- `withdrawn` : l'annonce, déjà liée à cet utilisateur, ne passe PLUS ses filtres/règles (prix hors budget, mot
-- « accident », SOH sous le seuil...). Posé par SON passage, levé quand un passage la retient de nouveau.
ALTER TABLE user_vehicle_matches ADD COLUMN IF NOT EXISTS withdrawn BOOLEAN NOT NULL DEFAULT false;

-- Préférences PERSONNELLES (absence de ligne = ni favori, ni rejeté, sans note).
CREATE TABLE IF NOT EXISTS user_vehicle_state (
    user_id      TEXT NOT NULL REFERENCES users(uid) ON DELETE CASCADE,
    deal_id      TEXT NOT NULL REFERENCES vehicle_deals(id) ON DELETE CASCADE,
    is_favorite  BOOLEAN NOT NULL DEFAULT false,
    is_rejected  BOOLEAN NOT NULL DEFAULT false,
    notes        TEXT,
    checklist    JSONB,
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, deal_id)
);

-- Un point par changement de prix constaté (le premier prix vu inclus).
CREATE TABLE IF NOT EXISTS vehicle_price_history (
    id       BIGSERIAL PRIMARY KEY,
    deal_id  TEXT NOT NULL REFERENCES vehicle_deals(id) ON DELETE CASCADE,
    price    NUMERIC NOT NULL,
    seen_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_vehicle_price_history_deal ON vehicle_price_history(deal_id, seen_at);

-- Temps réel : canal DÉDIÉ `vehicle_changes` (le canal `deal_changes` des guitares reste intact).
CREATE OR REPLACE FUNCTION notify_vehicle_change() RETURNS trigger AS $$
BEGIN
    PERFORM pg_notify('vehicle_changes', json_build_object('id', COALESCE(NEW.deal_id, OLD.deal_id))::text);
    RETURN COALESCE(NEW, OLD);
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION notify_vehicle_deal_change() RETURNS trigger AS $$
BEGIN
    -- Une annonce simplement REVUE (seul `last_seen_at` change) ne notifie pas : sinon chaque passage ferait
    -- rafraîchir tous les clients connectés pour rien.
    IF TG_OP = 'UPDATE' AND (to_jsonb(NEW) - 'last_seen_at') = (to_jsonb(OLD) - 'last_seen_at') THEN
        RETURN NEW;
    END IF;
    PERFORM pg_notify('vehicle_changes', json_build_object('id', COALESCE(NEW.id, OLD.id))::text);
    RETURN COALESCE(NEW, OLD);
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS vehicle_deals_notify ON vehicle_deals;
CREATE TRIGGER vehicle_deals_notify AFTER INSERT OR UPDATE OR DELETE ON vehicle_deals
    FOR EACH ROW EXECUTE FUNCTION notify_vehicle_deal_change();
DROP TRIGGER IF EXISTS user_vehicle_matches_notify ON user_vehicle_matches;
CREATE TRIGGER user_vehicle_matches_notify AFTER INSERT OR UPDATE OR DELETE ON user_vehicle_matches
    FOR EACH ROW EXECUTE FUNCTION notify_vehicle_change();
DROP TRIGGER IF EXISTS user_vehicle_state_notify ON user_vehicle_state;
CREATE TRIGGER user_vehicle_state_notify AFTER INSERT OR UPDATE ON user_vehicle_state
    FOR EACH ROW EXECUTE FUNCTION notify_vehicle_change();
