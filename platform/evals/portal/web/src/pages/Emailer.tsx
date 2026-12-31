import { track } from "@inkling/web";
import { api } from "../api";

export async function sendEmail(templateId: string, recipientIds: string[]) {
  track("email_send_started", { template_id: templateId, recipient_count: recipientIds.length });
  return api<{ sent: number }>("/api/email/send", {
    method: "POST",
    body: JSON.stringify({ template_id: templateId, recipient_ids: recipientIds }),
  });
}
