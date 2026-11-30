"use client";

import { useCallback, useEffect, useState } from "react";
import {
  AlertTriangle,
  ArrowRight,
  CalendarClock,
  CalendarX2,
  Check,
  Info,
  LoaderCircle,
  MailSearch,
  RotateCcw,
  X,
} from "lucide-react";
import { agentApi, ScheduleChange } from "@/lib/agent-api";

const POLL_MS = 120_000;

function formatSlot(iso: string | null | undefined) {
  if (!iso) return "";
  return new Date(iso).toLocaleString("fr-FR", {
    weekday: "short",
    day: "numeric",
    month: "short",
    hour: "2-digit",
    minute: "2-digit",
  });
}

function describe(change: ScheduleChange) {
  const { before, after } = change;
  if (change.change_type === "cancellation") return `${change.course_name} — ${formatSlot(change.course_start)}`;
  if (before && after && before.start_at !== after.start_at)
    return `${change.course_name} : ${formatSlot(before.start_at)} → ${formatSlot(after.start_at)}`;
  if (before && after && before.location !== after.location)
    return `${change.course_name} : ${before.location || "?"} → ${after.location || "?"}`;
  return `${change.course_name}${change.course_start ? ` — ${formatSlot(change.course_start)}` : ""}`;
}

type Props = {
  onOpenPlanning: () => void;
  onPlanningChanged?: () => void;
};

