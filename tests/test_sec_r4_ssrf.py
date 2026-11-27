"""Security round 4 (B4): IPv6 transition addresses embedding private IPv4."""
import ipaddress

import pytest

from hub.tools import web_fetch


@pytest.mark.parametrize("ip", [
    "64:ff9b::7f00:1", "64:ff9b::a9fe:a9fe", "64:ff9b::a00:1", "64:ff9b::c0a8:101",
    "2002:7f00:1::1", "2002:a9fe:a9fe::1", "2002:0a00:0001::", "2002:c0a8:0101::5",
    "::ffff:127.0.0.1", "::ffff:169.254.169.254",
    "2001:0:4136:e378:8000:63bf:80ff:fffe",   # teredo: server 65.54.227.120, client 127.0.0.1 (inverted)
    "2001:0:4136:e378:8000:63bf:3f57:fefe",   # teredo client 192.168.1.1
])
def test_transition_embedding_private_ipv4_blocked(ip):
    assert web_fetch._is_blocked_ip(ipaddress.ip_address(ip)) is True


@pytest.mark.parametrize("ip", ["64:ff9b::0808:0808", "2002:0808:0808::1", "8.8.8.8", "2606:4700:4700::1111"])
def test_transition_embedding_public_ipv4_ok(ip):
    assert web_fetch._is_blocked_ip(ipaddress.ip_address(ip)) is False
