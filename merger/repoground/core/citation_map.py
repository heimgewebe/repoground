"""
Citation Map Producer for citation_map_jsonl.

Pure functions for loading manifests, normalising chunk-index ranges,
deriving citation identifiers, verifying byte-range hashes, and
writing NDJSON output.  IO is isolated to produce_citation_map().
"""
import hashlib
import json
import os
import re
import uuid
import tempfile
from array import array
from bisect import bisect_left
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Set, Tuple

from merger.repoground.core.citation_id import make_citation_id
from merger.repoground.core.path_security import resolve_secure_path


_SHA256_RE = re.compile(r"^[a-f0-9]{64}$")
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_UNC_RE = re.compile(r"^\\\\")

PRODUCED_BY = "citation_map_producer/v1"


class CitationMapError(Exception):
    pass


# ---------------------------------------------------------------------------
# Path helpers (mirror citation_validate.py conventions)
# ---------------------------------------------------------------------------

def _normalize_relative_path(raw: str, label: str) -> str:
    if not isinstance(raw, str):
        raise ValueError(f"{label}: path must be a string")
    if raw.startswith("/"):
        raise ValueError(f"{label}: absolute paths are forbidden")
    if _UNC_RE.match(raw):
        raise ValueError(f"{label}: UNC paths are forbidden")
    if raw.startswith("\\"):
        raise ValueError(f"{label}: Windows rooted paths are forbidden")
    if _WINDOWS_DRIVE_RE.match(raw):
        raise ValueError(f"{label}: Windows drive-prefixed paths are forbidden")
    parts = raw.replace("\\", "/").split("/")
    if ".." in parts:
        raise ValueError(f"{label}: path traversal ('..') is forbidden")
    normalized = [p for p in parts if p not in ("", ".")]
    if not normalized:
        raise ValueError(f"{label}: path must not be empty")
    return "/".join(normalized)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for buf in iter(lambda: f.read(65536), b""):
            h.update(buf)
    return h.hexdigest()


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_bytes_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            delete=False,
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
        ) as tmp_file:
            tmp_file.write(data)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
            tmp_path = Path(tmp_file.name)
        os.replace(tmp_path, path)
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Manifest helpers
# ---------------------------------------------------------------------------

def load_manifest(manifest_path: Path) -> Dict[str, Any]:
    """Load and parse a bundle manifest JSON file."""
    with manifest_path.open("r", encoding="utf-8") as f:
        return json.load(f)


def resolve_artifact_by_role(
    manifest: Dict[str, Any],
    role: str,
    manifest_dir: Path,
) -> Tuple[Dict[str, Any], str, Path]:
    """
    Find artifact by role in manifest and resolve its absolute path.

    Returns (artifact_dict, normalized_rel_path, resolved_abs_path).
    Raises CitationMapError if the role is absent or the path is unsafe.
    """
    artifacts = manifest.get("artifacts", [])
    artifact = next(
        (a for a in artifacts if isinstance(a, dict) and a.get("role") == role),
        None,
    )
    if artifact is None:
        raise CitationMapError(f"Manifest has no artifact with role '{role}'")

    raw_path = artifact.get("path", "")
    try:
        rel_path = _normalize_relative_path(raw_path, f"{role}.path")
    except ValueError as e:
        raise CitationMapError(f"Artifact path rejected for role '{role}': {e}")

    try:
        abs_path = resolve_secure_path(manifest_dir, rel_path)
    except ValueError as e:
        raise CitationMapError(f"Cannot resolve artifact path for role '{role}': {e}")

    if not abs_path.exists():
        raise CitationMapError(
            f"Artifact file not found for role '{role}': {abs_path}"
        )

    return artifact, rel_path, abs_path


# ---------------------------------------------------------------------------
# Range normalisation
# ---------------------------------------------------------------------------

