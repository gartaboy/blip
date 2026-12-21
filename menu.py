#!/usr/bin/env python3
"""Простое меню для BLIP CLI: выбирайте цифры, ничего набирать вручную не нужно."""

from __future__ import annotations

import json
import sys
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Optional

from blip_cli import configure_stdio
from blip_cli.crypto import (
    Identity,
    default_identity_path,
    load_identity,
    new_identity,
    save_identity,
)
from blip_cli.errors import BlipCliError, NetworkError
from blip_cli.log import Logger
from blip_cli.net import (
    Discovery,
    TcpInboxServer,
    ping_peer,
    send_message_to_peer,
)
from blip_cli.output import EventWriter
from blip_cli.protocol import DEFAULT_TCP_PORT, DEFAULT_UDP_PORT, now_ms

IDENTITY_PATH = default_identity_path()
STATE_DIR = IDENTITY_PATH.parent
INBOX = STATE_DIR / "inbox.jsonl"
GROUPS = STATE_DIR / "groups.json"

# Узел считается «в сети», если его объявление было не старше этого времени.
PEER_TTL_MS = 30_000

BANNER = r"""
 ____  _     ___ ____    ____ _     ___
| __ )| |   |_ _|  _ \  / ___| |   |_ _|
|  _ \| |    | || |_) || |   | |    | |
| |_) | |___ | ||  __/ | |___| |___ | |
|____/|_____|___|_|     \____|_____|___|
        ~ tiny LAN messenger ~
"""


# --- helpers -----------------------------------------------------------------

def _clock(timestamp_ms: Any) -> str:
    try:
        return datetime.fromtimestamp(int(timestamp_ms) / 1000.0).strftime("%H:%M:%S")
    except (TypeError, ValueError, OSError):
        return "--:--:--"


def _iso_timestamp(timestamp_ms: Any) -> str:
    try:
        return datetime.fromtimestamp(int(timestamp_ms) / 1000.0).astimezone().isoformat(
            timespec="seconds"
        )
    except (TypeError, ValueError, OSError):
        return ""


def identity_exists() -> bool:
    return IDENTITY_PATH.exists()


