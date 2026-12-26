"""Failover decisions of the server: chains, pins, allowlists, end states, persistence."""

from __future__ import annotations

import time
from types import SimpleNamespace
from uuid import uuid4

import pytest

from omnigent.errors import OmnigentError
from omnigent.fallback import PURPOSE_LABEL, parse_fallback
from omnigent.server import model_fallback
from omnigent.server.model_availability import PROBE_LEASE_S, ProviderMonitor, Target
from omnigent.server.model_fallback import (
    CHAIN_LABEL,
    ROUTED_MODEL_LABEL,
    STRICT_LABEL,
    WAIT_LABEL,
    ResumeScheduler,
)
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.provider_health_store import ProviderHealthStore
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore

CONFIG = {
    "enabled": True,
    "purposes": {"review": "review"},
    "chains": {
        "economy": [
            {"provider": "primary", "model": "small"},
            {"provider": "reserve", "model": "large"},
        ],
        "review": {
            "strict": True,
            "entries": [
                {"provider": "judge", "model": "critic"},
                {"provider": "reserve", "model": "second-critic"},
            ],
        },
    },
}
CATALOG: dict[str, set[str]] = {name: set() for name in ("primary", "reserve", "judge")}


def _monitor(store=None, fingerprint="", **overrides):
    return ProviderMonitor(parse_fallback({**CONFIG, **overrides}, CATALOG), store, fingerprint)


def _conv(labels=None, override=None, **fields):
    defaults = {
        "id": "conv_1",
        "labels": labels or {},
        "model_fallback_override": override,
        "project_id": None,
        "agent_id": None,
        "sub_agent_name": None,
        "parent_conversation_id": None,
        "model_override": None,
        "title": None,
    }
    return SimpleNamespace(**{**defaults, **fields})


def _fail(monitor, target, reason="credit", now=1000.0, attempt="a"):
    item = {"router_source": "fallback", "reason": reason, "from_target": target}
    assert monitor.record_decision("owner", {**item, "decision_id": attempt}, now)


# AC-6, AC-7
def test_purpose_names_a_strict_chain_that_survives_config_loss():
    monitor = _monitor()
    directive = model_fallback.turn_directive(
        monitor, _conv({PURPOSE_LABEL: "review"}), model="small", routed=False
    )
    assert (directive.chain_id, directive.strict, directive.outside) == ("review", True, True)
    # The label written at creation keeps the chain strict after it left the config.
    gone = _monitor(purposes={}, chains={"economy": CONFIG["chains"]["economy"]})
    labels = {CHAIN_LABEL: "review", STRICT_LABEL: "true"}
    directive = model_fallback.turn_directive(gone, _conv(labels), model="critic", routed=False)
    assert directive.strict and directive.outside
    assert model_fallback.following_entries(gone.settings, directive, "critic", None) == []


# AC-7
def test_routed_model_records_its_only_chain(monkeypatch):
    monitor = _monitor()
    monkeypatch.setattr(model_fallback, "_monitor", lambda: monitor)
    assert model_fallback.routed_labels({}, "small") == {
        ROUTED_MODEL_LABEL: "small",
        CHAIN_LABEL: "economy",
        STRICT_LABEL: "false",
    }
    twice = _monitor(chains={**CONFIG["chains"], "other": CONFIG["chains"]["economy"]})
    monkeypatch.setattr(model_fallback, "_monitor", lambda: twice)
    assert model_fallback.routed_labels({}, "small") == {ROUTED_MODEL_LABEL: "small"}
    # A chain recorded by routing ends once the session runs another model.
    labels = {CHAIN_LABEL: "economy", STRICT_LABEL: "false"}
    assert model_fallback.session_chain(monitor.settings, labels, "small") is not None
    assert model_fallback.session_chain(monitor.settings, labels, "critic") is None
    monkeypatch.setattr(model_fallback, "_monitor", lambda: None)
    assert model_fallback.creation_labels({PURPOSE_LABEL: "review"}, "small") == {}


