#!/usr/bin/env python3
"""Minimal STUN binding responder (RFC 5389) for DERP latency measurement.

Responds only to STUN Binding Requests with a Binding Success Response
carrying XOR-MAPPED-ADDRESS and MAPPED-ADDRESS. No TURN relay capability.
"""
import socket
import struct
import sys

MAGIC_COOKIE = 0x2112A442
BINDING_REQUEST = 0x0001
BINDING_SUCCESS = 0x0101
ATTR_MAPPED_ADDRESS = 0x0001
ATTR_XOR_MAPPED_ADDRESS = 0x0020
FAMILY_IPV4 = 0x01


def build_response(txn_id, client_ip, client_port):
    ip_bytes = socket.inet_aton(client_ip)
    ip_int = struct.unpack("!I", ip_bytes)[0]

    # MAPPED-ADDRESS: reserved(1) family(1) port(2) address(4)
    mapped_value = struct.pack("!BBH", 0, FAMILY_IPV4, client_port) + ip_bytes
    mapped_attr = struct.pack("!HH", ATTR_MAPPED_ADDRESS, len(mapped_value)) + mapped_value

    # XOR-MAPPED-ADDRESS: reserved(1) family(1) x-port(2) x-address(4)
    x_port = client_port ^ (MAGIC_COOKIE >> 16)
    x_addr = ip_int ^ MAGIC_COOKIE
    xor_value = struct.pack("!BBHI", 0, FAMILY_IPV4, x_port, x_addr)
    xor_attr = struct.pack("!HH", ATTR_XOR_MAPPED_ADDRESS, len(xor_value)) + xor_value

    attrs = xor_attr + mapped_attr
    header = struct.pack("!HHI", BINDING_SUCCESS, len(attrs), MAGIC_COOKIE) + txn_id
    return header + attrs


def main():
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 3478
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("0.0.0.0", port))
    print(f"stun-responder listening on udp/{port}", flush=True)
    while True:
        try:
            data, addr = sock.recvfrom(2048)
        except OSError:
            continue
        if len(data) < 20:
            continue
        msg_type, msg_len, cookie = struct.unpack("!HHI", data[:8])
        if cookie != MAGIC_COOKIE or msg_type != BINDING_REQUEST:
            continue
        txn_id = data[8:20]
        client_ip, client_port = addr[0], addr[1]
        try:
            resp = build_response(txn_id, client_ip, client_port)
            sock.sendto(resp, addr)
        except OSError:
            continue


if __name__ == "__main__":
    main()
