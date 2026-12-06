import os
import sys
if sys.stdout.encoding.lower() != 'utf-8':
    sys.stdout.reconfigure(encoding='utf-8')
import sys
import time
import logging
import threading
import schedule

print("--- DÉMARRAGE DU SCRIPT MAIN.PY ---", flush=True)

from config import APP_ID_TARGET, USER_IDS_TARGET, FIREBASE_KEY_PATH, FIREBASE_STORAGE_BUCKET
from backend.database import DatabaseService
from backend.pg_db import init_pool as init_pg_pool, close_pool as close_pg_pool
from backend.bot import GuitarHunterBot
from backend.logging_config import setup_logging
from backend.services import TaskScheduler
from backend.log_retention import run_log_retention_job, run_pg_log_archive_job
import firebase_admin.auth as fb_auth

# --- Sémaphore global : limite le nombre de navigateurs Playwright simultanés ---
MAX_CONCURRENT_BROWSERS = int(os.getenv("MAX_CONCURRENT_BROWSERS", 3))
playwright_semaphore = threading.Semaphore(MAX_CONCURRENT_BROWSERS)

PAUSE_DURATION_SECONDS = 12 * 3600  # 12 heures
WATCHDOG_INTERVAL = 30              # Vérifie les threads toutes les 30s


def monitor_retries(bot):
    """Thread qui surveille et traite la file d'attente de réanalyse."""
    logger = logging.getLogger(__name__)
    logger.info("Thread de surveillance des réanalyses démarré.")
    while True:
        try:
            bot.process_retry_queue()
            time.sleep(5)
        except Exception as e:
            logger.error(f"Erreur dans le thread de réanalyse : {e}", exc_info=True)
            time.sleep(10)


def _trigger_stop_scan(scan_stop_event):
    """Active le scan_stop_event et le remet à zéro après 3 secondes dans un thread daemon."""
    logger = logging.getLogger(__name__)
    logger.info("⏹️ Commande STOP_SCAN reçue. Interruption du scan en cours...")
    scan_stop_event.set()
    def _reset():
        time.sleep(3)
        scan_stop_event.clear()
        logger.info("⏹️ scan_stop_event remis à zéro. Le bot peut relancer un scan.")
    threading.Thread(target=_reset, daemon=True).start()


