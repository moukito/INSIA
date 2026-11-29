import { processNewMailboxEmails } from "@/lib/email-auto-processor";
import {
  authenticateRequest,
  authorizeMailboxUser,
} from "@/lib/supabase-server";

export async function POST(request: Request) {
  const auth = await authenticateRequest(request);
  if (!auth.ok) return auth.response;

  const mailboxAccessError = authorizeMailboxUser(auth.user);
  if (mailboxAccessError) return mailboxAccessError;

  try {
    const result = await processNewMailboxEmails(auth.client, auth.user.id);
    return Response.json(result);
  } catch (error) {
    console.error(
      "Automatic email processing failed:",
      error instanceof Error ? error.message : "Erreur inconnue"
    );
    return Response.json(
      {
        error:
          error instanceof Error
            ? error.message
            : "Le traitement automatique des emails a échoué.",
      },
      { status: 500 }
    );
  }
}