# AC-6
def test_strict_chain_limits_the_model_of_a_new_session(monkeypatch):
    monkeypatch.setattr(model_fallback, "_monitor", lambda: _monitor())
    labels = {PURPOSE_LABEL: "review"}
    assert model_fallback.strict_creation_model(labels, "pi") == "critic"
    assert model_fallback.strict_creation_model(labels, "pi", lambda: "reserve") == "second-critic"
    with pytest.raises(OmnigentError, match="on provider 'primary'"):
        model_fallback.strict_creation_model(labels, "pi", lambda: "primary")
    with pytest.raises(OmnigentError, match="no model for harness"):
        model_fallback.strict_creation_model(labels, "claude-sdk")
    with pytest.raises(OmnigentError, match="not in the strict fallback chain"):
        model_fallback.require_strict_model(labels, "small")
    model_fallback.require_strict_model(labels, "critic")
    assert model_fallback.strict_refusal(labels, "critic[1m]", "judge") is None
    assert model_fallback.strict_refusal(labels, "critic", "reserve") is not None
    assert model_fallback.strict_refusal(labels, None, "judge") is not None
    model_fallback.require_strict_model({}, "small")
    assert model_fallback.strict_creation_model({}, "claude-sdk") is None


# AC-17
@pytest.mark.parametrize(
    ("override", "labels", "parent", "routed", "switch"),
    [
        (None, {}, None, False, False),
        ("on", {}, None, False, True),
        (None, {ROUTED_MODEL_LABEL: "small"}, None, False, True),
        ("off", {ROUTED_MODEL_LABEL: "small"}, None, False, False),
        ("off", {}, None, True, False),
        (None, {ROUTED_MODEL_LABEL: "large"}, None, False, False),
        (None, {}, {ROUTED_MODEL_LABEL: "small"}, False, True),
        (None, {}, None, True, True),
    ],
)
def test_manual_pin_never_switches_without_the_override(override, labels, parent, routed, switch):
    directive = model_fallback.turn_directive(
        _monitor(),
        _conv(labels, override, model_override="small"),
        model="small",
        pinned="small",
        routed=routed,
        parent=_conv(parent) if parent is not None else None,
    )
    assert directive.switch is switch


# AC-17
def test_agent_default_model_may_switch():
    directive = model_fallback.turn_directive(_monitor(), _conv(), model="small", routed=False)
    assert directive.switch and directive.chain_id is None and not directive.outside


# AC-16
def test_allowlists_of_project_and_agent_intersect():
    monitor = _monitor(
        provider_allowlist={"proj": ["primary", "reserve"], "helper": ["reserve", "judge"]}
    )
    conv = _conv(project_id="proj")
    alone = model_fallback.turn_directive(monitor, conv, model="small", routed=True)
    both = model_fallback.turn_directive(monitor, conv, model="small", routed=True, agent="helper")
    assert alone.providers == ["primary", "reserve"] and both.providers == ["reserve"]
    free = model_fallback.turn_directive(monitor, _conv(), model="small", routed=True)
    assert free.providers is None


# AC-16
@pytest.mark.parametrize("sender_names_agent", [True, False])
def test_allowlist_covers_sub_agents_and_turns_without_an_agent_name(
    monkeypatch, sender_names_agent
):
    monitor = _monitor(
        provider_allowlist={"lead": ["primary", "reserve"], "helper": ["primary", "judge"]}
    )
    agents = SimpleNamespace(get=lambda agent_id: SimpleNamespace(name="lead"))
    monkeypatch.setattr("omnigent.runtime.get_agent_store", lambda: agents)
    directive = model_fallback.turn_directive(
        monitor,
        _conv(agent_id="agent_1", sub_agent_name="helper"),
        model="small",
        routed=True,
        agent="lead" if sender_names_agent else None,
    )
    assert directive.providers == ["primary"]


# AC-1, AC-20
def test_observe_mode_decides_nothing():
    monitor = _monitor(mode="observe")
    conv = _conv({PURPOSE_LABEL: "review"})
    assert model_fallback.turn_directive(monitor, conv, model="small", routed=False) is None


# AC-3
def test_only_one_session_probes_a_recovering_target():
    monitor = _monitor()
    _fail(monitor, "primary/small")
    primary = monitor.target("owner", "primary", "small")
    expired = monitor.registry.health(primary).open_until + 1
    assert monitor.snapshot("owner", expired, [primary], "first", primary) == []
    (blocked,) = monitor.snapshot("owner", expired, [primary], "second", primary)
    assert blocked["model"] == "small" and blocked["open_for_s"] > 0
    # A probe whose turn never reported frees the target after its lease.
    later = expired + PROBE_LEASE_S + 1
    assert monitor.snapshot("owner", later, [primary], "second", primary) == []
    # The first session's turn ends late; its probe is no longer the current one.
    monitor.finish_probe("first", later)
    assert monitor.registry.health(primary).state == "half_open"
    monitor.finish_probe("second", later)
    assert monitor.registry.health(primary).state == "closed"


