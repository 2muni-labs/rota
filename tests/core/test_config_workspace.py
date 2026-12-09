"""The [workspace] table of ~/.rota/config (m-ws-server, technical design 4.15).

rota workspace serve reads it outside the sandbox and passes it to the server
as arguments; the server process never reads ~/.rota/config.
"""

from pathlib import Path

import pytest

from rota.config import ConfigError, WorkspaceConfig, config_path, load_config

ADDRESS = "100.101.102.103"
HOST = "mac.tail1234.ts.net"


def write(home: Path, body: str) -> None:
    path = config_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")


def table(**values: object) -> str:
    """A [workspace] table; None leaves a key out."""
    defaults: dict[str, object] = {
        "address": ADDRESS,
        "host": HOST,
        "cert_file": "/etc/rota/ws.crt",
        "key_file": "/etc/rota/ws.key",
    }
    defaults.update(values)
    lines = ["[workspace]"]
    for key, value in defaults.items():
        if value is None:
            continue
        if isinstance(value, str):
            lines.append(f'{key} = "{value}"')
        elif isinstance(value, bool):
            lines.append(f"{key} = {'true' if value else 'false'}")
        else:
            lines.append(f"{key} = {value}")
    return "\n".join(lines) + "\n"


def test_no_workspace_table_means_none(tmp_path: Path) -> None:
    # Passes with the stubs: load_config never reaches the stub without the table.
    write(tmp_path, "retention_days = 30\n")
    assert load_config(tmp_path).workspace is None


def test_no_config_file_means_none(tmp_path: Path) -> None:
    # Passes with the stubs, for the same reason.
    assert load_config(tmp_path).workspace is None


def test_the_full_table_loads(tmp_path: Path) -> None:
    write(
        tmp_path,
        table(port=9443, allow_list="/var/rota/devices.json"),
    )
    assert load_config(tmp_path).workspace == WorkspaceConfig(
        address=ADDRESS,
        host=HOST,
        port=9443,
        cert_file=Path("/etc/rota/ws.crt"),
        key_file=Path("/etc/rota/ws.key"),
        allow_list=Path("/var/rota/devices.json"),
    )


def test_defaults_for_port_and_allow_list(tmp_path: Path) -> None:
    write(tmp_path, table())
    ws = load_config(tmp_path).workspace
    assert ws is not None
    assert ws.port == 8443
    assert ws.allow_list == tmp_path / "workspace" / "devices.json"


def test_the_other_settings_still_load_with_the_table(tmp_path: Path) -> None:
    write(tmp_path, "retention_days = 9\n" + table())
    loaded = load_config(tmp_path)
    assert loaded.retention_days == 9
    assert loaded.workspace is not None


@pytest.mark.parametrize(
    ("given", "stored"),
    [
        ("100.64.0.1", "100.64.0.1"),
        ("100.127.255.254", "100.127.255.254"),
        ("fd7a:115c:a1e0::1", "fd7a:115c:a1e0::1"),
        ("FD7A:115C:A1E0:0:0:0:0:1", "fd7a:115c:a1e0::1"),
        ("fd7a:115c:a1e0:ffff::abcd", "fd7a:115c:a1e0:ffff::abcd"),
    ],
)
def test_tailscale_addresses_are_accepted_and_normalised(
    tmp_path: Path, given: str, stored: str
) -> None:
    write(tmp_path, table(address=given))
    ws = load_config(tmp_path).workspace
    assert ws is not None
    assert ws.address == stored


@pytest.mark.parametrize(
    "address",
    [
        "0.0.0.0",
        "::",
        "127.0.0.1",
        "::1",
        "192.168.1.10",
        "10.0.0.1",
        "100.63.255.255",
        "100.128.0.0",
        "fd7a:115c:a1e1::1",
        "fd7a:115c:a1e0::1%en0",
        "::ffff:100.64.0.1",
        "100.64.0.0/10",
        "localhost",
        "mac.tail1234.ts.net",
        " 100.64.0.1",
        "",
    ],
)
def test_other_addresses_are_refused(tmp_path: Path, address: str) -> None:
    write(tmp_path, table(address=address))
    with pytest.raises(ConfigError):
        load_config(tmp_path)


