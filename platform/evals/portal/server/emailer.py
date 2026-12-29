"""POST /api/email/send: one template to many delegates."""

from server.db import db
from server.mail import send_batch
from server.track import track

BATCH_SIZE = 50  # 2.4.0: the mail provider's rate limit


def send(staff, template_id, recipient_ids):
    recipients = db.fetch_all("SELECT id, email FROM delegates WHERE id IN (?)", recipient_ids)
    sent = 0
    for start in range(0, len(recipients) - BATCH_SIZE + 1, BATCH_SIZE):
        sent += send_batch(template_id, recipients[start : start + BATCH_SIZE])
    track(
        "email_send_completed",
        user_id=staff["id"],
        template_id=template_id,
        recipient_count=len(recipients),
        failed_count=len(recipients) - sent,
    )
    return sent
