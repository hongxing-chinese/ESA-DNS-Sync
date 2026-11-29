"""Encode and decode the RFC 7871 EDNS Client Subnet option."""

from ipaddress import ip_address, ip_network
from struct import pack, unpack

from dnslib import EDNSOption, QTYPE

ECS_CODE = 8
FAMILIES = {1: 4, 2: 16}


def read_ecs(message):
    options = [
        option.data
        for record in message.ar
        if record.rtype == QTYPE.OPT
        for option in record.rdata
        if option.code == ECS_CODE
    ]
    if not options:
        return None
    if len(options) != 1 or len(options[0]) < 4:
        raise ValueError("invalid ECS option count or header")
    data = options[0]
    family, prefix, scope = unpack("!HBB", data[:4])
    width = FAMILIES.get(family)
    if width is None or max(prefix, scope) > width * 8 or len(data[4:]) != (prefix + 7) // 8:
        raise ValueError("invalid ECS family, prefix or address length")
    address = ip_address(data[4:].ljust(width, b"\x00"))
    network = ip_network((address, prefix), strict=True)
    return network, scope


def ecs_option(network, scope=0):
    family = 1 if network.version == 4 else 2
    prefix = network.prefixlen
    address = network.network_address.packed[: (prefix + 7) // 8]
    return EDNSOption(ECS_CODE, pack("!HBB", family, prefix, scope) + address)
