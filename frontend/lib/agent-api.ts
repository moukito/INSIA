export type PendingConfirmation = {
    id: string;
    tool: string;
    summary: string;
};

export type AgentNavigation = {
    url: string;
    label: string;
};

export type AgentTask = {
    id: number;
    title: string;
    course: string;
    due: string;
    priority: "Urgent" | "Normal" | "Faible";
    done: boolean;
    instructions: string;
    estimated_time: string;
};

export type EmailOverlayEntry = {
    category_slug: string | null;
    priority: string;
    labels: string[];
    status: "inbox" | "archived" | "trash";
    needs_reply: boolean | null;
    is_spam: boolean;
    kind: string | null;
    summary: string;
    deleted_at: string | null;
};

export type EmailCategoryRow = {
    slug: string;
    name: string;
    parent_slug: string | null;
    is_system: boolean;
};

export type AgentAssociationEvent = {
    id: number;
    title: string;
    association: string;
    event_date: string | null;
    event_time: string;
    place: string;
    category: string;
    description: string;
    source_email_uid: number | null;
    in_planning: boolean;
};

export type ScheduleChange = {
    id: number;
    change_type: string;
    label: string;
    status: "applied" | "needs_confirmation" | "ignored" | "already_up_to_date" | "superseded" | "reverted" | "dismissed" | "failed";
    status_label: string;
    course_name: string;
    course_start: string | null;
    email_subject: string;
    email_from: string;
    evidence: string;
    explanation: string;
    pending_action_id: string | null;
    candidates: { id: number; title: string; start_at: string; location: string }[];
    before: { title: string; start_at: string; end_at: string; location: string } | null;
    after: { title: string; start_at: string; end_at: string; location: string } | null;
    new_slot: { start_at: string; end_at: string | null; location: string } | null;
    seen_at: string | null;
};

export type EmailTaskDetection = {
    id: number;
    kind: string;
    label: string;
    status: "created" | "needs_confirmation" | "ignored" | "duplicate" | "dismissed" | "failed";
    status_label: string;
    title: string;
    due_at: string | null;
    email_subject: string;
    email_from: string;
    evidence: string;
    explanation: string;
    task_id: number | null;
    pending_action_id: string | null;
    seen_at: string | null;
};

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
    const response = await fetch(`/api/agent/${path}`, {
        ...init,
        headers: init.body ? {"Content-Type": "application/json"} : undefined,
    });
    if (response.status === 204) return undefined as T;
    const data = await response.json().catch(() => null);
    if (!response.ok) {
        const detail = data?.detail;
        throw new Error(
            typeof detail === "object" && detail?.message
                ? detail.message
                : typeof detail === "string"
                    ? detail
                    : data?.error ?? "Le service de l'agent est indisponible."
        );
    }
    return data as T;
}

export const agentApi = {
    pending: () => request<PendingConfirmation[]>("actions/pending"),
    confirm: (id: string) =>
        request<{ executed: boolean; summary: string; result: unknown }>(
            `actions/${id}/confirm`,
            {method: "POST", body: "{}"}
        ),
    cancel: (id: string) =>
        request<{ cancelled: boolean; summary: string }>(`actions/${id}/cancel`, {
            method: "POST",
            body: "{}",
        }),
    tasks: () => request<AgentTask[]>("tasks"),
    createTask: (task: Omit<AgentTask, "id">) =>
        request<AgentTask>("tasks", {method: "POST", body: JSON.stringify(task)}),
    updateTask: (id: number, values: Partial<AgentTask>) =>
        request<AgentTask>(`tasks/${id}`, {method: "PATCH", body: JSON.stringify(values)}),
    deleteTask: (id: number) => request<void>(`tasks/${id}`, {method: "DELETE"}),
    scheduleChanges: (unseen = true) =>
        request<ScheduleChange[]>(`schedule-changes?unseen=${unseen}`),
    markScheduleChangesSeen: (ids: number[]) =>
        request<{ marked: number }>("schedule-changes/seen", {method: "POST", body: JSON.stringify({ids})}),
    scanScheduleChanges: () =>
        request<{ emails_examined: number; changes_detected: number; by_status: Record<string, number>; errors: string[]; skipped?: boolean; message?: string }>(
            "schedule-changes/scan",
            {method: "POST", body: "{}"}
        ),
    applyScheduleChange: (id: number, eventId?: number) =>
        request<unknown>(`schedule-changes/${id}/apply`, {
            method: "POST",
            body: JSON.stringify(eventId ? {event_id: eventId} : {}),
        }),
    dismissScheduleChange: (id: number) =>
        request<unknown>(`schedule-changes/${id}/dismiss`, {method: "POST", body: "{}"}),
    revertScheduleChange: (id: number) =>
        request<unknown>(`schedule-changes/${id}/revert`, {method: "POST", body: "{}"}),
    emailTasks: (unseen = true) => request<EmailTaskDetection[]>(`email-tasks?unseen=${unseen}`),
    markEmailTasksSeen: (ids: number[]) =>
        request<{ marked: number }>("email-tasks/seen", {method: "POST", body: JSON.stringify({ids})}),
    scanEmailTasks: () =>
        request<{ emails_examined: number; tasks_detected: number; by_status: Record<string, number>; errors: string[] }>(
            "email-tasks/scan",
            {method: "POST", body: "{}"}
        ),
    dismissEmailTask: (id: number) =>
        request<unknown>(`email-tasks/${id}/dismiss`, {method: "POST", body: "{}"}),
    associationEvents: () => request<AgentAssociationEvent[]>("association-events"),
    createAssociationEvent: (event: Omit<AgentAssociationEvent, "id" | "in_planning" | "source_email_uid">) =>
        request<AgentAssociationEvent>("association-events", {
            method: "POST",
            body: JSON.stringify(event),
        }),
};