def main_loop(bot, pg_handler, stop_event, start_event, scan_stop_event):
    logger = logging.getLogger(__name__)
    logger.info("--- Démarrage de la boucle principale ---")

    # Verrou + set protégé pour les commandes en cours d'exécution
    in_flight_lock = threading.Lock()
    in_flight_command_ids = set()

    # Démarrage du thread de surveillance des réanalyses
    threading.Thread(target=monitor_retries, args=(bot,), daemon=True).start()

    command_handlers = {
        'REFRESH': lambda _: bot.run_scan(),
        'CLEANUP': lambda _: bot.cleanup_sold_listings(),
        'REANALYZE_ALL': lambda _: bot.reanalyze_all_listings(),
        'SCAN_URL': lambda url: bot.scan_specific_url(url),
        # payload : chaîne simple (repli historique) ou dict {name, latitude, longitude,
        # region_hint} depuis la sélection explicite d'une suggestion côté frontend — voir
        # bot.py::add_city_auto().
        'ADD_CITY': lambda payload: bot.add_city_auto(payload),
        'ANALYZE_DEAL': lambda payload: bot.analyze_single_deal(payload),
        # Rattrapage Chantier G (2026-09-19) : voir bot.py::reevaluate_not_promoted.
        'REEVALUATE_NOT_PROMOTED': lambda _: bot.reevaluate_not_promoted(),
        'CLEAR_LOGS': lambda _: bot.clear_logs(),
        'STOP_BOT': lambda _: stop_event.set(),
        'STOP_SCAN': lambda _: _trigger_stop_scan(scan_stop_event),
        'START_BOT': lambda _: start_event.set(),
    }

    # Leaf Hunter (2026-11-22) : boucle de fond + commandes LEAF_*. Désactivé par défaut (double interrupteur :
    # LEAF_ENABLED côté serveur + leafConfig.enabled par utilisateur) ; toute erreur y est capturée.
    leaf_hunter = None
    try:
        from backend.leaf import config as leaf_config
        if leaf_config.server_enabled():
            from backend.leaf.hunter import LeafHunter
            from backend.leaf.repository import LeafRepository
            leaf_hunter = LeafHunter(LeafRepository(bot.repo.pool, bot.logger.getChild('leaf')), bot.repo.user_id,
                                     bot.logger.getChild('leaf'),
                                     browser_guard=getattr(bot, '_browser_semaphore', None),   # même plafond de navigateurs que les guitares
                                     stop_events=(stop_event, scan_stop_event), analyzer=getattr(bot, 'analyzer', None),
                                     photo_uploader=getattr(bot.repo, 'upload_images_to_storage', None))     # photos Facebook -> stockage (elles expirent)                # STOP_BOT / STOP_SCAN interrompent un scan Facebook
            command_handlers.update(leaf_hunter.command_handlers())
            # Boucle de fond DÉDIÉE (un fil par utilisateur, démarrée une seule fois même si le watchdog relance
            # main_loop) : un passage long ne bloque pas la boucle du bot, la fréquence se relit à chaud.
            leaf_hunter.ensure_background()     # sans stop_event : STOP_BOT (pause) ne doit pas tuer la boucle
            bot.logger.info("[Leaf] Module activé côté serveur (actif par utilisateur selon leafConfig.enabled).")
    except Exception as e:
        bot.logger.error(f"[Leaf] Initialisation impossible, module ignoré : {e}", exc_info=True)

    scheduler = None
    try:
        scheduler = TaskScheduler(
            scan_func=bot.run_scan,
            cleanup_func=bot.cleanup_sold_listings,
            initial_frequency=bot.config_manager.get_valid_scan_frequency(),
            purge_func=bot.purge_rejected_images,
            bot_logger=bot.logger,
        )
        # Le compteur de 6 h repart à zéro à chaque redémarrage/déploiement : sans ce passage
        # initial, le nettoyage pouvait ne jamais s'exécuter (2026-12-06). Déjà en thread, gardé par is_cleaning.
        bot.cleanup_sold_listings()
        while True:
            try:
                scheduler.run_pending()
                sync_result = bot.sync_and_apply_config()

                if sync_result:
                    for command in sync_result.commands:
                        bot.logger.info(f"Commande reçue : {command.type} (ID: {command.command_id})")

                        with in_flight_lock:
                            already_running = command.command_id in in_flight_command_ids
                        if already_running:
                            bot.logger.warning(f"Commande {command.type} (ID: {command.command_id}) déjà en cours. Ignorée.")
                            continue

                        handler = command_handlers.get(command.type)
                        if handler:
                            def execute_command_async(h, p, cid, ctype):
                                with in_flight_lock:
                                    in_flight_command_ids.add(cid)
                                try:
                                    h(p)
                                    if cid: bot.repo.mark_command_completed(cid)
                                except Exception as e:
                                    bot.logger.error(f"Erreur exécution asynchrone commande {ctype}: {e}", exc_info=True)
                                    if cid: bot.repo.mark_command_failed(cid, str(e))
                                finally:
                                    with in_flight_lock:
                                        in_flight_command_ids.discard(cid)

                            if command.type in ['REFRESH', 'REANALYZE_ALL', 'SCAN_URL', 'ADD_CITY', 'REEVALUATE_NOT_PROMOTED', 'LEAF_REFRESH', 'LEAF_CLEANUP', 'LEAF_ANALYZE', 'LEAF_REANALYZE']:
                                bot.logger.info(f"Lancement de la commande {command.type} dans un thread séparé...")
                                threading.Thread(
                                    target=execute_command_async,
                                    args=(handler, command.payload, command.command_id, command.type),
                                    daemon=True
                                ).start()
                            else:
                                # Exécution synchrone pour les commandes rapides/vitales
                                try:
                                    handler(command.payload)
                                    if command.command_id: bot.repo.mark_command_completed(command.command_id)
                                except Exception as e:
                                    bot.logger.error(f"Erreur exécution synchrone commande {command.type}: {e}", exc_info=True)
                                    if command.command_id: bot.repo.mark_command_failed(command.command_id, str(e))
                        else:
                            bot.logger.warning(f"Type de commande inconnu : {command.type}")
                            if command.command_id:
                                bot.repo.mark_command_failed(command.command_id, f"Type de commande inconnu : {command.type}")

                    if sync_result.new_scan_frequency is not None:
                        scheduler.update_scan_frequency(sync_result.new_scan_frequency)

                time.sleep(5)

                # Vérification de l'arrêt demandé
                if stop_event.is_set():
                    logger.info("⏸️ Commande STOP_BOT reçue. Mise en pause pour 12h max...")
                    bot.set_status('paused', task_name='paused')

                    waited = 0
                    wake_commands = []
                    POLL_INTERVAL = 5

                    while waited < PAUSE_DURATION_SECONDS:
                        if start_event.wait(timeout=POLL_INTERVAL):
                            logger.info("▶️ Commande START_BOT reçue. Reprise immédiate.")
                            break
                        waited += POLL_INTERVAL

                        try:
                            sync_result = bot.sync_and_apply_config()
                            if sync_result and sync_result.commands:
                                actionable = [c for c in sync_result.commands if c.type not in ('STOP_BOT', 'START_BOT')]
                                if actionable:
                                    logger.info(f"▶️ Commande reçue pendant la pause ({actionable[0].type}). Réveil du bot.")
                                    wake_commands = actionable
                                    break
                        except Exception as e:
                            logger.warning(f"Erreur sondage Firestore pendant la pause : {e}")
                    else:
                        logger.info("⏰ Pause de 12h écoulée. Reprise automatique.")

                    stop_event.clear()
                    start_event.clear()
                    bot.set_status('idle', task_name='paused')
                    logger.info("✅ Bot de retour en état idle.")

                    for command in wake_commands:
                        bot.logger.info(f"Traitement de la commande post-pause : {command.type} (ID: {command.command_id})")
                        handler = command_handlers.get(command.type)
                        if handler:
                            try:
                                handler(command.payload)
                                if command.command_id: bot.repo.mark_command_completed(command.command_id)
                            except Exception as e:
                                bot.logger.error(f"Erreur exécution commande post-pause {command.type}: {e}", exc_info=True)
                                if command.command_id: bot.repo.mark_command_failed(command.command_id, str(e))

            except Exception as e:
                logger.error(f"Erreur dans la boucle principale : {e}", exc_info=True)
                time.sleep(15)
    finally:
        logger.info("Arrêt de la boucle principale. Nettoyage...")
        if scheduler:
            scheduler.close()
        if pg_handler:
            pg_handler.close()


