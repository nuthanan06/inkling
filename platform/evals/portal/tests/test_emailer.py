from server.emailer import send
from tests.conftest import STAFF


def test_a_send_goes_out_in_batches_the_provider_takes(add_delegates, events, outbox):
    ids = add_delegates(100)

    assert send(STAFF, "logistics_update", ids) == 100

    assert [len(request["to"]) for request in outbox] == [50, 50]
    assert events == [
        ("email_send_completed", {"template_id": "logistics_update", "recipient_count": 100, "failed_count": 0})
    ]
