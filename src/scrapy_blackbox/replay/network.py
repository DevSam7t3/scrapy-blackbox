"""Stops new connections while a replay runs."""

from __future__ import annotations

import socket
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

# The position of the address among the arguments, without the socket itself.
SOCKET_METHODS = {"connect": 0, "connect_ex": 0, "sendto": -1, "sendmsg": 3}
LOOKUPS = ("getaddrinfo", "gethostbyname", "gethostbyname_ex", "gethostbyaddr")

_MISSING: Any = object()


class ConnectionBlockedError(OSError):
    """Code of the project tried to connect to something during a replay."""


@contextmanager
def blocked_connections(on_attempt: Callable[[str], None]) -> Iterator[None]:
    """Refuse connections and name lookups made with Python's sockets.

    This affects the whole process, so run one replay at a time. It does not stop
    libraries written in C, such as curl and some database drivers, other
    processes, or connections that were open before.
    """
    replacements: list[tuple[Any, str, Any]] = [
        (socket.socket, name, _refuse_method(name, position, on_attempt))
        for name, position in SOCKET_METHODS.items()
    ]
    replacements += [(socket, name, _refuse_lookup(on_attempt)) for name in LOOKUPS]
    # The class inherits these methods, so most of them are not its own.
    originals = [vars(owner).get(name, _MISSING) for owner, name, _ in replacements]
    try:
        for owner, name, replacement in replacements:
            setattr(owner, name, replacement)
        yield
    finally:
        for (owner, name, replacement), original in zip(
            replacements, originals, strict=True
        ):
            if vars(owner).get(name) is not replacement:
                continue
            if original is _MISSING:
                delattr(owner, name)
            else:
                setattr(owner, name, original)


def _refuse_method(
    name: str, position: int, on_attempt: Callable[[str], None]
) -> Callable[..., Any]:
    original = getattr(socket.socket, name)

    def method(self: socket.socket, *args: Any) -> Any:
        if name == "sendmsg" and len(args) <= position:
            # Without an address it uses a connection that is already open, such
            # as one between two parts of this process.
            return original(self, *args)
        raise _blocked(args[position] if args else None, on_attempt)

    return method


def _refuse_lookup(on_attempt: Callable[[str], None]) -> Callable[..., Any]:
    def lookup(host: Any = None, port: Any = None, *args: Any, **kwargs: Any) -> Any:
        raise _blocked(host if port is None else (host, port), on_attempt)

    return lookup


def _blocked(address: Any, on_attempt: Callable[[str], None]) -> ConnectionBlockedError:
    target = _describe(address)
    on_attempt(target)
    return ConnectionBlockedError(
        f"Connections are blocked during a replay. This one was to {target}"
    )


def _describe(address: Any) -> str:
    if isinstance(address, tuple) and len(address) >= 2:
        return f"{address[0]}:{address[1]}"
    if isinstance(address, bytes):
        return address.decode(errors="replace")
    return str(address)
