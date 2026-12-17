"""Validation of listeners inherited from the server launcher."""

from __future__ import annotations

import os
import socket

import click
import pytest

from omnigent.server_listener import inherited_server_listener


def test_accepts_a_listening_stream_socket() -> None:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(5)
        with inherited_server_listener(os.dup(listener.fileno())) as inherited:
            assert inherited.getsockname() == listener.getsockname()


def test_rejects_an_unbound_socket() -> None:
    with socket.socket() as candidate:
        with pytest.raises(click.UsageError, match="already be listening"):
            inherited_server_listener(os.dup(candidate.fileno()))


def test_rejects_a_connected_socket() -> None:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(5)
        with socket.create_connection(listener.getsockname()) as client:
            with pytest.raises(click.UsageError, match="already be listening"):
                inherited_server_listener(os.dup(client.fileno()))
