"""The shared JSON bound protects every database backend from oversized overrides."""

import json

import pytest

from omnigent.db.db_models import SqlConversation
from omnigent.errors import OmnigentError
from omnigent.stores.conversation_store.overrides import (
    _SESSION_OVERRIDE_KEYS,
    decode_session_overrides,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore


@pytest.mark.parametrize("prefix", ["", "模型", 'a"b\\c'])
def test_encoded_override_limit_preserves_prior_row(
    conversation_store: SqlAlchemyConversationStore, prefix: str
) -> None:
    store = conversation_store
    conv = store.create_conversation(title="original")
    limit = SqlConversation.__table__.c.session_overrides.type.length
    overhead = len(json.dumps({"model_override": prefix}, separators=(",", ":")))
    model = prefix + "a" * (limit - overhead)
    store.update_conversation(conv.id, model_override=model)
    assert store.get_conversation(conv.id).model_override == model
    with pytest.raises(OmnigentError, match="Session overrides exceed"):
        store.update_conversation(conv.id, model_override=model + "a", title="rejected")
    saved = store.get_conversation(conv.id)
    assert saved.model_override == model
    assert saved.title == "original"


@pytest.mark.parametrize("raw", [None, "", "{}"])
def test_decoding_no_stored_overrides_returns_a_new_all_unset_dict(raw: str | None) -> None:
    """Callers read, modify and write the result, so it must never be shared."""
    first = decode_session_overrides(raw)
    assert list(first.items()) == [(key, None) for key in _SESSION_OVERRIDE_KEYS]
    first["model_override"] = "changed"
    assert decode_session_overrides(raw)["model_override"] is None


def test_routed_effort_yields_to_an_explicit_one(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    store = conversation_store
    conv = store.create_conversation()
    assert conv.reasoning_effort_source is None
    assert store.set_routed_reasoning_effort(conv.id, "low") == ("low", "smart_routing")
    assert store.set_routed_reasoning_effort(conv.id, "high") == ("high", "smart_routing")
    # The same value set explicitly takes it over, and routing leaves it alone.
    updated = store.update_conversation(conv.id, reasoning_effort="high")
    assert updated.reasoning_effort_source == "caller"
    assert store.set_routed_reasoning_effort(conv.id, "low") == ("high", "caller")
    # Clearing hands the choice back.
    store.update_conversation(conv.id, _unset_reasoning_effort=True)
    assert store.set_routed_reasoning_effort(conv.id, "low") == ("low", "smart_routing")
    assert store.set_routed_reasoning_effort(conv.id, None) == (None, None)
    assert store.set_routed_reasoning_effort("0" * 32, "low") is None


def test_effort_source_follows_create_and_fork(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    store = conversation_store
    routed = store.create_conversation(
        reasoning_effort="low", reasoning_effort_source="smart_routing"
    )
    explicit = store.create_conversation(reasoning_effort="low")
    assert routed.reasoning_effort_source == "smart_routing"
    assert explicit.reasoning_effort_source == "caller"
    assert store.fork_conversation(routed.id).reasoning_effort_source == "smart_routing"
    pinned = store.fork_conversation(
        routed.id, override_reasoning_effort="high", override_reasoning_effort_set=True
    )
    assert (pinned.reasoning_effort, pinned.reasoning_effort_source) == ("high", "caller")


def test_refused_effort_update_restores_the_routed_source(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    store = conversation_store
    previous = store.create_conversation(
        reasoning_effort="low", reasoning_effort_source="smart_routing"
    )
    attempted = store.update_conversation(previous.id, reasoning_effort="high")
    store.restore_session_settings_if_matches(previous.id, previous=previous, attempted=attempted)
    restored = store.get_conversation(previous.id)
    assert (restored.reasoning_effort, restored.reasoning_effort_source) == (
        "low",
        "smart_routing",
    )


def test_a_reported_effort_keeps_the_source_unless_chosen_in_the_terminal(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    store = conversation_store
    conv = store.create_conversation(
        reasoning_effort="high", reasoning_effort_source="smart_routing"
    )
    for effort, report, source in (
        ("high", "observed", "smart_routing"),
        # Fitted to the model by Omnigent: still the router's pick.
        ("medium", "applied", "smart_routing"),
        ("low", "observed", "caller"),
        ("medium", "applied", "caller"),
    ):
        result = store.update_conversation_with_changes(
            conv.id, reasoning_effort=effort, effort_report=report
        )
        assert result.conversation.reasoning_effort_source == source


def test_a_refused_resend_of_the_routed_effort_restores_its_source(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    store = conversation_store
    previous = store.create_conversation(
        reasoning_effort="high", reasoning_effort_source="smart_routing"
    )
    attempted = store.update_conversation(previous.id, reasoning_effort="high")
    assert attempted.reasoning_effort_source == "caller"
    store.restore_session_settings_if_matches(previous.id, previous=previous, attempted=attempted)
    restored = store.get_conversation(previous.id)
    assert restored.reasoning_effort_source == "smart_routing"


def test_a_terminal_default_is_nobodys_choice(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    store = conversation_store
    conv = store.create_conversation()
    store.update_conversation_with_changes(
        conv.id, reasoning_effort="medium", effort_report="applied"
    )
    assert store.get_conversation(conv.id).reasoning_effort_source == "default"
    # Without a pick it stays on record; a pick replaces it.
    assert store.set_routed_reasoning_effort(conv.id, None) == ("medium", "default")
    assert store.set_routed_reasoning_effort(conv.id, "high") == ("high", "smart_routing")
