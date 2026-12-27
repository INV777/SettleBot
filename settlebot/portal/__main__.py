"""Start a local loopback preview or one explicitly configured deployment."""
import argparse
import os

import uvicorn

from .server import create_site

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", default=8080, type=int)
    args = parser.parse_args()
    if args.host not in ("localhost", "127.0.0.1") and not os.getenv("PUBLIC_ORIGIN"):
        parser.error("Non-loopback serving requires PUBLIC_ORIGIN.")
    uvicorn.run(create_site(), host=args.host, port=args.port, access_log=False)
