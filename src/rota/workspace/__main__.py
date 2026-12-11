"""python -m rota.workspace: run the workspace server (ADR 0055).

rota workspace serve execs this with the [workspace] settings as arguments;
this process never reads the rota configuration file.
"""

import argparse
import asyncio
import sys
from collections.abc import Sequence
from pathlib import Path

from rota.workspace import app, auth, contract, server, state


def parse_args(argv: Sequence[str]) -> tuple[server.ServerConfig, app.AppConfig]:
    parser = argparse.ArgumentParser(prog="python -m rota.workspace")
    parser.add_argument("--address", required=True)
    parser.add_argument("--port", required=True, type=int)
    parser.add_argument("--host", required=True)
    parser.add_argument("--cert-file", required=True, type=Path)
    parser.add_argument("--key-file", required=True, type=Path)
    parser.add_argument("--allow-list", required=True, type=Path)
    parser.add_argument("--tmux", required=True, type=Path)
    parser.add_argument("--tmux-socket", required=True, type=Path)
    parser.add_argument("--relay-socket", required=True, type=Path)
    parser.add_argument("--state-dir", required=True, type=Path)
    args = parser.parse_args(argv)
    return (
        server.ServerConfig(
            address=args.address,
            port=args.port,
            host=args.host,
            cert_file=args.cert_file,
            key_file=args.key_file,
            allow_list=args.allow_list,
        ),
        app.AppConfig(
            tmux=args.tmux,
            tmux_socket=args.tmux_socket,
            relay_socket=args.relay_socket,
            state_dir=args.state_dir,
        ),
    )


def main(argv: Sequence[str] | None = None) -> int:
    server_config, app_config = parse_args(sys.argv[1:] if argv is None else argv)
    try:
        workspace_app, view = app.build(app_config)
        stop = asyncio.Event()
        asyncio.run(
            server.serve(
                server_config,
                app=workspace_app,
                background=(
                    lambda: contract.follow(
                        app_config.relay_socket,
                        view,
                        workspace_app.on_contract,
                        stop=stop,
                    ),
                    lambda: workspace_app.run(stop),
                ),
            )
        )
    except KeyboardInterrupt:
        return 0
    except _CONFIG_ERRORS as exc:
        sys.stderr.write(f"rota workspace: {exc}\n")
        return 64
    except BaseExceptionGroup as group:
        every = _leaves(group)
        leaves = [leaf for leaf in every if not isinstance(leaf, KeyboardInterrupt)]
        if every and not leaves:
            return 0
        first = leaves[0] if leaves else group
        sys.stderr.write(f"rota workspace: {first}\n")
        if leaves and all(isinstance(leaf, _CONFIG_ERRORS) for leaf in leaves):
            return 64
        return 70
    return 0


_CONFIG_ERRORS = (server.ServerConfigError, auth.AuthError, state.SaveError)


def _leaves(group: BaseExceptionGroup) -> list[BaseException]:
    leaves: list[BaseException] = []
    for exc in group.exceptions:
        if isinstance(exc, BaseExceptionGroup):
            leaves.extend(_leaves(exc))
        else:
            leaves.append(exc)
    return leaves


if __name__ == "__main__":
    sys.exit(main())
