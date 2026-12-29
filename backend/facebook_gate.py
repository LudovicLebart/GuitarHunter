"""Rythme commun des visites à Facebook (2026-12-29) : un seul état pour TOUS les comptes, Leaf compris, parce que
Facebook voit une seule adresse (celle du serveur), pas des comptes séparés.

But : charger moins Facebook et s'arrêter quand il dit non. Ce module ne masque rien et ne contourne aucun blocage.
- une session Facebook à la fois (`acquire()` / `release()`), les autres attendent leur tour ;
- un délai minimal entre deux pages (`wait_turn()`) ;
- après un blocage (`report_block()`), les scans automatiques attendent `SCAN_PAUSE_S` et le nettoyage `CLEANUP_PAUSE_S` ;
- un compteur de pages par activité, écrit au journal au moment d'un blocage (sert à comprendre le suivant).
État en mémoire : remis à zéro à chaque redémarrage du bot. Aucune dépendance (ni Playwright, ni base)."""
import threading
import time
from collections import Counter, deque
from math import ceil

PAGE_INTERVAL_S = 10            # entre deux pages, toutes activités confondues
CLEANUP_INTERVAL_S = 20         # entre deux vérifications d'annonces en vente
# Volontairement plus court que l'intervalle des scans (30 min) : l'utilisateur a refusé une pause de plusieurs heures
# (2026-08-24, la réactivité prime). Empêche surtout les autres comptes, villes et Leaf d'insister juste après un blocage.
SCAN_PAUSE_S = 20 * 60
CLEANUP_PAUSE_S = 5 * 3600      # la vérification des vendues peut attendre (un peu moins que ses 6 h : un seul passage sauté)
TURN_TIMEOUT_S = 30 * 60        # attente maximale de son tour : une session figée doit se voir au journal, pas tout geler en silence
RECHECK_AFTER_S = 22 * 3600     # une annonce en vente est revérifiée environ une fois par jour (avant : toutes les 6 h)
CLEANUP_PASSES_PER_DAY = 4
CLEANUP_MAX_PER_PASS = 60


class FacebookGate:
    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._session = threading.Lock()
        self._state = threading.Lock()
        self._next_page_at = 0.0
        self._scan_block = self._cleanup_block = None
        self._pages = deque()          # (instant, activité) sur la dernière heure
        self._checked = {}             # url -> instant de la dernière vérification de disponibilité

    def acquire(self, timeout=None):
        """Tour exclusif sur Facebook ; False si `timeout` secondes passent. TOUJOURS demandé APRÈS le sémaphore des
        navigateurs, jamais avant : l'ordre inverse pourrait bloquer les deux."""
        return self._session.acquire(timeout=-1 if timeout is None else timeout)

    def release(self):
        self._session.release()

    def wait_turn(self, kind):
        """À appeler juste avant d'ouvrir une page Facebook : attend le délai minimal et compte la page."""
        with self._state:
            now = self._clock()
            start = max(now, self._next_page_at)
            self._next_page_at = start + PAGE_INTERVAL_S
            self._pages.append((start, kind))
            while self._pages and self._pages[0][0] < now - 3600:
                self._pages.popleft()
        if start > now:
            time.sleep(start - now)

    def pages_since(self, seconds):
        """Compteur {activité: pages} sur les `seconds` dernières secondes (une heure au plus)."""
        with self._state:
            limit = self._clock() - seconds
            return Counter(kind for at, kind in self._pages if at >= limit)

    def report_block(self, kind, logger):
        with self._state:
            self._scan_block = self._cleanup_block = self._clock()
        def text(counts):
            return f"{sum(counts.values())} ({', '.join(f'{k} {n}' for k, n in counts.most_common()) or '-'})"
        logger.warning(f"⛔ [Rythme Facebook] blocage pendant « {kind} ». Pages ouvertes, 10 dernières min : "
                       f"{text(self.pages_since(600))} ; dernière heure : {text(self.pages_since(3600))}.")

    def report_open(self):
        """Une recherche s'est chargée normalement : les scans reprennent (le nettoyage, lui, garde sa pause)."""
        with self._state:
            self._scan_block = None

    def _left(self, since, pause):
        return 0 if since is None else max(0, since + pause - self._clock())

    def scan_pause_left(self):
        with self._state:
            return self._left(self._scan_block, SCAN_PAUSE_S)

    def cleanup_pause_left(self):
        with self._state:
            return self._left(self._cleanup_block, CLEANUP_PAUSE_S)

    def pick_for_cleanup(self, listings):
        """Annonces à vérifier à ce passage : pas vues depuis environ un jour (par n'importe quel compte), les plus
        anciennes d'abord, un quart du total au plus (4 passages par jour) et jamais plus de `CLEANUP_MAX_PER_PASS`."""
        with self._state:
            now = self._clock()
            self._checked = {u: t for u, t in self._checked.items() if now - t < 3 * 86400}
            due = [i for i in listings if now - self._checked.get(i['url'], float('-inf')) >= RECHECK_AFTER_S]
            due.sort(key=lambda i: self._checked.get(i['url'], float('-inf')))
        return due[:min(CLEANUP_MAX_PER_PASS, ceil(len(listings) / CLEANUP_PASSES_PER_DAY))]

    def mark_checked(self, url):
        with self._state:
            self._checked[url] = self._clock()


FACEBOOK_GATE = FacebookGate()
