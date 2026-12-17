"""A customer's pick served through the lazy host (`python -m loom.api`'s wiring: a `PendingStorage` over an
existing store, `LazyCommands` over `build_commands`) records the customer turn's `choice`, as a pick served
over `Commands` does (goal 19). The store is written through `PendingStorage.append_turn` and the turn is
taken through `LazyCommands.take_turn`; each of those drops `choice` in its own mutation, and this test fails on either.
"""

from __future__ import annotations

from loom.api.lazy_storage import PendingStorage
from loom.core.__main__ import build_commands
from loom.core.commands import LazyCommands
from loom.storage import SqliteStorageBackend

from .support import SignedInClient, signed_app
from .test_chat_choices_turns import _Fixed, _offering
from .test_chat_kind import _CHOICES
from .test_chat_takeover import _chat
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

_PRICES = {"id": "prices", "label": "Precios"}


def test_pick_through_lazy_host_is_recorded(tmp_path, monkeypatch):
    bundle = _chat(choices=_CHOICES)
    SqliteStorageBackend(bundle, base_dir=tmp_path).close()  # `python -m loom.core` made the store
    pending = PendingStorage(bundle, base_dir=tmp_path)
    transport = _Fixed(_offering("hola", ["hours", "prices"]))
    monkeypatch.setattr("loom.core.__main__._model_transport", lambda b, who: transport)
    served = signed_app(bundle, pending, commands=LazyCommands(lambda: build_commands(bundle, pending)))
    client = SignedInClient(served, base_url="http://127.0.0.1")
    customer = {"channel": "web", "customer": "cust-a"}
    conversation = client.post("/conversations", json=customer).json()["id"]

    said = client.post(f"/conversations/{conversation}/turns", json={"text": "hi", **customer})
    picked = client.post(f"/conversations/{conversation}/turns", json={"choice": "prices", **customer})

    assert said.status_code == 200 and picked.status_code == 200, picked.text
    read = client.get(f"/conversations/{conversation}/turns").json()["turns"]
    assert read[2]["role"] == "customer" and read[2]["choice"] == _PRICES and read[2]["text"] == "Precios"
    assert read[0]["choice"] is None and read[1]["choice"] is None
    pending.close()
