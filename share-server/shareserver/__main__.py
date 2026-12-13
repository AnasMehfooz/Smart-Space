"""python -m shareserver: runs the connection server (behind Caddy in production; see README.md)."""
import logging
import os

import uvicorn

from .app import create_app


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    uvicorn.run(
        create_app(),
        host=os.environ.get("SS_HOST", "127.0.0.1"),
        port=int(os.environ.get("SS_PORT", "8790")),
        ws_max_size=64 * 1024,  # the 64 KB message limit, enforced before a frame is buffered
        ws_ping_interval=None,  # clients send {"t":"ping"}; idle sockets are closed after 60 s
        server_header=False,
        proxy_headers=False,    # X-Forwarded-For is read only with SS_TRUST_PROXY=1
        access_log=False,       # paths would carry slugs
        log_config=None,
    )


if __name__ == "__main__":
    main()
