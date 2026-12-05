"""Isolated dossier maintenance and admission-reject archival sidecar.

Non-critical background maintenance strictly isolated from formal deal issuance,
live execution, and P5 hold review. Failures here never block business paths.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import time
from typing import Any, Mapping

try:
    from . import astra_decision_seal_v1 as seal
except ImportError:
    import astra_decision_seal_v1 as seal


def archive_hand_admission_rejects(
    dossier_root: Path,
    *,
    exec_status_path: Path,
) -> dict[str, Any]:
    """Copy `hand_admission_rejects` from Coordinator public_status.json into hand folders."""
    try:
        status_doc = json.loads(exec_status_path.read_bytes().decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError, json.JSONDecodeError):
        return {"archived": 0, "error": "status_unreadable"}

    rejects = status_doc.get("hand_admission_rejects")
    if not isinstance(rejects, Mapping):
        return {"archived": 0, "error": None}

    archived = 0
    for hand_id, rec in rejects.items():
        if not isinstance(rec, Mapping):
            continue
        dossier_id = str(rec.get("dossier_id") or "").strip()
        if not dossier_id or not hand_id:
            continue
        hand_dir = dossier_root / "dossiers" / dossier_id / "hands" / hand_id
        if not hand_dir.is_dir():
            continue
        target = hand_dir / "tracking" / "admission_reject.json"
        try:
            with seal.hand_exclusive_lock(hand_dir, timeout_s=0.0):
                if target.is_file():
                    try:
                        cur = json.loads(target.read_bytes().decode("utf-8"))
                        if isinstance(cur, Mapping) and cur.get("kind") == "TERMINAL":
                            continue
                    except (OSError, ValueError):
                        pass
                target.parent.mkdir(parents=True, exist_ok=True)
                tmp = target.with_name(f".{target.name}.tmp-{os.getpid()}-{time.time_ns()}")
                payload = (json.dumps(dict(rec), ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
                with tmp.open("wb") as fh:
                    fh.write(payload)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp, target)
                archived += 1
        except BlockingIOError:
            continue
    return {"archived": archived, "error": None}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="xxproject V2.2 isolated dossier maintenance sidecar")
    parser.add_argument("--root", required=True)
    parser.add_argument("--exec-status", required=True)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    if args.dry_run:
        print(json.dumps({"status": "DRY_RUN", "root": args.root, "exec_status": args.exec_status}, ensure_ascii=False))
        return 0

    res = archive_hand_admission_rejects(Path(args.root), exec_status_path=Path(args.exec_status))
    print(json.dumps(res, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
