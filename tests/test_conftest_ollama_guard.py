"""conftest.py 的联网保险：目标端口 11434（本机 Ollama）一律在连接前抛错。"""
import socket
import threading

import pytest

MSG = "测试不能连本机 Ollama（11434），请用替身"


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "::1"])
def test_connect_to_ollama_port_raises(host):
    fam = socket.AF_INET6 if ":" in host else socket.AF_INET
    s = socket.socket(fam, socket.SOCK_STREAM)
    try:
        with pytest.raises(OSError, match="11434"):
            s.connect((host, 11434))
    finally:
        s.close()


def test_connect_ex_to_ollama_port_raises():
    s = socket.socket()
    try:
        with pytest.raises(OSError, match="11434"):
            s.connect_ex(("127.0.0.1", 11434))
    finally:
        s.close()


def test_create_connection_to_ollama_port_raises():
    with pytest.raises(OSError) as e:
        socket.create_connection(("localhost", 11434), timeout=1)
    assert MSG in str(e.value)


def test_loopback_other_port_still_works():
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    assert port != 11434
    t = threading.Thread(target=lambda: srv.accept()[0].close())
    t.start()
    try:
        c = socket.create_connection(("127.0.0.1", port), timeout=2)
        c.close()
    finally:
        t.join(2)
        srv.close()