def _create_user_bot(pg_pool, storage_bucket, user_id):
    """Instancie un GuitarHunterBot + ses events pour un utilisateur donné.
    Retourne (bot, stop_event, start_event, scan_stop_event) ou lève une exception."""
    stop_event = threading.Event()
    start_event = threading.Event()
    scan_stop_event = threading.Event()

    bot = GuitarHunterBot(
        pg_pool,
        storage_bucket,
        is_offline=False,
        stop_event=stop_event,
        scan_stop_event=scan_stop_event,
        app_id=APP_ID_TARGET,
        user_id=user_id,
        browser_semaphore=playwright_semaphore,
    )
    return bot, stop_event, start_event, scan_stop_event


def _get_user_label(uid):
    """Retourne 'email (uid[:8])' pour les logs. Fallback sur uid[:8] si Firebase Auth échoue."""
    try:
        fb_user = fb_auth.get_user(uid)
        email = fb_user.email or uid[:8]
        return f"{email} ({uid[:8]})"
    except Exception:
        return uid[:8]


def discover_users(pg_pool):
    """Lit la table `users` Postgres pour trouver tous les UIDs enregistrés."""
    try:
        with pg_pool.connection() as conn:
            rows = conn.execute("SELECT uid FROM users").fetchall()
        return [row["uid"] for row in rows]
    except Exception as e:
        logging.getLogger(__name__).error(f"Erreur lors de la découverte des utilisateurs : {e}")
        return []


def start_user_bot(user_id, pg_pool, storage_bucket, user_contexts, offline_mode=False):
    """Initialise et démarre un bot pour un utilisateur s'il n'existe pas déjà."""
    if user_id in user_contexts:
        return False

    label = _get_user_label(user_id)
    logging.getLogger(__name__).info(f"🆕 Nouveau bot détecté pour {label}. Initialisation...")

    try:
        pg_handler = setup_logging(pg_pool, user_id, offline_mode)
        bot, stop_event, start_event, scan_stop_event = _create_user_bot(pg_pool, storage_bucket, user_id)

        t = threading.Thread(
            target=main_loop,
            args=(bot, pg_handler, stop_event, start_event, scan_stop_event),
            daemon=True,
            name=f"bot-{label}"
        )
        user_contexts[user_id] = {
            "thread": t,
            "bot": bot,
            "stop_event": stop_event,
            "start_event": start_event,
            "scan_stop_event": scan_stop_event,
            "pg_handler": pg_handler,
        }
        t.start()
        print(f"✅ Bot démarré pour {label}", flush=True)
        return True
    except Exception as e:
        print(f"❌ Impossible de démarrer le bot pour {label}: {e}", flush=True)
        return False