# AC-3
def test_a_turn_that_left_the_probed_target_does_not_close_it():
    monitor = _monitor()
    _fail(monitor, "primary/small")
    primary = monitor.target("owner", "primary", "small")
    expired = monitor.registry.health(primary).open_until + 1
    assert monitor.snapshot("owner", expired, [primary], "first", primary) == []
    # The executor skipped the primary; the reserve answered.
    monitor.note_report("first", "primary/small")
    monitor.finish_probe("first", expired + 1)
    assert monitor.registry.health(primary).state == "open"


# AC-3
@pytest.mark.parametrize(
    ("moved", "state"), [("reserve/large", "closed"), ("judge/x", "open"), (None, "open")]
)
def test_only_the_target_that_served_the_turn_recovers(moved, state):
    monitor = _monitor()
    _fail(monitor, "primary/small", "auth")
    _fail(monitor, "reserve/large", attempt="b")
    primary = monitor.target("owner", "primary", "small")
    reserve = monitor.target("owner", "reserve", "large")
    expired = monitor.registry.health(reserve).open_until + 1
    monitor.snapshot("owner", expired, [primary, reserve], "first", primary)
    # A target in between that the executor skipped is not named in any report.
    if moved is not None:
        monitor.note_report("first", "primary/small")
        monitor.note_move("first", moved)
    monitor.finish_probe("first", expired + 1)
    assert monitor.registry.health(reserve).state == state


# AC-3
def test_interrupted_probe_does_not_answer_for_the_next_turn():
    monitor = _monitor()
    _fail(monitor, "primary/small")
    primary = monitor.target("owner", "primary", "small")
    reserve = monitor.target("owner", "reserve", "large")
    expired = monitor.registry.health(primary).open_until + 1
    assert monitor.snapshot("owner", expired, [primary], "first", primary) == []
    # The turn was interrupted. The session's next one runs on the reserve.
    monitor.snapshot("owner", expired + 1, [reserve], "first", reserve)
    monitor.finish_probe("first", expired + 2)
    assert monitor.registry.health(primary).state == "open"
    assert monitor.snapshot("owner", expired + 3, [primary], "second", primary) == []


# AC-3
def test_auth_failure_stays_open_until_reset():
    monitor = _monitor()
    _fail(monitor, "primary/small", "auth")
    primary = monitor.target("owner", "primary", "small")
    (row,) = monitor.snapshot("owner", 10**9, [primary], "first", primary)
    assert row["reason"] == "auth" and row["open_for_s"] is None
    monitor.registry.reset(primary)
    assert monitor.snapshot("owner", 10**9) == []


# AC-18
def test_health_survives_a_restart(db_uri):
    store = ProviderHealthStore(db_uri)
    first = _monitor(store, "config-1")
    _fail(first, "primary/small", now=1000)
    _fail(first, "judge/critic", "auth", now=1000)
    first.save()
    restarted = _monitor(ProviderHealthStore(db_uri), "config-1")
    restarted.load()
    for provider, model in (("primary", "small"), ("judge", "critic")):
        target = first.target("owner", provider, model)
        assert restarted.registry.health(target) == first.registry.health(target)
    # A changed provider configuration ends an auth block, but not a cooldown.
    changed = _monitor(ProviderHealthStore(db_uri), "config-2")
    changed.load()
    assert changed.registry.health(first.target("owner", "judge", "critic")).state == "closed"
    assert changed.registry.health(first.target("owner", "primary", "small")).state == "open"
    restarted.registry.reset(first.target("owner", "primary", "small"))
    restarted.save()
    assert [target["provider"] for target, _health in store.load()] == ["judge"]


# AC-18
def test_unavailable_store_keeps_health_in_memory(caplog):
    class Broken:
        def load(self):
            raise OSError("no database")

        def save(self, rows, now):
            raise OSError("no database")

    monitor = _monitor(Broken())
    monitor.load()
    _fail(monitor, "primary/small")
    monitor.save()
    monitor.save()
    assert monitor.registry.health(monitor.target("owner", "primary", "small")).state == "open"
    assert "unavailable" in caplog.text and caplog.text.count("not stored") == 1


