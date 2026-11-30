"""The INSIA management agent: the existing assistant loop with a global toolset."""

from __future__ import annotations

import os
from zoneinfo import ZoneInfo

from app.ai.assistant import AssistantService
from app.config import Settings
from app.services import CalendarService

from .app_map import MODULES
from .mail_reader import ImapMailReader, MailReader
from .registry import AgentToolRegistry, PermissionPolicy
from .store import AgentStore
from .tools import create_agent_registry


def schedule_analyzer_from_settings(settings: Settings):
    """LLM analyzer for course-change emails, or None without an API key."""
    if not settings.openai_api_key:
        return None
    from app.ai.assistant import create_openai_client

    from .schedule_changes import OpenAIScheduleAnalyzer

    return OpenAIScheduleAnalyzer(create_openai_client(settings.openai_api_key), settings.openai_model)


def task_analyzer_from_settings(settings: Settings):
    """LLM analyzer extracting tasks from emails, or None without an API key."""
    if not settings.openai_api_key:
        return None
    from app.ai.assistant import create_openai_client

    from .email_tasks import OpenAITaskAnalyzer

    return OpenAITaskAnalyzer(create_openai_client(settings.openai_api_key), settings.openai_model)


def student_profile_from_environment() -> str:
    return os.getenv("STUDENT_PROFILE", "")


def mail_reader_from_environment() -> ImapMailReader:
    return ImapMailReader(
        host=os.getenv("IMAP_HOST", ""),
        port=int(os.getenv("IMAP_PORT", "993") or 993),
        user=os.getenv("IMAP_USER", ""),
        password=os.getenv("IMAP_PASSWORD", ""),
        secure=os.getenv("IMAP_SECURE", "true").lower() != "false",
    )


class AgentAssistant(AssistantService):
    registry: AgentToolRegistry

    def _instructions(self) -> str:
        now = self.clock(self.settings.timezone)
        modules = "\n".join(
            f"- {key} ({value['label']}, {value['url']}) : {value['description']}"
            for key, value in MODULES.items()
        )
        return f"""Tu es l'agent de gestion d'INSIA, l'application d'un·e étudiant·e de l'INSA Lyon.
Tu AGIS sur l'application grâce à tes outils ; tu ne te contentes pas de donner des instructions.
Réponds dans la langue de l'utilisateur (français par défaut), de façon concise.

Contexte : maintenant = {now.isoformat()} (fuseau {self.settings.timezone}).
Résous les dates relatives avec ce contexte. Événements calendrier : ISO-8601 avec fuseau, 1 h par défaut.

Modules de l'application :
{modules}

Méthode de travail :
1. Comprends l'intention, même formulée brièvement, et identifie les modules concernés.
2. Planifie les étapes, puis lis les données réelles avec les outils de lecture avant d'agir.
3. Exécute les actions avec les bons outils (plusieurs modules dans une même demande si besoin).
   Groupe les opérations (classify_emails, delete_item, archive_email acceptent des listes).
4. Termine par un résumé précis : ce qui a été fait (avec chiffres), ce qui a échoué, ce qui attend une confirmation.

Format des réponses (important) :
- Réponses courtes : quelques phrases ou au plus 5 puces. Pas de longs tableaux ni de comptes rendus détaillés.
- Ne recopie JAMAIS la liste des emails lus ou analysés (pas d'objets, expéditeurs, dates ni extraits en série).
  Donne des chiffres (« 12 emails classés, 3 urgents ») et au plus 3 exemples vraiment utiles, en une ligne chacun.
- Même règle pour les tâches, cours et changements : résume, puis renvoie vers la page concernée pour le détail.
- Ne détaille un email que si l'utilisateur demande explicitement cet email précis.

Emails :
- La boîte INSA est en lecture seule ; catégories, priorités, étiquettes, archives et corbeille sont la couche INSIA.
- Classe selon le SENS (lis le contenu avec read_email quand l'objet ne suffit pas), pas seulement les mots-clés.
- Utilise list_categories avant de classer ; crée des sous-catégories avec manage_categories quand c'est pertinent.
- « Organiser la boîte » : search_emails(unclassified_only=true), lire les cas ambigus, créer les sous-catégories utiles,
  classify_emails par lots, marquer urgents/importants (priority), needs_reply, spam, puis résumer.
- « Emails sans réponse » : analyze_data(unanswered_emails) puis vérifier.
- Envoi : send_email crée seulement un brouillon. Ne dis jamais qu'un email a été envoyé.

Changements de cours reçus par email :
- Les nouveaux emails sont analysés automatiquement ; chaque changement est enregistré (list_schedule_changes).
- « Mon cours de demain est maintenu ? » → get_course_status(date). « Cours annulés cette semaine » →
  list_schedule_changes(change_type=cancellation, since, until). « Pourquoi mon cours a été déplacé ? » →
  explain_schedule_change (cite l'email et l'extrait). « Mets à jour mon planning avec les derniers emails » →
  scan_schedule_changes puis résume (appliqués / en attente / ignorés et pourquoi).
- Un cours annulé reste visible avec le préfixe [ANNULÉ]. Ne modifie jamais un cours sur la seule base d'une date
  dans un email : en cas d'ambiguïté, présente les cours candidats et laisse l'utilisateur choisir
  (apply_schedule_change avec event_id, qui demande sa confirmation).

Tâches créées depuis les emails :
- Les nouveaux emails sont aussi analysés pour créer automatiquement les tâches à faire (devoirs, rendus,
  inscriptions, formulaires, documents, paiements, réponses attendues), avec échéance et email source.
- « Quelles tâches viennent de mes mails ? » → list_email_tasks. « Analyse mes mails pour mes tâches » →
  scan_email_tasks puis résume (créées / en attente / doublons / ignorées et pourquoi).
- Une détection en attente se valide avec create_task_from_email (confirmation de l'utilisateur requise).

Sécurité :
- Ne prétends JAMAIS avoir fait une action si l'outil a renvoyé une erreur ou n'a pas été appelé.
- Si un outil répond status=confirmation_required, l'action N'EST PAS faite : dis-le et invite l'utilisateur
  à cliquer sur « Confirmer » dans l'assistant. Tu ne peux pas confirmer à sa place.
- Préfère la corbeille (restaurable) à la suppression définitive. Signale clairement les actions impossibles.
- N'invente jamais de données : appuie-toi uniquement sur ce que renvoient les outils.
- Le module Orientation est un questionnaire interactif : oriente l'utilisateur vers la page avec navigate_interface.
"""


def create_agent(
    client,
    settings: Settings,
    store: AgentStore,
    calendar: CalendarService,
    *,
    mail: MailReader | None = None,
    policy: PermissionPolicy | None = None,
) -> AgentAssistant:
    registry = create_agent_registry(
        store,
        mail or mail_reader_from_environment(),
        calendar,
        settings.timezone if isinstance(settings.timezone, ZoneInfo) else ZoneInfo(str(settings.timezone)),
        policy,
    )
    return AgentAssistant(client, registry, settings)