def main():
    """Point d'entrée principal de l'application."""
    print("DEBUG: Initialisation Firebase (Auth + Storage)...", flush=True)
    db_service = DatabaseService(FIREBASE_KEY_PATH, FIREBASE_STORAGE_BUCKET)
    offline_mode = db_service.offline_mode

    if offline_mode:
        print("Le bot est en mode hors ligne. Sortie.", flush=True)
        sys.exit(1)

    print("DEBUG: Initialisation du pool Postgres...", flush=True)
    pg_pool = init_pg_pool()
    print("Pool Postgres initialisé.", flush=True)

    print(f"🎸 MAX_CONCURRENT_BROWSERS = {MAX_CONCURRENT_BROWSERS}", flush=True)

    # Dictionnaire : user_id -> { thread, bot, stop_event, start_event, scan_stop_event, pg_handler }
    user_contexts = {}

    # Amorce : utilisateurs déjà présents dans Postgres + ceux forcés par config
    discovered_uids = discover_users(pg_pool)
    all_target_uids = list(set(USER_IDS_TARGET + discovered_uids))

    for user_id in all_target_uids:
        start_user_bot(user_id, pg_pool, db_service.bucket, user_contexts, offline_mode)

    print(f"✅ {len(user_contexts)} bot(s) actif(s). Watchdog et Découverte dynamique activés.", flush=True)

    # Job global (singleton) : rétention de l'archive de logs locale (backend/logging_config.py,
    # dossier logs/) — compresse >30j, supprime >1 an. Ne dépend pas de Postgres.
    schedule.every().day.at("03:15").do(run_log_retention_job).tag('log_retention')

    # Job global (singleton) : fenêtre glissante de la table Postgres `logs` — déplace >30j vers
    # `logs_archive` (interrogeable en SQL), purge l'archive >12 mois. Décalé de 5 min du job
    # de fichiers ci-dessus pour ne pas chevaucher.
    schedule.every().day.at("03:20").do(run_pg_log_archive_job, pg_pool).tag('pg_log_archive')

    try:
        # Boucle de surveillance (watchdog) + Découverte dynamique
        while True:
            time.sleep(WATCHDOG_INTERVAL)
            try:
                schedule.run_pending()
            except Exception as e:
                logging.getLogger(__name__).error(f"Erreur dans schedule.run_pending() (watchdog) : {e}", exc_info=True)

            # 1. Découverte de nouveaux utilisateurs (depuis Postgres)
            current_uids = discover_users(pg_pool)

            # 2. Suppression des bots obsolètes
            for uid in list(user_contexts.keys()):
                if uid not in current_uids and uid not in USER_IDS_TARGET:
                    label = _get_user_label(uid)
                    logging.getLogger(__name__).info(f"🗑️ Utilisateur {label} retiré de Postgres. Nettoyage du bot...")
                    ctx = user_contexts.pop(uid)
                    ctx["stop_event"].set()
                    try:
                        from backend.leaf.hunter import stop_background as stop_leaf_background
                        stop_leaf_background(uid)      # plus de passage Leaf ni de notification pour un utilisateur retiré
                    except Exception:
                        pass
                    if ctx.get("pg_handler"):
                        ctx["pg_handler"].close()

            # 3. Lancement des nouveaux bots
            for uid in current_uids:
                if uid not in user_contexts:
                    start_user_bot(uid, pg_pool, db_service.bucket, user_contexts, offline_mode)

            # 4. Watchdog : redémarre les threads morts
            for user_id, ctx in list(user_contexts.items()):
                t = ctx["thread"]
                if not t.is_alive():
                    label = _get_user_label(user_id)
                    logging.getLogger(__name__).critical(
                        f"⚠️ Thread bot-{label} est mort ! Tentative de redémarrage..."
                    )
                    try:
                        new_handler = setup_logging(pg_pool, user_id, offline_mode)
                        new_bot, new_stop, new_start, new_scan_stop = _create_user_bot(pg_pool, db_service.bucket, user_id)

                        new_t = threading.Thread(
                            target=main_loop,
                            args=(new_bot, new_handler, new_stop, new_start, new_scan_stop),
                            daemon=True,
                            name=f"bot-{label}"
                        )
                        ctx.update({
                            "thread": new_t,
                            "bot": new_bot,
                            "stop_event": new_stop,
                            "start_event": new_start,
                            "scan_stop_event": new_scan_stop,
                            "pg_handler": new_handler,
                        })
                        new_t.start()
                        logging.getLogger(__name__).info(f"✅ Bot pour {label} redémarré avec un nouveau handler.")
                    except Exception as e:
                        logging.getLogger(__name__).error(
                            f"❌ Redémarrage échoué pour {label}: {e}", exc_info=True
                        )

    except KeyboardInterrupt:
        logging.getLogger(__name__).info("Interruption clavier reçue. Arrêt du bot.")
    finally:
        for ctx in user_contexts.values():
            if ctx.get("pg_handler"):
                ctx["pg_handler"].close()
        close_pg_pool()
        sys.exit(0)


if __name__ == "__main__":
    main()
