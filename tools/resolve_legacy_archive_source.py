"""Read-only legacy source recovery on an offline archive snapshot.

Run from repository root with python -m tools.resolve_legacy_archive_source.
Supply ALL archive roots from a complete, immutable local copy, never the live
archive. The result is a proof on that supplied snapshot, not an automatic
repair, production provenance record, or authorization to change the archive.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import signal_archive


def resolve_snapshot(roots: tuple[Path, ...], candidate_id: str,
                     max_records: int) -> dict:
    if (type(max_records) is not int or max_records <= 0
            or not isinstance(candidate_id, str) or not candidate_id.strip()
            or not roots):
        return {"status": "UNRESOLVED"}
    try:
        # Never silently omit a missing root or count one directory twice.
        if any(not root.is_absolute() or root.is_symlink() or not root.is_dir()
               for root in roots):
            return {"status": "UNRESOLVED"}
        resolved = tuple(root.resolve(strict=True) for root in roots)
        if len(set(resolved)) != len(resolved):
            return {"status": "UNRESOLVED"}
        originals = []
        for root in resolved:
            key = signal_archive._key(candidate_id)
            meta_path = root / (key + ".json")
            if not meta_path.exists() and not meta_path.is_symlink():
                continue
            if (meta_path.is_symlink() or not meta_path.is_file()
                    or meta_path.stat().st_size > 65_536
                    or (root / (key + ".png")).is_symlink()):
                return {"status": "UNRESOLVED"}
            original = signal_archive.load_original_signal([candidate_id], directory=root)
            if original is None:
                return {"status": "UNRESOLVED"}
            originals.append((root, original))
        if len(originals) != 1:
            return {"status": "UNRESOLVED"}
        root, original = originals[0]
        if signal_archive.load_frozen_signal_geometry(candidate_id, directory=root) is not None:
            return {"status": "EXACT_CANDIDATE_GEOMETRY_PRESENT"}
        links = original.get("source_formation_ids", [])
        if not isinstance(links, list):
            return {"status": "UNRESOLVED"}
        if any(isinstance(link, str) and link.startswith("source-original:") for link in links):
            return {"status": "EXPLICIT_SOURCE_PRESENT"}
        source_id = signal_archive._find_unique_legacy_frozen_source_id(
            original, roots=resolved, max_records=max_records,
        )
        if source_id is None:
            return {"status": "UNRESOLVED"}
        # Reject ambiguous physical identity even if only one copy validated.
        source_key = signal_archive._key(source_id)
        source_roots = [r for r in resolved
                        if (r / (source_key + ".json")).exists()
                        or (r / (source_key + ".json")).is_symlink()]
        if len(source_roots) != 1:
            return {"status": "UNRESOLVED"}
        if any((source_roots[0] / (source_key + suffix)).is_symlink()
               for suffix in (".json", ".png", ".geometry.json")):
            return {"status": "UNRESOLVED"}
        return {"status": "MATCH_ON_SUPPLIED_SNAPSHOT", "candidate_id": candidate_id,
                "source_id": source_id}
    except (OSError, ValueError, TypeError, AttributeError):
        return {"status": "UNRESOLVED"}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot-root", type=Path, action="append", required=True)
    parser.add_argument("--candidate-id", required=True)
    parser.add_argument("--max-records", type=int, required=True)
    args = parser.parse_args()
    print(json.dumps(resolve_snapshot(tuple(args.snapshot_root), args.candidate_id,
                                      args.max_records), sort_keys=True))


if __name__ == "__main__":
    main()
