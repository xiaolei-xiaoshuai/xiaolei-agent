"""回归守卫: conftest 网络守卫 DNS 层盲区 — 外网主机名解析挂死测试

根因 (2026-10-12): _no_network_outside_marker 只拦 socket.socket.connect,
不拦 DNS 解析。test_regress_subagent_parent_state_isolation 在 .venv
(Python 3.13 + duckduckgo_search 已装) 下经 search_engine_factory →
duckduckgo_search._get_vqd 发起真实外呼, 卡在 getaddrinfo 阶段
(connect 从未到达), 300s file_timeout 超时 (pass1 + retry 双挂)。
修复: tests/conftest.py _no_network_outside_marker 补
socket.getaddrinfo / gethostbyname 拦截 — 外网主机名解析即刻 raise,
数字 IP 与 localhost 放行 (connect 层仍拦外网 IP)。
"""
import socket

import pytest


def test_external_hostname_dns_blocked():
    """外网主机名 DNS 解析必须被守卫拦截 — DDG 挂死路径的最小复现"""
    with pytest.raises(AssertionError, match="DNS"):
        socket.getaddrinfo("duckduckgo.com", 443)


def test_external_hostname_gethostbyname_blocked():
    """gethostbyname 同样是 DNS 入口, 必须同守卫拦截"""
    with pytest.raises(AssertionError, match="DNS"):
        socket.gethostbyname("example.com")


def test_localhost_and_numeric_allowed():
    """localhost / 数字 IP / bind 通配符不发起真实外网 DNS, 必须放行"""
    socket.getaddrinfo("127.0.0.1", 80)
    socket.getaddrinfo("localhost", 80)
    socket.getaddrinfo(None, 80)
    socket.gethostbyname("localhost")


def test_ddgs_get_url_blocked():
    """DDGS 6.x Rust C 扩展 client 绕过 socket 守卫 — _get_url 咽喉点必须被封"""
    pytest.importorskip("duckduckgo_search")
    from duckduckgo_search import DDGS

    with pytest.raises(AssertionError, match="duckduckgo_search"):
        DDGS()._get_url("POST", "https://duckduckgo.com", data={"q": "test"})
