"""Stops new connections while a replay runs."""

from __future__ import annotations

import errno
import socket
import sys
from collections.abc import Callable
from typing import Any

from twisted.internet.interfaces import IHostnameResolver, IHostResolution
from zope.interface import implementer  # type: ignore[import-untyped]

# Called with a description of what the code tried to reach.
OnAttempt = Callable[[str], None]

# How to find the address among the arguments of each function. Without one, a
# message uses a connection that is already open, such as one between two parts of
# this process.
SOCKET_METHODS: dict[str, Callable[[Any], Any]] = {
    "connect": lambda args: args[0],
    "connect_ex": lambda args: args[0],
    "sendto": lambda args: args[-1],
    "sendmsg": lambda args: args[3] if len(args) > 3 else None,
}
LOOKUPS: dict[str, Callable[[Any], Any]] = {
    "getaddrinfo": lambda args: args[:2],
    "gethostbyaddr": lambda args: args[0],
    "gethostbyname": lambda args: args[0],
    "gethostbyname_ex": lambda args: args[0],
    "getnameinfo": lambda args: args[0],
}


class ConnectionBlockedError(OSError):
    """Code of the project tried to connect to something during a replay."""


class _Block:
    """Refuses connections in the whole process while a replay is active.

    Other code can keep a reference to one of our functions for ever, for example
    if it is imported during a replay. So each function works normally again when
    no replay is active, also if it cannot be removed.
    """

    def __init__(self) -> None:
        self._watchers: list[OnAttempt] = []
        self._undo: list[Callable[[], None]] = []

    @property
    def is_active(self) -> bool:
        return bool(self._watchers)

    def add(self, on_attempt: OnAttempt) -> None:
        if not self._watchers:
            for name, find_address in SOCKET_METHODS.items():
                self._replace(socket.socket, name, find_address)
            for name, find_address in LOOKUPS.items():
                self._replace(socket, name, find_address)
            self._replace_twisted_resolver()
        self._watchers.append(on_attempt)

    def remove(self, on_attempt: OnAttempt) -> None:
        self._watchers.remove(on_attempt)
        if not self._watchers:
            for undo in self._undo:
                undo()
            self._undo.clear()

    def report(self, address: Any) -> str:
        """Tell every replay about an attempt, and return the error message."""
        target = _describe(address)
        for on_attempt in self._watchers.copy():
            on_attempt(target)
        return f"Connections are blocked during a replay. This one was to {target}"

    def _replace(
        self, owner: Any, name: str, find_address: Callable[[Any], Any]
    ) -> None:
        is_own = name in vars(owner)
        original = getattr(owner, name)
        is_method = owner is socket.socket

        def refuse(*args: Any, **kwargs: Any) -> Any:
            found = [*args, *kwargs.values()][is_method:]
            address = find_address(found) if found else ""
            if not self.is_active or address is None:
                return original(*args, **kwargs)
            raise ConnectionBlockedError(errno.EACCES, self.report(address))

        def undo() -> None:
            if vars(owner).get(name) is not refuse:
                return
            if is_own:
                setattr(owner, name, original)
            else:
                # The class inherits this method.
                delattr(owner, name)

        setattr(owner, name, refuse)
        self._undo.append(undo)

    def _replace_twisted_resolver(self) -> None:
        """Twisted keeps its own reference to getaddrinfo()."""
        if "twisted.internet.reactor" not in sys.modules:
            return
        reactor: Any = sys.modules["twisted.internet.reactor"]
        if not hasattr(reactor, "installNameResolver"):
            return
        simple_resolver = reactor.resolver
        refusing = _RefusingResolver(self)
        refusing.original = reactor.installNameResolver(refusing)

        def undo() -> None:
            if reactor.nameResolver is refusing:
                reactor.installNameResolver(refusing.original)
                reactor.resolver = simple_resolver

        self._undo.append(undo)


@implementer(IHostResolution)
class _NoResolution:
    def __init__(self, name: str) -> None:
        self.name = name

    def cancel(self) -> None:
        pass


@implementer(IHostnameResolver)
class _RefusingResolver:
    """Finds no address for any name."""

    original: Any

    def __init__(self, block: _Block) -> None:
        self._block = block

    def resolveHostName(
        self, resolutionReceiver: Any, hostName: str, *args: Any, **kwargs: Any
    ) -> Any:
        if not self._block.is_active:
            return self.original.resolveHostName(
                resolutionReceiver, hostName, *args, **kwargs
            )
        self._block.report(hostName)
        resolution = _NoResolution(hostName)
        resolutionReceiver.resolutionBegan(resolution)
        resolutionReceiver.resolutionComplete()
        return resolution


_block = _Block()


def block_connections(on_attempt: OnAttempt) -> Callable[[], None]:
    """Refuse connections and name lookups until the returned function is called.

    It does not stop libraries written in C, such as curl and some database
    drivers, other processes, or connections that were open before.
    """
    _block.add(on_attempt)
    return lambda: _block.remove(on_attempt)


def _describe(address: Any) -> str:
    if isinstance(address, (tuple, list)):
        parts = [part for part in address[:2] if part is not None]
        return ":".join(map(_describe, parts))
    if isinstance(address, bytes):
        return address.decode(errors="replace")
    return str(address)
