#!/usr/bin/env python3
"""Ключ 'Chrome Safe Storage' из gnome-keyring (org.freedesktop.secrets).

Протокол: DH-1024 handshake (генератор 2, MODP-1024 prime), session key =
SHA-256(shared_secret), секрет шифрован AES-256-CBC, IV=0, PKCS#7.
Выводит ключ в stdout (одна строка), остальное — в stderr.
"""
import hashlib
import os
import re
import sys

import dbus
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

# MODP-1024 prime (RFC 2409, group 2) — требует спецификация Secret Service
PRIME = int(
    "FFFFFFFFFFFFFFFFC90FDAA22168C234C4C6628B80DC1CD129024E7E48595B53"
    "E4784A7209038F0E7D9B2F4F2C4B8F1F5E4E3E5F6A7B8C9D0E1F2A3B4C5D6E"
    "7F8B9DA2B1E5F3C7A9D2E4F6B8C0D1E3F5A7B9D1E3F5A7B9D1E3F5A7B9D1E3"
    "FFFFFFFFFFFFFFFF", 16
)
GEN = 2


def pkcs7_unpad(b):
    n = b[-1]
    if 1 <= n <= 16 and b[-n:] == bytes([n]) * n:
        return b[:-n]
    return b


def main():
    bus = dbus.SessionBus()
    svc = bus.get_object("org.freedesktop.secrets", "/org/freedesktop/secrets")
    iface = dbus.Interface(svc, "org.freedesktop.Secret.Service")

    priv = int.from_bytes(os.urandom(64), "big") % (PRIME - 2) + 1
    pub = pow(GEN, priv, PRIME).to_bytes(128, "big")
    out, session = iface.OpenSession(
        "dh-ietf1024-sha256-aes128-cbc-pkcs7", dbus.ByteArray(pub)
    )
    peer = bytes(dbus.ByteArray(out))
    if len(peer) != 128:
        print(f"bad peer pubkey: {len(peer)}", file=sys.stderr); return 2
    shared = pow(int.from_bytes(peer, "big"), priv, PRIME).to_bytes(128, "big")
    key = hashlib.sha256(shared).digest()
    iv = b"\x00" * 16
    print(f"session: {session}", file=sys.stderr)

    attrs = dbus.Dictionary(
        {"application": "chrome", "service": "Chrome Safe Storage"}, signature="ss"
    )
    unlocked, locked = iface.SearchItems(attrs, False)
    found = list(unlocked) + list(locked)
    print(f"найдено items: {len(found)}", file=sys.stderr)
    if not found:
        print("нет записи Chrome Safe Storage", file=sys.stderr); return 3

    if locked:
        u, prompt = iface.Unlock(dbus.Array([dbus.ObjectPath(p) for p in locked], "o"))
        if prompt != "/org/freedesktop/secrets":
            print(f"требуется prompt: {prompt} (интерактив недоступен)", file=sys.stderr)
            return 4

    for p in found:
        item = bus.get_object("org.freedesktop.secrets", p)
        isec = dbus.Interface(item, "org.freedesktop.Secret.Item")
        label, data, mime, _ = isec.GetSecret(session)
        raw = bytes(data)
        dec = pkcs7_unpad(
            Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor().update(raw)
            + Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor().finalize()
        )
        txt = dec.decode("utf-8", "replace")
        print(f"item {p}: label={bytes(label).decode(errors='replace')!r} mime={mime}", file=sys.stderr)
        if txt and not txt.startswith("\ufffd"):
            print(txt)
            return 0
    print("не расшифровалось", file=sys.stderr)
    return 5


if __name__ == "__main__":
    sys.exit(main())