/** Notifications des changements de cours détectés dans les emails. */
export function ScheduleChangeNotifications({ onOpenPlanning, onPlanningChanged }: Props) {
  const [changes, setChanges] = useState<ScheduleChange[]>([]);
  const [busy, setBusy] = useState<number | "scan" | null>(null);
  const [message, setMessage] = useState<string | null>(null);

  const load = useCallback(() => {
    agentApi
      .scheduleChanges(true)
      .then((rows) =>
        // Les cas ignorés/dejà à jour ne méritent pas de notification
        setChanges(rows.filter((c) => ["applied", "needs_confirmation", "failed", "superseded"].includes(c.status)))
      )
      .catch(() => setChanges([]));
  }, []);

  useEffect(() => {
    load();
    const timer = setInterval(load, POLL_MS);
    return () => clearInterval(timer);
  }, [load]);

  async function run(id: number | "scan", action: () => Promise<unknown>, done: string, planningChanged = false) {
    setBusy(id);
    setMessage(null);
    try {
      await action();
      setMessage(done);
      if (planningChanged) onPlanningChanged?.();
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "Action impossible.");
    } finally {
      setBusy(null);
      load();
    }
  }

  async function scan() {
    setBusy("scan");
    setMessage(null);
    try {
      const result = await agentApi.scanScheduleChanges();
      const applied = result.by_status.applied ?? 0;
      const pending = result.by_status.needs_confirmation ?? 0;
      setMessage(
        result.skipped
          ? result.message ?? "Planning vide."
          : result.errors.length
          ? `Analyse interrompue : ${result.errors[0]}`
          : `${result.emails_examined} nouvel(s) email(s) reçu(s) analysé(s) : ${applied} changement(s) appliqué(s), ${pending} à confirmer.`
      );
      if (applied) onPlanningChanged?.();
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "Analyse impossible.");
    } finally {
      setBusy(null);
      load();
    }
  }

  return (
    <section className="rounded-2xl border border-slate-200 bg-white p-4 shadow-sm">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex items-center gap-2">
          <CalendarClock size={18} className="text-indigo-600" />
          <h2 className="text-sm font-bold text-slate-800">Changements de cours reçus par email</h2>
          {changes.length > 0 && (
            <span className="rounded-full bg-rose-100 px-2 py-0.5 text-[11px] font-bold text-rose-700">
              {changes.length}
            </span>
          )}
        </div>
        <button
          type="button"
          onClick={() => void scan()}
          disabled={busy !== null}
          className="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 px-2.5 py-1.5 text-xs font-semibold text-slate-600 hover:bg-slate-50 disabled:opacity-50"
        >
          {busy === "scan" ? <LoaderCircle size={14} className="animate-spin" /> : <MailSearch size={14} />}
          Vérifier les nouveaux emails
        </button>
      </div>

      {message && <p className="mt-2 text-xs text-slate-600">{message}</p>}

      {changes.length === 0 ? (
        <p className="mt-2 text-xs text-slate-400">Aucun nouveau changement détecté.</p>
      ) : (
        <ul className="mt-3 space-y-2">
          {changes.map((change) => {
            const pending = change.status === "needs_confirmation";
            const failed = change.status === "failed";
            const Icon = change.change_type === "cancellation" ? CalendarX2 : pending || failed ? AlertTriangle : Info;
            return (
              <li
                key={change.id}
                className={`rounded-xl border px-3 py-2.5 text-sm ${
                  pending ? "border-amber-200 bg-amber-50" : failed ? "border-red-200 bg-red-50" : "border-indigo-100 bg-indigo-50/60"
                }`}
              >
                <div className="flex items-start gap-2">
                  <Icon size={16} className={pending ? "mt-0.5 text-amber-600" : failed ? "mt-0.5 text-red-600" : "mt-0.5 text-indigo-600"} />
                  <div className="min-w-0 flex-1">
                    <p className="font-semibold text-slate-800">
                      {change.label} · <span className="font-normal">{describe(change)}</span>
                    </p>
                    <p className="mt-0.5 text-xs text-slate-500">
                      {change.status_label} — email « {change.email_subject} » ({change.email_from})
                    </p>
                    {change.evidence && <p className="mt-1 text-xs italic text-slate-600">« {change.evidence} »</p>}
                    {(pending || failed) && <p className="mt-1 text-xs text-amber-800">{change.explanation}</p>}
                    {(pending || failed) && change.new_slot && (
                      <p className="mt-1 text-xs text-slate-700">
                        Nouveau créneau : {formatSlot(change.new_slot.start_at)}
                        {change.new_slot.location ? ` · ${change.new_slot.location}` : ""}
                      </p>
                    )}
                    {(pending || failed) && change.candidates.length > 1 && (
                      <p className="mt-1 text-xs text-slate-600">Plusieurs cours possibles : choisis celui à modifier.</p>
                    )}
                    <div className="mt-2 flex flex-wrap gap-2">
                      {(pending || failed) && change.candidates.length > 1 &&
                        change.candidates.map((candidate) => (
                          <button
                            key={candidate.id}
                            type="button"
                            disabled={busy !== null}
                            onClick={() =>
                              void run(change.id, () => agentApi.applyScheduleChange(change.id, candidate.id), "Changement appliqué au planning.", true)
                            }
                            className="inline-flex items-center gap-1 rounded-lg bg-indigo-600 px-2.5 py-1 text-xs font-semibold text-white hover:bg-indigo-700 disabled:opacity-50"
                          >
                            <Check size={13} /> Appliquer sur {candidate.title} ({formatSlot(candidate.start_at)})
                          </button>
                        ))}
                      {(pending || failed) && change.candidates.length <= 1 && (change.candidates.length === 1 || change.new_slot) && (
                        <button
                          type="button"
                          disabled={busy !== null}
                          onClick={() =>
                            void run(
                              change.id,
                              () => agentApi.applyScheduleChange(change.id, change.candidates[0]?.id),
                              change.candidates.length ? "Changement appliqué au planning." : "Nouveau créneau ajouté au planning.",
                              true
                            )
                          }
                          className="inline-flex items-center gap-1 rounded-lg bg-indigo-600 px-2.5 py-1 text-xs font-semibold text-white hover:bg-indigo-700 disabled:opacity-50"
                        >
                          <Check size={13} /> {change.candidates.length ? "Appliquer" : "Appliquer (ajouter au planning)"}
                        </button>
                      )}
                      {pending && (
                        <button
                          type="button"
                          disabled={busy !== null}
                          onClick={() => void run(change.id, () => agentApi.dismissScheduleChange(change.id), "Changement ignoré.")}
                          className="inline-flex items-center gap-1 rounded-lg border border-slate-300 bg-white px-2.5 py-1 text-xs font-semibold text-slate-600 hover:bg-slate-50 disabled:opacity-50"
                        >
                          <X size={13} /> Ignorer
                        </button>
                      )}
                      {change.status === "applied" && (
                        <button
                          type="button"
                          disabled={busy !== null}
                          onClick={() => void run(change.id, () => agentApi.revertScheduleChange(change.id), "Modification annulée, cours restauré.", true)}
                          className="inline-flex items-center gap-1 rounded-lg border border-slate-300 bg-white px-2.5 py-1 text-xs font-semibold text-slate-600 hover:bg-slate-50 disabled:opacity-50"
                        >
                          <RotateCcw size={13} /> Annuler la modification
                        </button>
                      )}
                      {!pending && (
                        <button
                          type="button"
                          disabled={busy !== null}
                          onClick={() => void run(change.id, () => agentApi.markScheduleChangesSeen([change.id]), "")}
                          className="inline-flex items-center gap-1 rounded-lg border border-slate-300 bg-white px-2.5 py-1 text-xs font-semibold text-slate-600 hover:bg-slate-50 disabled:opacity-50"
                        >
                          <Check size={13} /> Vu
                        </button>
                      )}
                      <button
                        type="button"
                        onClick={onOpenPlanning}
                        className="inline-flex items-center gap-1 rounded-lg px-2 py-1 text-xs font-semibold text-indigo-700 hover:underline"
                      >
                        Voir le planning <ArrowRight size={13} />
                      </button>
                    </div>
                  </div>
                </div>
              </li>
            );
          })}
        </ul>
      )}
    </section>
  );
}
