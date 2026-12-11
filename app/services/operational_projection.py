"""Projection lisible du parcours demande -> *ARR -> Plex.

Les donnees historiques n'ont pas toutes une demande utilisateur. Cette projection
conserve donc l'origine reelle au lieu de fabriquer une etape "demande" pour les
medias decouverts dans *ARR ou deja presents dans Plex.
"""

from typing import Any

from ..serializers import format_datetime

ARR_SOURCES = {"arr", "arr_sync", "sonarr", "radarr", "manual_import"}
PLEX_SOURCES = {"plex", "plex_sync", "library"}
SEER_SOURCES = {"seer", "overseerr", "jellyseerr"}


def _value(value: Any) -> str:
    return value.value if hasattr(value, "value") else str(value or "")


def request_origin(source: str | None) -> dict[str, str]:
    normalized = (source or "").strip().lower()
    if normalized in ARR_SOURCES:
        return {"kind": "arr", "label": "Ajoute directement dans *ARR"}
    if normalized in PLEX_SOURCES:
        return {"kind": "plex", "label": "Deja present dans Plex"}
    if normalized in SEER_SOURCES:
        return {"kind": "request", "label": "Demande via Seerr"}
    return {"kind": "request", "label": "Demande utilisateur"}


def request_operational_projection(
    req: Any, *, availability: dict | None = None, queue_entry: dict | None = None
) -> dict[str, Any]:
    from .handling_problem import request_problems
    from .request_journey import request_journey

    origin = request_origin(getattr(req, "source", None))
    fulfillment = _value(getattr(req, "fulfillment_status", None)) or "not_submitted"
    error = getattr(req, "fulfillment_error", None)

    labels = {
        "not_submitted": "En attente d'approbation",
        "awaiting_submission": "En attente d'envoi vers *ARR",
        "submitted": "Transmis a *ARR",
        "queued": "En file de telechargement",
        "downloading": "Telechargement en cours",
        "importing": "Import *ARR en cours",
        "awaiting_plex": "Importe, en attente de Plex",
        "partially_available": "Partiellement disponible dans Plex",
        "completed": "Disponible dans Plex",
        "failed": "Traitement en erreur",
        "removed": "Retire de *ARR",
    }
    waiting_reasons = {
        "not_submitted": "La demande doit encore etre approuvee.",
        "awaiting_submission": "Aucune confirmation d'envoi vers Sonarr/Radarr n'a encore ete recue.",
        "submitted": "Le media est suivi par *ARR, mais aucune release n'est encore en file.",
        "queued": "Une release est en file et attend son demarrage.",
        "downloading": "Le client de telechargement n'a pas encore termine.",
        "importing": "Sonarr/Radarr est en train d'importer les fichiers termines.",
        "awaiting_plex": "L'import *ARR est termine; Plex doit encore indexer et confirmer le media.",
        "partially_available": "Une partie des episodes ou saisons est deja dans Plex.",
        "failed": error or "Une erreur technique bloque le parcours.",
        "removed": "Le media n'est plus suivi par *ARR.",
    }
    projection: dict[str, Any] = {
        "origin_kind": origin["kind"],
        "origin_label": origin["label"],
        "operational_status": fulfillment,
        "operational_status_label": labels.get(fulfillment, fulfillment),
        "waiting_reason": waiting_reasons.get(fulfillment),
        "workflow_timeline": request_workflow_timeline(req, origin=origin, fulfillment=fulfillment),
    }
    projection["journey"] = request_journey(req, projection, availability=availability, queue_entry=queue_entry)
    projection["problems"] = request_problems(req, projection["journey"])
    return projection


