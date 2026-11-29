import { ImapFlow } from "imapflow";
import { classifyEmail, CATEGORIES, EmailCategory } from "@/lib/email-classifier";
import { proxyCalendarRequest } from "@/lib/calendar-proxy";
import type { EmailCategoryRow, EmailOverlayEntry } from "@/lib/agent-api";

export interface EmailListItem {
  id: number;
  subject: string;
  from: string;
  fromAddress: string;
  to: string;
  date: string | null;
  unread: boolean;
  category: EmailCategory;
  // Couche INSIA gérée par l'agent IA (la boîte réelle n'est pas modifiée)
  subCategory?: string | null;
  priority?: string;
  labels?: string[];
  needsReply?: boolean | null;
  isSpam?: boolean;
}

type Overlay = {
  categories: EmailCategoryRow[];
  emails: Record<string, EmailOverlayEntry>;
};

async function loadOverlay(): Promise<Overlay | null> {
  try {
    const response = await proxyCalendarRequest("/api/agent/emails/overlay");
    return response.ok ? ((await response.json()) as Overlay) : null;
  } catch {
    return null;
  }
}

function rootCategory(slug: string, categories: EmailCategoryRow[]): string {
  const bySlug = new Map(categories.map((c) => [c.slug, c]));
  let current = slug;
  for (let depth = 0; depth < 10; depth++) {
    const parent = bySlug.get(current)?.parent_slug;
    if (!parent) break;
    current = parent;
  }
  return current;
}

function applyOverlay(emails: EmailListItem[], overlay: Overlay | null): EmailListItem[] {
  if (!overlay) return emails;
  const names = new Map(overlay.categories.map((c) => [c.slug, c.name]));
  return emails.flatMap((email) => {
    const meta = overlay.emails[String(email.id)];
    if (!meta) return [email];
    if (meta.deleted_at || meta.status === "archived" || meta.status === "trash") return [];
    const root = meta.category_slug ? rootCategory(meta.category_slug, overlay.categories) : null;
    const category = root && root in CATEGORIES ? (root as EmailCategory) : email.category;
    return [{
      ...email,
      category,
      subCategory: meta.category_slug && meta.category_slug !== root ? names.get(meta.category_slug) ?? null : null,
      priority: meta.priority,
      labels: meta.labels,
      needsReply: meta.needs_reply,
      isSpam: meta.is_spam,
    }];
  });
}

export async function GET() {
  const client = new ImapFlow({
    host: process.env.IMAP_HOST!,
    port: Number(process.env.IMAP_PORT ?? 993),
    secure: true,
    auth: {
      user: process.env.IMAP_USER!,
      pass: process.env.IMAP_PASSWORD!,
    },
    logger: false,
  });

  try {
    await client.connect();
    const lock = await client.getMailboxLock("INBOX");

    try {
      const total =
        client.mailbox && typeof client.mailbox !== "boolean"
          ? client.mailbox.exists
          : 0;
      const unseen = (await client.search({ seen: false })) || [];
      const rawEmails: EmailListItem[] = [];

      if (total > 0) {
        // Récupérer les 50 derniers mails pour bien alimenter chaque catégorie
        const start = Math.max(1, total - 49);
        for await (const msg of client.fetch(`${start}:*`, {
          envelope: true,
          flags: true,
          uid: true,
        })) {
          const from = msg.envelope?.from?.[0];
          const to = msg.envelope?.to?.[0];
          const subject = msg.envelope?.subject ?? "(sans objet)";
          const fromName = from?.name || "";
          const fromAddress = from?.address || "";
          const category = classifyEmail(subject, fromName, fromAddress);

          rawEmails.push({
            id: msg.uid,
            subject,
            from: fromName || fromAddress || "Inconnu",
            fromAddress,
            to: to?.address || to?.name || "",
            date: msg.envelope?.date
              ? new Date(msg.envelope.date).toISOString()
              : null,
            unread: !msg.flags?.has("\\Seen"),
            category,
          });
        }
      }

      rawEmails.reverse(); // plus récent en premier
      // Catégories / archives / corbeille décidées dans INSIA (agent IA)
      const emails = applyOverlay(rawEmails, await loadOverlay());

      // Compteurs par catégorie
      const categoryCounts = {
        all: emails.length,
        stage: emails.filter((e) => e.category === "stage").length,
        departement: emails.filter((e) => e.category === "departement").length,
        association: emails.filter((e) => e.category === "association").length,
        urgence: emails.filter((e) => e.category === "urgence").length,
        cours: emails.filter((e) => e.category === "cours").length,
        autre: emails.filter((e) => e.category === "autre").length,
      };

      return Response.json({
        unreadCount: unseen.length,
        categoryCounts,
        emails,
      });
    } finally {
      lock.release();
    }
  } catch (error) {
    console.error("IMAP error:", error);
    return Response.json(
      { error: "Impossible de récupérer les emails." },
      { status: 500 }
    );
  } finally {
    await client.logout().catch(() => {});
  }
}
