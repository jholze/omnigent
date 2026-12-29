"""Learned model routing: outcome storage and selection.

This package adds the feedback loop that closes the gap between routing
decisions and task outcomes, and a learned router that selects the cheapest
model still meeting a quality bar derived from those outcomes.

The learned router wraps — and falls back to — the existing Smart Routing
judge (:class:`~omnigent.server.smart_routing.LLMRoutingClient`).  It never
replaces provider failover, which is a separate layer.
"""
