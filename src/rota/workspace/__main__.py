"""python -m rota.workspace: run the workspace server (ADR 0055).

rota workspace serve execs this with the [workspace] settings as arguments;
this process never reads the rota configuration file.
"""

import argparse
import asyncio
import sys
from collections.abc import Sequence
from pathlib import Path

from rota.workspace import auth, server


def parse_args(argv: Sequence[str]) -> server.ServerConfig:
    parser = argparse.ArgumentParser(prog="python -m rota.workspace")
    parser.add_argument("--address", required=True)
    parser.add_argument("--port", required=True, type=int)
    parser.add_argument("--host", required=True)
    parser.add_argument("--cert-file", required=True, type=Path)
    parser.add_argument("--key-file", required=True, type=Path)
    parser.add_argument("--allow-list", required=True, type=Path)
    args = parser.parse_args(argv)
    return server.ServerConfig(
        address=args.address,
        port=args.port,
        host=args.host,
        cert_file=args.cert_file,
        key_file=args.key_file,
        allow_list=args.allow_list,
    )


def main(argv: Sequence[str] | None = None) -> int:
    config = parse_args(sys.argv[1:] if argv is None else argv)
    try:
        asyncio.run(server.serve(config))
    except KeyboardInterrupt:
        return 0
    except (server.ServerConfigError, auth.AuthError) as exc:
        sys.stderr.write(f"rota workspace: {exc}\n")
        return 64
    return 0


if __name__ == "__main__":
    sys.exit(main())
