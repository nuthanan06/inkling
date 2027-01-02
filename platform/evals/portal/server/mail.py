"""The mail provider's API."""

import json
import os
import urllib.request

MAX_RECIPIENTS = 50


def send_batch(template_id, recipients):
    """Send a template to at most 50 recipients. Returns how many the provider accepted."""
    if len(recipients) > MAX_RECIPIENTS:
        raise ValueError(f"The provider takes at most {MAX_RECIPIENTS} recipients at once.")
    reply = post("/v1/send", {"template": template_id, "to": [r["email"] for r in recipients]})
    return reply["accepted"]


def post(path, body):
    request = urllib.request.Request(
        os.environ["MAIL_URL"] + path,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {os.environ['MAIL_KEY']}"},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)
