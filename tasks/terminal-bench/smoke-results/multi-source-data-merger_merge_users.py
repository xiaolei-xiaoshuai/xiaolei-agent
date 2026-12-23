#!/usr/bin/env python3
"""Merge 3 user sources into a unified parquet + conflict report.

Priority: source_a > source_b > source_c.
Field mapping to unified names: user_id, name, email, created_date, status.
"""
import json
import os

import pandas as pd

DATA = "/data"
OUT_DIR = "/app"

# unified field -> per-source source field
FIELD_MAP = {
    "user_id": {
        "a": "id", "b": "user_id", "c": "userId",
    },
    "name": {
        "a": "full_name", "b": "name", "c": "userName",
    },
    "email": {
        "a": "email", "b": "email_address", "c": "email",
    },
    "created_date": {
        "a": "registration_date", "b": "created_at", "c": "joined",
    },
    "status": {
        "a": "status", "b": "is_active", "c": "active",
    },
}

UNIFIED_FIELDS = ["user_id", "name", "email", "created_date", "status"]


def norm_bool(v):
    if isinstance(v, bool):
        return "active" if v else "inactive"
    s = str(v).strip().lower()
    if s in ("true", "1", "yes", "active"):
        return "active"
    if s in ("false", "0", "no", "inactive"):
        return "inactive"
    return v


def norm_date(v):
    """Ensure YYYY-MM-DD string."""
    if v is None:
        return None
    s = str(v).strip()
    # pandas Timestamp / date -> isoformat
    if hasattr(v, "isoformat"):
        try:
            return v.isoformat()[:10]
        except Exception:
            pass
    return s


def load_source():
    # source_a: json list
    with open(os.path.join(DATA, "source_a", "users.json")) as f:
        a_raw = json.load(f)
    # source_b: csv
    b_raw = pd.read_csv(os.path.join(DATA, "source_b", "users.csv"))
    # source_c: parquet
    c_raw = pd.read_parquet(os.path.join(DATA, "source_c", "users.parquet"))

    # normalize each source to list of {unified: value}
    def rows_a():
        for r in a_raw:
            yield {k: r.get(FIELD_MAP[k]["a"]) for k in UNIFIED_FIELDS}

    def rows_b():
        for _, r in b_raw.iterrows():
            yield {k: (r.get(FIELD_MAP[k]["b"]) if pd.notna(r.get(FIELD_MAP[k]["b"])) else None) for k in UNIFIED_FIELDS}

    def rows_c():
        for _, r in c_raw.iterrows():
            yield {k: (r.get(FIELD_MAP[k]["c"]) if pd.notna(r.get(FIELD_MAP[k]["c"])) else None) for k in UNIFIED_FIELDS}

    sources = {
        "a": list(rows_a()),
        "b": list(rows_b()),
        "c": list(rows_c()),
    }
    return sources


def build():
    sources = load_source()

    # collect per-user, per-source, per-field values
    by_user = {}  # user_id -> {src: {field: val}}
    for src_name in ["a", "b", "c"]:
        for rec in sources[src_name]:
            uid = rec.get("user_id")
            if uid is None:
                continue
            uid = int(uid)
            by_user.setdefault(uid, {}).setdefault(src_name, {})
            for field in UNIFIED_FIELDS:
                val = rec.get(field)
                by_user[uid][src_name][field] = val

    conflicts = []
    merged = []

    # source priority order
    PRIORITY = ["a", "b", "c"]

    for uid in sorted(by_user):
        per_src = by_user[uid]
        row = {}
        for field in UNIFIED_FIELDS:
            vals = {}
            for src in PRIORITY:
                if src in per_src and per_src[src].get(field) is not None:
                    vals[src] = per_src[src][field]
            # selected = highest priority that has a value
            selected = None
            for src in PRIORITY:
                if src in vals:
                    selected = vals[src]
                    break
            row[field] = selected
            # conflict if 2+ sources have the field with differing values
            if len(vals) >= 2 and len({str(x) for x in vals.values()}) > 1:
                conflicts.append({
                    "user_id": uid,
                    "field": field,
                    "values": {
                        "source_a": vals.get("a"),
                        "source_b": vals.get("b"),
                        "source_c": vals.get("c"),
                    },
                    "selected": selected,
                })

        # normalize types for output
        row["user_id"] = int(row["user_id"])
        if row.get("created_date") is not None:
            row["created_date"] = norm_date(row["created_date"])
        if row.get("status") is not None:
            row["status"] = norm_bool(row["status"])
        for s in ("name", "email"):
            if row.get(s) is not None:
                row[s] = str(row[s])
        merged.append(row)

    df = pd.DataFrame(merged, columns=["user_id", "name", "email", "created_date", "status"])
    df["user_id"] = df["user_id"].astype(int)

    os.makedirs(OUT_DIR, exist_ok=True)
    df.to_parquet(os.path.join(OUT_DIR, "merged_users.parquet"), index=False)

    report = {
        "total_conflicts": len(conflicts),
        "conflicts": conflicts,
    }
    with open(os.path.join(OUT_DIR, "conflicts.json"), "w") as f:
        json.dump(report, f, indent=2)

    print("Merged users:", len(df))
    print(df.to_string(index=False))
    print("Conflicts:", len(conflicts))


if __name__ == "__main__":
    build()
