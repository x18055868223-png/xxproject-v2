"""Read the one candidate manifest and live runtime release/deploy metadata without calling or deploying."""
from pathlib import Path
import hashlib
import json
import re
import threading

MANIFEST_PATH = Path(__file__).resolve().parents[1]/'deploy'/'signal_audit'/'release_candidate_manifest.json'
INSTALLED_MANIFEST_PATH = Path(__file__).resolve().parent/'release_candidate_manifest.json'
_RUNTIME_RELEASE_LOCK = threading.Lock()
_RUNTIME_RELEASE_CACHE: tuple[object, dict] | None = None
_SEMVER_TAG_RE = re.compile(r"^[vV](\d+\.\d+\.\d+)(?:[-+].*)?$")


def release_identity():
    path=MANIFEST_PATH if MANIFEST_PATH.is_file() else INSTALLED_MANIFEST_PATH
    if not path.is_file():
        return {'release_id':'WPEM-RC-20261005-01','status':'MANIFEST_PREPARING','manifest_hash':None,'llm_protocol':'bounded_claim_ids@2.5.0'}
    raw=path.read_bytes()
    value=json.loads(raw)
    return {key:value.get(key) for key in ('schema','release_id','status','runtime_status','native_feed_status','risk_reference_status','llm_protocol','llm_model','components')} | {'manifest_hash':hashlib.sha256(raw).hexdigest()}


def _file_sig(path: Path):
    try:
        st = path.stat()
        return (str(path), st.st_size, st.st_mtime_ns)
    except OSError:
        return (str(path), None)


def _display_version(release_tag: str | None, release_id: str | None) -> str | None:
    if isinstance(release_tag, str) and release_tag.strip():
        tag = release_tag.strip()
        m = _SEMVER_TAG_RE.match(tag)
        if m:
            return f"V{m.group(1)}"
        return tag
    if isinstance(release_id, str) and release_id.strip():
        return release_id.strip()
    return None


def _deployed_at_from_jsonl(deployments_path: Path, release_id: str | None) -> int | None:
    if not release_id or not deployments_path.is_file():
        return None
    deployed_at: int | None = None
    try:
        for line in deployments_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if (isinstance(row, dict) and row.get("ok") is True
                    and row.get("action") in {"install", "rollback"}
                    and row.get("release_id") == release_id
                    and isinstance(row.get("at_ms"), int) and not isinstance(row.get("at_ms"), bool)):
                deployed_at = row["at_ms"]
    except OSError:
        return None
    return deployed_at


def runtime_release_info(release_root: str | Path | None = None) -> dict | None:
    """Resolve true runtime release version, short SHA, and actual deploy timestamp.

    Reads ``RELEASE_MANIFEST.json`` from the active release directory and matches it against
    ``release_pointers.json`` (falling back to ``deployments.jsonl``) in the app root. Never
    fabricates a deploy time from build timestamps or source mtime.
    """
    global _RUNTIME_RELEASE_CACHE
    root = Path(release_root).resolve() if release_root is not None else Path(__file__).resolve().parents[1]
    manifest_path = root / "RELEASE_MANIFEST.json"
    app_root = root.parent.parent if root.parent.name == "releases" else root.parent
    pointers_path = app_root / "release_pointers.json"
    deployments_path = app_root / "deployments.jsonl"
    sig = (_file_sig(manifest_path), _file_sig(pointers_path), _file_sig(deployments_path))
    if release_root is None:
        with _RUNTIME_RELEASE_LOCK:
            if _RUNTIME_RELEASE_CACHE is not None and _RUNTIME_RELEASE_CACHE[0] == sig:
                return dict(_RUNTIME_RELEASE_CACHE[1]) if _RUNTIME_RELEASE_CACHE[1] is not None else None
    if not manifest_path.is_file():
        return None
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError):
        return None
    if not isinstance(manifest, dict):
        return None
    release_id = manifest.get("release_id") if isinstance(manifest.get("release_id"), str) else None
    release_tag = manifest.get("release_tag") if isinstance(manifest.get("release_tag"), str) else None
    source_commit = manifest.get("source_commit") if isinstance(manifest.get("source_commit"), str) else None
    short_sha = source_commit[:7] if source_commit and len(source_commit) >= 7 else source_commit
    deployed_at_ms: int | None = None
    deploy_action: str | None = None
    if pointers_path.is_file():
        try:
            pointers = json.loads(pointers_path.read_text(encoding="utf-8"))
            if isinstance(pointers, dict) and release_id and pointers.get("current") == release_id:
                raw_ts = pointers.get("deployed_at_ms")
                if isinstance(raw_ts, int) and not isinstance(raw_ts, bool):
                    deployed_at_ms = raw_ts
                raw_act = pointers.get("action")
                if isinstance(raw_act, str) and raw_act:
                    deploy_action = raw_act
        except (OSError, ValueError, json.JSONDecodeError):
            pass
    if deployed_at_ms is None:
        deployed_at_ms = _deployed_at_from_jsonl(deployments_path, release_id)
    info = {
        "version": _display_version(release_tag, release_id),
        "release_tag": release_tag,
        "release_id": release_id,
        "short_sha": short_sha,
        "source_commit": source_commit,
        "deployed_at_ms": deployed_at_ms,
        "deploy_action": deploy_action,
    }
    if release_root is None:
        with _RUNTIME_RELEASE_LOCK:
            _RUNTIME_RELEASE_CACHE = (sig, dict(info))
    return info