def request_workflow_timeline(
    req: Any, *, origin: dict[str, str] | None = None, fulfillment: str | None = None
) -> list[dict[str, Any]]:
    """Construit le parcours visible sans inventer les etapes anterieures a l'entree."""
    origin = origin or request_origin(getattr(req, "source", None))
    fulfillment = fulfillment or _value(getattr(req, "fulfillment_status", None)) or "not_submitted"

    if origin["kind"] == "plex":
        return [
            {
                "key": "completed",
                "label": "Deja present dans Plex",
                "state": "completed",
                "occurred_at": format_datetime(getattr(req, "available_at", None)),
            }
        ]

    steps: list[dict[str, Any]] = []
    if origin["kind"] == "request":
        steps.append(
            {
                "key": "requested",
                "label": origin["label"],
                "state": "completed",
                "occurred_at": format_datetime(getattr(req, "requested_at", None)),
            }
        )
        if getattr(req, "approved_at", None) is not None or fulfillment == "not_submitted":
            steps.append(
                {
                    "key": "approval",
                    "label": "Approbation de la demande",
                    "state": "completed" if getattr(req, "approved_at", None) else "current",
                    "occurred_at": format_datetime(getattr(req, "approved_at", None)),
                }
            )

    technical_steps = [
        ("awaiting_submission", "En attente d'envoi vers *ARR"),
        ("submitted", "Transmis a *ARR"),
        ("queued", "En file de telechargement"),
        ("downloading", "Telechargement en cours"),
        ("importing", "Import *ARR en cours"),
        ("awaiting_plex", "En attente d'indexation Plex"),
        ("partially_available", "Partiellement disponible dans Plex"),
        ("completed", "Disponible dans Plex"),
    ]
    start_key = "submitted" if origin["kind"] == "arr" else "awaiting_submission"
    start_index = next(i for i, (key, _) in enumerate(technical_steps) if key == start_key)
    visible_steps = technical_steps[start_index:]

    if fulfillment in {"failed", "removed"}:
        completed_until = "submitted" if getattr(req, "arr_processed_at", None) else None
        for key, label in visible_steps:
            if completed_until is None:
                break
            steps.append(
                {
                    "key": key,
                    "label": label,
                    "state": "completed",
                    "occurred_at": format_datetime(getattr(req, "arr_processed_at", None))
                    if key == "submitted"
                    else None,
                }
            )
            if key == completed_until:
                break
        steps.append(
            {
                "key": fulfillment,
                "label": "Traitement en erreur" if fulfillment == "failed" else "Retire de *ARR",
                "state": "error",
                "occurred_at": format_datetime(getattr(req, "fulfillment_updated_at", None)),
            }
        )
        return steps

    current_index = next(
        (i for i, (key, _) in enumerate(visible_steps) if key == fulfillment),
        -1,
    )
    for index, (key, label) in enumerate(visible_steps):
        occurred_at = None
        if key == "submitted":
            occurred_at = format_datetime(getattr(req, "arr_processed_at", None))
        elif key == "completed":
            occurred_at = format_datetime(getattr(req, "available_at", None))
        elif key == fulfillment:
            occurred_at = format_datetime(getattr(req, "fulfillment_updated_at", None))
        steps.append(
            {
                "key": key,
                "label": label,
                "state": (
                    "completed"
                    if current_index >= 0 and index < current_index
                    else "current"
                    if index == current_index
                    else "upcoming"
                ),
                "occurred_at": occurred_at,
            }
        )
    return steps


