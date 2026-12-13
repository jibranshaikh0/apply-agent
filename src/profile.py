#!/usr/bin/env python3
"""Materialise a flat, per-application profile from the reviewed profile source.

The source profile (Hermes "application kit") keeps policy instead of values:

  "address_line1": {"mode": "select_application_variant", "field": "address_line1"}
  "desired_salary": {"mode": "per_application", "instruction": "..."}
  "pronouns":       {"mode": "omit"}

`fill.py` only understands scalars, so one variant is resolved here first and the
result is written to a throwaway file for that application. Nothing is invented:
an unresolved `per_application` key is left out, which surfaces it as a human
to-do in the fill plan rather than guessing.

Usage:
    python src/profile.py --source answers/profile.source.json --variant potomac --out /tmp/p.json
"""
from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fill  # noqa: E402

# Keys whose per-application instruction still has one safe literal to offer.
PER_APPLICATION_FALLBACK = {
    "current_company": "most_recent_employer",
    "current_title": "most_recent_title",
    "referral_source": "usual_source",
}

# Review metadata and kit-only keys that must not reach the fill plan.
NOT_ANSWERS = {"_review", "application_variants"}


def materialize(source: dict, variant: str | None, base_dir: str) -> dict:
    """Resolve one variant into plain values. Raises on an unknown variant."""
    variants = source.get("application_variants") or {}
    if variant:
        if variant not in variants:
            raise SystemExit(f"unknown variant {variant!r}; known: {', '.join(sorted(variants))}")
        chosen = variants[variant]
    elif variants:
        raise SystemExit(f"this profile needs a variant: {', '.join(sorted(variants))}")
    else:
        chosen = {}

    out: dict = {}
    for key, value in source.items():
        if key in NOT_ANSWERS:
            continue
        if not isinstance(value, dict):
            out[key] = value
            continue
        mode = value.get("mode")
        if mode == "select_application_variant":
            field = value.get("field") or key
            if field in chosen:
                out[field] = chosen[field]
            # a variant without the field leaves the key absent - a human to-do
        elif mode == "omit":
            continue
        elif mode == "per_application":
            fallback = PER_APPLICATION_FALLBACK.get(key)
            if fallback and value.get(fallback):
                out[key] = value[fallback]
        # anything else stays absent so the plan reports it

    out["custom_answers"] = {k: v for k, v in (source.get("custom_answers") or {}).items()
                             if not str(v).startswith("TODO")}
    resume = out.get("resume_path")
    if resume and not os.path.isabs(resume):
        out["resume_path"] = os.path.join(base_dir, resume)
    cover = out.get("cover_letter_path")
    if cover and not os.path.isabs(cover):
        out["cover_letter_path"] = os.path.join(base_dir, cover)
    out["_variant"] = variant or "none"
    return out


def main() -> int:
    p = argparse.ArgumentParser(description="Resolve one application variant into a flat profile.")
    p.add_argument("--source", default=os.environ.get("APPLY_PROFILE_SOURCE", "answers/profile.source.json"))
    p.add_argument("--variant", required=True)
    p.add_argument("--out", default=None)
    args = p.parse_args()

    with open(args.source) as f:
        source = json.load(f)
    base = os.path.dirname(os.path.abspath(args.source))
    resolved = materialize(source, args.variant, base)

    text = json.dumps(resolved, indent=2)
    if args.out:
        with open(args.out, "w") as f:
            f.write(text)
        missing = [k for k, v in resolved.items() if isinstance(v, str) and v.startswith("TODO")]
        print(f"variant {args.variant}: {len(resolved)} keys, {len(missing)} left for review "
              f"({', '.join(missing) or 'none'})", file=sys.stderr)
    else:
        print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
