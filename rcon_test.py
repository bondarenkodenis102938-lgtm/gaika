#!/usr/bin/env python3
"""Проверка RCON-подключения к Minecraft-серверу. Только стандартная библиотека.

Примеры:
    python rcon_test.py --host g-fi-09.serverspark.nl --port 25xxx
    python rcon_test.py --host ... --port ... --cmd "data get entity Ник Pos"

Пароль берётся из переменной окружения RCON_PASSWORD или запрашивается
при запуске (не вводите его в командной строке и не публикуйте).
"""
import argparse
import getpass
import os
import socket
import struct
import sys

LOGIN, COMMAND = 3, 2


def send_packet(sock, req_id, ptype, payload):
    body = struct.pack("<ii", req_id, ptype) + payload.encode("utf-8") + b"\x00\x00"
    sock.sendall(struct.pack("<i", len(body)) + body)


def recv_exact(sock, n):
    data = b""
    while len(data) < n:
        chunk = sock.recv(n - len(data))
        if not chunk:
            raise ConnectionError("Сервер закрыл соединение")
        data += chunk
    return data


def recv_packet(sock):
    (length,) = struct.unpack("<i", recv_exact(sock, 4))
    body = recv_exact(sock, length)
    req_id, ptype = struct.unpack("<ii", body[:8])
    return req_id, ptype, body[8:-2].decode("utf-8", errors="replace")


def rcon(host, port, password, commands, timeout=8):
    with socket.create_connection((host, port), timeout=timeout) as sock:
        sock.settimeout(timeout)
        send_packet(sock, 1, LOGIN, password)
        req_id, _, _ = recv_packet(sock)
        if req_id == -1:
            raise PermissionError("Неверный пароль RCON")
        results = []
        for i, cmd in enumerate(commands, start=2):
            send_packet(sock, i, COMMAND, cmd)
            _, _, text = recv_packet(sock)
            results.append(text)
        return results


def main():
    ap = argparse.ArgumentParser(description="Проверка RCON")
    ap.add_argument("--host", required=True)
    ap.add_argument("--port", type=int, required=True)
    ap.add_argument("--cmd", default="list", help="команда для проверки (по умолчанию: list)")
    args = ap.parse_args()

    password = os.environ.get("RCON_PASSWORD") or getpass.getpass("Пароль RCON: ")

    try:
        (answer,) = rcon(args.host, args.port, password, [args.cmd])
    except (socket.timeout, TimeoutError):
        sys.exit("Таймаут: порт не отвечает. Проверьте номер порта, включён ли RCON и перезапущен ли сервер.")
    except ConnectionRefusedError:
        sys.exit("Соединение отклонено: на этом порту RCON не слушает.")
    except PermissionError as e:
        sys.exit(str(e))
    except OSError as e:
        sys.exit(f"Ошибка сети: {e}")

    print("RCON работает. Ответ сервера:")
    print(answer or "(пустой ответ)")


if __name__ == "__main__":
    main()
