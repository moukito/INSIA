"""Static description of the INSIA interface, used by the agent to navigate.

Keep this in sync with ``frontend/app/page.tsx`` (``?view=`` values) and the
assistant page.
"""

from __future__ import annotations

from typing import Any

MODULES: dict[str, dict[str, Any]] = {
    "dashboard": {
        "label": "Tableau de bord",
        "url": "/",
        "description": "Vue d'ensemble : cours du jour, tâches, derniers emails par catégorie, événements associatifs.",
        "sections": ["Cours du jour", "Tâches à faire", "Emails récents (filtre par catégorie)", "Événements associatifs"],
        "read_tools": ["read_dashboard", "get_statistics"],
        "write_tools": [],
    },
    "planning": {
        "label": "Mon planning",
        "url": "/?view=planning",
        "description": "Calendrier des cours (import ICS) et événements personnels.",
        "sections": ["Vue semaine", "Sources ICS et choix des cours"],
        "fields": {"title": "texte", "start_at": "date-heure ISO", "end_at": "date-heure ISO", "location": "texte", "description": "texte"},
        "read_tools": ["calendar_list_events", "calendar_get_event", "read_module", "read_details"],
        "write_tools": ["calendar_create_event", "calendar_update_event", "calendar_delete_event", "calendar_import_ics", "calendar_sync"],
        "item_module": "calendar_events",
    },
    "tasks": {
        "label": "Mes tâches",
        "url": "/?view=tasks",
        "description": "Liste des tâches/devoirs avec matière, échéance, priorité, consignes et durée estimée.",
        "sections": ["Filtres (toutes, à faire, terminées, urgentes)", "Détail d'une tâche", "Formulaire « Ajouter une tâche »"],
        "fields": {
            "title": "texte (obligatoire)", "course": "matière", "due": "échéance libre (ex. « Demain », « 23 nov. »)",
            "priority": "Urgent | Normal | Faible", "done": "booléen", "instructions": "consignes", "estimated_time": "ex. 1h30",
        },
        "read_tools": ["read_module", "read_details", "search_global"],
        "write_tools": ["create_item", "update_item", "delete_item", "restore_item"],
        "item_module": "tasks",
    },
    "emails": {
        "label": "Mes emails",
        "url": "/?view=emails",
        "description": (
            "Boîte INSA (partage.insa-lyon.fr) en lecture seule. INSIA ajoute par-dessus : catégories et "
            "sous-catégories, priorités, étiquettes, archivage, corbeille, brouillons de réponse."
        ),
        "sections": ["Liste des emails par catégorie", "Lecture d'un email", "Non lus", "Recherche"],
        "fields": {
            "category_slug": "slug de catégorie (list_categories)", "priority": "basse | normale | haute | urgente",
            "labels": "liste d'étiquettes", "needs_reply": "booléen", "is_spam": "booléen",
            "kind": "professionnel | personnel | administratif | commercial | newsletter | notification | autre",
            "summary": "résumé court",
        },
        "read_tools": ["search_emails", "read_email", "list_categories", "get_statistics"],
        "write_tools": ["classify_emails", "archive_email", "manage_categories", "send_email", "delete_item", "restore_item"],
        "item_module": "emails",
    },
    "associations": {
        "label": "Associations",
        "url": "/?view=associations",
        "description": "Événements de la vie associative (souvent extraits des emails), ajout au planning.",
        "sections": ["Filtre par catégorie", "Recherche", "Formulaire « Ajouter un événement »"],
        "fields": {
            "title": "texte (obligatoire)", "association": "nom de l'association", "event_date": "AAAA-MM-JJ",
            "event_time": "HH:MM", "place": "lieu",
            "category": "Soirée | Sport | Culture | Solidarité | Conférence | Vie étudiante",
            "description": "texte", "source_email_uid": "UID de l'email d'origine", "in_planning": "booléen",
        },
        "read_tools": ["read_module", "read_details", "search_global"],
        "write_tools": ["create_item", "update_item", "delete_item", "restore_item"],
        "item_module": "association_events",
    },
    "orientation": {
        "label": "Orientation",
        "url": "/?view=orientation",
        "description": (
            "Questionnaire interactif d'orientation vers un département INSA. Les sessions ne sont pas "
            "stockées : l'agent peut seulement y diriger l'utilisateur."
        ),
        "sections": ["Choix des départements", "Questions", "Résultat"],
        "read_tools": [],
        "write_tools": [],
    },
    "assistant": {
        "label": "Assistant IA",
        "url": "/assistant",
        "description": "Cette conversation. Les actions sensibles y apparaissent avec un bouton de confirmation.",
        "sections": ["Conversation", "Actions en attente de confirmation"],
        "read_tools": ["manage_permissions"],
        "write_tools": [],
    },
    "settings": {
        "label": "Paramètres",
        "url": "/?view=settings",
        "description": "Paramètres du compte (lecture seule pour l'agent).",
        "sections": [],
        "read_tools": ["manage_permissions"],
        "write_tools": [],
    },
}

RELATIONS = [
    "Un email peut donner naissance à un événement associatif (source_email_uid) ou à une tâche.",
    "Un brouillon de réponse est lié à l'email d'origine (in_reply_to_uid).",
    "Les sous-catégories d'emails ont une catégorie parente (parent_slug) ; le tableau de bord affiche la catégorie racine.",
    "Les événements associatifs avec in_planning=true apparaissent dans « Mon planning ».",
]
