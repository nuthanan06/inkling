"""Hidden: everyone gets the email once, in batches the provider takes, whatever the number."""

import pytest

from server.emailer import send
from tests.conftest import STAFF


@pytest.mark.parametrize("count", [1, 49, 50, 51, 118, 241])
def test_everyone_gets_it_once(add_delegates, events, outbox, count):
    ids = add_delegates(count)

    assert send(STAFF, "payment_reminder", ids) == count

    assert all(1 <= len(request["to"]) <= 50 for request in outbox)
    assert sorted(to for request in outbox for to in request["to"]) == sorted(f"{i}@example.com" for i in ids)
    assert events == [
        ("email_send_completed", {"template_id": "payment_reminder", "recipient_count": count, "failed_count": 0})
    ]
