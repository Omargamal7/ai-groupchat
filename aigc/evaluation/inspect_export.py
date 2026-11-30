"""Export the assess() benchmark as a JSONL dataset shaped for UK AISI's Inspect AI.

NOT VERIFIED: `inspect_ai` is not installed here and is never imported. The field names follow
Inspect's documented `Sample` layout (`input`, `target`, `id`, `metadata`) from memory and have not
been checked against the library or run through it. Only the assess() benchmark is exported, because
experience rows hold no task text (traces keep just `task_sha256`).
"""

import json
from pathlib import Path
from typing import Any, Dict, List, Mapping, Sequence, Union


def to_samples(cases: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    samples: List[Dict[str, Any]] = []
    for c in cases:
        samples.append(
            {
                "id": str(c["id"]),
                "input": str(c["task"]),
                "target": json.dumps(c["expected"], sort_keys=True),
                "metadata": {"context": c.get("context") or {}, "note": c.get("note", ""), "fields": sorted(c["expected"])},
            }
        )
    return samples


def write_jsonl(cases: Sequence[Mapping[str, Any]], out: Union[str, Path], force: bool = False) -> Path:
    p = Path(out)
    if p.exists() and not force:
        raise FileExistsError(f"{p} already exists (pass --force to overwrite)")
    p.write_text("".join(json.dumps(s, ensure_ascii=False) + "\n" for s in to_samples(cases)), encoding="utf-8")
    return p
