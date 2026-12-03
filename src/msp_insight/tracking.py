"""Cross-month recommendation tracking.

Status of a previous recommendation is decided from data, not by the model:
a recommendation is ``done`` when none of its resource ids appear in this
period's inventory, ``open`` otherwise. Customer decisions (accepted / rejected)
are recorded by the TAM in the console and override nothing automatically.

Backends:
* LocalTracker: JSON file, for tests and local runs.
* AgentCoreMemoryTracker: Amazon Bedrock AgentCore Memory, actor = tenant.
"""

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path
from typing import Protocol

from .collectors import RawBundle
from .review import Recommendation


def inventory_ids(bundle: RawBundle) -> set[str]:
    ids: set[str] = set()
    for v in bundle.data.get("ec2_volumes") or []:
        ids.add(v.get("VolumeId", ""))
    for a in bundle.data.get("ec2_addresses") or []:
        ids.update(x for x in (a.get("AllocationId"), a.get("PublicIp")) if x)
    for r in bundle.data.get("ec2_instances") or []:
        for i in r.get("Instances", []):
            if i.get("State", {}).get("Name") != "terminated":
                ids.add(i.get("InstanceId", ""))
    ids.discard("")
    return ids


TRACKABLE_DATASETS = ("ec2_volumes", "ec2_addresses", "ec2_instances")
REMOVAL_WORDS = ("delete", "release", "terminate", "remove", "clean up", "删除", "释放", "终止", "清理")


def is_removal(rec: dict) -> bool:
    """Only removal recommendations can be verified by a resource disappearing from inventory.
    A Savings Plans purchase that lists instance ids is NOT done when those instances still exist."""
    if rec.get("action_type") not in (None, "", "other"):
        return rec["action_type"] == "remove_resource"
    title = rec.get("title", "").lower()  # records written before action_type existed
    return any(w in title for w in REMOVAL_WORDS)


def evaluate_previous(previous: list[dict], bundle: RawBundle) -> list[dict]:
    """Return previous recommendations with a data-derived ``status``."""
    if any(d in bundle.unavailable for d in TRACKABLE_DATASETS):
        return [{**p, "status": "unknown", "status_reason": "inventory unavailable this period"} for p in previous]
    inv = inventory_ids(bundle)
    out = []
    for p in previous:
        res = [r for r in p.get("resource_ids", []) if r.startswith(("vol-", "i-", "eipalloc-"))]
        if not res or not is_removal(p):
            out.append({**p, "status": "manual",
                        "status_reason": "cannot be verified from inventory; account team to confirm"})
            continue
        remaining = [r for r in res if r in inv]
        resolved = [r for r in res if r not in inv]
        status = "done" if not remaining else "partially_done" if resolved else "open"
        out.append({**p, "status": status, "remaining_resource_ids": remaining, "resolved_resource_ids": resolved,
                    "status_basis": "resource inventory at collection time"})
    return out


class Tracker(Protocol):
    def load(self, tenant_id: str, period: str) -> list[dict]: ...
    def save(self, tenant_id: str, period: str, recs: list[Recommendation]) -> None: ...


class LocalTracker:
    def __init__(self, root: Path):
        self.root = root

    def _path(self, tenant_id: str) -> Path:
        return self.root / "tracking" / f"{tenant_id}.json"

    def load(self, tenant_id: str, period: str) -> list[dict]:
        p = self._path(tenant_id)
        if not p.exists():
            return []
        hist = json.loads(p.read_text())
        earlier = sorted(k for k in hist if k < period)
        return hist[earlier[-1]] if earlier else []

    def save(self, tenant_id: str, period: str, recs: list[Recommendation]) -> None:
        p = self._path(tenant_id)
        p.parent.mkdir(parents=True, exist_ok=True)
        hist = json.loads(p.read_text()) if p.exists() else {}
        hist[period] = [asdict(r) for r in recs]
        p.write_text(json.dumps(hist, indent=2, ensure_ascii=False))


class AgentCoreMemoryTracker:
    """Stores one event per (tenant, period) in AgentCore Memory."""

    SESSION = "recommendations"

    def __init__(self, memory_id: str, region: str):
        from bedrock_agentcore.memory import MemoryClient
        self.memory_id = memory_id
        self.client = MemoryClient(region_name=region)

    def load(self, tenant_id: str, period: str) -> list[dict]:
        events = self.client.list_events(memory_id=self.memory_id, actor_id=tenant_id, session_id=self.SESSION)
        best_period, best = "", []
        for e in events:
            for item in e.get("payload", []):
                text = item.get("conversational", {}).get("content", {}).get("text")
                if not text:
                    continue
                doc = json.loads(text)
                if best_period < doc["period"] < period:
                    best_period, best = doc["period"], doc["recommendations"]
        return best

    def save(self, tenant_id: str, period: str, recs: list[Recommendation]) -> None:
        doc = {"period": period, "recommendations": [asdict(r) for r in recs]}
        self.client.create_event(memory_id=self.memory_id, actor_id=tenant_id, session_id=self.SESSION,
                                 messages=[(json.dumps(doc, ensure_ascii=False), "ASSISTANT")])