# AC-18
def test_save_keeps_what_it_did_not_store(monkeypatch):
    class Flaky:
        def __init__(self):
            self.saved, self.broken = [], True

        def load(self):
            return []

        def save(self, rows, now):
            if self.broken:
                raise OSError("no database")
            self.saved += [key["provider"] for key, _health in rows]

    store = Flaky()
    monitor = _monitor(store)
    _fail(monitor, "primary/small")
    monkeypatch.setattr("omnigent.server.model_availability.current_workspace_id", lambda: 7)
    judge = Target("owner", "judge", "judge", "critic", workspace=7)
    assert monitor.registry.failure(judge, "b", "credit", 1000.0)
    monitor.save()
    store.broken = False
    monitor.save()
    assert store.saved == ["judge"]
    monkeypatch.undo()
    monitor.save()
    assert store.saved == ["judge", "primary"]


class _Stores:
    def __init__(self, db_uri):
        self.agent = SqlAlchemyAgentStore(db_uri).create(uuid4().hex, "helper", "bundle")
        self.conversations = SqlAlchemyConversationStore(db_uri)
        self.tasks = SqlAlchemyScheduledTaskStore(db_uri)
        self.events: list[tuple[str, str]] = []

    def resumes(self):
        return ResumeScheduler(
            self.tasks,
            lambda task: self.events.append(("add", task.id)),
            lambda task_id: self.events.append(("remove", task_id)),
        )


@pytest.fixture
def stores(db_uri):
    return _Stores(db_uri)


def _settle(monitor, stores, conv, now):
    return model_fallback.settle(
        monitor, stores.conversations, conv, None, "owner", "primary/small", now
    )


# AC-14, AC-18
def test_unattended_session_waits_and_continues_at_the_root(stores):
    now = float(int(time.time()))
    monitor = _monitor(
        chains={"economy": [{"provider": "primary", "model": "small"}]}, purposes={}
    )
    monitor.resumes = stores.resumes()
    root = stores.conversations.create_conversation(agent_id=stores.agent.id, title="lead")
    child = stores.conversations.create_conversation(
        agent_id=stores.agent.id, parent_conversation_id=root.id, kind="sub_agent", title="worker"
    )
    _fail(monitor, "primary/small", now=now)
    end = _settle(monitor, stores, child, now)
    assert end["end_state"] == "wait"
    child = stores.conversations.get_conversation(child.id)
    pending = model_fallback.PendingResume.read(child.labels)
    open_until = monitor.registry.health(monitor.target("owner", "primary", "small")).open_until
    assert open_until <= pending.resume_at <= open_until + 90 and pending.resume_at % 60 == 0
    task = stores.tasks.get(pending.task_id)
    assert (task.session_id, task.session_mode, task.kind) == (root.id, "continue", "reminder")
    assert child.id in task.prompt and "COUNT=1" in task.rrule
    # The same failure reported twice schedules one resume.
    assert _settle(monitor, stores, child, now) == end
    assert stores.events == [("add", pending.task_id)]
    # A message that arrives first takes the task away again.
    model_fallback.drop_pending_resume(monitor, stores.conversations, child, now + 1)
    assert stores.events[-1] == ("remove", pending.task_id)
    assert not stores.conversations.get_conversation(child.id).labels.get(WAIT_LABEL)


# AC-14
def test_wait_ends_in_stop_after_the_maximum(stores):
    now = float(int(time.time()))
    monitor = _monitor(exhausted={"max_wait_s": 1800})
    monitor.resumes = stores.resumes()
    root = stores.conversations.create_conversation(agent_id=stores.agent.id)
    child = stores.conversations.create_conversation(
        agent_id=stores.agent.id, parent_conversation_id=root.id, kind="sub_agent"
    )
    child.labels[WAIT_LABEL] = f"task|{int(now) - 60}|{int(now) - 1700}"
    for target in ("primary/small", "reserve/large"):
        _fail(monitor, target, now=now)
    assert _settle(monitor, stores, child, now) == {"end_state": "stop"}
    assert stores.events == []