def test_a_non_string_address_is_refused(tmp_path: Path) -> None:
    write(tmp_path, table(address=1684300900))
    with pytest.raises(ConfigError):
        load_config(tmp_path)


@pytest.mark.parametrize(
    "host",
    [
        "mac.tail1234.ts.net",
        "a.b",
        "my-mac.example-net.ts.net",
        "x" * 63 + ".ts.net",
        ".".join(["a" * 63] * 3 + ["b" * 61]),  # 253 characters
    ],
)
def test_host_names_are_accepted(tmp_path: Path, host: str) -> None:
    write(tmp_path, table(host=host))
    ws = load_config(tmp_path).workspace
    assert ws is not None
    assert ws.host == host


@pytest.mark.parametrize(
    "host",
    [
        "",
        "mac",
        "Mac.tail1234.ts.net",
        "mac.tail1234.ts.net.",
        "mac..ts.net",
        ".mac.ts.net",
        "-mac.ts.net",
        "mac-.ts.net",
        "my_mac.ts.net",
        "mac.ts.net:8443",
        "mac ts.net",
        "x" * 64 + ".ts.net",
        ".".join(["a" * 63] * 3 + ["b" * 62]),  # 254 characters
        "mäc.ts.net",
        "https://mac.ts.net",
    ],
)
def test_bad_host_names_are_refused(tmp_path: Path, host: str) -> None:
    write(tmp_path, table(host=host))
    with pytest.raises(ConfigError):
        load_config(tmp_path)


@pytest.mark.parametrize("port", [1, 443, 8443, 65535])
def test_ports_in_range_are_accepted(tmp_path: Path, port: int) -> None:
    write(tmp_path, table(port=port))
    ws = load_config(tmp_path).workspace
    assert ws is not None
    assert ws.port == port


@pytest.mark.parametrize("port", [0, -1, 65536, '"8443"', "true", "8443.0"])
def test_bad_ports_are_refused(tmp_path: Path, port: object) -> None:
    write(tmp_path, table() + f"port = {port}\n")
    with pytest.raises(ConfigError):
        load_config(tmp_path)


@pytest.mark.parametrize("missing", ["address", "host", "cert_file", "key_file"])
def test_required_keys(tmp_path: Path, missing: str) -> None:
    write(tmp_path, table(**{missing: None}))
    with pytest.raises(ConfigError):
        load_config(tmp_path)


@pytest.mark.parametrize("key", ["cert_file", "key_file", "allow_list"])
@pytest.mark.parametrize("value", ["relative/ws.crt", "", "ws.crt"])
def test_paths_must_be_absolute(tmp_path: Path, key: str, value: str) -> None:
    write(tmp_path, table(**{key: value}))
    with pytest.raises(ConfigError):
        load_config(tmp_path)


@pytest.mark.parametrize("key", ["cert_file", "key_file", "allow_list"])
def test_paths_must_be_strings(tmp_path: Path, key: str) -> None:
    write(tmp_path, table(**{key: 5}))
    with pytest.raises(ConfigError):
        load_config(tmp_path)


def test_an_unknown_key_is_refused(tmp_path: Path) -> None:
    write(tmp_path, table(bind="100.64.0.1"))
    with pytest.raises(ConfigError):
        load_config(tmp_path)


def test_workspace_must_be_a_table(tmp_path: Path) -> None:
    write(tmp_path, 'workspace = "on"\n')
    with pytest.raises(ConfigError):
        load_config(tmp_path)


def test_errors_name_the_key_not_the_value(tmp_path: Path) -> None:
    secret_like = "/very/secret/place/ws.key"
    write(tmp_path, table(address="10.9.8.7", key_file=secret_like))
    with pytest.raises(ConfigError) as caught:
        load_config(tmp_path)
    assert "10.9.8.7" not in str(caught.value)
    assert "address" in str(caught.value)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("host", "Mac.example.com"),
        ("port", 0),
        ("cert_file", "relative/ws.crt"),
        ("key_file", "relative/ws.key"),
        ("allow_list", "relative/devices.json"),
    ],
)
def test_each_error_names_its_key(tmp_path: Path, key: str, value: object) -> None:
    write(tmp_path, table(**{key: value}))
    with pytest.raises(ConfigError) as caught:
        load_config(tmp_path)
    assert key in str(caught.value)
