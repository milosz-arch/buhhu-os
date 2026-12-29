"""Pure fixtures, never network clients. Custom GPTs are not invoked here."""

import hashlib
import json
import re
from typing import Protocol

from ..adapters import AdapterOutput


class SyntheticResearch:
    def execute(self, task, *, idempotency_key):
        key = json.loads(task["description"])["fixture_key"]
        if not isinstance(key, str) or not re.fullmatch(r"[a-z0-9-]{1,50}", key):
            raise ValueError("Invalid synthetic fixture key")
        return AdapterOutput({
            "schema_version": "bd-research-1", "synthetic": True,
            "company": {"name": f"SYNTHETIC Company {key}", "domain": f"company-{key}.invalid"},
            "identity_verified": True,
            "service_fit": "technical_recruitment",
            "observations": ["Synthetic fixture has an open technical role"],
            "assumptions": ["External recruitment demand is unknown"],
            "counterevidence": ["No real company or buying intent verified"],
        }, [{"reference": f"mock://sweep/{key}", "note": "SYNTHETIC company fixture", "synthetic": True}])


class PreparedAction:
    def execute(self, task, *, idempotency_key):
        payload = json.loads(task["description"])
        if payload.get("synthetic") is not True:
            raise ValueError("Only synthetic actions supported")
        return AdapterOutput(payload, [{"reference": f"mock://bd/action/{idempotency_key}",
                                       "note": "SYNTHETIC internal action", "synthetic": True}])


class SimulatedEmail(Protocol):
    """Pure simulation contract, NOT an interface authorized for live email."""
    def simulate(self, payload: dict, *, idempotency_key: str) -> dict: ...


class SyntheticMailbox:
    def simulate(self, payload, *, idempotency_key):
        return {"synthetic": True, "status": "simulated_sent", "delivered": False,
                "receipt_id": hashlib.sha256(idempotency_key.encode()).hexdigest()}


class SyntheticNotifications:
    def simulate(self, channel, *, task_id):
        return {"synthetic": True, "status": "simulated_delivered"}


def personalized_draft(company, contact):
    return {
        "subject": f"Synthetic conversation about {company['name']}",
        "body": (f"Hi {contact['name']},\n\nIn this synthetic scenario, "
                 f"{company['research']['observations'][0]}. "
                 "Buhhu offers technical recruitment, sourcing and embedded TA support. "
                 "I do not know whether external help is useful to you. "
                 "Would a conversation be relevant?\n\nBuhhu founder (synthetic)\n"
                 "This is a simulation; no email is transmitted."),
    }
