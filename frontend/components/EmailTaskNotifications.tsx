"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { AlertTriangle, Check, ClipboardList, ListPlus, LoaderCircle, MailSearch, X } from "lucide-react";
import { agentApi, EmailTaskDetection } from "@/lib/agent-api";

const POLL_MS = 120_000;

function formatDue(iso: string | null) {
  if (!iso) return "sans échéance";
  return new Date(iso).toLocaleString("fr-FR", { weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
}

type Props = {
  onOpenTasks: () => void;
  onTasksChanged: () => void;
};

/** Notifications des tâches créées automatiquement à partir des emails. */
export function EmailTaskNotifications({ onOpenTasks, onTasksChanged }: Props) {
  const [items, setItems] = useState<EmailTaskDetection[]>([]);
  const [busy, setBusy] = useState<number | "scan" | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const knownCreated = useRef<Set<number>>(new Set());

  const load = useCallback(() => {
    agentApi
      .emailTasks(true)
      .then((rows) => {
        const visible = rows.filter((d) => d.status === "created" || d.status === "needs_confirmation" || d.status === "failed");
        // Une tâche a été créée en arrière-plan : on recharge la liste des tâches
        const created = visible.filter((d) => d.status === "created").map((d) => d.id);
        if (created.some((id) => !knownCreated.current.has(id))) {
          created.forEach((id) => knownCreated.current.add(id));
          onTasksChanged();
        }
        setItems(visible);
      })
      .catch(() => setItems([]));
  }, [onTasksChanged]);

  useEffect(() => {
    load();
    const timer = setInterval(load, POLL_MS);
    return () => clearInterval(timer);
  }, [load]);

  async function run(id: number | "scan", action: () => Promise<unknown>, done: string, changed = false) {
    setBusy(id);
    setMessage(null);
    try {
      await action();
      setMessage(done || null);
      if (changed) onTasksChanged();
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
      const result = await agentApi.scanEmailTasks();
      const created = result.by_status.created ?? 0;
      const pending = result.by_status.needs_confirmation ?? 0;
      setMessage(
        result.errors.length
          ? `Analyse interrompue : ${result.errors[0]}`
          : `${result.emails_examined} nouvel(s) email(s) reçu(s) analysé(s) : ${created} tâche(s) créée(s), ${pending} à confirmer.`
      );
      if (created) onTasksChanged();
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
          <ClipboardList size={18} className="text-emerald-600" />
          <h2 className="text-sm font-bold text-slate-800">Tâches détectées dans tes emails</h2>
          {items.length > 0 && (
            <span className="rounded-full bg-emerald-100 px-2 py-0.5 text-[11px] font-bold text-emerald-700">{items.length}</span>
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

      {items.length === 0 ? (
        <p className="mt-2 text-xs text-slate-400">Aucune nouvelle tâche détectée.</p>
      ) : (
        <ul className="mt-3 space-y-2">
          {items.map((item) => {
            const pending = item.status === "needs_confirmation";
            return (
              <li
                key={item.id}
                className={`rounded-xl border px-3 py-2.5 text-sm ${pending ? "border-amber-200 bg-amber-50" : "border-emerald-100 bg-emerald-50/60"}`}
              >
                <div className="flex items-start gap-2">
                  {pending ? <AlertTriangle size={16} className="mt-0.5 text-amber-600" /> : <ListPlus size={16} className="mt-0.5 text-emerald-600" />}
                  <div className="min-w-0 flex-1">
                    <p className="font-semibold text-slate-800">
                      {item.title} <span className="font-normal text-slate-500">· {item.label} · {formatDue(item.due_at)}</span>
                    </p>
                    <p className="mt-0.5 text-xs text-slate-500">
                      {item.status_label} — email « {item.email_subject} » ({item.email_from})
                    </p>
                    {item.evidence && <p className="mt-1 text-xs italic text-slate-600">« {item.evidence} »</p>}
                    {pending && <p className="mt-1 text-xs text-amber-800">{item.explanation}</p>}
                    <div className="mt-2 flex flex-wrap gap-2">
                      {pending && item.pending_action_id && (
                        <button
                          type="button"
                          disabled={busy !== null}
                          onClick={() => void run(item.id, () => agentApi.confirm(item.pending_action_id!), "Tâche ajoutée.", true)}
                          className="inline-flex items-center gap-1 rounded-lg bg-emerald-600 px-2.5 py-1 text-xs font-semibold text-white hover:bg-emerald-700 disabled:opacity-50"
                        >
                          <Check size={13} /> Créer la tâche
                        </button>
                      )}
                      {pending && (
                        <button
                          type="button"
                          disabled={busy !== null}
                          onClick={() => void run(item.id, () => agentApi.dismissEmailTask(item.id), "Ignoré.")}
                          className="inline-flex items-center gap-1 rounded-lg border border-slate-300 bg-white px-2.5 py-1 text-xs font-semibold text-slate-600 hover:bg-slate-50 disabled:opacity-50"
                        >
                          <X size={13} /> Ignorer
                        </button>
                      )}
                      {!pending && (
                        <button
                          type="button"
                          disabled={busy !== null}
                          onClick={() => void run(item.id, () => agentApi.markEmailTasksSeen([item.id]), "")}
                          className="inline-flex items-center gap-1 rounded-lg border border-slate-300 bg-white px-2.5 py-1 text-xs font-semibold text-slate-600 hover:bg-slate-50 disabled:opacity-50"
                        >
                          <Check size={13} /> Vu
                        </button>
                      )}
                      <button type="button" onClick={onOpenTasks} className="rounded-lg px-2 py-1 text-xs font-semibold text-emerald-700 hover:underline">
                        Voir mes tâches →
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
