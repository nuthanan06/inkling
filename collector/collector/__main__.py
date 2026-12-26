"""Run the collector: `uv run python -m collector`. Configuration comes from the environment."""

from __future__ import annotations

import logging
import os
import sys

import uvicorn

from .app import create_app
from .config import Config, ConfigError
from .store import MemoryStore, Store


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        config = Config.from_env(os.environ)
    except ConfigError as error:
        print("collector: can't start, the configuration has problems:", file=sys.stderr)
        for problem in error.problems:
            print(f"  - {problem}", file=sys.stderr)
        sys.exit(2)

    store: Store
    if config.store == "postgres":
        assert config.database_url is not None  # from_env guarantees it
        from .postgres import PostgresStore

        store = PostgresStore(config.database_url)
    else:
        logging.getLogger("collector").warning("storing events in memory: they are lost when it stops")
        store = MemoryStore()
    server = uvicorn.Server(
        uvicorn.Config(
            create_app(config, store),
            host=config.host,
            port=config.port,
            # On SIGTERM uvicorn stops accepting connections, lets in-flight requests finish
            # (for at most this long), then runs the app's shutdown and exits.
            timeout_graceful_shutdown=config.shutdown_timeout,
            log_config=None,
            # Access logs would record every request line; the collector logs what it needs.
            access_log=False,
            server_header=False,
        )
    )
    server.run()


if __name__ == "__main__":
    main()
