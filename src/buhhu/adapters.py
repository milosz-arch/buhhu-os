"""Adapters return untrusted data; only the task service writes to PostgreSQL.

Future Sweep Lab / Agent Lab ports implement this interface. Custom GPTs in
GPT Builder are specifications to port, not API-callable backend agents.
"""

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class AdapterOutput:
    result: dict
    evidence: list[dict]


class ExecutionAdapter(Protocol):
    # The task UUID is the stable idempotency key. v0.1 permits pure adapters
    # only; a future external-action adapter needs a separately approved design.
    def execute(self, task: dict, *, idempotency_key: str) -> AdapterOutput: ...


class MockSweep:
    def execute(self, task: dict, *, idempotency_key: str) -> AdapterOutput:
        return AdapterOutput(
            result={
                "schema_version": "1",
                "synthetic": True,
                "company": {
                    "name": "SYNTHETIC Example Recruitment Client",
                    "industry": "Synthetic software company",
                    "hiring_signal": "Fictional hiring scenario; no research performed",
                },
                "observations": ["Deterministic test fixture; no external sources consulted"],
                "assumptions": ["Any recruitment opportunity is fictional"],
            },
            evidence=[{
                "reference": "mock://sweep/company/example",
                "note": "SYNTHETIC fixture, not real market research",
                "synthetic": True,
            }],
        )


def default_adapters():
    from .bd.adapters import PreparedAction, SyntheticResearch
    from .bd.sweep_lab import SweepLabRecord

    return {"mock_sweep": MockSweep(), "bd_sweep": SyntheticResearch(), "bd_action": PreparedAction(),
            "sweep_lab_record": SweepLabRecord()}
