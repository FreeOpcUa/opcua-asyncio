import concurrent.futures
import signal
import subprocess
import sys
from unittest.mock import patch

import pytest

from asyncua import Server
from asyncua.tools import _lsprint_0, uacall, uaclient, uadiscover, uahistoryread, uals, uaread, uawrite

ROOT_NODE = "i=85"
RW_NODE = "i=3078"
HISTORIZED_NODE = "ns=2;s=Historized"


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_cli_tools(running_server):
    # admin privileges are only needed for uawrite
    url = running_server.replace("//", "//admin@")
    default_opts = ["mock_func", "-u", f"{url}"]
    rw_node = ["-n", RW_NODE]
    call_node = ["-n", ROOT_NODE]
    write_val = ["val_to_write"]
    rw_opts = default_opts + rw_node
    write_opts = rw_opts + write_val
    call_opts = default_opts + call_node + ["-m", "2:ServerMethodNoArg"]

    tool_opts = {}
    tool_opts[uaread] = rw_opts
    tool_opts[uals] = rw_opts
    tool_opts[uawrite] = write_opts
    tool_opts[uahistoryread] = [*default_opts, "-n", HISTORIZED_NODE]
    tool_opts[uaclient] = default_opts
    tool_opts[uadiscover] = default_opts
    tool_opts[uacall] = call_opts

    for tool in (uaread, uals, uawrite, uahistoryread, uaclient, uadiscover, uacall):
        # It's necessary to mock argv, else the tool is invoked with *pytest's* argv
        with patch.object(sys, "argv", tool_opts[tool]), patch("asyncua.tools.start_ipython"):
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
                result = executor.submit(tool)
                for future in concurrent.futures.as_completed([result]):
                    exception = future.exception()
                    # py3.6 returns SystemExit(0,)
                    str_exp = repr(exception).replace(",", "")
                    assert str_exp == "SystemExit(0)"


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_uaclient_shell_provides_nodes(running_server):
    proc = subprocess.run(
        [sys.executable, "tools/uaclient", "-u", running_server, "-n", RW_NODE],
        input="print([node.read_browse_name().Name for node in (root, objects, mynode)])\n",
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert "['Root', 'Objects', 'ProductUri']" in proc.stdout
    assert proc.returncode == 0


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_cli_tools_which_require_sigint(running_server):
    url = running_server
    tools = (["tools/uaserver"], ["tools/uasubscribe", "-u", url, "-n", RW_NODE])
    for tool in tools:
        proc = subprocess.Popen(tool, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        with pytest.raises(subprocess.TimeoutExpired):
            # we consider there's no error if the process is still alive
            proc.communicate(timeout=2)
        proc.send_signal(signal.SIGINT)


async def test_uals_prints_the_display_name_text(capsys):
    server = Server()
    await server.init()
    await _lsprint_0(server.nodes.root, 0)
    out = capsys.readouterr().out
    assert "Objects " in out
    assert "LocalizedText" not in out
