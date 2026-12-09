"""python -m rota.workspace: run the workspace server (ADR 0055).

rota workspace serve execs this with the [workspace] settings as arguments;
this process never reads the rota configuration file.
"""

import sys
from collections.abc import Sequence

from rota.workspace import server


def parse_args(argv: Sequence[str]) -> server.ServerConfig:
    raise NotImplementedError


def main(argv: Sequence[str] | None = None) -> int:
    raise NotImplementedError


if __name__ == "__main__":
    sys.exit(main())
