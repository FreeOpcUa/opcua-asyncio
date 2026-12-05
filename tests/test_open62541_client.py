"""
Interoperability tests of the server against a C client built on open62541.

Start the example server and run:

    (cd examples && uv run python server-example.py)
    uv run pytest tests/test_open62541_client.py

The checks live in tests/open62541_client/client.c, one TEST(...) per check. The client is built with
cmake; open62541 is taken from the system when installed, otherwise downloaded and built on the first run.
The whole module is skipped when cmake is missing or no server answers at EXAMPLE_SERVER_URL.
"""

import os
import re
import shutil
import socket
import subprocess
from pathlib import Path
from urllib.parse import urlparse

import pytest

URL = os.environ.get("EXAMPLE_SERVER_URL", "opc.tcp://localhost:4840/freeopcua/server/")
CLIENT_DIR = Path(__file__).parent / "open62541_client"
BUILD_DIR = CLIENT_DIR / "build"
CHECKS = re.findall(r"^TEST\((\w+)\)", (CLIENT_DIR / "client.c").read_text(), re.MULTILINE)
RESULT_LINE = re.compile(r"^RESULT (\w+) (.*)$", re.MULTILINE)

KNOWN_SERVER_DEVIATIONS = {
    "browse_next_follows_the_continuation_point": "RequestedMaxReferencesPerNode is ignored, BrowseNext is missing",
    "browse_unknown_node_is_rejected": "Browse returns BadNodeIdInvalid instead of BadNodeIdUnknown",
    "read_value_updated_by_the_server_carries_a_server_timestamp": (
        "a value set with Server.write_attribute_value is read back without any timestamp"
    ),
    "read_array_with_index_range": "Read ignores IndexRange and returns the whole array",
    "write_array_with_index_range": "Write ignores IndexRange and replaces the whole array",
    "write_read_only_variable_is_rejected": "Write returns BadUserAccessDenied instead of BadNotWritable",
    "write_unknown_node_is_rejected": "Write returns BadUserAccessDenied instead of BadNodeIdUnknown",
    "call_method_with_missing_argument_is_rejected": "Call returns BadUnexpectedError, arguments are not validated",
    "call_method_with_too_many_arguments_is_rejected": "Call returns BadUnexpectedError, arguments are not validated",
    "call_method_with_wrong_argument_type_is_rejected": "Call returns BadUnexpectedError, arguments are not validated",
    "call_unknown_method_is_rejected": "Call returns BadNodeIdInvalid instead of BadMethodInvalid",
    "history_read_of_a_variable_without_history_is_rejected": "HistoryRead returns Good and no values",
    "modify_subscription_changes_the_publishing_interval": "ModifySubscription keeps the old publishing interval",
}


def _server_is_reachable() -> bool:
    parsed = urlparse(URL)
    try:
        with socket.create_connection((parsed.hostname, parsed.port), timeout=1):
            return True
    except OSError:
        return False


pytestmark = [
    pytest.mark.skipif(shutil.which("cmake") is None, reason="cmake is needed to build the open62541 client"),
    pytest.mark.skipif(not _server_is_reachable(), reason=f"no example server at {URL}"),
]


def _run(command: list[str | Path], timeout: float) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=timeout, check=False
    )


def _build(command: list[str | Path]) -> None:
    build = _run(command, timeout=900)
    if build.returncode != 0:
        pytest.fail(f"building the open62541 client failed:\n{build.stdout}", pytrace=False)


@pytest.fixture(scope="module")
def client_binary() -> Path:
    _build(["cmake", "-S", CLIENT_DIR, "-B", BUILD_DIR, "-DCMAKE_BUILD_TYPE=Release"])
    _build(["cmake", "--build", BUILD_DIR, "--parallel"])
    return BUILD_DIR / "open62541_client"


@pytest.fixture(scope="module")
def client_output(client_binary: Path) -> str:
    return _run([client_binary, URL], timeout=300).stdout


@pytest.fixture(scope="module")
def results(client_output: str) -> dict[str, str]:
    return dict(RESULT_LINE.findall(client_output))


def _check_parameter(name: str) -> object:
    if name in KNOWN_SERVER_DEVIATIONS:
        return pytest.param(name, marks=pytest.mark.xfail(reason=KNOWN_SERVER_DEVIATIONS[name], strict=True))
    return name


@pytest.mark.parametrize("check", [_check_parameter(name) for name in CHECKS])
def test_open62541_client(check: str, results: dict[str, str], client_output: str) -> None:
    assert check in results, f"the client stopped before this check:\n{client_output[-2000:]}"
    assert results[check] == "PASS"


def test_known_deviations_name_existing_checks() -> None:
    assert set(KNOWN_SERVER_DEVIATIONS) <= set(CHECKS)