def _ask_plain(prompt: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    value = input(f"{prompt}{suffix}: ").strip()
    return value or default


def _ask_number_plain(prompt: str, default: Optional[str] = None) -> str:
    while True:
        value = _ask_plain(prompt, default or "")
        if value.isdigit() and 1 <= int(value) <= 64:
            return value
        print("  Введите число от 1 до 64.")


def _parse_ids(raw: str, exclude: Optional[int] = None) -> list[int]:
    ids: list[int] = []
    for part in raw.replace(",", " ").replace(";", " ").split():
        if not part.isdigit():
            continue
        number = int(part)
        if 1 <= number <= 64 and number != exclude and number not in ids:
            ids.append(number)
    return sorted(ids)


def load_or_create_identity() -> Identity:
    """Загружает профиль из стандартного места, создаёт или восстанавливает его."""

    try:
        identity = load_identity(IDENTITY_PATH)
    except ValueError as exc:
        print(f"\n  Файл профиля повреждён: {exc}")
        answer = _ask_plain("Создать новый профиль? (y/N)", "n").lower()
        if answer not in ("y", "yes", "д", "да"):
            raise SystemExit("Без профиля работать нельзя.")
        backup = IDENTITY_PATH.with_name(IDENTITY_PATH.name + ".broken")
        try:
            IDENTITY_PATH.replace(backup)
            print(f"  Старый файл сохранён как {backup}")
        except OSError:
            pass
        identity = None
    except OSError as exc:
        raise SystemExit(f"Не удалось прочитать профиль {IDENTITY_PATH}: {exc}")

    if identity is None:
        print("\n=== Первая настройка ===")
        print("  Придумайте номер от 1 до 64 — он же будет вашим именем в сети.")
        number = _ask_number_plain("Ваш номер (1-64)")
        identity = new_identity(int(number), str(number))
        try:
            save_identity(IDENTITY_PATH, identity)
        except OSError as exc:
            raise SystemExit(f"Не удалось сохранить профиль {IDENTITY_PATH}: {exc}")
        print(f"  Готово! Ваш номер: #{identity.blip_id}")

    return identity


# --- node --------------------------------------------------------------------

class App:
    """Живой узел BLIP: приём сообщений и поиск узлов работают, пока открыто меню."""

    def __init__(self, identity: Identity):
        self.identity = identity
        self.logger = Logger(quiet=True)
        self.server: Optional[TcpInboxServer] = None
        self.discovery: Optional[Discovery] = None
        self.writer: Optional[EventWriter] = None
        self.tcp_port: Optional[int] = None
        self.groups: dict[str, list[int]] = self._load_groups()
        self.active_chat: Optional[int] = None
        self.prompt = ""
        self._print_lock = threading.Lock()

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        self._start_writer()
        self._start_server()
        self._start_discovery()

    def stop(self) -> None:
        if self.discovery is not None:
            self.discovery.stop()
        if self.server is not None:
            self.server.stop()
        if self.writer is not None:
            self.writer.close()

    def _start_writer(self) -> None:
        try:
            self.writer = EventWriter(str(INBOX), append=True)
        except BlipCliError as exc:
            print(f"  Внимание: история входящих не сохраняется: {exc.message}")

    def _start_server(self) -> None:
        last_error: Optional[BlipCliError] = None
        for port in (DEFAULT_TCP_PORT, 0):
            try:
                server = TcpInboxServer(
                    self.identity,
                    port=port,
                    on_frame=self._on_frame,
                    logger=self.logger,
                )
                server.start()
                self.server = server
                self.tcp_port = server.bound_port
                if port != DEFAULT_TCP_PORT:
                    print(
                        f"  Порт {DEFAULT_TCP_PORT} занят — принимаю сообщения на TCP "
                        f"{server.bound_port}."
                    )
                return
            except NetworkError as exc:
                last_error = exc
        print(
            "  Внимание: не удалось открыть порт для приёма сообщений: "
            f"{last_error.message if last_error else 'неизвестная ошибка'}"
        )

    def _start_discovery(self) -> None:
        tcp_port = self.tcp_port or DEFAULT_TCP_PORT
        discovery = Discovery(
            self.identity,
            udp_port=DEFAULT_UDP_PORT,
            tcp_port=tcp_port,
            logger=self.logger,
            receive=True,
        )
        try:
            discovery.start()
        except BlipCliError as exc:
            print(f"  Внимание: поиск узлов в сети недоступен: {exc.message}")
            return
        self.discovery = discovery

    # -- prompt / console --------------------------------------------------

    def input_line(self, prompt: str) -> str:
        self.set_prompt(prompt)
        try:
            return input(prompt)
        finally:
            self.set_prompt("")

    def ask(self, prompt: str, default: str = "") -> str:
        suffix = f" [{default}]" if default else ""
        value = self.input_line(f"{prompt}{suffix}: ").strip()
        return value or default

    def ask_number(self, prompt: str, default: Optional[str] = None) -> str:
        while True:
            value = self.ask(prompt, default or "")
            if value.isdigit() and 1 <= int(value) <= 64:
                return value
            print("  Введите число от 1 до 64.")

    def pause(self) -> None:
        self.input_line("\nEnter — назад в меню...")

    def set_prompt(self, text: str) -> None:
        with self._print_lock:
            self.prompt = text

    def _notice(self, line: str) -> None:
        """Печатает строку, не ломая приглашение ввода, если оно сейчас на экране."""
        with self._print_lock:
            if self.prompt:
                sys.stdout.write("\r" + " " * len(self.prompt) + "\r")
            sys.stdout.write(line + "\n")
            if self.prompt:
                sys.stdout.write(self.prompt)
            sys.stdout.flush()

    # -- incoming messages -------------------------------------------------

    def _on_frame(self, frame: dict[str, Any], metadata: dict[str, Any]) -> None:
        if frame.get("type") != "message":
            return
        raw_from = frame.get("from")
        try:
            sender: Any = int(raw_from)
        except (TypeError, ValueError):
            sender = raw_from
        text = str(frame.get("text") or "")
        received = metadata.get("receivedAt") or now_ms()
        event = {
            "event": "message",
            "from": sender,
            "to": frame.get("to"),
            "text": text,
            "messageId": frame.get("id"),
            "timestamp": frame.get("timestamp"),
            "receivedAt": received,
            "receivedAtHuman": _iso_timestamp(received),
            "remoteIp": metadata.get("remoteIp"),
            "remotePort": metadata.get("remotePort"),
            "authenticated": metadata.get("authenticated"),
            "peerId": metadata.get("peerId"),
            "frame": frame,
        }
        self._append_event(event)
        stamp = _clock(received)
        with self._print_lock:
            if self.prompt:
                sys.stdout.write("\r" + " " * len(self.prompt) + "\r")
            if self.active_chat is not None and sender == self.active_chat:
                sys.stdout.write(f"[{stamp}] #{sender}: {text}\n")
            else:
                sys.stdout.write(f"[{stamp}] Новое сообщение от #{sender}: {text}\n")
            if self.prompt:
                sys.stdout.write(self.prompt)
            sys.stdout.flush()

    def _append_event(self, event: dict[str, Any]) -> None:
        if self.writer is None:
            return
        try:
            self.writer.write(event)
        except BlipCliError as exc:
            print(f"\n  Не удалось записать историю: {exc.message}")

    # -- history -----------------------------------------------------------

    def _iter_inbox(self):
        if not INBOX.exists():
            return
        try:
            with INBOX.open("r", encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(event, dict):
                        yield event
        except OSError:
            return

    def recent_messages(self, limit: int = 40) -> list[dict[str, Any]]:
        messages: deque[dict[str, Any]] = deque(maxlen=limit)
        for event in self._iter_inbox():
            if event.get("event") == "message":
                messages.append(event)
        return list(messages)

    def chat_history(self, peer_id: int, limit: int = 20) -> list[dict[str, Any]]:
        events: deque[dict[str, Any]] = deque(maxlen=limit)
        for event in self._iter_inbox():
            kind = event.get("event")
            if kind == "message" and event.get("from") == peer_id:
                events.append(event)
            elif kind == "sent" and event.get("to") == peer_id:
                events.append(event)
        return list(events)

    # -- peers -------------------------------------------------------------

    def peers(self):
        if self.discovery is None:
            return []
        cutoff = now_ms() - PEER_TTL_MS
        return [
            peer
            for peer in self.discovery.peers()
            if peer.blip_id != self.identity.blip_id and peer.last_seen_ms >= cutoff
        ]

    def get_peer(self, peer_id: int):
        for peer in self.peers():
            if peer.blip_id == peer_id:
                return peer
        return None

    def resolve_peer(self, peer_id: int, timeout: float = 0.0):
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            peer = self.get_peer(peer_id)
            if peer is not None or time.monotonic() >= deadline:
                return peer
            time.sleep(0.1)

    # -- groups ------------------------------------------------------------

    def _load_groups(self) -> dict[str, list[int]]:
        if not GROUPS.exists():
            return {}
        try:
            raw = json.loads(GROUPS.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(raw, dict):
            return {}
        groups: dict[str, list[int]] = {}
        for name, values in raw.items():
            if not isinstance(name, str) or not isinstance(values, list):
                continue
            ids: list[int] = []
            for value in values:
                try:
                    number = int(value)
                except (TypeError, ValueError):
                    continue
                if 1 <= number <= 64 and number not in ids:
                    ids.append(number)
            if ids:
                groups[name] = sorted(ids)
        return groups

    def save_groups(self) -> None:
        try:
            GROUPS.parent.mkdir(parents=True, exist_ok=True)
            temporary = GROUPS.with_name(GROUPS.name + ".tmp")
            temporary.write_text(
                json.dumps(self.groups, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            temporary.replace(GROUPS)
        except OSError as exc:
            print(f"  Не удалось сохранить группы: {exc}")

    # -- identity / sending ------------------------------------------------

    def change_number(self, new_number: int) -> None:
        updated = self.identity.with_changes(
            blip_id=int(new_number), display_name=str(new_number)
        )
        save_identity(IDENTITY_PATH, updated)
        self.identity = updated
        if self.server is not None:
            self.server.identity = updated
        if self.discovery is not None:
            self.discovery.identity = updated
            try:
                self.discovery.announce_once()
            except Exception:
                pass

    def send_text(
        self,
        peer_id: int,
        text: str,
        *,
        host: Optional[str] = None,
        port: Optional[int] = None,
        hosts: Optional[Iterable[str]] = None,
    ):
        candidates: list[tuple[str, int]] = []

        def add(host_name: Optional[str], port_number: Optional[int]) -> None:
            if not host_name:
                return
            try:
                number = int(port_number or DEFAULT_TCP_PORT)
            except (TypeError, ValueError):
                number = DEFAULT_TCP_PORT
            if not 1 <= number <= 65535:
                number = DEFAULT_TCP_PORT
            pair = (str(host_name), number)
            if pair not in candidates:
                candidates.append(pair)

        default_port = port or DEFAULT_TCP_PORT
        add(host, default_port)
        for extra in hosts or ():
            add(extra, default_port)

        live = self.get_peer(peer_id)
        if live is not None:
            for extra in (live.ip, *live.ips):
                add(extra, live.tcp_port)

        if not candidates:
            if self.discovery is None:
                raise NetworkError(
                    "поиск узлов в сети недоступен",
                    hint="Запустите BLIP так, чтобы UDP-порт 42069 был свободен.",
                )
            peer = self.resolve_peer(peer_id, timeout=3.0)
            if peer is None:
                raise NetworkError(
                    f"узел #{peer_id} не найден в сети",
                    hint="Проверьте, что у него открыт BLIP в той же сети/VPN.",
                )
            for extra in (peer.ip, *peer.ips):
                add(extra, peer.tcp_port)

        last_error: Optional[BlipCliError] = None
        for host_name, port_number in candidates:
            try:
                result = send_message_to_peer(
                    self.identity,
                    peer_id,
                    host_name,
                    port_number,
                    text,
                    connect_timeout=3.0,
                    handshake_timeout=2.0,
                    logger=self.logger,
                )
            except NetworkError as exc:
                last_error = exc
                continue
            self._append_event(
                {
                    "event": "sent",
                    "from": self.identity.blip_id,
                    "to": peer_id,
                    "text": text,
                    "messageId": result.message_id,
                    "timestamp": result.timestamp,
                    "sentAt": now_ms(),
                }
            )
            return result
        if last_error is not None:
            raise last_error
        raise NetworkError(f"не удалось доставить сообщение узлу #{peer_id}")

    def ping(self, peer_id: int, host: Optional[str] = None, port: Optional[int] = None) -> float:
        peer = self.get_peer(peer_id)
        targets: list[tuple[str, int]] = []
        if host:
            targets.append((host, int(port or DEFAULT_TCP_PORT)))
        if peer is not None:
            for extra in (peer.ip, *peer.ips):
                pair = (extra, peer.tcp_port)
                if extra and pair not in targets:
                    targets.append(pair)
        if not targets:
            raise NetworkError(f"узел #{peer_id} не найден в сети")
        last_error: Optional[BlipCliError] = None
        for target_host, target_port in targets:
            try:
                return ping_peer(
                    target_host, target_port, timeout=3.0, logger=self.logger
                )
            except BlipCliError as exc:
                last_error = exc
        if last_error is not None:
            raise last_error
        raise NetworkError(f"узел #{peer_id} не отвечает")


# --- actions -----------------------------------------------------------------

def live_chat(app: App) -> None:
    """Чат с одним человеком: входящие появляются сразу, внизу строка ответа."""
    peer = int(app.ask_number("С каким номером общаемся (1-64)"))
    if peer == app.identity.blip_id:
        print("  Это ваш собственный номер — выберите номер собеседника.")
        app.pause()
        return

    existing = app.get_peer(peer)
    if existing is None:
        print(f"  Ищем #{peer} в сети...")
        existing = app.resolve_peer(peer, timeout=6.0)

    host: Optional[str] = None
    port: Optional[int] = None
    hosts: list[str] = []
    if existing is not None:
        host, port = existing.ip, existing.tcp_port
        hosts = list(existing.ips)
        label = f"#{existing.blip_id}"
        if existing.display_name and existing.display_name != str(existing.blip_id):
            label += f" {existing.display_name}"
        print(f"  Найден: {label} — {host}:{port} ({existing.presence})")
    else:
        print(f"  #{peer} пока не отвечает на поиск в сети.")
        host = app.ask(f"IP-адрес узла #{peer} вручную (Enter — отмена)")
        if not host:
            return
        port_text = app.ask("TCP-порт", str(DEFAULT_TCP_PORT))
        if not port_text.isdigit() or not 1 <= int(port_text) <= 65535:
            print("  Некорректный порт.")
            return
        port = int(port_text)
        hosts = [host]

    print(f"\n=== Чат с #{peer} ===  (/выход — выйти, /ping — проверить связь, /help — команды)")
    history = app.chat_history(peer, 20)
    if history:
        print("  --- последние сообщения ---")
        for event in history:
            stamp = _clock(
                event.get("receivedAt")
                or event.get("sentAt")
                or event.get("timestamp")
            )
            if event.get("event") == "sent" and event.get("to") == peer:
                print(f"  [{stamp}] Вы: {event.get('text', '')}")
            else:
                print(f"  [{stamp}] #{event.get('from')}: {event.get('text', '')}")
        print("  ---------------------------")
    print()

    with app._print_lock:
        app.active_chat = peer
    try:
        while True:
            line = app.input_line("> ")
            text = line.strip()
            if not text:
                continue
            if text.lower() in ("/выход", "/exit", "/quit", "/q"):
                break
            if text.lower() in ("/help", "/помощь", "/?"):
                print("  /выход — закрыть чат")
                print("  /ping  — проверить связь с собеседником")
                print("  /help  — эта справка")
                continue
            if text.lower() == "/ping":
                print(f"  Проверяем #{peer}...")
                try:
                    latency = app.ping(peer, host=host, port=port)
                except BlipCliError as exc:
                    print(f"  Нет ответа: {exc.message}")
                else:
                    print(f"  Ответ от #{peer} за {latency:.1f} мс")
                continue

            try:
                result = app.send_text(peer, text, host=host, port=port, hosts=hosts)
            except BlipCliError as exc:
                with app._print_lock:
                    print(f"  Не доставлено: {exc.message}")
                    if exc.hint:
                        print(f"  Подсказка: {exc.hint}")
                continue
            with app._print_lock:
                print(f"  [{_clock(result.timestamp)}] Вы: {text}")
    except (KeyboardInterrupt, EOFError):
        pass
    finally:
        with app._print_lock:
            app.active_chat = None
    print("\nЧат закрыт.")


def create_group(app: App) -> None:
    name = app.ask("Название группы")
    if not name:
        return
    online = app.peers()
    if online:
        print("  Сейчас в сети: " + ", ".join(f"#{peer.blip_id}" for peer in online))
    raw = app.ask("Номера участников через запятую (например 2,3,5)")
    ids = _parse_ids(raw, exclude=app.identity.blip_id)
    if not ids:
        print("  Нужен хотя бы один номер от 1 до 64 (кроме вашего).")
        return
    updated = name in app.groups
    app.groups[name] = ids
    app.save_groups()
    print(f"  Группа «{name}» {'обновлена' if updated else 'сохранена'}: "
          + ", ".join(map(str, ids)))


def send_to_many(app: App, ids: Iterable[int], text: str) -> None:
    """Каждому по очереди; ошибка одного не останавливает остальных."""
    for peer_id in ids:
        peer = app.get_peer(peer_id)
        if peer is None:
            print(f"  #{peer_id}: не в сети (не найден)")
            continue
        try:
            app.send_text(
                peer_id, text, host=peer.ip, port=peer.tcp_port, hosts=peer.ips
            )
        except BlipCliError as exc:
            print(f"  #{peer_id}: не доставлено ({exc.message})")
        else:
            print(f"  #{peer_id}: отправлено")


def write_to(app: App) -> None:
    """Один экран: выбрать группу, всех в сети, создать или удалить группу."""
    groups = app.groups
    names = list(groups)
    print("\n  a. Всем в сети")
    for i, name in enumerate(names, 1):
        print(f"  {i}. {name} ({', '.join(map(str, groups[name]))})")
    print("  m. По номерам (например 2,3,5)")
    print("  n. Создать группу" + ("   d. Удалить группу" if names else ""))
    choice = app.ask("Кому (a, m, n, d или номер группы)")

    if not choice:
        return
    if choice == "n":
        create_group(app)
        app.pause()
        return
    if choice == "d" and names:
        num = app.ask("Номер группы для удаления")
        if num.isdigit() and 1 <= int(num) <= len(names):
            removed = names[int(num) - 1]
            del groups[removed]
            app.save_groups()
            print(f"  Группа «{removed}» удалена.")
        else:
            print("  Нет такой группы.")
        app.pause()
        return

    if choice == "a":
        print()
        ids = [peer.blip_id for peer in app.peers()]
        if not ids:
            print("  Ищем всех в сети...")
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                ids = [peer.blip_id for peer in app.peers()]
                if ids:
                    break
                time.sleep(0.2)
        if not ids:
            print("  В сети никого не нашли. Проверьте, что у других открыт BLIP в той же сети.")
            app.pause()
            return
    elif choice == "m":
        raw = app.ask("Номера получателей через запятую")
        ids = _parse_ids(raw, exclude=app.identity.blip_id)
        if not ids:
            print("  Нужен хотя бы один номер от 1 до 64 (кроме вашего).")
            app.pause()
            return
    elif choice.isdigit() and 1 <= int(choice) <= len(names):
        ids = list(groups[names[int(choice) - 1]])
    else:
        print("  Нет такого пункта.")
        app.pause()
        return

    if not ids:
        print("  Никого не нашли.")
        app.pause()
        return

    text = app.ask("Текст сообщения")
    if not text:
        print("  Пустое сообщение не отправляется.")
        app.pause()
        return
    send_to_many(app, sorted(set(ids)), text)
    app.pause()


def _format_peer_table(peers) -> str:
    rows = [("НОМЕР", "ИМЯ", "СТАТУС", "АДРЕС", "ПРОТОКОЛ")]
    for peer in peers:
        status = peer.presence + (
            f" / {peer.presence_text}" if peer.presence_text else ""
        )
        rows.append(
            (
                f"#{peer.blip_id}",
                peer.display_name,
                status,
                f"{peer.ip}:{peer.tcp_port}",
                str(peer.mesh_proto),
            )
        )
    widths = [max(len(row[index]) for row in rows) for index in range(len(rows[0]))]
    lines = []
    for row in rows:
        lines.append(
            "  ".join(
                cell.ljust(widths[index]) for index, cell in enumerate(row)
            ).rstrip()
        )
    return "\n".join(lines)


def discover(app: App) -> None:
    print()
    peers = app.peers()
    if not peers:
        print("  Ищем узлы в сети...")
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline:
            peers = app.peers()
            if peers:
                break
            time.sleep(0.2)
    if not peers:
        print("  В сети никого не видно.")
        if app.discovery is None:
            print("  Поиск в сети недоступен (UDP-порт 42069 занят).")
        else:
            print("  Проверьте, что другие устройства в той же сети/VPN и у них открыт BLIP.")
        app.pause()
        return

    print("  Сейчас в сети:")
    print(_format_peer_table(peers))
    choice = app.ask("Проверить связь с номером (Enter — назад)")
    if choice.isdigit():
        peer_id = int(choice)
        peer = app.get_peer(peer_id)
        if peer is None:
            print(f"  Узел #{peer_id} сейчас не в сети.")
        else:
            print(f"  Проверяем #{peer_id}...")
            try:
                latency = app.ping(peer_id)
            except BlipCliError as exc:
                print(f"  Нет ответа: {exc.message}")
            else:
                print(f"  Ответ от #{peer_id} за {latency:.1f} мс")
        app.pause()


def inbox(app: App) -> None:
    """Показывает последние входящие; новые приходят автоматически."""
    events = app.recent_messages(40)
    print("\n--- Последние входящие ---")
    if not events:
        print("  Пока пусто.")
    else:
        for event in events:
            stamp = _clock(event.get("receivedAt") or event.get("timestamp"))
            print(f"  [{stamp}] #{event.get('from')}: {event.get('text', '')}")
    print(f"\nНовые сообщения приходят автоматически, пока меню открыто.")
    print(f"История: {INBOX}")
    app.pause()


def settings(app: App) -> None:
    while True:
        print("\n=== Настройки ===")
        print(f"  Ваш номер: #{app.identity.blip_id}")
        print(f"  Имя в сети: {app.identity.display_name}")
        print(f"  Профиль: {IDENTITY_PATH}")
        if app.tcp_port:
            print(f"  Приём: TCP {app.tcp_port} · поиск: UDP {DEFAULT_UDP_PORT}")
        print("  1. Сменить номер")
        print("  2. Показать публичный ключ")
        print("  0. Назад")
        choice = app.ask("Выбор", "0")
        if choice == "1":
            current = str(app.identity.blip_id)
            number = app.ask_number("Новый номер (1-64)", current)
            if number == current:
                print("  Номер не изменился.")
                continue
            try:
                app.change_number(int(number))
            except OSError as exc:
                print(f"  Не удалось сохранить профиль: {exc}")
            else:
                print(
                    f"  Готово: ваш номер теперь #{number}. "
                    "Собеседники увидят его при следующем объявлении."
                )
        elif choice == "2":
            print(f"  Публичный ключ: {app.identity.public_key_b64}")
            app.pause()
        elif choice in ("0", ""):
            return
        else:
            print("  Нет такого пункта.")


# --- menu --------------------------------------------------------------------

MENU = [
    ("Чат с человеком", live_chat),
    ("Написать группе или всем", write_to),
    ("Кто в сети", discover),
    ("Входящие", inbox),
    ("Настройки", settings),
    ("Выход", None),
]


def main() -> None:
    configure_stdio()
    print(BANNER)
    identity = load_or_create_identity()
    app = App(identity)
    try:
        app.start()
        print(
            f"\n  Вы — #{app.identity.blip_id}. "
            "Пока меню открыто, вы на связи и принимаете сообщения."
        )
        while True:
            online = len(app.peers())
            print("\n=== BLIP CLI ===")
            print(f"  Вы: #{app.identity.blip_id}   В сети: {online}")
            for i, (title, _) in enumerate(MENU, 1):
                print(f"  {i}. {title}")
            choice = app.ask("Цифра")
            if not choice.isdigit() or not (1 <= int(choice) <= len(MENU)):
                print("  Введите цифру из списка.")
                continue
            _, action = MENU[int(choice) - 1]
            if action is None:
                return
            action(app)
    finally:
        app.stop()


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        print("\nДо встречи!")