# AC-14
@pytest.mark.parametrize(
    ("exhausted", "reason", "scheduler", "expected"),
    [
        ({}, "credit", True, "ask"),
        ({"attended": "stop"}, "credit", True, "stop"),
        ({"attended": "wait"}, "auth", True, "ask"),
        ({"attended": "wait"}, "credit", False, "ask"),
        ({"attended": "wait"}, "credit", True, "wait"),
    ],
)
def test_attended_session_always_ends_in_a_named_state(
    stores, exhausted, reason, scheduler, expected
):
    now = float(int(time.time()))
    monitor = _monitor(
        chains={"economy": [{"provider": "primary", "model": "small"}]},
        purposes={},
        exhausted=exhausted,
    )
    monitor.resumes = stores.resumes() if scheduler else None
    conv = stores.conversations.create_conversation(agent_id=stores.agent.id)
    _fail(monitor, "primary/small", reason, now=now)
    end = _settle(monitor, stores, conv, now)
    assert end["end_state"] == expected
    assert ("resume_at" in end) is (expected == "wait")


# AC-12, AC-14
@pytest.mark.parametrize("usable", [None, ["primary/small"], ["primary/small", "reserve/large"]])
def test_wait_counts_only_targets_the_session_can_use(stores, usable):
    now = float(int(time.time()))
    monitor = _monitor()
    monitor.resumes = stores.resumes()
    root = stores.conversations.create_conversation(agent_id=stores.agent.id)
    child = stores.conversations.create_conversation(
        agent_id=stores.agent.id, parent_conversation_id=root.id, kind="sub_agent"
    )
    _fail(monitor, "primary/small", now=now)
    model_fallback.settle(
        monitor, stores.conversations, child, None, "owner", "primary/small", now, usable
    )
    child = stores.conversations.get_conversation(child.id)
    resume_at = model_fallback.PendingResume.read(child.labels).resume_at
    open_until = monitor.registry.health(monitor.target("owner", "primary", "small")).open_until
    # The healthy reserve shortens the wait only for a session that can run on it.
    earliest = now if usable and len(usable) == 2 else open_until
    assert earliest <= resume_at <= earliest + 90


# AC-3
def test_an_answer_from_another_chain_model_closes_no_breaker():
    monitor = _monitor()
    small, large = (t for t in monitor.targets("owner") if t.model in ("small", "large"))
    monitor.registry.failure(small, "a", "credit", 0)
    later = 10**6
    for model, state in ((large.model, "open"), ("small-dated", "closed")):
        monitor.snapshot("owner", later, [small], "first", small)
        monitor.finish_probe("first", later + 1, model=model)
        assert monitor.registry.health(small).state == state


# AC-3, FR-021
@pytest.mark.parametrize(
    ("configured", "label", "reported", "expected"),
    [
        ("small", "|large", "large", ("small", True)),
        (None, None, "small", ("small", False)),
        (None, "", "small", (None, True)),
        (None, "|small", "large", ("small", True)),
        ("alias", "alias|small", "large", ("small", True)),
        # The agent was configured anew since the label was written.
        ("other", "alias|small", "large", ("other", True)),
        ("other", None, "unlisted", ("other", True)),
        (None, "|small|send", "large", ("small", True)),
    ],
)
def test_default_model_ignores_reports_of_turns_with_a_named_model(
    configured, label, reported, expected
):
    labels = {} if label is None else {model_fallback.DEFAULT_MODEL_LABEL: label}
    conv = _conv(labels)
    conv.reported_model = reported
    assert model_fallback.default_model(_monitor(), conv, configured) == expected


# AC-3
def test_a_turn_names_the_default_only_after_another_model_ran():
    left = model_fallback.left_default_label
    key = model_fallback.DEFAULT_MODEL_LABEL
    assert left(None, None, "small") == {key: "|small|send"}
    assert left("|small", None, None) == {key: "|small|send"}
    # A configured model comes back by itself.
    assert left(None, "alias", "small") == {key: "alias|small"}
    for known in ("|small|send", "alias|small", "", None):
        assert left(known, None, None) == {}
    assert model_fallback.default_model_label(None, "new", "|small|send") == {key: "|new|send"}
    send = model_fallback.default_to_send
    assert send({key: "|small|send"}, None) == "small"
    assert send({key: "|small"}, None) is None and send({}, None) is None
    assert send({key: "|small|send"}, "configured") is None


# AC-6
def test_a_strict_session_that_changes_only_its_model_keeps_its_provider():
    monitor = _monitor()
    directive = model_fallback.turn_directive(
        monitor, _conv({PURPOSE_LABEL: "review"}), model="critic", routed=False, provider="reserve"
    )
    assert directive.outside
    following = model_fallback.next_entries

    def models(runs_on):
        entries = following(monitor.settings, directive, "critic", runs_on, runs_on=runs_on)[1]
        return [entry.model for entry in entries]

    assert models("reserve") == ["second-critic"]
    assert models("primary") == []


