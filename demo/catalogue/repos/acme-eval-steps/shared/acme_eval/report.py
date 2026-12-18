# SPDX-License-Identifier: Apache-2.0

"""Report helpers shared by every acme-eval step.

Both eval/toy-accuracy and eval/toy-latency declare this directory in their
definition's ``shared_files``, so a change here changes the content hash of
both steps, and the next catalogue release lists both.
"""

import json
from pathlib import Path
from typing import Any, Dict, List

#: Written into every report; consumers key their parsing on it.
REPORT_FORMAT = 1


def percentile(values: List[float], fraction: float) -> float:
    """Nearest-rank percentile of sorted ``values`` (``fraction`` in [0, 1])."""
    index = round(fraction * (len(values) - 1))
    return values[max(0, min(len(values) - 1, index))]


def write_report(output_dir: Path, step: str, fields: Dict[str, Any]) -> Path:
    """Write ``results.json`` with the common header and the step's fields."""
    output_dir.mkdir(parents=True, exist_ok=True)
    report = {"report_format": REPORT_FORMAT, "step": step, **fields}
    target = output_dir / "results.json"
    target.write_text(json.dumps(report, sort_keys=True) + "\n", encoding="utf-8")
    return target
