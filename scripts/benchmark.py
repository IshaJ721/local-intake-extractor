"""Field-level accuracy benchmark against a labeled set. Run this on dummy data to compare models.

  python -m scripts.benchmark --dir samples --models qwen2.5:7b-instruct llama3.1:8b

Expects <dir>/expected.json: {"file.pdf": {"field": "expected value", ...}, ...}
Prints only per-field match rates, never values.
"""
import argparse
import json
import re
import time
from collections import defaultdict
from pathlib import Path

from app import config, llm, text_extract, validators
from app.fields import FIELDS


def norm(v):
    return re.sub(r"[^a-z0-9]", "", (v or "").lower())


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--dir", default="samples")
    p.add_argument("--models", nargs="+", default=[config.OLLAMA_MODEL])
    args = p.parse_args()

    d = Path(args.dir)
    expected = json.loads((d / "expected.json").read_text())
    texts = {f: validators.screen_injection(text_extract.extract((d / f).read_bytes(), f).text)[0] for f in expected}

    for model in args.models:
        config.OLLAMA_MODEL = model
        hits, total, flagged_wrong = defaultdict(int), defaultdict(int), 0
        wrong = 0
        t0 = time.time()
        for f, exp in expected.items():
            got = validators.validate(llm.extract_fields(texts[f])["fields"], texts[f])
            for field, ev in exp.items():
                total[field] += 1
                if norm(got[field]["value"]) == norm(validators.normalize(FIELDS[field].type, ev, field)):
                    hits[field] += 1
                else:
                    wrong += 1
                    if got[field]["status"] != "ok":
                        flagged_wrong += 1
        secs = time.time() - t0
        n = sum(total.values())
        print(f"\n== {model}: {sum(hits.values())}/{n} fields correct "
              f"({100 * sum(hits.values()) / n:.1f}%), {secs / len(expected):.1f}s/doc")
        print(f"   wrong values caught by validators (status != ok): {flagged_wrong}/{wrong}")
        for field in total:
            if hits[field] < total[field]:
                print(f"   {field}: {hits[field]}/{total[field]}")


if __name__ == "__main__":
    main()
