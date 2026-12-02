"""Evidence model.

Every number that can appear in a report is an Evidence record. Agents never
write numbers themselves: they reference evidence by id with a token
``[[ev:<evidence_id>]]`` and the renderer substitutes the stored value.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class Evidence:
    evidence_id: str
    tenant_id: str
    period: str
    metric: str
    value: str  # stored as string to keep Decimal precision
    unit: str  # USD | percent | count | days | text
    source: dict[str, Any]
    derivation: str
    raw_ref: str
    raw_sha256: str
    collected_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def display(self) -> str:
        """Value formatted for a report (R2 rounding rules)."""
        if self.unit == "USD":
            return f"${Decimal(self.value).quantize(Decimal('0.01'), ROUND_HALF_UP):,}"
        if self.unit == "percent":
            return f"{Decimal(self.value).quantize(Decimal('0.1'), ROUND_HALF_UP)}%"
        if self.unit in ("count", "days"):
            return str(int(Decimal(self.value)))
        return self.value


def sha256_of(obj: Any) -> str:
    data = json.dumps(obj, sort_keys=True, default=str, ensure_ascii=False).encode()
    return hashlib.sha256(data).hexdigest()


class EvidenceStore:
    """Holds evidence for one tenant and period. Persists to a local directory.

    The S3 backend in production writes the same JSON layout under
    ``s3://<bucket>/evidence/<tenant>/<period>/``.
    """

    def __init__(self, tenant_id: str, period: str, root: Path | None = None):
        self.tenant_id = tenant_id
        self.period = period
        self.root = root
        self._items: dict[str, Evidence] = {}
        self._seq: dict[str, int] = {}

    def add(
        self,
        *,
        prefix: str,
        metric: str,
        value: Decimal | int | str,
        unit: str,
        source: dict[str, Any],
        derivation: str,
        raw_ref: str,
        raw: Any,
    ) -> Evidence:
        n = self._seq.get(prefix, 0) + 1
        self._seq[prefix] = n
        ev = Evidence(
            evidence_id=f"ev-{self.period}-{prefix}-{n:04d}",
            tenant_id=self.tenant_id,
            period=self.period,
            metric=metric,
            value=str(value),
            unit=unit,
            source=source,
            derivation=derivation,
            raw_ref=raw_ref,
            raw_sha256=sha256_of(raw),
        )
        self._items[ev.evidence_id] = ev
        return ev

    def get(self, evidence_id: str) -> Evidence | None:
        return self._items.get(evidence_id)

    def all(self) -> list[Evidence]:
        return list(self._items.values())

    def save(self) -> Path | None:
        if self.root is None:
            return None
        out = self.root / "evidence" / self.tenant_id / self.period
        out.mkdir(parents=True, exist_ok=True)
        path = out / "evidence.json"
        path.write_text(json.dumps([asdict(e) for e in self.all()], indent=2, ensure_ascii=False))
        return path