def normalize_canonical_range(
    chunk: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """
    Return the canonical range dict for a chunk, normalising legacy input.

    Priority:
      1. chunk["canonical_range"]  if artifact_role == "canonical_md"
      2. chunk["content_range_ref"] if artifact_role == "canonical_md"

    Returns None when no usable range is found.
    content_range_ref is legacy-input only; the output always calls the result
    canonical_range.
    """
    cr = chunk.get("canonical_range")
    if cr is not None:
        if isinstance(cr, dict) and cr.get("artifact_role") == "canonical_md":
            return cr
        # canonical_range present but wrong role — do not silently fall back
        return None

    crr = chunk.get("content_range_ref")
    if crr is not None and isinstance(crr, dict):
        if crr.get("artifact_role") == "canonical_md":
            return crr

    return None


def _is_split_mode_noncanonical_chunk(chunk: Dict[str, Any]) -> bool:
    """
    Return True only for split-mode non-canonical chunks that are intentionally
    excluded from citation-map coherence and production.

    Required conditions:
      - source_range is present (dict)
      - source_status == "full"
      - canonical_range is absent
      - content_range_ref is absent

    Conservative positive split-shape signals:
      - content_artifact == "merge_md"
      - content_range is present (dict)
      - chunk.path matches source_range.file_path
      - source_range.status == "declared", or an explicitly marked secondary
        part with unavailable source coordinates and hash-verified inline bytes
    """
    source_range = chunk.get("source_range")
    source_status = chunk.get("source_status")

    if not isinstance(source_range, dict):
        return False
    if (
        source_status != "full"
        or chunk.get("canonical_range") is not None
        or chunk.get("content_range_ref") is not None
        or chunk.get("content_artifact") != "merge_md"
        or not isinstance(chunk.get("content_range"), dict)
    ):
        return False

    chunk_path = chunk.get("path")
    source_file_path = source_range.get("file_path")
    if not (
        isinstance(chunk_path, str)
        and bool(chunk_path)
        and isinstance(source_file_path, str)
        and bool(source_file_path)
        and chunk_path == source_file_path
    ):
        return False

    if source_range.get("status") == "declared":
        return True

    # Only the producer's positive secondary-part placement can establish
    # a redacted noncanonical split. Never invent original source coordinates.
    if (
        source_range.get("status") != "unavailable"
        or chunk.get("canonical_range_status") != "noncanonical_split"
        or chunk.get("truncated") is not False
        or set(source_range) != {"file_path", "repo_id", "status"}
        or source_range.get("repo_id") != chunk.get("repo")
    ):
        return False

    content = chunk.get("content")
    if not isinstance(content, str):
        return False
    try:
        content_bytes = content.encode("utf-8")
    except UnicodeEncodeError:
        return False
    start = chunk["content_range"].get("start_byte")
    end = chunk["content_range"].get("end_byte")
    return (
        isinstance(start, int) and not isinstance(start, bool)
        and isinstance(end, int) and not isinstance(end, bool)
        and 0 <= start < end
        and end - start == len(content_bytes)
        and chunk.get("sha256") == hashlib.sha256(content_bytes).hexdigest()
    )


# ---------------------------------------------------------------------------
# repo_id resolution
# ---------------------------------------------------------------------------

def _first_nonempty_str(value: Any) -> Optional[str]:
    if isinstance(value, str) and value:
        return value
    return None


def resolve_repo_id(
    chunk: Dict[str, Any],
    normalized_range: Dict[str, Any],
    lineno: int,
) -> Tuple[str, str]:
    """
    Resolve repo_id and return (repo_id, source_description).

    Collects all non-empty sources in priority order:
      1. normalized_range["repo_id"]
      2. chunk["repo"]
      3. chunk["search_keys"]["repo_id"]

    If all present sources agree on the same value, returns the highest-priority one.
    If any two sources disagree, raises CitationMapError (ambiguity is a hard error;
    derivation from filenames is forbidden).
    If no source has a value, raises CitationMapError.
    """
    candidates: List[Tuple[str, str]] = []  # (source_label, value)

    v = _first_nonempty_str(normalized_range.get("repo_id"))
    if v:
        candidates.append(("range.repo_id", v))

    v = _first_nonempty_str(chunk.get("repo"))
    if v:
        candidates.append(("chunk.repo", v))

    sk = chunk.get("search_keys")
    if isinstance(sk, dict):
        v = _first_nonempty_str(sk.get("repo_id"))
        if v:
            candidates.append(("search_keys.repo_id", v))

    if not candidates:
        raise CitationMapError(
            f"Line {lineno}: no repo_id source found in chunk "
            "(range.repo_id, chunk.repo, and search_keys.repo_id all absent or empty)"
        )

    unique_values = {val for _, val in candidates}
    if len(unique_values) > 1:
        raise CitationMapError(
            f"Line {lineno}: ambiguous repo_id — sources disagree: "
            + ", ".join(f"{src}={val!r}" for src, val in candidates)
        )

    return candidates[0][1], candidates[0][0]


def normalize_source_range(chunk: Dict[str, Any], lineno: int) -> Optional[Dict[str, Any]]:
    """Return a schema-clean source_range from a chunk, when present and usable."""
    raw = chunk.get("source_range")
    if not isinstance(raw, dict):
        return None
    raw_status = raw.get("status")
    if raw_status not in {"declared", "exact", "derived", "unavailable"}:
        return None
    raw_path = raw.get("file_path") or chunk.get("path")
    if not isinstance(raw_path, str) or not raw_path:
        return None
    try:
        file_path = _normalize_relative_path(raw_path, f"source_range.file_path line {lineno}")
    except ValueError:
        return None

    source_range: Dict[str, Any] = {"file_path": file_path, "status": raw_status}
    for field in ("start_byte", "end_byte", "start_line", "end_line"):
        value = raw.get(field)
        if isinstance(value, bool) or not isinstance(value, int):
            if raw_status in {"declared", "exact", "derived"}:
                return None
            continue
        source_range[field] = value
    content_sha256 = raw.get("content_sha256")
    if isinstance(content_sha256, str) and _SHA256_RE.fullmatch(content_sha256):
        source_range["content_sha256"] = content_sha256
    return source_range


def _snapshot_repo(snapshot_provenance: Any, repo_id: str) -> Optional[Dict[str, Any]]:
    repositories = (
        snapshot_provenance.get("repositories")
        if isinstance(snapshot_provenance, dict)
        else None
    )
    if not isinstance(repositories, list):
        return None
    for repo in repositories:
        if isinstance(repo, dict) and repo.get("name") == repo_id:
            return repo
    return None


def _valid_git_blob_sha1(value: Any) -> Optional[str]:
    if isinstance(value, str) and re.fullmatch(r"[a-f0-9]{40}", value):
        return value
    return None


def _live_repo_provenance_state(
    repo: Optional[Dict[str, Any]],
) -> Tuple[str, str, Optional[str], Optional[str], Optional[bool], Any]:
    if repo is None:
        return "unknown", "snapshot_provenance_missing", None, None, None, None

    provenance_status = repo.get("provenance_status")
    repo_remote = (
        repo.get("repo_remote") if isinstance(repo.get("repo_remote"), str) else None
    )
    git_commit = (
        repo.get("git_commit") if isinstance(repo.get("git_commit"), str) else None
    )
    git_dirty = (
        repo.get("git_dirty") if isinstance(repo.get("git_dirty"), bool) else None
    )

    if provenance_status != "present":
        status = "unavailable"
        reason = f"snapshot_provenance_status_{provenance_status or 'unknown'}"
    elif not git_commit:
        status = "unknown"
        reason = "git_commit_missing"
    elif git_dirty is True:
        status = "degraded"
        reason = "snapshot_worktree_dirty"
    else:
        status = "available"
        reason = "snapshot_git_provenance_present"

    return status, reason, repo_remote, git_commit, git_dirty, provenance_status


def build_live_repo_address(
    chunk: Dict[str, Any],
    repo_id: str,
    source_range: Optional[Dict[str, Any]],
    snapshot_provenance: Any,
) -> Optional[Dict[str, Any]]:
    """Build a convenience source address without replacing canonical authority."""
    path_value = (
        source_range.get("file_path")
        if isinstance(source_range, dict)
        else chunk.get("path")
    )
    if not isinstance(path_value, str) or not path_value:
        return None
    try:
        path_value = _normalize_relative_path(path_value, "live_repo_address.path")
    except ValueError:
        return None

    repo = _snapshot_repo(snapshot_provenance, repo_id)
    (
        status,
        reason,
        repo_remote,
        git_commit,
        git_dirty,
        provenance_status,
    ) = _live_repo_provenance_state(repo)

    if isinstance(source_range, dict) and source_range.get("status") == "unavailable":
        status = "unavailable"
        reason = "source_range_unavailable"

    raw_source_range = chunk.get("source_range") if isinstance(chunk.get("source_range"), dict) else {}
    blob_sha1 = _valid_git_blob_sha1(raw_source_range.get("git_blob_sha1"))
    if blob_sha1 is None and status == "available":
        status = "degraded"
        reason = "source_blob_sha_unavailable"

    address: Dict[str, Any] = {
        "status": status,
        "reason": reason,
        "authority": "source_address_convenience",
        "canonical_authority_preserved": True,
        "repo_id": repo_id,
        "repo_remote": repo_remote,
        "git_commit": git_commit,
        "git_dirty": git_dirty,
        "provenance_status": provenance_status,
        "path": path_value,
        "does_not_establish": [
            "canonical_content",
            "freshness_against_remote",
            "runtime_correctness",
            "merge_readiness",
        ],
    }
    if isinstance(source_range, dict):
        for out_key, in_key in (("start_line", "start_line"), ("end_line", "end_line")):
            value = source_range.get(in_key)
            if isinstance(value, int) and not isinstance(value, bool):
                address[out_key] = value
    if blob_sha1 is not None:
        address["blob_sha1"] = blob_sha1
        address["blob_hash_algorithm"] = "git-sha1"
        address["blob_hash_basis"] = raw_source_range.get(
            "git_blob_sha1_basis",
            "source_worktree_file_content",
        )
    return address


# ---------------------------------------------------------------------------
# Byte-range verification
# ---------------------------------------------------------------------------

def _canonical_newline_offsets(canonical_md_bytes: bytes) -> array:
    """Index newline byte positions once per chunk-index iteration."""
    offsets = array("I" if len(canonical_md_bytes) < 2**32 else "Q")
    pos = canonical_md_bytes.find(b"\n")
    while pos != -1:
        offsets.append(pos)
        pos = canonical_md_bytes.find(b"\n", pos + 1)
    return offsets


def byte_range_to_line_range(
    canonical_md_bytes: bytes,
    start_byte: int,
    end_byte: int,
    *,
    newline_offsets: Optional[array] = None,
) -> Tuple[int, int]:
    """
    Compute 1-based global line numbers for [start_byte, end_byte) within canonical_md.

    A b'\\n' byte belongs to the line it terminates; end_byte is exclusive.
    For batch production, reuse one snapshot-local newline_offsets index.
    Direct callers without an index retain the historical counting semantics.
    """
    if newline_offsets is not None:
        return (
            1 + bisect_left(newline_offsets, start_byte),
            1 + bisect_left(newline_offsets, end_byte - 1),
        )
    start_line = 1 + canonical_md_bytes.count(b"\n", 0, start_byte)
    end_line = 1 + canonical_md_bytes.count(b"\n", 0, end_byte - 1)
    return start_line, end_line


def verify_byte_range_hash(
    canonical_md_bytes: bytes,
    start_byte: int,
    end_byte: int,
    expected_sha256: str,
    lineno: int,
) -> str:
    """
    Verify the byte slice [start_byte, end_byte) against expected_sha256.

    Returns the actual SHA256 on success.
    Raises CitationMapError on bounds violation or hash mismatch.
    """
    file_size = len(canonical_md_bytes)
    if start_byte < 0:
        raise CitationMapError(
            f"Line {lineno}: start_byte={start_byte} must be >= 0"
        )
    if end_byte <= start_byte:
        raise CitationMapError(
            f"Line {lineno}: end_byte={end_byte} must be > start_byte={start_byte}"
        )
    if end_byte > file_size:
        raise CitationMapError(
            f"Line {lineno}: end_byte={end_byte} exceeds file size={file_size}"
        )
    actual_sha = _sha256_bytes(canonical_md_bytes[start_byte:end_byte])
    if actual_sha != expected_sha256:
        raise CitationMapError(
            f"Line {lineno}: byte-range SHA256 mismatch: "
            f"expected={expected_sha256!r} actual={actual_sha!r}"
        )
    return actual_sha


# ---------------------------------------------------------------------------
# Row iterator (pure — yields structured results, never writes)
# ---------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class _ChunkResult:
    row: Optional[Dict[str, Any]]
    error: Optional[str]
    repo_id_source: Optional[str]


@dataclass(frozen=True, slots=True)
class _ResolvedChunkRange:
    repo_id: str
    repo_id_source: str
    start_byte: int
    end_byte: int
    actual_sha256: str


class _ChunkLineError(ValueError):
    """One chunk-index line failed validation without aborting the producer."""


def _parse_chunk_line(raw_line: str, lineno: int) -> Dict[str, Any]:
    try:
        chunk = json.loads(raw_line)
    except json.JSONDecodeError as e:
        raise _ChunkLineError(f"Line {lineno}: invalid JSON: {e}") from e
    if not isinstance(chunk, dict):
        raise _ChunkLineError(f"Line {lineno}: chunk must be a JSON object")
    return chunk


def _normalized_chunk_range(
    chunk: Dict[str, Any],
    lineno: int,
) -> Optional[Dict[str, Any]]:
    norm_range = normalize_canonical_range(chunk)
    if norm_range is not None:
        return norm_range
    if _is_split_mode_noncanonical_chunk(chunk):
        return None
    raise _ChunkLineError(
        f"Line {lineno}: no valid canonical range found "
        "(need canonical_range or content_range_ref with artifact_role='canonical_md')"
    )


def _resolve_chunk_range(
    chunk: Dict[str, Any],
    norm_range: Dict[str, Any],
    canonical_md_bytes: bytes,
    canonical_md_rel: str,
    lineno: int,
) -> _ResolvedChunkRange:
    try:
        repo_id, repo_id_source = resolve_repo_id(chunk, norm_range, lineno)
    except CitationMapError as e:
        raise _ChunkLineError(str(e)) from e

    raw_fp = norm_range.get("file_path", "")
    try:
        norm_fp = _normalize_relative_path(raw_fp, "range.file_path")
    except ValueError as e:
        raise _ChunkLineError(
            f"Line {lineno}: range.file_path rejected: {e}"
        ) from e
    if norm_fp != canonical_md_rel:
        raise _ChunkLineError(
            f"Line {lineno}: range.file_path {raw_fp!r} "
            f"(normalized {norm_fp!r}) does not match "
            f"manifest canonical_md path {canonical_md_rel!r}"
        )

    start_byte = norm_range.get("start_byte")
    end_byte = norm_range.get("end_byte")
    for name, value in (("start_byte", start_byte), ("end_byte", end_byte)):
        if isinstance(value, bool) or not isinstance(value, int):
            raise _ChunkLineError(f"Line {lineno}: range.{name} must be an int")

    content_sha256 = norm_range.get("content_sha256", "")
    if (
        not content_sha256
        or not isinstance(content_sha256, str)
        or not _SHA256_RE.fullmatch(content_sha256)
    ):
        raise _ChunkLineError(
            f"Line {lineno}: range.content_sha256 is missing or invalid"
        )

    try:
        actual_sha256 = verify_byte_range_hash(
            canonical_md_bytes,
            start_byte,
            end_byte,
            content_sha256,
            lineno,
        )
    except CitationMapError as e:
        raise _ChunkLineError(str(e)) from e

    return _ResolvedChunkRange(
        repo_id=repo_id,
        repo_id_source=repo_id_source,
        start_byte=start_byte,
        end_byte=end_byte,
        actual_sha256=actual_sha256,
    )


def _build_chunk_base_row(
    resolved: _ResolvedChunkRange,
    canonical_md_bytes: bytes,
    canonical_md_rel: str,
    canonical_md_sha256: str,
    snapshot: Dict[str, Any],
    lineno: int,
    newline_offsets: Optional[array] = None,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    start_line, end_line = byte_range_to_line_range(
        canonical_md_bytes,
        resolved.start_byte,
        resolved.end_byte,
        newline_offsets=newline_offsets,
    )
    try:
        citation_id = make_citation_id(
            canonical_md_sha256,
            resolved.start_byte,
            resolved.end_byte,
            resolved.actual_sha256,
        )
    except (ValueError, TypeError) as e:
        raise _ChunkLineError(f"Line {lineno}: make_citation_id failed: {e}") from e

    range_ref: Dict[str, Any] = {
        "artifact_role": "canonical_md",
        "repo_id": resolved.repo_id,
        "file_path": canonical_md_rel,
        "start_byte": resolved.start_byte,
        "end_byte": resolved.end_byte,
        "start_line": start_line,
        "end_line": end_line,
        "content_sha256": resolved.actual_sha256,
    }
    row: Dict[str, Any] = {
        "citation_id": citation_id,
        "repo_id": resolved.repo_id,
        "snapshot": snapshot,
        "canonical_range": {
            "file_path": canonical_md_rel,
            "start_byte": resolved.start_byte,
            "end_byte": resolved.end_byte,
            "start_line": start_line,
            "end_line": end_line,
            "content_sha256": resolved.actual_sha256,
        },
        "range_ref": range_ref,
        "produced_by": PRODUCED_BY,
    }
    return row, range_ref


def iter_chunk_results(
    chunk_index_path: Path,
    canonical_md_bytes: bytes,
    canonical_md_rel: str,
    canonical_md_sha256: str,
    run_id: str,
    snapshot_provenance: Any = None,
) -> Iterator[_ChunkResult]:
    """
    Yield one _ChunkResult per non-empty line of the chunk index.

    On success: result.row is a schema-valid citation map entry dict.
    On error:   result.row is None; result.error describes the problem.
    """
    snapshot = {
        "run_id": run_id,
        "canonical_md_path": canonical_md_rel,
        "canonical_md_sha256": canonical_md_sha256,
    }

    # Build only if a valid chunk requires line lookup. Never retain globally.
    newline_offsets: Optional[array] = None
    with chunk_index_path.open("r", encoding="utf-8") as f:
        for lineno, raw_line in enumerate(f, start=1):
            raw_line = raw_line.strip()
            if not raw_line:
                continue

            try:
                chunk = _parse_chunk_line(raw_line, lineno)
                norm_range = _normalized_chunk_range(chunk, lineno)
                if norm_range is None:
                    continue
                resolved = _resolve_chunk_range(
                    chunk,
                    norm_range,
                    canonical_md_bytes,
                    canonical_md_rel,
                    lineno,
                )
                if newline_offsets is None:
                    newline_offsets = _canonical_newline_offsets(canonical_md_bytes)
                row, range_ref = _build_chunk_base_row(
                    resolved,
                    canonical_md_bytes,
                    canonical_md_rel,
                    canonical_md_sha256,
                    snapshot,
                    lineno,
                    newline_offsets=newline_offsets,
                )
            except _ChunkLineError as e:
                yield _ChunkResult(None, str(e), None)
                continue

            source_range = normalize_source_range(chunk, lineno)
            if source_range is not None:
                row["source_range"] = source_range

            live_repo_address = build_live_repo_address(
                chunk,
                resolved.repo_id,
                source_range,
                snapshot_provenance,
            )
            if live_repo_address is not None:
                row["live_repo_address"] = live_repo_address

            chunk_id = chunk.get("chunk_id")
            if chunk_id is not None:
                row["chunk_id"] = str(chunk_id)
                range_ref["chunk_id"] = str(chunk_id)

            yield _ChunkResult(row, None, resolved.repo_id_source)


# ---------------------------------------------------------------------------
# IO adapter
# ---------------------------------------------------------------------------

_MANIFEST_SUFFIX = ".bundle.manifest.json"
_OUTPUT_SUFFIX = ".citation_map.jsonl"


def _default_output_path(manifest_path: Path) -> Path:
    """
    Derive citation map output path from manifest path.

    Requires the manifest to end with '.bundle.manifest.json'.
    Raises CitationMapError if the suffix is missing (would silently produce
    the same filename and overwrite the manifest).
    """
    name = manifest_path.name
    if not name.endswith(_MANIFEST_SUFFIX):
        raise CitationMapError(
            f"Cannot derive safe output path: manifest filename {name!r} "
            f"does not end with '{_MANIFEST_SUFFIX}'. "
            "Pass --output explicitly."
        )
    stem = name[: -len(_MANIFEST_SUFFIX)]
    return manifest_path.parent / (stem + _OUTPUT_SUFFIX)


def _remove_stale_output(
    output_path: Optional[Path],
    protected_paths: Set[Path],
) -> Optional[str]:
    """
    Remove a stale citation_map_jsonl left by a prior run, if it exists and is
    not a protected input (manifest, canonical_md, chunk_index_jsonl).

    Returns None when there is nothing to do or removal succeeds.
    Returns an error string if removal fails — the caller includes it in errors[].
    """
    if output_path is None:
        return None
    try:
        resolved = output_path.resolve()
    except OSError:
        return None
    if resolved in protected_paths:
        return None
    try:
        output_path.unlink(missing_ok=True)
        return None
    except OSError as e:
        return f"Could not remove stale output {str(output_path)!r}: {e}"


def _fail_report(
    production_run_id: str,
    manifest_path_str: str,
    errors: List[str],
    *,
    bundle_run_id: Any = None,
    error_kind: str = "production_error",
    snapshot_source: Optional[str] = None,
) -> Dict[str, Any]:
    return {
        "status": "fail",
        "error_kind": error_kind,
        "bundle_manifest_path": manifest_path_str,
        "bundle_run_id": bundle_run_id,
        "production_run_id": production_run_id,
        "canonical_md_sha256": None,
        "chunk_index_sha256": None,
        "output_path": None,
        "output_sha256": None,
        "output_bytes": None,
        "chunk_count": 0,
        "valid_chunk_count": 0,
        "citation_map_row_count": 0,
        "citation_id_count": 0,
        "citation_id_duplicate_count": 0,
        "repo_id_source": None,
        "snapshot_source": snapshot_source,
        "errors": errors,
        "warnings": [],
        "sample_rows": [],
    }


@dataclass(frozen=True, slots=True)
class CitationMapCoherence:
    coherent: bool
    skip_allowed: bool
    reason: str


def _citation_map_artifact_relative_path(
    manifest: Dict[str, Any],
    role: str,
    path_label: str,
    *,
    missing_reason: str,
    invalid_reason: str,
    unsafe_reason: str,
) -> Tuple[Optional[str], Optional[CitationMapCoherence]]:
    artifact = next(
        (
            item
            for item in manifest.get("artifacts", [])
            if isinstance(item, dict) and item.get("role") == role
        ),
        None,
    )
    if artifact is None:
        return None, CitationMapCoherence(False, False, missing_reason)

    raw_path = artifact.get("path")
    if not isinstance(raw_path, str) or not raw_path:
        return None, CitationMapCoherence(False, False, invalid_reason)

    try:
        return _normalize_relative_path(raw_path, path_label), None
    except ValueError:
        return None, CitationMapCoherence(False, False, unsafe_reason)


def _check_citation_map_chunk_line(
    line: str,
    lineno: int,
    canonical_md_rel: str,
) -> Optional[CitationMapCoherence]:
    try:
        chunk = json.loads(line)
    except json.JSONDecodeError:
        return CitationMapCoherence(False, False, "invalid_chunk_index_json")

    normalized_range = normalize_canonical_range(chunk)
    if normalized_range is None:
        if _is_split_mode_noncanonical_chunk(chunk):
            return None
        return CitationMapCoherence(False, False, "missing_or_invalid_canonical_range")

    chunk_file_raw = normalized_range.get("file_path")
    if not isinstance(chunk_file_raw, str) or not chunk_file_raw:
        return CitationMapCoherence(False, False, "missing_range_file_path")

    try:
        chunk_file_rel = _normalize_relative_path(
            chunk_file_raw, f"range.file_path line {lineno}"
        )
    except ValueError:
        return CitationMapCoherence(False, False, "unsafe_range_file_path")

    if chunk_file_rel != canonical_md_rel:
        return CitationMapCoherence(False, True, "range_file_path_mismatch")
    return None


def _check_citation_map_chunk_index(
    chunk_index_path: Path,
    canonical_md_rel: str,
) -> CitationMapCoherence:
    saw_nonempty_line = False
    try:
        with chunk_index_path.open("r", encoding="utf-8") as f:
            for lineno, line in enumerate(f, start=1):
                if not line.strip():
                    continue
                saw_nonempty_line = True
                coherence = _check_citation_map_chunk_line(
                    line, lineno, canonical_md_rel
                )
                if coherence is not None:
                    return coherence
    except OSError:
        return CitationMapCoherence(False, False, "unreadable_chunk_index")

    if not saw_nonempty_line:
        return CitationMapCoherence(True, False, "coherent_empty_chunk_index")
    return CitationMapCoherence(True, False, "coherent")


def check_manifest_coherence_for_citation_map(manifest_path: Path) -> CitationMapCoherence:
    """
    Validate whether manifest pairing is suitable for citation-map emission.

    Structured semantics:
      - coherent=True: run producer (hard failures still surface)
      - coherent=False + skip_allowed=True: known benign mismatch case
      - coherent=False + skip_allowed=False: hard defect, caller should fail

    In pro-repo/multi-repo aggregation, a provisional manifest may pair
    canonical_md from repoA with chunk_index_jsonl from repoB. This must be a
    deliberate skip, not a failure. Other defects (invalid JSON, unsafe paths,
    missing artifacts) are hard errors and must not be silently downgraded.
    """
    try:
        manifest = load_manifest(manifest_path)
    except (json.JSONDecodeError, OSError):
        return CitationMapCoherence(False, False, "invalid_manifest")

    canonical_md_rel, coherence = _citation_map_artifact_relative_path(
        manifest,
        "canonical_md",
        "canonical_md.path",
        missing_reason="missing_canonical_md_artifact",
        invalid_reason="invalid_canonical_md_path",
        unsafe_reason="unsafe_canonical_md_path",
    )
    if coherence is not None:
        return coherence

    chunk_index_rel, coherence = _citation_map_artifact_relative_path(
        manifest,
        "chunk_index_jsonl",
        "chunk_index_jsonl.path",
        missing_reason="missing_chunk_index_artifact",
        invalid_reason="invalid_chunk_index_path",
        unsafe_reason="unsafe_chunk_index_path",
    )
    if coherence is not None:
        return coherence

    try:
        chunk_index_path = resolve_secure_path(manifest_path.parent, chunk_index_rel)
    except ValueError:
        return CitationMapCoherence(False, False, "unsafe_chunk_index_path")

    if not chunk_index_path.exists() or not chunk_index_path.is_file():
        return CitationMapCoherence(False, False, "missing_chunk_index_file")

    return _check_citation_map_chunk_index(chunk_index_path, canonical_md_rel)


def is_manifest_coherent_for_citation_map(manifest_path: Path) -> bool:
    """Compatibility wrapper around check_manifest_coherence_for_citation_map."""
    return check_manifest_coherence_for_citation_map(manifest_path).coherent


def produce_citation_map(  # lenskit:requires-authority=canonical_content
    manifest_path_str: str,
    output_path_str: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Produce a citation_map_jsonl from a bundle manifest and return a report dict.

    The output NDJSON file is written adjacent to the manifest unless
    output_path_str is given.  Each line is a schema-valid citation map entry.
    An empty chunk index writes an empty file (0 bytes) with status=ok.
    """
    production_run_id = str(uuid.uuid4())
    errors: List[str] = []
    warnings: List[str] = []

    chunk_count = 0
    valid_chunk_count = 0
    citation_id_duplicate_count = 0
    seen_citation_ids: Dict[str, int] = {}
    sample_rows: List[Dict[str, Any]] = []
    repo_id_source: Optional[str] = None

    # --- resolve manifest path ---
    manifest_path = Path(manifest_path_str)
    if not manifest_path.is_absolute():
        manifest_path = Path.cwd() / manifest_path
    manifest_path = manifest_path.resolve()
    bundle_manifest_path_str = str(manifest_path)

    # --- determine output path as early as possible ---
    # This allows stale-output cleanup even for pre-iteration failures (SHA mismatch,
    # bad run_id, etc.).  output_path stays None only when the manifest suffix check
    # fails; that error is surfaced at the normal location below.
    output_path: Optional[Path] = None
    if output_path_str:
        p = Path(output_path_str)
        output_path = p if p.is_absolute() else Path.cwd() / p
    elif manifest_path.name.endswith(_MANIFEST_SUFFIX):
        stem = manifest_path.name[: -len(_MANIFEST_SUFFIX)]
        output_path = manifest_path.parent / (stem + _OUTPUT_SUFFIX)

    # Explicit --output paths may coincide with input artifacts not yet in
    # protected_paths. Skip early-fail cleanup for explicit paths until both
    # canonical_md and chunk_index_jsonl are resolved and protected.
    output_path_is_explicit = output_path_str is not None

    # protected_paths grows as artifacts are resolved; at minimum contains the manifest.
    protected_paths: Set[Path] = {manifest_path.resolve()}

    if not manifest_path.exists() or not manifest_path.is_file():
        _s = _remove_stale_output(output_path, protected_paths) if not output_path_is_explicit else None
        return _fail_report(
            production_run_id,
            bundle_manifest_path_str,
            [f"Manifest not found or not a file: {manifest_path}"] + ([_s] if _s else []),
            error_kind="path_read_error",
        )

    manifest_dir = manifest_path.parent

    # --- load manifest ---
    try:
        manifest = load_manifest(manifest_path)
    except (json.JSONDecodeError, OSError) as e:
        _s = _remove_stale_output(output_path, protected_paths) if not output_path_is_explicit else None
        return _fail_report(
            production_run_id,
            bundle_manifest_path_str,
            [f"Cannot load manifest: {e}"] + ([_s] if _s else []),
            error_kind="path_read_error",
        )

    bundle_run_id = manifest.get("run_id")
    snapshot_provenance = manifest.get("snapshot_provenance")

    # H3: run_id must be a non-empty string — an empty snapshot.run_id is invalid.
    if not isinstance(bundle_run_id, str) or not bundle_run_id:
        _s = _remove_stale_output(output_path, protected_paths) if not output_path_is_explicit else None
        return _fail_report(
            production_run_id,
            bundle_manifest_path_str,
            [
                f"Manifest 'run_id' is missing or empty: {bundle_run_id!r}. "
                "A non-empty run_id is required for snapshot identity."
            ] + ([_s] if _s else []),
            bundle_run_id=bundle_run_id,
        )

    # --- resolve canonical_md ---
    try:
        canonical_md_art, canonical_md_rel, canonical_md_path = (
            resolve_artifact_by_role(manifest, "canonical_md", manifest_dir)
        )
    except CitationMapError as e:
        _s = _remove_stale_output(output_path, protected_paths) if not output_path_is_explicit else None
        return _fail_report(
            production_run_id,
            bundle_manifest_path_str,
            [str(e)] + ([_s] if _s else []),
            bundle_run_id=bundle_run_id,
            error_kind="path_read_error",
        )

    canonical_md_manifest_sha = canonical_md_art.get("sha256", "")
    protected_paths.add(canonical_md_path.resolve())

    # --- resolve chunk_index_jsonl ---
    try:
        chunk_index_art, chunk_index_rel, chunk_index_path = (
            resolve_artifact_by_role(manifest, "chunk_index_jsonl", manifest_dir)
        )
    except CitationMapError as e:
        _s = _remove_stale_output(output_path, protected_paths) if not output_path_is_explicit else None
        return _fail_report(
            production_run_id,
            bundle_manifest_path_str,
            [str(e)] + ([_s] if _s else []),
            bundle_run_id=bundle_run_id,
            error_kind="path_read_error",
        )

    chunk_index_manifest_sha = chunk_index_art.get("sha256", "")
    protected_paths.add(chunk_index_path.resolve())

    # --- verify SHAs ---
    try:
        actual_canonical_sha = _sha256_file(canonical_md_path)
    except OSError as e:
        _s = _remove_stale_output(output_path, protected_paths)
        return _fail_report(
            production_run_id,
            bundle_manifest_path_str,
            [f"Cannot read canonical_md: {e}"] + ([_s] if _s else []),
            bundle_run_id=bundle_run_id,
            error_kind="path_read_error",
        )

    if actual_canonical_sha != canonical_md_manifest_sha:
        _s = _remove_stale_output(output_path, protected_paths)
        return _fail_report(
            production_run_id,
            bundle_manifest_path_str,
            [
                f"canonical_md SHA256 mismatch: "
                f"manifest={canonical_md_manifest_sha!r} actual={actual_canonical_sha!r}"
            ] + ([_s] if _s else []),
            bundle_run_id=bundle_run_id,
        )

    try:
        actual_chunk_sha = _sha256_file(chunk_index_path)
    except OSError as e:
        _s = _remove_stale_output(output_path, protected_paths)
        return _fail_report(
            production_run_id,
            bundle_manifest_path_str,
            [f"Cannot read chunk_index_jsonl: {e}"] + ([_s] if _s else []),
            bundle_run_id=bundle_run_id,
            error_kind="path_read_error",
        )

    if actual_chunk_sha != chunk_index_manifest_sha:
        _s = _remove_stale_output(output_path, protected_paths)
        return _fail_report(
            production_run_id,
            bundle_manifest_path_str,
            [
                f"chunk_index_jsonl SHA256 mismatch: "
                f"manifest={chunk_index_manifest_sha!r} actual={actual_chunk_sha!r}"
            ] + ([_s] if _s else []),
            bundle_run_id=bundle_run_id,
        )

    # --- read canonical_md bytes ---
    try:
        canonical_md_bytes = canonical_md_path.read_bytes()
    except OSError as e:
        _s = _remove_stale_output(output_path, protected_paths)
        return _fail_report(
            production_run_id,
            bundle_manifest_path_str,
            [f"Cannot read canonical_md bytes: {e}"] + ([_s] if _s else []),
            bundle_run_id=bundle_run_id,
            error_kind="path_read_error",
        )

    # If output_path is still None, the manifest filename lacks the required suffix.
    if output_path is None:
        return _fail_report(
            production_run_id,
            bundle_manifest_path_str,
            [
                f"Cannot derive safe output path: manifest filename {manifest_path.name!r} "
                f"does not end with '{_MANIFEST_SUFFIX}'. Pass --output explicitly."
            ],
            bundle_run_id=bundle_run_id,
        )

    # H2: output path must not collide with any input artifact.
    output_path_resolved = output_path.resolve()
    if output_path_resolved in protected_paths:
        return _fail_report(
            production_run_id,
            bundle_manifest_path_str,
            [
                f"Output path {str(output_path)!r} collides with an input artifact "
                "(manifest, canonical_md, or chunk_index_jsonl). "
                "Pass --output to specify a safe destination."
            ],
            bundle_run_id=bundle_run_id,
        )

    # --- iterate rows and collect ---
    output_lines: List[str] = []

    for result in iter_chunk_results(
        chunk_index_path,
        canonical_md_bytes,
        canonical_md_rel,
        actual_canonical_sha,
        bundle_run_id or "",
        snapshot_provenance=snapshot_provenance,
    ):
        chunk_count += 1

        if result.error is not None:
            errors.append(result.error)
            continue

        row = result.row

        # Track repo_id_source from first valid chunk
        if repo_id_source is None and result.repo_id_source is not None:
            repo_id_source = result.repo_id_source

        citation_id = row["citation_id"]

        if citation_id in seen_citation_ids:
            citation_id_duplicate_count += 1
            errors.append(
                f"duplicate citation_id {citation_id!r} "
                f"(first at row {seen_citation_ids[citation_id]})"
            )
            continue

        seen_citation_ids[citation_id] = valid_chunk_count + 1
        valid_chunk_count += 1

        if len(sample_rows) < 3:
            sample_rows.append(row)

        output_lines.append(json.dumps(row, ensure_ascii=False))

    citation_id_count = len(seen_citation_ids)

    # --- write output or clean up stale file ---
    output_sha256: Optional[str] = None
    output_bytes_count: Optional[int] = None
    written_output_path: Optional[str] = None

    if errors:
        status = "fail"
        # Remove any stale output from a prior successful run at the same path.
        # output_path is safe (collision check above ensures it is not a protected input).
        _s = _remove_stale_output(output_path, protected_paths)
        if _s:
            errors.append(_s)
    else:
        status = "ok"
        # A: Always write, even when there are no rows (empty chunk index → empty file).
        ndjson_bytes = (
            ("\n".join(output_lines) + "\n").encode("utf-8") if output_lines else b""
        )
        try:
            _write_bytes_atomic(output_path, ndjson_bytes)
        except OSError as e:
            return _fail_report(
                production_run_id,
                bundle_manifest_path_str,
                [f"Cannot write output: {e}"],
                bundle_run_id=bundle_run_id,
                error_kind="path_read_error",
            )
        output_sha256 = _sha256_bytes(ndjson_bytes)
        output_bytes_count = len(ndjson_bytes)
        written_output_path = str(output_path)

    return {
        "status": status,
        "error_kind": "ok" if status == "ok" else "production_error",
        "bundle_manifest_path": bundle_manifest_path_str,
        "bundle_run_id": bundle_run_id,
        "production_run_id": production_run_id,
        "canonical_md_sha256": actual_canonical_sha,
        "chunk_index_sha256": actual_chunk_sha,
        "output_path": written_output_path,
        "output_sha256": output_sha256,
        "output_bytes": output_bytes_count,
        "chunk_count": chunk_count,
        "valid_chunk_count": valid_chunk_count,
        "citation_map_row_count": len(output_lines) if status == "ok" else 0,
        "citation_id_count": citation_id_count,
        "citation_id_duplicate_count": citation_id_duplicate_count,
        "repo_id_source": repo_id_source,
        "snapshot_source": "bundle_manifest",
        "errors": errors,
        "warnings": warnings,
        "sample_rows": sample_rows,
    }