# AC-14
def test_a_target_outside_a_strict_chain_is_not_waited_for(stores):
    monitor = _monitor(chains={"economy": CONFIG["chains"]["economy"]}, purposes={})
    monitor.resumes = stores.resumes()
    root = stores.conversations.create_conversation(agent_id=stores.agent.id)
    child = stores.conversations.create_conversation(
        agent_id=stores.agent.id, parent_conversation_id=root.id, kind="sub_agent"
    )
    child.labels.update({CHAIN_LABEL: "review", STRICT_LABEL: "true"})
    assert _settle(monitor, stores, child, time.time()) == {"end_state": "stop"}
    assert stores.events == []


# AC-6
def test_fork_starts_inside_the_strict_chain(monkeypatch):
    monkeypatch.setattr(model_fallback, "_monitor", lambda: _monitor())
    labels = {PURPOSE_LABEL: "review"}
    fork = model_fallback.strict_fork_model
    assert fork(labels, None, "critic", "pi") is None
    assert fork(labels, None, "small", "pi") == "critic"
    assert fork(labels, None, None, "pi") == "critic"
    assert fork(labels, "second-critic", None, "pi") is None
    assert fork({}, "small", None, "pi") is None
    with pytest.raises(OmnigentError, match="not in the strict fallback chain"):
        fork(labels, "small", "critic", "pi")


# AC-14
def test_fork_does_not_take_over_a_pending_resume(stores):
    source = stores.conversations.create_conversation(agent_id=stores.agent.id)
    stores.conversations.set_labels(source.id, {WAIT_LABEL: "task|100|40", CHAIN_LABEL: "review"})
    fork = stores.conversations.fork_conversation(source.id, title="copy")
    assert WAIT_LABEL not in fork.labels and fork.labels[CHAIN_LABEL] == "review"


# AC-14
def test_finished_turn_clears_a_wait_but_the_resume_itself_keeps_its_start(stores):
    monitor = _monitor()
    monitor.resumes = stores.resumes()
    conv = stores.conversations.create_conversation(agent_id=stores.agent.id)
    conv.labels[WAIT_LABEL] = "task|100|40"
    model_fallback.drop_pending_resume(monitor, stores.conversations, conv, 100)
    assert conv.labels[WAIT_LABEL] == "task|100|40"
    model_fallback.drop_pending_resume(monitor, stores.conversations, conv, 130, done=True)
    assert WAIT_LABEL not in conv.labels and stores.events == []


# AC-8
def test_routing_candidates_stay_in_the_chain(monkeypatch):
    from omnigent.runtime import get_caps
    from omnigent.server.smart_routing import _quota_eligible

    monitor = _monitor()
    monkeypatch.setattr(get_caps(), "provider_monitor", monitor)
    offered = {"pi": ["small", "critic", "second-critic"], "codex": ["large"]}
    chain = model_fallback.chain_models({PURPOSE_LABEL: "review"})
    assert _quota_eligible(offered, None, chain) == ({"pi": ["critic", "second-critic"]}, False)
    _fail(monitor, "judge/critic", now=time.time())
    assert _quota_eligible(offered, "owner", chain) == ({"pi": ["second-critic"]}, True)
    # All blocked: the last request stays inside the chain.
    _fail(monitor, "reserve/second-critic", now=time.time())
    assert _quota_eligible(offered, "owner", chain)[0] == {"pi": ["critic", "second-critic"]}
    # Outside: a strict chain leaves nothing to route, any other chain leaves the offer alone.
    assert _quota_eligible({"codex": ["large"]}, "owner", chain) == ({}, False)
    economy = model_fallback.chain_models({CHAIN_LABEL: "economy"})
    assert _quota_eligible({"codex": ["critic"]}, None, economy) == ({"codex": ["critic"]}, False)
    assert model_fallback.chain_models({}) is None


# AC-7
def test_unknown_labels_are_server_owned():
    from omnigent.server.routes._sessions.helpers import _reject_server_reserved_label_seed

    labels = {CHAIN_LABEL: "economy", PURPOSE_LABEL: "review"}
    with pytest.raises(OmnigentError, match="server-owned"):
        _reject_server_reserved_label_seed(dict(labels))
    _reject_server_reserved_label_seed(labels, at_creation=True)
    assert labels == {PURPOSE_LABEL: "review"}
