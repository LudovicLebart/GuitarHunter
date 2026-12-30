"""Réglages de Leaf Hunter : lit `leaf_settings.json` une seule fois, au démarrage. Aucun seuil, barème, texte à reconnaître ou délai de la
note, des exclusions et de la vérification des ventes n'est écrit dans le code : le fichier JSON est la seule source (consigne utilisateur,
2026-12-30). Un fichier absent ou cassé LÈVE au démarrage : une note calculée avec des réglages devinés serait pire que pas de note."""
import json
import os
import re
from functools import lru_cache
from typing import Any, Dict, Iterable, Optional

PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "leaf_settings.json")


def load(path: str = PATH) -> Dict[str, Any]:
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


SETTINGS: Dict[str, Any] = load()


@lru_cache(maxsize=512)
def rx(pattern: str) -> "re.Pattern[str]":
    return re.compile(pattern)


def first_match(patterns: Iterable[str], text: str) -> Optional["re.Match[str]"]:
    """Première expression (dans l'ordre du fichier) trouvée dans `text`, ou None."""
    for p in patterns:
        m = rx(p).search(text)
        if m:
            return m
    return None


def by_kwh(table: Dict[str, Any], kwh: Optional[int]) -> Any:
    """Lecture d'une table du JSON dont les clés sont des capacités (« 24 », « 30 », « 40 ») ; None si inconnue."""
    return table.get(str(kwh)) if kwh is not None else None
