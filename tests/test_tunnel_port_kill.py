"""The Windows stale-port cleanup kills only a process listening on exactly the port (meridian/__main__.py).

Nothing here opens a socket or kills a real process: the netstat output, the socket probe and os.kill are fakes.
"""

import os
import types

from meridian import __main__ as entry

NETSTAT = """Active Connections

  Proto  Local Address          Foreign Address        State           PID
  TCP    127.0.0.1:8808         0.0.0.0:0              LISTENING       30776
  TCP    127.0.0.1:52001        127.0.0.1:8808         ESTABLISHED     4242
  TCP    127.0.0.1:8808         127.0.0.1:52002        TIME_WAIT       0
  TCP    127.0.0.1:18808        0.0.0.0:0              LISTENING       9999
  TCP    [::]:8808              [::]:0                 LISTENING       30776
  UDP    0.0.0.0:8808           *:*                                    5555
"""


def test_only_the_listener_on_the_exact_port_is_returned():
    assert entry.listening_pids(NETSTAT, 8808) == [30776]


def test_a_longer_port_number_does_not_match_and_has_its_own_listener():
    assert 9999 not in entry.listening_pids(NETSTAT, 8808)
    assert entry.listening_pids(NETSTAT, 18808) == [9999]


def test_a_port_with_no_listener_has_nothing_to_kill():
    assert entry.listening_pids(NETSTAT, 8809) == []


class _ProbeConnects:
    """Stands in for the socket probe: every port answers, so the cleanup goes on to look for the owner."""

    def __init__(self, *args, **kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def settimeout(self, value):
        pass

    def connect_ex(self, address):
        return 0


def test_the_kill_spares_its_own_process_and_its_parent_and_client_connections(monkeypatch):
    killed = []
    netstat = (
        f"  TCP    127.0.0.1:8808  0.0.0.0:0  LISTENING  555\n"
        f"  TCP    127.0.0.1:8808  0.0.0.0:0  LISTENING  {os.getpid()}\n"
        f"  TCP    127.0.0.1:8808  0.0.0.0:0  LISTENING  {os.getppid()}\n"
        f"  TCP    127.0.0.1:52001  127.0.0.1:8808  ESTABLISHED  4242\n"
    )
    monkeypatch.setattr(entry, "sys", types.SimpleNamespace(platform="win32"))
    monkeypatch.setattr(
        entry,
        "socket",
        types.SimpleNamespace(socket=_ProbeConnects, AF_INET=2, SOCK_STREAM=1),
    )
    monkeypatch.setattr(entry.subprocess, "run", lambda *args, **kwargs: types.SimpleNamespace(stdout=netstat))
    monkeypatch.setattr(entry.os, "kill", lambda pid, sig: killed.append(pid))
    entry._kill_port(8808)
    assert killed == [555]