def build_media_history(
    vf_suggestions: list[Any], diagnostic_events: list[Any], issues: list[Any]
) -> list[dict[str, Any]]:
    """Evenements post-disponibilite d'un media, en historique ouvert (pas une pipeline).

    Contrairement a `request_workflow_timeline` (etapes fixes, une seule "actuelle"), ceci
    s'allonge dans le temps : upgrades VF, fichiers remplaces par *ARR, signalements. Les
    appelants passent des lignes deja chargees (aucune requete DB ici), pour rester coherent
    avec le reste de ce module -- voir app/services/media_detail.py pour les requetes.
    """
    events: list[dict[str, Any]] = []

    for suggestion in vf_suggestions:
        accepted_at = getattr(suggestion, "accepted_at", None)
        if accepted_at:
            events.append(
                {
                    "kind": "vf_upgrade",
                    "label": "Upgrade VF envoye a *ARR",
                    "state": "completed",
                    "occurred_at": format_datetime(accepted_at),
                }
            )
        completed_at = getattr(suggestion, "completed_at", None)
        failed_at = getattr(suggestion, "failed_at", None)
        if completed_at:
            events.append(
                {
                    "kind": "vf_upgrade",
                    "label": "VF verifiee",
                    "state": "completed",
                    "occurred_at": format_datetime(completed_at),
                }
            )
        elif failed_at:
            events.append(
                {
                    "kind": "vf_upgrade",
                    "label": "Verification VF echouee",
                    "state": "error",
                    "occurred_at": format_datetime(failed_at),
                }
            )

    # Le premier `availability_detected` par demande correspond a l'etape "Disponible dans
    # Plex" deja affichee dans la pipeline fixe -- seuls les suivants sont de vrais
    # remplacements (voir app/routers/webhook.py:154-169). `diagnostic_events` doit deja
    # etre trie par created_at croissant (requete appelante).
    seen_requests: set[int] = set()
    for event in diagnostic_events:
        action = getattr(event, "action", None)
        if action in ("relayed", "relay_failed"):
            # Relais du mandataire vers une instance suiveuse (voir arr_relay).
            events.append(
                {
                    "kind": "relay",
                    "label": getattr(event, "message", None)
                    or ("Relayé vers une suiveuse" if action == "relayed" else "Relais impossible"),
                    "state": "completed" if action == "relayed" else "error",
                    "occurred_at": format_datetime(getattr(event, "created_at", None)),
                }
            )
            continue
        request_id = getattr(event, "request_id", None)
        if request_id in seen_requests:
            events.append(
                {
                    "kind": "file_replaced",
                    "label": "Fichier mis a jour par *ARR",
                    "state": "completed",
                    "occurred_at": format_datetime(getattr(event, "created_at", None)),
                }
            )
        elif request_id is not None:
            seen_requests.add(request_id)

    for issue in issues:
        issue_type = getattr(issue, "issue_type", None) or "probleme"
        events.append(
            {
                "kind": "issue",
                "label": f"Signalement ouvert : {issue_type}",
                "state": "error",
                "occurred_at": format_datetime(getattr(issue, "created_at", None)),
            }
        )
        if getattr(issue, "status", None) == "closed":
            events.append(
                {
                    "kind": "issue",
                    "label": "Signalement resolu",
                    "state": "completed",
                    "occurred_at": format_datetime(getattr(issue, "updated_at", None)),
                }
            )

    events.sort(key=lambda event: event["occurred_at"] or "", reverse=True)
    return events


def plex_library_timeline(item: Any = None) -> list[dict[str, Any]]:
    """Parcours d'un media arrive dans Plex sans demande, a partir de ce qu'on sait.

    Rien n'est invente : on ne connait ni la demande ni le telechargement, mais on sait
    quand Plex l'a ajoute, s'il est suivi par *ARR et quand ses langues ont ete
    analysees. Sans ces faits, le parcours se reduit a son etat final -- c'est ce qui
    n'affichait qu'une etape.
    """
    steps: list[dict[str, Any]] = []
    if item is not None:
        if getattr(item, "added_at", None):
            steps.append(
                {
                    "key": "added_to_plex",
                    "label": "Ajoute a la bibliotheque Plex",
                    "state": "completed",
                    "occurred_at": format_datetime(item.added_at),
                }
            )
        if getattr(item, "arr_id", None):
            steps.append(
                {
                    "key": "tracked_by_arr",
                    "label": "Suivi par " + ("Radarr" if getattr(item, "media_type", None) == "movie" else "Sonarr"),
                    "state": "completed",
                    "occurred_at": None,
                }
            )
        if getattr(item, "vf_checked_at", None):
            steps.append(
                {
                    "key": "languages_checked",
                    "label": "Langues analysees",
                    "state": "completed",
                    "occurred_at": format_datetime(item.vf_checked_at),
                }
            )
        if getattr(item, "vf_available_at", None):
            steps.append(
                {
                    "key": "vf_available",
                    "label": "VF disponible",
                    "state": "completed",
                    "occurred_at": format_datetime(item.vf_available_at),
                }
            )
    steps.append(
        {
            "key": "completed",
            "label": "Disponible dans Plex",
            "state": "current" if steps else "completed",
            "occurred_at": None,
        }
    )
    return steps


def plex_library_projection(item: Any = None) -> dict[str, Any]:
    return {
        "origin_kind": "plex",
        "origin_label": "Deja present dans Plex",
        "operational_status": "completed",
        "operational_status_label": "Disponible dans Plex",
        "waiting_reason": None,
        "workflow_timeline": plex_library_timeline(item),
    }
