#!/usr/bin/env python3
"""Свежая сессия onlinehome24 из основного профиля Chrome.

1. Ключ 'Chrome Safe Storage' из gnome-keyring через алгоритм 'plain'
   (секрет возвращается без шифрования — DH-handshake не нужен).
2. Копия Cookies DB (Chrome запущен — берём файл + WAL, читаем read-only).
3. AES-128-CBC, key=PBKDF2-SHA1(ключ, 'saltysalt', 1, 16), IV=0, префикс 'v10'.

Вывод: строка cookie в stdout.
"""
import base64
import hashlib
import os
import shutil
import sqlite3
import sys
import tempfile

import dbus
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes


def chrome_key():
    bus = dbus.SessionBus()
    svc = bus.get_object("org.freedesktop.secrets", "/org/freedesktop/secrets")
    iface = dbus.Interface(svc, "org.freedesktop.Secret.Service")
    _out, session = iface.OpenSession("plain", dbus.String("", variant_level=1))
    attrs = dbus.Dictionary(
        {"application": "chrome", "service": "Chrome Safe Storage"}, signature="ss"
    )
    unlocked, locked = iface.SearchItems(attrs)
    found = list(unlocked) + list(locked)
    if not found:
        raise SystemExit("нет записи Chrome Safe Storage в keyring")
    if locked:
        u, prompt = iface.Unlock(dbus.Array([dbus.ObjectPath(p) for p in locked], "o"))
        if prompt != "/org/freedesktop/secrets":
            raise SystemExit(f"keyring требует интерактивный prompt: {prompt}")
        found = [str(p) for p in u] or found
    item = bus.get_object("org.freedesktop.secrets", found[0])
    _label, data, _mime, _t = dbus.Interface(item, "org.freedesktop.Secret.Item").GetSecret(session)
    return bytes(data)


def decrypt(value: bytes, key: bytes) -> str:
    if not value:
        return ""
    if value[:3] not in (b"v10", b"v11"):
        return value.decode("utf-8", "replace")
    enc = hashlib.pbkdf2_hmac("sha1", key, b"saltysalt", 1, 16)
    d = Cipher(algorithms.AES(enc), modes.CBC(b"\x00" * 16)).decryptor()
    raw = d.update(value[3:]) + d.finalize()
    pad = raw[-1]
    if 1 <= pad <= 16 and raw[-pad:] == bytes([pad]) * pad:
        raw = raw[:-pad]
    return raw.decode("utf-8", "replace")


def main():
    src = os.path.expanduser("~/.config/google-chrome/Default/Cookies")
    tmp = tempfile.mkdtemp(prefix="ckcookies")
    db = os.path.join(tmp, "Cookies")
    shutil.copyfile(src, db)
    for suf in ("-wal", "-journal", "-shm"):
        if os.path.exists(src + suf):
            shutil.copyfile(src + suf, db + suf)
    key = chrome_key()
    c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    parts = []
    for name, enc in c.execute(
        "SELECT name, encrypted_value FROM cookies "
        "WHERE host_key LIKE '%onlinehome24%' AND name IN ('sessionid','csrftoken')"
    ):
        val = decrypt(enc, key)
        if val:
            parts.append(f"{name}={val}")
    c.close()
    shutil.rmtree(tmp, ignore_errors=True)
    if not parts:
        raise SystemExit("sessionid не извлечён")
    print("; ".join(parts))


if __name__ == "__main__":
    main()
