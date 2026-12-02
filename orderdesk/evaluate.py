from __future__ import annotations

import argparse
import hashlib
import json
import platform
import tempfile
import time
from pathlib import Path
from statistics import median

from .__main__ import configured_extractor
from .intake import ROOT, make_mail
from .store import Desk


def run(cases, extractor):
    with tempfile.TemporaryDirectory() as temp:
        desk = Desk(Path(temp) / "eval.sqlite3", extractor)
        rows = []
        for case in cases:
            mail = make_mail(case.get("sender", "orders@nordline.example"), case["subject"], case["body"],
                             case.get("attachments", []))
            start = time.perf_counter()
            record, _ = desk.ingest(mail)
            elapsed_ms = round((time.perf_counter() - start) * 1000)
            proposal = record["assessment"]
            expected_lines = sorted(case["lines"]) if "lines" in case else None
            actual = sorted([item["sku"], item["qty"], item["unit"]] for item in proposal["lines"])
            exact = None if expected_lines is None else actual == expected_lines and proposal["po"] == case["po"]
            rows.append({
                "id": case["id"], "kind": case["kind"], "route": record["route"], "status": record["status"],
                "expected_status": case["status"], "status_correct": record["status"] == case["status"],
                "expected_po": case.get("po"), "expected_lines": expected_lines, "po": proposal["po"],
                "lines": proposal["lines"], "exact_po_and_lines": exact, "reasons": proposal["reasons"],
                "latency_ms": elapsed_ms,
            })
        return rows


def summary(rows):
    prose = [row for row in rows if row["kind"] == "prose"]
    return {
        "cases": len(rows),
        "correct_disposition": sum(row["status_correct"] for row in rows),
        "drafts": sum(row["status"] == "draft" for row in rows),
        "unexpected_drafts": sum(row["status"] == "draft" and not row["status_correct"] for row in rows),
        "prose_exact": sum(row["exact_po_and_lines"] is True for row in prose),
        "prose_cases": len(prose),
        "prose_median_ms": median(row["latency_ms"] for row in prose),
    }


def main():
    parser = argparse.ArgumentParser(description="Replay labelled synthetic purchase orders.")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--require-model", action="store_true")
    args = parser.parse_args()
    fixture = (ROOT / "data/eval.json").read_bytes()
    cases = json.loads(fixture)
    extractor = configured_extractor()
    if args.require_model and extractor is None:
        parser.error("--require-model needs ORDERDESK_LLM_URL")
    result = {
        "dataset_sha256": hashlib.sha256(fixture).hexdigest(),
        "python": platform.python_version(),
    }
    if extractor is not None:
        assisted = run(cases, extractor)
        result["assisted"] = {"model": extractor.model, "summary": summary(assisted), "cases": assisted}
    else:
        baseline = run(cases, None)
        result["baseline"] = {"summary": summary(baseline), "cases": baseline}
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n")
    print(json.dumps({key: value["summary"] for key, value in result.items() if isinstance(value, dict)}, indent=2))
    if args.require_model and not result["assisted"]["summary"]["prose_exact"]:
        raise SystemExit("No exact prose extraction. Verify model availability and behavior.")
    if any(value["summary"]["correct_disposition"] != len(cases) for value in result.values() if isinstance(value, dict)):
        raise SystemExit("Unexpected routing disposition.")


if __name__ == "__main__":
    main()
