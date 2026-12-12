"""Compte les écritures SQL faites par une tâche de fond.

Les tâches planifiées (`app/jobs.py`) annonçaient leur évènement temps réel à chaque
passage, qu'elles aient changé quelque chose ou non : `new-vff` publiait ainsi
`request.updated` chaque minute, et chaque onglet ouvert relisait le tableau de bord
pour rien. Ce module dit si un passage a réellement écrit en base, sans demander à
chaque service de le déclarer lui-même.

Le compteur vit dans une variable de contexte : les tâches asyncio créées pendant le
passage en héritent, et deux tâches qui tournent en même temps ne se mélangent pas.
Les tables de simple journalisation (traces d'exécution, observations de file, caches)
ne comptent pas : y écrire ne change rien de ce que l'interface affiche.
"""

import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from sqlalchemy import event

_counter: ContextVar[list[int] | None] = ContextVar("watchdeck_write_counter", default=None)

#: Écritures de suivi interne : elles n'appellent aucun rafraîchissement de l'interface.
IGNORED_TABLES = frozenset(
    {
        "job_run_logs",
        "diagnostic_events",
        "search_cache",
        "tracker_favicons",
        "sonarr_queue_observations",
        "radarr_queue_observations",
        "login_attempts",
        "playback_ip_locations",
    }
)

_WRITE = re.compile(r"^\s*(?:INSERT\s+INTO|UPDATE|DELETE\s+FROM)\s+\"?(\w+)", re.IGNORECASE)
_CTE_WRITE = re.compile(r"\b(?:INSERT\s+INTO|UPDATE|DELETE\s+FROM)\s+\"?(\w+)", re.IGNORECASE)


def statement_writes(statement: str) -> bool:
    """Vrai si l'instruction modifie une table qui compte pour l'interface."""
    match = _WRITE.match(statement)
    if match is None and statement.lstrip()[:4].upper() == "WITH":
        match = _CTE_WRITE.search(statement)
    return bool(match) and match.group(1).lower() not in IGNORED_TABLES


def _before_cursor_execute(conn, cursor, statement, parameters, context, executemany) -> None:
    counter = _counter.get()
    if counter is not None and statement_writes(statement):
        counter[0] += 1


def install(engine) -> None:
    """Branche le compteur sur un moteur (asynchrone ou non)."""
    target = getattr(engine, "sync_engine", engine)
    if not event.contains(target, "before_cursor_execute", _before_cursor_execute):
        event.listen(target, "before_cursor_execute", _before_cursor_execute)


@contextmanager
def track_writes() -> Iterator[list[int]]:
    """`with track_writes() as writes:` puis `writes[0]` = nombre d'écritures comptées."""
    counter = [0]
    token = _counter.set(counter)
    try:
        yield counter
    finally:
        _counter.reset(token)
