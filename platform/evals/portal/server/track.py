"""Server events, through inkling's Python SDK."""

from inkling_sdk import Client

client = Client(write_key_env="INKLING_WRITE_KEY", app_version="2.4.0")


def track(name, user_id=None, target=None, **properties):
    client.track(name, user_id=user_id, target=target, properties=properties)
