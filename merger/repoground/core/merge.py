from __future__ import annotations
# -*- coding: utf-8 -*-

"""
merge_core – Core functions for RepoGround build (v2.4 contract).
Implements AI-friendly formatting, tagging, and strict Pflichtenheft structure.
"""

import os
import sys
import json
import base64
import hashlib
import datetime
import logging
import re
import unicodedata
import concurrent.futures
import functools
from array import array
from bisect import bisect_left
from pathlib import Path
from typing import List, Dict, Optional, Tuple, Any, Iterator, NamedTuple, Set
from dataclasses import dataclass, asdict

from . import bundle_sidecars, lenses
from .artifact_io import (
    append_unique_path as _append_unique_path,
    compute_file_sha256 as _compute_file_sha256,
    json_safe as _json_safe,
    write_text_atomic as _write_text_atomic,
)
from .constants import (
    ArtifactRole,
    CLAIM_EVIDENCE_MAP_ABSENCE_REASON_LINK_KEY,
)
from . import clock
from .chunker import Chunker
from .citation_projection import (
    source_authority_classification_from_lifecycle,
    source_authority_projection,
)
from .redactor import Redactor
from .range_resolver import build_explicit_range_ref
from .yaml_compat import ensure_pyyaml_collections_abc_compat
from . import __core_version__ as CORE_VERSION

try:
    import yaml  # PyYAML
except Exception:  # pragma: no cover
    yaml = None


_NON_ALNUM = re.compile(r"[^a-z0-9]+")

EPISTEMIC_HUMILITY_WARNING = "⚠️ **Hinweis:** Dieses Profil/Filter erlaubt keine Aussagen über das Nicht-Vorhandensein von Dateien im Repository. Fehlende Einträge bedeuten lediglich „nicht im Ausschnitt enthalten“."

logger = logging.getLogger(__name__)


def _register_optional_artifact(
    path: Optional[Path],
    *,
    role: ArtifactRole,
    content_type: str,
    out_paths: List[Path],
    other_paths: List[Path],
    add_artifact: Any,
) -> Optional[Path]:
    """Record an optional artifact in both path lists; return it unchanged."""
    if path is None:
        return None
    out_paths.append(path)
    _append_unique_path(other_paths, path)
    add_artifact(path, role, content_type)
    return path


def _write_language_structure_artifact(
    *,
    enabled: bool,
    base_manifest_path: Path,
    repo_summaries: List[Dict[str, Any]],
    final_dump_index: Optional[Path],
    run_id: str,
    exclude_root_dirs: tuple[str, ...] = (),
) -> Optional[Path]:
    if not enabled:
        return None
    return bundle_sidecars.write_language_structure_json(
        base_manifest_path=base_manifest_path,
        repo_summaries=repo_summaries,
        final_dump_index=final_dump_index,
        run_id=run_id,
        exclude_root_dirs=exclude_root_dirs,
    )


def _slug_token(s: str) -> str:
    """Deterministic ASCII token suitable for heading ids across renderers."""

    # Normalize to NFC to ensure consistent handling of diacritics
    # (e.g. ü as single char vs u+umlaut) before regex stripping
    s = unicodedata.normalize("NFC", s)
    s = s.lower()
    s = s.replace("/", "-").replace(".", "-")
    s = _NON_ALNUM.sub("-", s).strip("-")
    return s


READING_POLICY_BANNER = (
    "**READING POLICY (verbindlich):**\n"
    "- Dieses Markdown ist die kanonische Quelle und vollständig zu lesen.\n"
    "- Die JSON-Datei ist nur Index/Metadaten/Einstieg und enthält NICHT die volle Information.\n"
    "\n"
)


@dataclass(frozen=True)
class NavStyle:
    """
    Controls how much navigation noise is emitted into the report.
    - emit_search_markers: show '§§ token' lines for fallback search
    """

    emit_search_markers: bool = False


def _heading_block(level: int, token: str, title: Optional[str] = None, nav: Optional[NavStyle] = None) -> List[str]:
    """
    Return heading lines with stable token-based ids and optional title.

    Many Markdown renderers (especially on iOS) fail to emit heading IDs, and
    some ignore the `{#id}` syntax. To maximize compatibility for links like
    `#manifest` or `#file-tools-...`, we emit an explicit HTML anchor before the
    tokenized heading. This keeps links working when either heading IDs *or*
    HTML anchors are supported by the renderer.
    """

    # NOTE:
    # - Some renderers do not generate heading IDs.
    # - Some renderers strip HTML anchors.
    # We therefore provide three layers:
    #   (1) visible search marker: "§§ <token>" (works even if links are dead)
    #   (2) HTML anchor: <a id="token"></a> (works if HTML allowed)
    #   (3) tokenized heading: "## token" (works if heading IDs generated)
    nav = nav or NavStyle()
    lines: List[str] = []
    if nav.emit_search_markers:
        lines.append(f"§§ {token}")

    # Correction for readable headers (Spec v2.4):
    # Instead of "## token", we use "## Title" if available, keeping the anchor for linking.
    # Option A (Conservative): Separate anchor line + Markdown heading.

    # Validation/Sanitization:
    # If token is safe (alphanumeric + . _ : -), use it directly.
    # Otherwise, fallback to _slug_token to ensure valid HTML ID.
    if re.fullmatch(r"[A-Za-z0-9._:-]+", token):
        safe_token = token
    else:
        safe_token = _slug_token(token)

    lines.append(f'<a id="{safe_token}"></a>')

    if title:
        lines.append("#" * level + " " + title)
    else:
        # Note: If no title is provided, we use safe_token (sanitized) as the visible text.
        # This ensures the visible heading matches the anchor ID for consistency,
        # even if the original token contained unsafe characters.
        lines.append("#" * level + " " + safe_token)

    lines.append("")
    return lines

# --- Configuration & Heuristics ---

# Report/merge contract (spec) version — unrelated to the RepoGround product
# release version (see merger.repoground.__version__ / RELEASE_VERSION).
# Exposed over the API as "contract_version" (see service/app.py); the legacy
# "version" key on /api/health is a deprecated alias for this value, not the
# product version.
SPEC_VERSION = "2.4"
CANONICAL_REPORT_HEADING = "# RepoGround Report"
LEGACY_REPORT_HEADING = "# repoLens Report"
REPORT_HEADINGS = (CANONICAL_REPORT_HEADING, LEGACY_REPORT_HEADING)
MERGES_DIR_NAME = "merges"
PR_SCHAU_DIR = Path(".repoground") / "pr-schau"

# Formale Contract-Deklaration für alle repoLens-Reports.
# Name/Version können von nachgelagerten Tools verwendet werden,
# um das Format eindeutig zu erkennen.
MERGE_CONTRACT_NAME = "repolens-report"
MERGE_CONTRACT_VERSION = SPEC_VERSION

# Ab v2.3+: 0 = "kein Limit pro Datei".
# max_file_bytes wirkt nur noch als optionales Soft-Limit / Hint,
# nicht mehr als harte Abschneide-Grenze. Große Dateien werden
# vollständig gelesen und nur über die Split-Logik in Parts verteilt.
DEFAULT_MAX_BYTES = 0

def _debug_log_func(debug: "DebugCollector", level: str):
    """
    Map configured severity levels to DebugCollector methods.
    If misconfigured, warn once (per call) and fall back to warn.
    """
    lvl = (level or "warn").strip().lower()
    if lvl in ("warn", "warning"):
        return debug.warn
    if lvl in ("error", "err"):
        return getattr(debug, "error", debug.warn)
    if lvl in ("info",):
        return getattr(debug, "info", debug.warn)

    # Misconfiguration: make it visible, then fall back.
    debug.warn(
        "debug-config-invalid",
        "merge_core",
        f"Unbekannter severity-level '{level}'. Erlaubt: info|warn|error. Fallback: warn.",
    )
    return debug.warn

# Debug-Config (erweitert für v2.4)
@dataclass
class DebugConfig:
    """
    Zentralisiert Debug- und Validierungs-Einstellungen.
    Ermöglicht spätere Erweiterung (Severity-Levels, neue Tags) ohne API-Break.
    """
    allowed_categories: Set[str]
    allowed_tags: Set[str]
    code_only_categories: Set[str]

    # Severity levels for checks (extensions)
    unknown_category_level: str = "warn"
    unknown_tag_level: str = "warn"

    @classmethod
    def defaults(cls) -> "DebugConfig":
        return cls(
            allowed_categories={"source", "test", "doc", "config", "contract", "other"},
            allowed_tags={
                "ai-context", "runbook", "lockfile", "script", "ci",
                "adr", "feed", "wgx-profile"
            },
            code_only_categories={"source", "test", "config", "contract"}
        )

DEBUG_CONFIG = DebugConfig.defaults()

AGENT_CONTRACT_NAME = "repolens-agent"
AGENT_CONTRACT_VERSION = "v2"

# Module-level registries so tests can import them without calling write_reports_v2.
# write_reports_v2 references these via local aliases (CONTRACT_REGISTRY / AUTHORITY_REGISTRY).
ARTIFACT_CONTRACT_REGISTRY = {
    ArtifactRole.INDEX_SIDECAR_JSON: {"id": AGENT_CONTRACT_NAME, "version": AGENT_CONTRACT_VERSION},
    ArtifactRole.RETRIEVAL_EVAL_JSON: {"id": "retrieval-eval", "version": "v1"},
    ArtifactRole.ARCHITECTURE_GRAPH_JSON: {"id": "architecture.graph", "version": "v1"},
    ArtifactRole.ENTRYPOINTS_JSON: {"id": "entrypoints", "version": "v1"},
    ArtifactRole.GRAPH_INDEX_JSON: {"id": "architecture.graph_index", "version": "v1"},
    ArtifactRole.PR_DELTA_JSON: {"id": "pr-schau-delta", "version": "1.0"},
    ArtifactRole.CITATION_MAP_JSONL: {"id": "citation-map", "version": "v1"},
    ArtifactRole.CLAIM_EVIDENCE_MAP_JSON: {"id": "claim-evidence-map", "version": "v1"},
    ArtifactRole.AGENT_ENTRY_MANIFEST: {"id": "agent-entry-manifest", "version": "v1"},
    ArtifactRole.EXPORT_SAFETY_REPORT: {"id": "export-safety-report", "version": "v1"},
    ArtifactRole.SNAPSHOT_PLAN_JSON: {"id": "repobrief.snapshot_plan", "version": "v1"},
    ArtifactRole.LENS_CARDS_JSONL: {"id": "lens-card", "version": "v1"},
    ArtifactRole.CONCEPT_CARDS_JSONL: {"id": "concept-card", "version": "v1"},
    ArtifactRole.RELATION_CARDS_JSONL: {"id": "relation-card", "version": "v1"},
    ArtifactRole.PR_DELTA_CARDS_JSONL: {"id": "pr-delta-card", "version": "v1"},
    ArtifactRole.PYTHON_SYMBOL_INDEX_JSON: {"id": "python-symbol-index", "version": "v1"},
    ArtifactRole.PYTHON_CALL_GRAPH_JSON: {"id": "python-call-graph", "version": "v1"},
    ArtifactRole.LANGUAGE_STRUCTURE_JSON: {"id": "language-structure", "version": "v1"},
    ArtifactRole.RELATIONSHIP_PROJECTION_JSON: {"id": "relationship_projection", "version": "v1"},
    ArtifactRole.FLAKE_RELATION_EVIDENCE_JSON: {"id": "repoground.flake_relation_evidence_pack", "version": "1.0"},
}

ARTIFACT_AUTHORITY_REGISTRY = {
    ArtifactRole.CANONICAL_MD: {
        "authority": "canonical_content",
        "canonicality": "content_source",
        "risk_class": "content",
        "regenerable": True,
        "staleness_sensitive": False,
    },
    ArtifactRole.INDEX_SIDECAR_JSON: {
        "authority": "navigation_index",
        "canonicality": "index_only",
        "risk_class": "navigation",
        "regenerable": True,
        "staleness_sensitive": True,
    },
    ArtifactRole.DUMP_INDEX_JSON: {
        "authority": "navigation_index",
        "canonicality": "index_only",
        "risk_class": "navigation",
        "regenerable": True,
        "staleness_sensitive": True,
    },
    ArtifactRole.DERIVED_MANIFEST_JSON: {
        "authority": "navigation_index",
        "canonicality": "derived",
        "risk_class": "navigation",
        "regenerable": True,
        "staleness_sensitive": True,
    },
    ArtifactRole.CHUNK_INDEX_JSONL: {
        "authority": "retrieval_index",
        "canonicality": "derived",
        "regenerable": True,
        "staleness_sensitive": True,
    },
    ArtifactRole.SQLITE_INDEX: {
        "authority": "runtime_cache",
        "canonicality": "cache",
        "risk_class": "cache",
        "regenerable": True,
        "staleness_sensitive": True,
    },
    ArtifactRole.RETRIEVAL_EVAL_JSON: {
        "authority": "diagnostic_signal",
        "canonicality": "diagnostic",
        "risk_class": "diagnostic",
        "regenerable": True,
        "staleness_sensitive": True,
    },
    ArtifactRole.OUTPUT_HEALTH: {
        "authority": "diagnostic_signal",
        "canonicality": "diagnostic",
        "risk_class": "diagnostic",
        "regenerable": True,
        "staleness_sensitive": True,
    },
    ArtifactRole.PR_DELTA_JSON: {
        "authority": "diagnostic_signal",
        "canonicality": "diagnostic",
        "risk_class": "diagnostic",
        "regenerable": True,
        "staleness_sensitive": True,
    },
    ArtifactRole.ARCHITECTURE_GRAPH_JSON: {
        "authority": "diagnostic_signal",
        "canonicality": "diagnostic",
        "risk_class": "diagnostic",
        "regenerable": True,
        "staleness_sensitive": True,
    },
    ArtifactRole.ENTRYPOINTS_JSON: {
        "authority": "diagnostic_signal",
        "canonicality": "diagnostic",
        "risk_class": "diagnostic",
        "regenerable": True,
        "staleness_sensitive": True,
    },
    ArtifactRole.GRAPH_INDEX_JSON: {
        "authority": "retrieval_index",
        "canonicality": "derived",
        "regenerable": True,
        "staleness_sensitive": True,
    },
    ArtifactRole.CITATION_MAP_JSONL: {
        "authority": "navigation_index",
        "canonicality": "derived",
        "risk_class": "navigation",
        "regenerable": True,
        "staleness_sensitive": True,
    },
    ArtifactRole.FLAKE_RELATION_EVIDENCE_JSON: {
        "authority": "navigation_index",
        "canonicality": "derived",
        "risk_class": "evidence_index",
        "regenerable": True,
        "staleness_sensitive": True,
    },
    ArtifactRole.CLAIM_EVIDENCE_MAP_JSON: {
        "authority": "navigation_index",
        "canonicality": "derived",
        "risk_class": "evidence_index",
        "regenerable": True,
        "staleness_sensitive": True,
    },
    ArtifactRole.AGENT_READING_PACK: {
        "authority": "navigation_index",
        "canonicality": "derived",
        "risk_class": "navigation",
        "regenerable": True,
        "staleness_sensitive": True,
    },
    ArtifactRole.AGENT_ENTRY_MANIFEST: {
        "authority": "navigation_index",
        "canonicality": "derived",
        "risk_class": "navigation",
        "regenerable": True,
        "staleness_sensitive": True,
    },
    ArtifactRole.EXPORT_SAFETY_REPORT: {
        "authority": "diagnostic_signal",
        "canonicality": "diagnostic",
        "risk_class": "diagnostic",
        "regenerable": True,
        "staleness_sensitive": True,
    },
    ArtifactRole.SNAPSHOT_PLAN_JSON: {
        "authority": "diagnostic_signal",
        "canonicality": "diagnostic",
        "risk_class": "diagnostic",
        "regenerable": True,
        "staleness_sensitive": True,
    },
    ArtifactRole.LENS_CARDS_JSONL: {
        "authority": "navigation_index",
        "canonicality": "derived",
        "risk_class": "navigation",
        "regenerable": True,
        "staleness_sensitive": True,
    },
    ArtifactRole.CONCEPT_CARDS_JSONL: {
        "authority": "navigation_index",
        "canonicality": "derived",
        "risk_class": "navigation",
        "regenerable": True,
        "staleness_sensitive": True,
    },
    ArtifactRole.RELATION_CARDS_JSONL: {
        "authority": "navigation_index",
        "canonicality": "derived",
        "risk_class": "navigation",
        "regenerable": True,
        "staleness_sensitive": True,
    },
    ArtifactRole.PR_DELTA_CARDS_JSONL: {
        "authority": "diagnostic_signal",
        "canonicality": "diagnostic",
        "risk_class": "diagnostic",
        "regenerable": True,
        "staleness_sensitive": True,
    },
    ArtifactRole.PYTHON_SYMBOL_INDEX_JSON: {
        "authority": "navigation_index",
        "canonicality": "derived",
        "risk_class": "navigation",
        "regenerable": True,
        "staleness_sensitive": True,
    },
    ArtifactRole.PYTHON_CALL_GRAPH_JSON: {
        "authority": "navigation_index",
        "canonicality": "derived",
        "risk_class": "navigation",
        "regenerable": True,
        "staleness_sensitive": True,
    },
    ArtifactRole.LANGUAGE_STRUCTURE_JSON: {
        "authority": "navigation_index",
        "canonicality": "derived",
        "risk_class": "navigation",
        "regenerable": True,
        "staleness_sensitive": True,
    },
    ArtifactRole.RELATIONSHIP_PROJECTION_JSON: {
        "authority": "navigation_index",
        "canonicality": "derived",
        "risk_class": "navigation",
        "regenerable": True,
        "staleness_sensitive": True,
    },
}

# Delta Report configuration
MAX_DELTA_FILES = 10  # Maximum number of files to show in each delta section

# Canonical set of build-artefact and tool-cache entry names.
# These are used for:
#   - SKIP_DIRS: name-level ignore list applied by both prescan_repo (files and
#     directories) and scan_repo (directory traversal only).
#   - is_noise_file(): path-component matching to annotate files for manifest display.
# A single source of truth here means adding/removing one entry propagates to
# both uses automatically and cannot drift.
#
# Not included: VCS/IDE dirs (.git, .idea) and system junk (.DS_Store).
# Those are traversal-skip only and have no meaningful is_noise_file semantic.
#
# Intentionally preserved (not noise): .github/, .wgx/, .ai-context.yml and
# other repo config/CI paths that carry real project context.
_BUILD_AND_CACHE_DIRS: frozenset[str] = frozenset({
    ".tmp",
    "node_modules",
    ".svelte-kit",
    ".next",
    "dist",
    "build",
    "target",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".cache",
    "coverage",
})

# Traversal skip set: build/cache dirs plus VCS and system noise.
SKIP_DIRS: frozenset[str] = _BUILD_AND_CACHE_DIRS | frozenset({".git", ".idea", ".DS_Store"})
NOISE_HYGIENE_SAMPLE_LIMIT = 20
NOISE_HYGIENE_COUNT_LIMIT = 1000
NOISE_HYGIENE_PATTERNS: tuple[str, ...] = tuple(
    f"{name}/" for name in sorted(_BUILD_AND_CACHE_DIRS)
)

# Top-level roots to skip in auto-discovery
SKIP_ROOTS = {
    MERGES_DIR_NAME,
    "merge",
    "output",
    "out",
}

# Individual files to ignore
SKIP_FILES = {
    ".DS_Store",
    "thumbs.db",
}

def _is_runtime_worktree_path(rel_path: str) -> bool:
    """Return True for .claude/worktrees paths — agent runtime artefacts, not repo content."""
    norm = rel_path.replace("\\", "/")
    return norm == ".claude/worktrees" or norm.startswith(".claude/worktrees/")

# Extensions considered text (broadened)
TEXT_EXTENSIONS = {
    ".md", ".txt", ".rst", ".py", ".rs", ".ts", ".tsx", ".js", ".jsx",
    ".json", ".jsonl", ".yml", ".yaml", ".toml", ".ini", ".cfg", ".conf",
    ".sh", ".bash", ".zsh", ".fish", ".dockerfile", "dockerfile",
    ".svelte", ".css", ".scss", ".html", ".htm", ".xml", ".csv", ".log",
    ".lock", ".bats", ".properties", ".gradle", ".groovy", ".kt", ".kts",
    ".java", ".c", ".cpp", ".h", ".hpp", ".go", ".rb", ".php", ".pl",
    ".lua", ".sql", ".bat", ".cmd", ".ps1", ".make", "makefile", "justfile",
    ".tf", ".hcl", ".gitignore", ".gitattributes", ".editorconfig", ".cs",
    ".swift", ".adoc", ".ai-context"
}


def _stable_file_id(fi: "FileInfo") -> str:
    """Canonical HTML anchor from SHA-256(root_label + NUL + original rel_path).

    Stable across runs as long as repo + rel-path stay the same.
    Uses SHA-256 for a globally unique, collision-resistant path anchor.
    """
    repo = (
        getattr(fi, "root_label", None)
        or getattr(fi, "repo", None)
        or getattr(fi, "repo_name", None)
        or ""
    )
    path = str(
        getattr(fi, "rel_path", None)
        or getattr(fi, "path", None)
        or getattr(fi, "abs_path", None)
        or ""
    )

    repo = unicodedata.normalize("NFC", repo)
    path = unicodedata.normalize("NFC", path)

    raw = f"{repo}\x00{path}".encode("utf-8", errors="ignore")
    return "FILE:f_" + hashlib.sha256(raw).hexdigest()[:24]


def resolve_canonical_md(md_parts: List[Path]) -> Optional[Path]:  # lenskit:requires-authority=canonical_content
    """
    Returns the canonical markdown artifact from a list of markdown parts.
    By contract, only the first part is fully bundle-backed.
    """
    return md_parts[0] if md_parts else None


def _canonical_newline_offsets(data: bytes) -> array:
    """Index newline byte positions once for this canonical Markdown artifact."""
    offsets = array("I" if len(data) < 2**32 else "Q")
    position = data.find(b"\n")
    while position != -1:
        offsets.append(position)
        position = data.find(b"\n", position + 1)
    return offsets


def _line_for_byte(
    data: bytes, byte_offset: int, *, newline_offsets: Optional[array] = None,
) -> int:
    """Return the 1-based line number, with optional snapshot-local indexing.

    A newline at byte_offset belongs to the current line, not the next.
    Negative offsets retain the historical bytes.count behavior.
    """
    if newline_offsets is not None and byte_offset >= 0:
        return bisect_left(newline_offsets, byte_offset) + 1
    return data.count(b"\n", 0, byte_offset) + 1

def _validate_agent_json_dict(d: Dict[str, Any], allow_empty_primary: bool = False) -> None:
    """
    Minimal, dependency-free validation. Purpose: prevent "success but nothing usable".
    (Full JSON-Schema validation can be added later; this is the hard safety belt.)
    """

    if not isinstance(d, dict):
        raise ValueError("agent-json: top-level is not an object")
    meta = d.get("meta")
    if not isinstance(meta, dict):
        raise ValueError("agent-json: missing/invalid meta")
    if meta.get("contract") != AGENT_CONTRACT_NAME:
        raise ValueError(f"agent-json: meta.contract must be {AGENT_CONTRACT_NAME}")
    if meta.get("contract_version") != AGENT_CONTRACT_VERSION:
        raise ValueError(
            f"agent-json: meta.contract_version must be {AGENT_CONTRACT_VERSION}"
        )
    artifacts = d.get("artifacts")
    if not isinstance(artifacts, dict):
        raise ValueError("agent-json: missing/invalid artifacts")
    if "index_json" not in artifacts:
        raise ValueError("agent-json: artifacts.index_json missing")
    if not allow_empty_primary and not artifacts.get("index_json"):
        raise ValueError("agent-json: artifacts.index_json missing")
    files = d.get("files")
    if not isinstance(files, list):
        raise ValueError("agent-json: missing/invalid files[]")


# --- Debug-Kollektor -------------------------------------------------------

class DebugItem(NamedTuple):
    level: str   # "info", "warn", "error"
    code: str    # z. B. "tag-unknown"
    context: str # kurzer Pfad oder Repo-Name
    message: str # Menschentext


@dataclass
class ExtrasConfig:
    health: bool = False
    organism_index: bool = False
    fleet_panorama: bool = False
    augment_sidecar: bool = False
    delta_reports: bool = False
    heatmap: bool = False
    json_sidecar: bool = False  # NEW: Enable JSON sidecar output
    language_structure: bool = False

    @classmethod
    def none(cls):
        return cls()

    @classmethod
    def from_csv(cls, csv_str: str) -> Tuple["ExtrasConfig", List[str]]:
        """
        Parses a comma-separated string of extras keys and returns a populated ExtrasConfig object
        along with a list of warning messages (e.g. deprecations or unknown keys).
        """
        config = cls()
        warnings = []

        if not csv_str or csv_str.strip().lower() == "none":
            return config, warnings

        items = [x.strip().lower() for x in csv_str.split(",") if x.strip()]

        for item in items:
            if item == "ai_heatmap":
                warnings.append("Deprecated: 'ai_heatmap' is now 'heatmap'. Please update your config.")
                item = "heatmap"

            if hasattr(config, item):
                setattr(config, item, True)
            else:
                warnings.append(f"Unknown extra '{item}' ignored.")

        return config, warnings


class DebugCollector:
    """Sammelt Debug-Infos für optionale Report-Sektionen."""

    def __init__(self) -> None:
        self._items: List[DebugItem] = []

    @property
    def items(self) -> List[DebugItem]:
        return list(self._items)

    def info(self, code: str, context: str, msg: str) -> None:
        self._items.append(DebugItem("info", code, context, msg))

    def warn(self, code: str, context: str, msg: str) -> None:
        self._items.append(DebugItem("warn", code, context, msg))

    def error(self, code: str, context: str, msg: str) -> None:
        self._items.append(DebugItem("error", code, context, msg))

    def has_items(self) -> bool:
        return bool(self._items)

    def render_markdown(self) -> str:
        """Erzeugt eine optionale ## Debug-Sektion als Markdown-Tabelle."""
        if not self._items:
            return ""
        lines: List[str] = []
        lines.append("<!-- @debug:start -->")
        lines.append("## Debug")
        lines.append("")
        lines.append("| Level | Code | Kontext | Hinweis |")
        lines.append("|-------|------|---------|---------|")
        for it in self._items:
            lines.append(
                f"| {it.level} | `{it.code}` | `{it.context}` | {it.message} |"
            )
        lines.append("")
        lines.append("<!-- @debug:end -->")
        lines.append("")
        return "\n".join(lines)


@dataclass
class MergeArtifacts:
    """
    Result object for write_reports_v2() containing all generated artifacts.
    Makes it explicit which artifact is the primary (JSON or Markdown).
    """
    index_json: Optional[Path] = None
    canonical_md: Optional[Path] = None
    chunk_index: Optional[Path] = None
    md_parts: List[Path] = None
    dump_index: Optional[Path] = None
    sqlite_index: Optional[Path] = None
    retrieval_eval: Optional[Path] = None
    derived_manifest: Optional[Path] = None
    bundle_manifest: Optional[Path] = None
    output_health: Optional[Path] = None
    claim_evidence_map: Optional[Path] = None
    agent_reading_pack: Optional[Path] = None
    agent_entry_manifest: Optional[Path] = None
    lens_cards: Optional[Path] = None
    concept_cards: Optional[Path] = None
    relation_cards: Optional[Path] = None
    delta_json: Optional[Path] = None
    pr_delta_cards: Optional[Path] = None
    python_symbol_index: Optional[Path] = None
    python_call_graph: Optional[Path] = None
    language_structure: Optional[Path] = None
    other: List[Path] = None
    legacy_bundle_manifest: Optional[Path] = None
    bundle_generation: Optional[Dict[str, Any]] = None
    relationship_projection: Optional[Path] = None

    def __post_init__(self):
        if self.md_parts is None:
            self.md_parts = []
        if self.other is None:
            self.other = []

    def get_all_paths(self) -> List[Path]:
        """Return all paths in deterministic order: primary first, then others."""
        paths = []

        # Primary / Navigation
        if self.index_json:
            paths.append(self.index_json)
        if self.canonical_md and self.canonical_md not in paths:
            paths.append(self.canonical_md)
        if self.chunk_index:
            paths.append(self.chunk_index)
        if self.dump_index:
            paths.append(self.dump_index)

        # Derived
        if self.derived_manifest:
            paths.append(self.derived_manifest)
        if self.sqlite_index:
            paths.append(self.sqlite_index)
        if self.retrieval_eval:
            paths.append(self.retrieval_eval)
        if self.output_health:
            paths.append(self.output_health)
        if self.claim_evidence_map and self.claim_evidence_map not in paths:
            paths.append(self.claim_evidence_map)
        if self.agent_reading_pack and self.agent_reading_pack not in paths:
            paths.append(self.agent_reading_pack)
        if self.agent_entry_manifest and self.agent_entry_manifest not in paths:
            paths.append(self.agent_entry_manifest)
        if self.lens_cards and self.lens_cards not in paths:
            paths.append(self.lens_cards)
        if self.concept_cards and self.concept_cards not in paths:
            paths.append(self.concept_cards)
        if self.relation_cards and self.relation_cards not in paths:
            paths.append(self.relation_cards)
        if self.delta_json and self.delta_json not in paths:
            paths.append(self.delta_json)
        if self.pr_delta_cards and self.pr_delta_cards not in paths:
            paths.append(self.pr_delta_cards)
        _append_unique_path(paths, self.python_symbol_index)
        _append_unique_path(paths, self.python_call_graph)
        _append_unique_path(paths, self.language_structure)
        _append_unique_path(paths, self.relationship_projection)
        if self.bundle_manifest:
            paths.append(self.bundle_manifest)

        for p in self.md_parts:
            if p not in paths:
                paths.append(p)
        for p in self.other:
            if p not in paths:
                paths.append(p)
        return paths

    def get_sqlite_index(self) -> Optional[Path]:
        if self.sqlite_index:
            return self.sqlite_index
        # Fallback
        return next((p for p in self.get_all_paths() if p.name.endswith(".index.sqlite")), None)

    def get_retrieval_eval(self) -> Optional[Path]:
        if self.retrieval_eval:
            return self.retrieval_eval
        # Fallback
        return next((p for p in self.get_all_paths() if p.name.endswith(".retrieval_eval.json")), None)

    def get_derived_manifest(self) -> Optional[Path]:
        if self.derived_manifest:
            return self.derived_manifest
        # Fallback
        return next((p for p in self.get_all_paths() if p.name.endswith(".derived_index.json")), None)

    def get_primary_path(self) -> Optional[Path]:
        """Return the primary artifact path (JSON if exists, otherwise Markdown)."""
        return self.index_json or self.canonical_md


def _publish_merge_artifact_generation(
    artifacts: MergeArtifacts,
    *,
    output_root: Path,
    flat_bundle_manifest: Path,
    extra_paths: List[Path],
) -> MergeArtifacts:
    from .bundle_generation import publish_bundle_generation

    generation = publish_bundle_generation(
        flat_bundle_manifest,
        output_root=output_root,
        extra_paths=extra_paths,
    )

    def current(path: Optional[Path]) -> Optional[Path]:
        return generation.current_path_for(path) if path is not None else None

    return MergeArtifacts(
        index_json=current(artifacts.index_json),
        canonical_md=current(artifacts.canonical_md),
        chunk_index=current(artifacts.chunk_index),
        md_parts=[generation.current_path_for(path) for path in artifacts.md_parts],
        dump_index=current(artifacts.dump_index),
        sqlite_index=current(artifacts.sqlite_index),
        retrieval_eval=current(artifacts.retrieval_eval),
        derived_manifest=current(artifacts.derived_manifest),
        bundle_manifest=generation.current_manifest_path,
        output_health=current(artifacts.output_health),
        claim_evidence_map=current(artifacts.claim_evidence_map),
        agent_reading_pack=current(artifacts.agent_reading_pack),
        agent_entry_manifest=current(artifacts.agent_entry_manifest),
        lens_cards=current(artifacts.lens_cards),
        concept_cards=current(artifacts.concept_cards),
        relation_cards=current(artifacts.relation_cards),
        delta_json=current(artifacts.delta_json),
        pr_delta_cards=current(artifacts.pr_delta_cards),
        python_symbol_index=current(artifacts.python_symbol_index),
        python_call_graph=current(artifacts.python_call_graph),
        language_structure=current(artifacts.language_structure),
        relationship_projection=current(artifacts.relationship_projection),
        other=[generation.current_path_for(path) for path in artifacts.other],
        legacy_bundle_manifest=flat_bundle_manifest,
        bundle_generation=generation.as_dict(),
    )


@dataclass
class RepoHealth:
    """Health status for a single repository."""
    repo_name: str
    status: str  # "ok", "warn", "critical"
    total_files: int
    category_counts: Dict[str, int]
    has_readme: bool
    has_wgx_profile: bool
    has_ci_workflows: bool
    has_contracts: bool
    has_ai_context: bool
    wgx_profile_expected: Optional[bool]  # True/False if declared, else None
    unknown_category_ratio: float
    unknown_categories: List[str]
    unknown_tags: List[str]
    warnings: List[str]
    recommendations: List[str]
    meta_sync_status: str = "unknown"  # "ok"|"warn"|"unknown"
    meta_sync: Optional[Dict[str, Any]] = None


class HealthCollector:
    """Collects health checks for repositories (Stage 1: Repo Doctor)."""

    def __init__(self, hub_path: Optional[Path] = None) -> None:
        self._repo_health: Dict[str, RepoHealth] = {}
        self.hub_path = hub_path
        self.fleet_snapshot = self._read_fleet_snapshot()
        self.fleet_snapshot_outdated = self._is_fleet_snapshot_outdated(self.fleet_snapshot)

    def _parse_dt(self, s: str) -> Optional[datetime.datetime]:
        # Accept "Z" timestamps and full ISO
        try:
            if s.endswith("Z"):
                return datetime.datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)
            # fromisoformat handles offsets like +00:00
            return datetime.datetime.fromisoformat(s)
        except Exception:
            return None

    def _is_fleet_snapshot_outdated(self, snap: Optional[Dict[str, Any]]) -> bool:
        if not snap or not isinstance(snap, dict):
            return False
        try:
            validity = snap.get("validity") if isinstance(snap.get("validity"), dict) else {}
            ttl_hours = validity.get("ttl_hours")
            if not isinstance(ttl_hours, int) or ttl_hours < 1:
                return False
            gen = snap.get("generated_at")
            if not isinstance(gen, str) or not gen.strip():
                return False
            dt = self._parse_dt(gen.strip())
            if not dt:
                return True
            now = clock.now_utc()
            # normalize naive datetimes to UTC to avoid crashes
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=datetime.timezone.utc)
            return (now - dt) > datetime.timedelta(hours=ttl_hours)
        except Exception:
            # Safer to assume outdated/invalid than fresh if parsing fails
            return True

    def _read_fleet_snapshot(self) -> Optional[Dict[str, Any]]:
        """Reads .gewebe/cache/fleet.snapshot.json if available."""
        if not self.hub_path:
            return None
        try:
            p = self.hub_path / ".gewebe/cache/fleet.snapshot.json"
            if p.exists():
                return json.loads(p.read_text(encoding="utf-8"))
        except Exception as e:
            sys.stderr.write(f"Warning: Failed to read fleet snapshot: {e}\n")
        return None

    def _pick_ai_context_paths(self, files: List["FileInfo"]) -> List[Path]:
        """
        Return candidate .ai-context.yml paths, preferring repo-root (shortest rel_path).
        Deterministic ordering prevents 'first file wins' randomness.
        """
        candidates: List[Tuple[int, str, Path]] = []
        for f in files:
            rp = str(getattr(f, "rel_path", ""))
            name = getattr(getattr(f, "rel_path", None), "name", "")
            if name == ".ai-context.yml" or rp.endswith("/.ai-context.yml") or rp.endswith(".ai-context.yml"):
                ap = getattr(f, "abs_path", None)
                if ap:
                    depth = rp.count("/")  # root file tends to have smallest depth
                    candidates.append((depth, rp, Path(ap)))
        candidates.sort(key=lambda t: (t[0], t[1]))
        return [p for _, __, p in candidates]

    def _read_sync_report(self, repo_root: Optional[Path]) -> Optional[Dict[str, Any]]:
        """Reads .gewebe/out/sync.report.json if available."""
        if not repo_root:
            return None
        try:
            p = repo_root / ".gewebe/out/sync.report.json"
            if p.exists():
                return json.loads(p.read_text(encoding="utf-8"))
        except Exception as e:
            sys.stderr.write(f"Warning: Failed to read sync report: {e}\n")
        return None

    def _eval_sync_status(self, report: Optional[Dict[str, Any]]) -> str:
        """Evaluates meta sync status: ok|warn|unknown."""
        if not report:
            return "unknown"

        # Immediate error check (Patch 1)
        if report.get("status") == "error":
            return "warn"

        # Safe access to fields
        summary = report.get("summary", {})
        mode = report.get("mode", "unknown")

        err_count = summary.get("error", 0)
        blocked_count = summary.get("blocked", 0)
        add_count = summary.get("add", 0)
        update_count = summary.get("update", 0)

        # Summary error check
        if err_count > 0:
            return "warn"

        if mode == "dry_run":
             # Pending changes in dry_run are a warning (not synced yet)
             if add_count > 0 or update_count > 0 or blocked_count > 0:
                 return "warn"
             return "ok" # Clean dry run means sync is up to date

        if mode == "apply":
            if blocked_count > 0:
                return "warn"
            # If applied successfully (error=0, blocked=0), status is ok.
            return "ok"

        return "unknown"

    def _read_wgx_profile_expected(self, files: List["FileInfo"], root_label: str) -> Optional[bool]:
        """
        Reads `profile_expected` from fleet snapshot (primary truth).
        """
        # T5: Fleet-Erwartungen nur aus fleet.snapshot.json
        if self.fleet_snapshot:
            repos = self.fleet_snapshot.get("data", {}).get("repos", {})
            repo_data = repos.get(root_label)
            if repo_data:
                wgx = repo_data.get("wgx") if isinstance(repo_data.get("wgx"), dict) else {}
                return wgx.get("profile_expected")
            # If repo not in snapshot, we assume unknown (None)
            return None

        # Fallback to local (deprecated by T5 but safe to keep as secondary?
        # T5 says "Fleet-Erwartungen ... NUR aus fleet.snapshot.json")
        # So we should probably return None if snapshot missing, or maybe
        # we check if we should strictly follow "NUR" (ONLY).
        # "wenn Snapshot fehlt/älter: WARN ... statt CRITICAL." implies we know it's missing.
        return None

    def analyze_repo(self, root_label: str, files: List["FileInfo"]) -> RepoHealth:
        """Analyze health of a single repository."""
        # Check if repo is known to fleet snapshot (completeness check)
        is_known_to_snapshot = True
        if self.fleet_snapshot:
            repos = self.fleet_snapshot.get("data", {}).get("repos", {})
            if root_label not in repos:
                is_known_to_snapshot = False

        # Try to determine repo root
        repo_root: Optional[Path] = None

        # Strategy A: Deterministic from Hub (Preferred)
        if self.hub_path:
            candidate = self.hub_path / root_label
            if candidate.exists() and candidate.is_dir():
                repo_root = candidate

        # Strategy B: Reconstruction from files (Fallback)
        if not repo_root and files:
            try:
                # Robust reconstruction: take abs path of first file, walk up by len(rel_path.parts) - 1
                f0 = files[0]
                if f0.abs_path and f0.rel_path:
                    # e.g. /a/b/c/d/file.txt, rel=d/file.txt -> len(parts)=2.
                    # parents[0] = /a/b/c/d
                    # parents[1] = /a/b/c <-- repo root
                    # Index should be len(f0.rel_path.parts) - 1
                    # Ensure index is within bounds of parents
                    idx = len(f0.rel_path.parts) - 1
                    if idx < len(f0.abs_path.parents):
                        repo_root = f0.abs_path.parents[idx]
            except Exception as e:
                sys.stderr.write(f"Warning: Failed to reconstruct repo root: {e}\n")

        # Count files per category
        category_counts: Dict[str, int] = {}
        for fi in files:
            cat = fi.category or "other"
            category_counts[cat] = category_counts.get(cat, 0) + 1

        # Check for key files
        has_readme = any(f.rel_path.name.lower() == "readme.md" for f in files)
        has_wgx_profile = any(
            ".wgx" in f.rel_path.parts and str(f.rel_path).endswith("profile.yml")
            for f in files
        )
        wgx_profile_expected = self._read_wgx_profile_expected(files, root_label)
        has_ci_workflows = any("ci" in (f.tags or []) for f in files)
        # 4. Contracts (heuristic extended: contracts/ OR **/*.schema.json)
        def is_contract(f):
            if f.category == "contract":
                return True
            rel = str(getattr(f, "rel_path", "")).lower()
            if rel.endswith(".schema.json"):
                return True
            return False

        has_contracts = any(is_contract(f) for f in files)
        # Enhanced AI context detection: check tags and file paths (cached to avoid repeated conversions)
        has_ai_context = False
        for f in files:
            if "ai-context" in (f.tags or []):
                has_ai_context = True
                break
            path_lower = str(f.rel_path).lower()
            if "ai-context" in path_lower or path_lower.endswith(".ai-context.yml") or "ai-context" in f.rel_path.parts:
                has_ai_context = True
                break

        # Check for unknown categories/tags
        unknown_categories = []
        unknown_tags = []
        unknown_cat_count = 0
        other_count = 0

        for fi in files:
            cat = fi.category or "other"
            if cat not in DEBUG_CONFIG.allowed_categories:
                if cat not in unknown_categories:
                    unknown_categories.append(cat)
                unknown_cat_count += 1
            if cat == "other":
                other_count += 1

            for tag in fi.tags or []:
                if tag not in DEBUG_CONFIG.allowed_tags:
                    if tag not in unknown_tags:
                        unknown_tags.append(tag)

        unknown_category_ratio = 0.0
        if len(files) > 0:
            unknown_category_ratio = unknown_cat_count / len(files)

        # Generate warnings and recommendations
        warnings = []
        recommendations = []

        if not is_known_to_snapshot:
            # We don't add a per-repo warning to avoid spam if the user requested "incomplete snapshot warning".
            # But the requirement says: "Snapshot incomplete (unknown repos: X)" global warning.
            # So we track it via a flag on RepoHealth or just count it globally.
            # Let's add an info-level warning here so it is visible in the per-repo details if desired?
            # User said: "optional pro repo: unknown_to_snapshot als Info/Warn (nicht als CRITICAL)."
            warnings.append("Repo unknown to fleet snapshot")
            # We do NOT mark this as CRITICAL, only warn/info.

        if not has_readme:
            warnings.append("No README.md found")
            recommendations.append("Add README.md for better AI/human navigation")

        # WGX profile policy:
        # - If explicitly NOT expected -> do not warn.
        # - If expected -> warn.
        # - If unknown (e.g. no snapshot) -> do NOT warn about profile itself, but we warned about snapshot.
        if not has_wgx_profile:
            if wgx_profile_expected is True:
                warnings.append("No .wgx/profile.yml found (expected by fleet snapshot)")
                recommendations.append("Create .wgx/profile.yml for Fleet conformance")
            elif wgx_profile_expected is None:
                # If unknown, we don't warn about missing profile, because we don't know if it is required.
                # (Strict logic T3/T5).
                pass

        if not has_ci_workflows:
            warnings.append("No CI workflows found")
            recommendations.append("Add .github/workflows for CI/CD")

        if not has_contracts:
            warnings.append("No contracts found")
            recommendations.append("Consider adding contract schemas")

        if not has_ai_context:
            warnings.append("No AI context files found")
            recommendations.append("Add .ai-context.yml files for better AI understanding")

        if unknown_categories:
            warnings.append(f"Unknown categories: {', '.join(unknown_categories)}")

        if unknown_tags:
            warnings.append(f"Unknown tags: {', '.join(unknown_tags)}")

        # Meta Sync Check
        meta_sync = self._read_sync_report(repo_root)
        meta_sync_status = self._eval_sync_status(meta_sync)

        if meta_sync_status == "warn":
             warnings.append("Meta Sync Issues (see details)")
             # We assume recommendation is handled by sync tool report

        # Determine overall status
        if len(warnings) >= 4:
            status = "critical"
        elif len(warnings) >= 2:
            status = "warn"
        else:
            status = "ok"

        health = RepoHealth(
            repo_name=root_label,
            status=status,
            total_files=len(files),
            category_counts=category_counts,
            has_readme=has_readme,
            has_wgx_profile=has_wgx_profile,
            has_ci_workflows=has_ci_workflows,
            has_contracts=has_contracts,
            has_ai_context=has_ai_context,
            wgx_profile_expected=wgx_profile_expected,
            unknown_category_ratio=unknown_category_ratio,
            unknown_categories=unknown_categories,
            unknown_tags=unknown_tags,
            warnings=warnings,
            recommendations=recommendations,
            meta_sync_status=meta_sync_status,
            meta_sync=meta_sync,
        )

        # Optional enrichment (keeps compatibility if RepoHealth doesn't define it)
        try:
            health.other_count = other_count
        except AttributeError:
            pass

        self._repo_health[root_label] = health
        return health

    def get_all_health(self) -> List[RepoHealth]:
        """Get all repo health reports."""
        return list(self._repo_health.values())

    def render_markdown(self) -> str:
        """Render health report as markdown."""
        if not self._repo_health:
            return ""

        lines: List[str] = []
        lines.append("<!-- @health:start -->")
        lines.append("## 🩺 Repo Health")
        lines.append("")

        # 1. Repo Feindynamiken (Global)
        no_ci = sum(1 for h in self._repo_health.values() if not h.has_ci_workflows)
        no_contracts = sum(1 for h in self._repo_health.values() if not h.has_contracts)
        # Only count missing WGX profile as a "problem" if expected is True or unknown.
        no_wgx = sum(
            1 for h in self._repo_health.values()
            if (not h.has_wgx_profile) and (h.wgx_profile_expected is not False)
        )

        # Snapshot Warn Global: missing OR outdated OR incomplete
        snapshot_missing = not self.fleet_snapshot
        snapshot_outdated = bool(self.fleet_snapshot_outdated)

        # Check for incomplete snapshot (repos present locally but not in snapshot)
        unknown_repos_count = 0
        if self.fleet_snapshot:
            snapshot_repos = self.fleet_snapshot.get("data", {}).get("repos", {})
            for h in self._repo_health.values():
                if h.repo_name not in snapshot_repos:
                    unknown_repos_count += 1

        if no_ci > 0 or no_contracts > 0 or no_wgx > 0 or snapshot_missing or snapshot_outdated or unknown_repos_count > 0:
            lines.append("### ⚔ Repo Feindynamiken (Global Risks)")
            lines.append("")
            if snapshot_missing:
                lines.append("- ⚠️ **Fleet Snapshot missing** – policy checks skipped or may be inaccurate.")
            elif snapshot_outdated:
                lines.append("- ⚠️ **Fleet Snapshot outdated (TTL exceeded)** – policy checks skipped or may be inaccurate.")

            if unknown_repos_count > 0:
                lines.append(f"- ⚠️ **Snapshot incomplete** – {unknown_repos_count} repositories unknown to fleet snapshot.")

            if no_ci > 0:
                lines.append(f"- {no_ci} Repos ohne CI-Workflows")
            if no_contracts > 0:
                lines.append(f"- {no_contracts} Repos ohne Contracts")
            if no_wgx > 0:
                lines.append(f"- {no_wgx} Repos ohne WGX-Profil")
            lines.append("")

        # 2. Per-Repo Report
        for health in sorted(self._repo_health.values(), key=lambda h: h.repo_name):
            # Status emoji
            status_emoji = {
                "ok": "✅",
                "warn": "⚠️",
                "critical": "🔴",
            }.get(health.status, "❓")

            lines.append(f"### {status_emoji} `{health.repo_name}` – {health.status.upper()}")
            lines.append("")
            lines.append(f"- **Total Files:** {health.total_files}")

            # Category breakdown
            if health.category_counts:
                cat_parts = [f"{cat}={count}" for cat, count in sorted(health.category_counts.items())]
                lines.append(f"- **Categories:** {', '.join(cat_parts)}")

            # Key indicators
            indicators = []
            indicators.append(f"README: {'yes' if health.has_readme else 'no'}")
            indicators.append(f"WGX Profile: {'yes' if health.has_wgx_profile else 'no'}")
            if health.wgx_profile_expected is True:
                indicators.append("WGX Expected: yes")
            elif health.wgx_profile_expected is False:
                indicators.append("WGX Expected: no")
            else:
                indicators.append("WGX Expected: unknown")
            indicators.append(f"CI: {'yes' if health.has_ci_workflows else 'no'}")
            indicators.append(f"Contracts: {'yes' if health.has_contracts else 'no'}")
            indicators.append(f"AI Context: {'yes' if health.has_ai_context else 'no'}")
            lines.append(f"- **Indicators:** {', '.join(indicators)}")

            # Meta Sync
            if health.meta_sync:
                ms = health.meta_sync
                summ = ms.get("summary", {})
                mode = ms.get("mode", "?")
                sync_detail = f"mode={mode} add={summ.get('add',0)} upd={summ.get('update',0)} blk={summ.get('blocked',0)} err={summ.get('error',0)}"
                lines.append(f"- **Meta Sync:** {health.meta_sync_status} ({sync_detail})")
            else:
                 lines.append("- **Meta Sync:** unknown")

            # Feindynamik-Scanner (Risiken)
            risks = []
            if not health.has_contracts:
                risks.append("❌ Keine Contracts gefunden → Änderungen nicht formal prüfbar.")
            else:
                risks.append("✅ Contracts vorhanden")

            if not health.has_ci_workflows:
                risks.append("❌ Keine CI-Workflows → Keine automatische Qualitätssicherung.")
            else:
                risks.append("✅ CI-Workflows vorhanden")

            if not health.has_wgx_profile:
                risks.append("❌ Kein WGX-Profil → Organismus kennt Standard-Jobs nicht.")
            else:
                risks.append("✅ WGX-Profil vorhanden")

            lines.append("")
            lines.append("**Risiko-Check (Feindynamik):**")
            for r in risks:
                lines.append(f"- {r}")

            # Warnings (Standard)
            if health.warnings:
                lines.append("")
                lines.append("**Detailed Warnings:**")
                for warning in health.warnings:
                    lines.append(f"  - {warning}")

            # Recommendations
            if health.recommendations:
                lines.append("")
                lines.append("**Recommendations:**")
                for rec in health.recommendations:
                    lines.append(f"  - {rec}")

            lines.append("")

        lines.append("<!-- @health:end -->")
        lines.append("")
        return "\n".join(lines)


class HeatmapCollector:
    """
    Identifies code hotspots and complexity clusters.
    """
    def __init__(self, files: List["FileInfo"]):
        self.files = files

    def render_markdown(self) -> str:
        if not self.files:
            return ""

        lines = []
        lines.append("<!-- @heatmap:start -->")
        lines.append("## 🔥 AI Heatmap – Code Hotspots")
        lines.append("")

        # 1. Top Files (Size & Complexity proxy)
        # Filter for relevant categories
        relevant = [f for f in self.files if f.category in ("source", "config", "contract", "test")]
        # Sort by size desc
        top_files = sorted(relevant, key=lambda f: f.size, reverse=True)[:5]

        lines.append("### Top-Level Hotspots (Files by Size)")
        for i, f in enumerate(top_files, 1):
            lines.append(f"{i}. `{f.rel_path}`")
            lines.append(f"   - Size: {human_size(f.size)}")
            lines.append(f"   - Category: {f.category}")
            if f.tags:
                lines.append(f"   - Tags: {', '.join(f.tags)}")
            lines.append("")

        # 2. Top Folders
        folder_stats = {}
        for f in self.files:
            parent = f.rel_path.parent
            if parent == Path("."):
                continue
            path_str = str(parent)
            if path_str not in folder_stats:
                folder_stats[path_str] = {"count": 0, "size": 0}
            folder_stats[path_str]["count"] += 1
            folder_stats[path_str]["size"] += f.size

        # Sort by size
        sorted_folders = sorted(folder_stats.items(), key=lambda x: x[1]["size"], reverse=True)[:5]

        lines.append("### Top Folder Hotspots")
        for path, stats in sorted_folders:
            lines.append(f"- `{path}/` → {stats['count']} Files, {human_size(stats['size'])}")

        lines.append("")
        lines.append("<!-- @heatmap:end -->")
        lines.append("")
        return "\n".join(lines)


def _build_extras_meta(extras: "ExtrasConfig", num_repos: int) -> Dict[str, bool]:
    """
    Hilfsfunktion: baut den extras-Block für den @meta-Contract.
    Alle Flags werden explizit gesetzt, um Konsistenz zu gewährleisten.

    Args:
        extras: ExtrasConfig mit den gewünschten Extras
        num_repos: Anzahl der Repos im Merge (für Fleet Panorama - muss explizit übergeben werden)
    """
    result = {
        "health": extras.health,
        "organism_index": extras.organism_index,
        "fleet_panorama": extras.fleet_panorama and num_repos > 1,
        "augment_sidecar": extras.augment_sidecar,
        "delta_reports": extras.delta_reports,
        "json_sidecar": extras.json_sidecar,
        "heatmap": extras.heatmap,
    }
    if bool(getattr(extras, "language_structure", False)):
        # Preserve byte-for-byte legacy report output when the new optional
        # lane is disabled; an activated lane remains explicit in report meta.
        result["language_structure"] = True
    return result


def _build_augment_meta(sources: List[Path]) -> Optional[Dict[str, Any]]:
    """
    Nutzt dieselbe Logik wie der Augment-Block, um das Sidecar im Meta zu verlinken.
    """
    sidecar = _find_augment_file_for_sources(sources)
    return {"sidecar": sidecar.name} if sidecar else None


def _render_fleet_panorama(sources: List[Path], files: List["FileInfo"]) -> Optional[str]:
    """
    Render the Fleet Panorama block.
    Only shown if:
      - extras.fleet_panorama is true
      - more than one repo is being merged
    """
    if len(sources) < 2:
        return None

    # Group files per repo
    grouped: Dict[str, List["FileInfo"]] = {}
    for fi in files:
        grouped.setdefault(fi.root_label, []).append(fi)

    lines: List[str] = []
    lines.append("<!-- @fleet-panorama:start -->")
    lines.append("## 🛰 Fleet Panorama")
    lines.append("")

    # Summary header
    total_files = sum(len(v) for v in grouped.values())
    total_bytes = sum(f.size for f in files)
    lines.append(f"**Summary:** {len(grouped)} repos, {total_bytes} bytes, {total_files} files")
    lines.append("")

    # Per-repo details
    for repo, repo_files in grouped.items():
        repo_bytes = sum(f.size for f in repo_files)
        lines.append(f"### `{repo}`")
        lines.append(f"- Files: {len(repo_files)}")
        lines.append(f"- Size: {repo_bytes} bytes")
        lines.append("")

    lines.append("<!-- @fleet-panorama:end -->")
    return "\n".join(lines) + "\n"


def _find_augment_file_for_sources(sources: List[Path]) -> Optional[Path]:
    """
    Locate an augment sidecar YAML file for the given sources.
    Convention: {repo_name}_augment.yml either in the repo root or its parent.
    """
    for source in sources:
        try:
            # Try in the repo directory itself
            candidate = source / f"{source.name}_augment.yml"
            if candidate.exists():
                return candidate

            # Try in parent directory
            candidate_parent = source.parent / f"{source.name}_augment.yml"
            if candidate_parent.exists():
                return candidate_parent
        except (OSError, PermissionError):
            # If we cannot access this source, skip it
            continue
    return None


def _render_augment_block(sources: List[Path], meta_density: str = "full") -> str:
    """
    Render the Augment Intelligence block based on an augment sidecar, if present.
    The expected structure matches tools_augment.yml (augment.hotspots, suggestions, risks, dependencies, priorities, context).
    """
    augment_path = _find_augment_file_for_sources(sources)
    if not augment_path:
        return ""

    # yaml is optional; if not available, render a basic block
    try:
        yaml  # type: ignore[name-defined]
    except NameError:
        lines = []
        lines.append("<!-- @augment:start -->")
        lines.append("## 🧩 Augment Intelligence")
        lines.append("")
        lines.append(f"**Sidecar:** `{augment_path.name}`")
        lines.append("")
        lines.append("_Hinweis: PyYAML nicht verfügbar – Details aus dem Sidecar können nicht automatisch geparst werden._")
        lines.append("")
        lines.append("<!-- @augment:end -->")
        lines.append("")
        return "\n".join(lines)

    try:
        raw = augment_path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return ""

    try:
        ensure_pyyaml_collections_abc_compat()
        data = yaml.safe_load(raw)  # type: ignore[name-defined]
    except Exception as e:
        # If the augment file is malformed, log error and do not break the merge
        sys.stderr.write(f"Warning: Failed to parse augment sidecar {augment_path}: {e}\n")
        return ""

    if not isinstance(data, dict):
        return ""

    augment = data.get("augment") or {}
    if not isinstance(augment, dict):
        return ""

    lines: List[str] = []
    lines.append("<!-- @augment:start -->")
    lines.append("## 🧩 Augment Intelligence")
    lines.append("")
    lines.append(f"**Sidecar:** `{augment_path.name}`")
    lines.append("")

    hotspots = augment.get("hotspots") or []
    if isinstance(hotspots, list) and hotspots and meta_density != "min":
        lines.append("### Hotspots")
        for hs in hotspots:
            if not isinstance(hs, dict):
                continue
            path = hs.get("path") or "?"
            reason = hs.get("reason") or ""
            severity = hs.get("severity") or ""
            line_range = hs.get("lines")
            details = []
            if severity:
                details.append(f"Severity: {severity}")
            if line_range:
                details.append(f"Lines: {line_range}")
            suffix = f" ({'; '.join(details)})" if details else ""
            if reason:
                lines.append(f"- `{path}` – {reason}{suffix}")
            else:
                lines.append(f"- `{path}`{suffix}")
        lines.append("")

    suggestions = augment.get("suggestions") or []
    if isinstance(suggestions, list) and suggestions:
        lines.append("### Suggestions")
        for s in suggestions:
            if isinstance(s, str):
                lines.append(f"- {s}")
        lines.append("")

    risks = augment.get("risks") or []
    if isinstance(risks, list) and risks:
        lines.append("### Risks")
        for r in risks:
            if isinstance(r, str):
                lines.append(f"- {r}")
        lines.append("")

    dependencies = augment.get("dependencies") or []
    if isinstance(dependencies, list) and dependencies:
        lines.append("### Dependencies")
        for dep in dependencies:
            if not isinstance(dep, dict):
                continue
            name = dep.get("name") or "unknown"
            required = dep.get("required")
            purpose = dep.get("purpose") or ""
            req_txt = ""
            if isinstance(required, bool):
                req_txt = "required" if required else "optional"
            parts = [name]
            if req_txt:
                parts.append(f"({req_txt})")
            if purpose:
                parts.append(f"– {purpose}")
            lines.append(f"- {' '.join(parts)}")
        lines.append("")

    priorities = augment.get("priorities") or []
    if isinstance(priorities, list) and priorities:
        lines.append("### Priorities")
        for pr in priorities:
            if not isinstance(pr, dict):
                continue
            prio = pr.get("priority")
            task = pr.get("task") or ""
            status = pr.get("status") or ""
            head = f"P{prio}: {task}" if prio is not None else task
            if status:
                lines.append(f"- {head} ({status})")
            else:
                lines.append(f"- {head}")
        lines.append("")

    context = augment.get("context") or {}
    if isinstance(context, dict) and context:
        lines.append("### Context")
        for key, value in context.items():
            lines.append(f"- **{key}:** {value}")
        lines.append("")

    lines.append("<!-- @augment:end -->")
    lines.append("")
    return "\n".join(lines)


def run_debug_checks(file_infos: List["FileInfo"], debug: DebugCollector) -> None:
    """
    Leichte, rein lesende Debug-Checks auf Basis der FileInfos.
    Verändert keine Merge-Logik, liefert nur Hinweise.
    """
    # 1. Unbekannte Kategorien / Tags
    for fi in file_infos:
        ctx = f"{fi.root_label}/{fi.rel_path.as_posix()}"
        cat = fi.category or "other"

        if cat not in DEBUG_CONFIG.allowed_categories:
            # Use configured severity
            log_func = _debug_log_func(debug, DEBUG_CONFIG.unknown_category_level)
            log_func(
                "category-unknown",
                ctx,
                f"Unbekannte Kategorie '{cat}' – erwartet sind {sorted(DEBUG_CONFIG.allowed_categories)}.",
            )

        for tag in getattr(fi, "tags", []) or []:
            if tag not in DEBUG_CONFIG.allowed_tags:
                log_func = _debug_log_func(debug, DEBUG_CONFIG.unknown_tag_level)
                log_func(
                    "tag-unknown",
                    ctx,
                    f"Tag '{tag}' ist nicht im v2.4-Schema registriert.",
                )

    # 2. Fleet-/Heimgewebe-Checks pro Repo
    per_root: Dict[str, List["FileInfo"]] = {}
    for fi in file_infos:
        per_root.setdefault(fi.root_label, []).append(fi)

    for root, fis in per_root.items():
        # README-Check
        if not any(f.rel_path.name.lower() == "readme.md" for f in fis):
            debug.info(
                "repo-no-readme",
                root,
                "README.md fehlt – Repo ist für KIs schwerer einzuordnen.",
            )
        # WGX-Profil-Check
        if not any(
            ".wgx" in f.rel_path.parts and str(f.rel_path).endswith("profile.yml")
            for f in fis
        ):
            debug.info(
                "repo-no-wgx-profile",
                root,
                "`.wgx/profile.yml` nicht gefunden – Repo ist nicht vollständig Fleet-konform.",
            )


# Standard lockfile names
LOCKFILE_NAMES = {
    "Cargo.lock",
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "poetry.lock",
    "Pipfile.lock",
}

# Files typically considered configuration
CONFIG_FILENAMES = {
    "pyproject.toml", "package.json", "package-lock.json", "pnpm-lock.yaml",
    "Cargo.toml", "Cargo.lock", "requirements.txt", "Pipfile", "Pipfile.lock",
    "poetry.lock", "Dockerfile", "docker-compose.yml", "docker-compose.yaml",
    "Justfile", "Makefile", "toolchain.versions.yml", ".editorconfig",
    ".markdownlint.jsonc", ".markdownlint.yaml", ".yamllint", ".yamllint.yml",
    ".lychee.toml", ".vale.ini", ".pre-commit-config.yaml", ".gitignore",
    ".gitmodules", "tsconfig.json", "babel.config.js", "webpack.config.js",
    "rollup.config.js", "vite.config.js", "vite.config.ts", ".ai-context.yml"
}

# Large generated files or lockfiles that should be summarized in 'dev' profile
SUMMARIZE_FILES = {
    "package-lock.json", "pnpm-lock.yaml", "Cargo.lock", "yarn.lock", "Pipfile.lock", "poetry.lock"
}

DOC_EXTENSIONS = {".md", ".rst", ".txt", ".adoc"}
SOURCE_EXTENSIONS = {
    ".py", ".rs", ".ts", ".tsx", ".js", ".jsx", ".svelte", ".c", ".cpp",
    ".h", ".hpp", ".go", ".java", ".cs", ".rb", ".php", ".swift", ".kt",
    ".sh", ".bash", ".pl", ".lua"
}

LANG_MAP = {
    "py": "python", "js": "javascript", "ts": "typescript", "html": "html", "css": "css",
    "scss": "scss", "sass": "sass", "json": "json", "xml": "xml", "yaml": "yaml", "yml": "yaml",
    "md": "markdown", "sh": "bash", "bat": "batch", "sql": "sql", "php": "php", "cpp": "cpp",
    "c": "c", "java": "java", "cs": "csharp", "go": "go", "rs": "rust", "rb": "ruby",
    "swift": "swift", "kt": "kotlin", "svelte": "svelte", "toml": "toml", "ini": "ini",
    "dockerfile": "dockerfile", "tf": "hcl", "hcl": "hcl", "bats": "bash", "pl": "perl", "lua": "lua",
    "ai-context": "yaml"
}

HUB_PATH_FILENAME = ".repoground-hub-path.txt"

# Constants
# Load Epistemic Charter from assets or fallback
_CHARTER_FALLBACK = """## Epistemic Reading Charter (Condensed)
**Status:** Normative | **Applied:** true | **Scope:** report_header

1. **Facts:** `full`/`snippet` = read. `meta` = unread/structure only.
2. **Constraint:** Strong claims only with `full` contact. `meta` requires hypothetical language.
3. **Duty:** If `risk_level != low`, explicitly flag uncertainty.
4. **Guard:** Do not simulate knowledge you don't have.

*Full Charter: merger/repoground/assets/epistemic_reading_charter.md*
"""

# Semantische Use-Case-Beschreibung pro Profil.
# Wichtig: das ersetzt NICHT den Repo-Zweck (Declared Purpose),
# sondern ergänzt ihn um die Rolle des aktuellen Merges.
PROFILE_USECASE = {
    "overview": "Tools – Index",
    "summary": "Tools – Doku/Kontext",
    "dev": "Tools – Code/Review Snapshot",
    "machine-lean": "Tools – Machine-Lean",
    "max": "Tools – Vollsnapshot",
}

# Mandatory Repository Order for Multi-Repo Merges (v2.1 Spec)
REPO_ORDER = [
    "metarepo",
    "wgx",
    "hausKI",
    "hausKI-audio",
    "heimgeist",
    "chronik",
    "aussensensor",
    "semantAH",
    "leitstand",
    "heimlern",
    "tools",
    "commonthing",
    "weltgewebe",
    "vault-gewebe",
]

class FileInfo(object):
    """Container for file metadata."""
    __slots__ = (
        "root_label", "abs_path", "rel_path", "size", "is_text", "md5",
        "category", "tags", "ext", "skipped", "reason", "content",
        "inclusion_reason", "anchor", "anchor_alias", "roles", "lens"
    )

    def __init__(self, root_label, abs_path, rel_path, size, is_text, md5, category, tags, ext, skipped=False, reason=None, content=None, inclusion_reason="normal"):
        self.root_label = root_label
        self.abs_path = abs_path
        self.rel_path = rel_path
        self.size = size
        self.is_text = is_text
        self.md5 = md5
        self.category = category
        self.tags = tags
        self.ext = ext
        self.skipped = skipped
        self.reason = reason
        self.content = content
        self.inclusion_reason = inclusion_reason
        self.anchor = "" # Will be set during report generation
        self.anchor_alias = "" # Backwards-compatible anchor (without hash suffix)
        self.roles = None # Will be computed during report generation (None = unset)
        self.lens = None # Assigned during scan or later


def _copy_file_info(fi: FileInfo) -> FileInfo:
    """Create a shallow render-local copy of a FileInfo object.

    The copy carries the same slot values (including mutable ones like tags
    and content which the renderer never mutates).  Render-local fields
    (anchor, anchor_alias, roles) are written to the copy, leaving the
    original untouched.
    """
    clone = FileInfo.__new__(FileInfo)
    for slot in FileInfo.__slots__:
        setattr(clone, slot, getattr(fi, slot))
    return clone


# --- Utilities ---

def _hub_path_file(script_path: Path) -> Path:
    # Stored beside the RepoGround Pythonista entry point.
    return script_path.parent / HUB_PATH_FILENAME


def load_saved_hub_path(script_path: Path) -> Optional[Path]:
    f = _hub_path_file(script_path)
    try:
        if not f.is_file():
            return None
        raw = f.read_text(encoding="utf-8").strip()
        if not raw:
            return None
        p = Path(raw).expanduser()
        if p.is_dir():
            return p
    except Exception as e:
        sys.stderr.write(f"Warning: Failed to load hub path from {f}: {e}\n")
        return None
    return None


def save_hub_path(script_path: Path, hub_dir: Path) -> bool:
    f = _hub_path_file(script_path)
    try:
        f.write_text(str(hub_dir.resolve()), encoding="utf-8")
        return True
    except Exception as e:
        sys.stderr.write(f"Warning: Failed to save hub path to {f}: {e}\n")
        return False


def _infer_repo_roles_from_name(root: str) -> List[str]:
    roles = []
    if "tool" in root or "merger" in root:
        roles.append("tooling")
    if "contract" in root or "schema" in root:
        roles.append("contracts")
    if "meta" in root:
        roles.append("governance")
    if "lern" in root:
        roles.append("education")
    if "geist" in root:
        roles.append("knowledge-base")
    if "haus" in root:
        roles.append("logic-core")
    if "sensor" in root:
        roles.append("ingestion")
    if "ui" in root or "app" in root or "leitstand" in root:
        roles.append("ui")
    if "wgx" in root:
        roles.append("fleet-management")
    return roles


def infer_repo_role(root_label: str, files: List["FileInfo"]) -> str:
    """
    Infers the high-level semantic role of the repository within the organism.
    """
    root = root_label.lower()
    roles = _infer_repo_roles_from_name(root)

    # Content-based heuristics
    has_contracts = any(f.category == "contract" for f in files)

    if has_contracts and "contracts" not in roles:
        roles.append("contracts")

    if not roles:
        roles.append("service")

    return " / ".join(roles)


def summarize_repo(files: List["FileInfo"], included_count: int) -> Dict[str, Any]:
    """
    Build a compact stats dict for a repository.
    """
    total = len(files)
    text_files = sum(
        1
        for f in files
        if f.is_text and f.category in {"source", "doc", "config", "test", "contract"}
    )
    total_bytes = sum(f.size for f in files)

    return {
        "total": total,
        "text_files": text_files,
        "bytes": total_bytes,
        "included": included_count,
    }


def compute_file_roles(fi: "FileInfo") -> List[str]:
    """
    Compute semantic roles with a lean, high-signal heuristic.

    Only adds roles that meaningfully refine the category:
    - doc-essential: README-level docs
    - config: configuration/contract-style paths or config extensions
    - entrypoint: common entrypoint filenames
    - ai-context: AI/context-bearing paths or tags
    """
    roles: List[str] = []

    path_str = fi.rel_path.as_posix().lower()
    filename = fi.rel_path.name.lower()

    if fi.category == "doc" and "readme" in filename:
        roles.append("doc-essential")

    if "config" in path_str or filename.endswith((".yml", ".yaml", ".toml")):
        roles.append("config")

    if filename.startswith(("run_", "main", "index")):
        roles.append("entrypoint")

    if "ai" in path_str or "context" in path_str or "ai-context" in (fi.tags or []):
        roles.append("ai-context")

    # Deduplicate while preserving order
    seen = set()
    deduped = []
    for r in roles:
        if r not in seen:
            deduped.append(r)
            seen.add(r)

    return deduped


def build_hotspots(processed_files: List[Tuple["FileInfo", str]], limit: int = 8) -> List[str]:
    """
    Build a concise hotspot list for quick navigation.

    Focuses on included files and boosts likely entrypoints/configs.
    """
    candidates: List[Tuple[float, FileInfo]] = []

    for fi, status in processed_files:
        if status not in ("full", "truncated"):
            continue

        score = 0.0

        if "entrypoint" in fi.roles:
            score += 5.0
        if fi.category == "contract":
            score += 3.0
        if "ai-context" in (fi.tags or []):
            score += 2.5
        if "ci" in (fi.tags or []):
            score += 1.5
        if fi.category == "config":
            score += 1.0

        # Light size bias to surface substantial files without overwhelming the list
        score += min(fi.size / 1024.0, 50) / 50.0

        candidates.append((score, fi))

    if not candidates:
        return []

    candidates.sort(key=lambda item: (-item[0], -item[1].size, str(item[1].rel_path)))
    top = candidates[:limit]

    lines = ["### Hotspots (Einstiegspunkte)"]
    for _, fi in top:
        link = f"[`{fi.rel_path}`](#{fi.anchor})"
        role_hint = f"roles: {', '.join(fi.roles)}" if fi.roles else "roles: -"
        tag_hint = f"tags: {', '.join(fi.tags)}" if fi.tags else "tags: -"
        lines.append(
            f"- {link} — repo `{fi.root_label}`, {fi.category}; {role_hint}, {tag_hint}"
        )

    return lines


def describe_scope(files: List["FileInfo"]) -> str:
    """Build a human-readable scope string from the involved roots."""
    roots = sorted({fi.root_label for fi in files})
    if not roots:
        return "empty (no matching files)"
    if len(roots) == 1:
        return f"single repo `{roots[0]}`"

    preview = ", ".join(f"`{r}`" for r in roots[:5])
    if len(roots) > 5:
        preview += ", …"
    return f"{len(roots)} repos: {preview}"


def determine_inclusion_status(fi: "FileInfo", level: str, max_file_bytes: int) -> str:
    """
    Determine whether a file is included with content based on profile settings.
    Returns one of {"full", "meta-only", "omitted", "truncated"} (truncated unused today).
    """
    if not fi.is_text:
        return "omitted"

    tags = fi.tags or []

    if level == "overview":
        return "full" if is_priority_file(fi) else "meta-only"

    if level == "summary":
        if fi.category in ["doc", "config", "contract"] or "ci" in tags or "ai-context" in tags or "wgx-profile" in tags:
            return "full"
        return "full" if is_priority_file(fi) else "meta-only"

    if level in ("dev", "machine-lean"):
        if "lockfile" in tags:
            return "meta-only" if fi.size > 20_000 else "full"
        if fi.category in ["source", "test", "config", "contract"] or "ci" in tags:
            return "full"
        if fi.category == "doc":
            return "full" if is_priority_file(fi) else "meta-only"
        return "meta-only"

    if level == "max":
        return "full"

    return "full" if fi.size <= max_file_bytes else "omitted"

def is_noise_file(fi: "FileInfo") -> bool:
    """
    Heuristik für 'Noise'-Dateien:
    - offensichtliche Lockfiles / Paketmanager-Artefakte
    - typische Build-/Vendor-Verzeichnisse
    ohne das Manifest-Schema zu verändern – nur das Included-Label wird erweitert.
    
    Path-component matching (not substring): a path like src/mycoverage/report.md
    is NOT considered noise even though "coverage" is in _BUILD_AND_CACHE_DIRS,
    because "coverage" is not an actual directory component (only "src" and "mycoverage" are).
    """
    try:
        path_str = str(fi.rel_path).replace("\\", "/").lower()
        name = fi.rel_path.name.lower()
    except Exception as e:
        sys.stderr.write(f"Warning: is_noise_file failed for {fi.rel_path}: {e}\n")
        return False

    # Check if any parent directory is in _BUILD_AND_CACHE_DIRS (exact component matching, not substring).
    path_parts = path_str.split("/")
    parent_dirs = set(path_parts[:-1])  # Exclude the file name itself
    if parent_dirs & _BUILD_AND_CACHE_DIRS:
        return True

    lock_names = {
        "cargo.lock",
        "package-lock.json",
        "pnpm-lock.yaml",
        "yarn.lock",
        "poetry.lock",
        "pipfile.lock",
        "composer.lock",
    }
    if name in lock_names or name.endswith(".lock"):
        return True

    tags_lower = {t.lower() for t in (fi.tags or [])}
    if "lockfile" in tags_lower or "deps" in tags_lower or "vendor" in tags_lower:
        return True

    return False

def detect_hub_dir(script_path: Path, arg_base_dir: Optional[str] = None) -> Path:
    if arg_base_dir:
        p = Path(arg_base_dir).expanduser()
        if p.is_dir():
            return p

    env_base = os.environ.get("REPOGROUND_BASEDIR")
    if env_base:
        p = Path(env_base).expanduser()
        if p.is_dir():
            return p

    saved = load_saved_hub_path(script_path)
    if saved is not None:
        return saved

    # Pythonista local Documents fallback
    script_str = str(script_path)
    is_pythonista_like = (
        "Pythonista" in script_str
        or "/private/var/mobile/" in script_str
    )

    if is_pythonista_like:
        try:
            local_docs = Path.home() / "Documents"
            candidate = local_docs / "wc-hub"
            if candidate.is_dir():
                return candidate
        except OSError:
            pass

    raise FileNotFoundError(
        "Hub-Verzeichnis nicht gefunden. "
        "Gepruefte Quellen: explizites Argument, Environment-Variable, "
        "gespeicherter Pfad sowie - im Pythonista-Kontext - lokales Documents/wc-hub. "
        "Hinweis: Bei Pythonista/iCloud koennen Script und Hub in getrennten "
        "Speicherwelten liegen; in diesem Fall muss ein gueltiger Hub-Pfad "
        "explizit bereitgestellt werden."
    )


def get_merges_dir(hub: Path) -> Path:
    merges = hub / MERGES_DIR_NAME
    merges.mkdir(parents=True, exist_ok=True)
    return merges


def human_size(n: float) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024.0 or unit == "GB":
            return f"{size:.2f} {unit}"
        size /= 1024.0
    return f"{size:.2f} GB"


def is_probably_text(path: Path, size: int) -> bool:
    name = path.name.lower()
    base, ext = os.path.splitext(name)
    if ext in TEXT_EXTENSIONS or name in TEXT_EXTENSIONS:
        return True
    if size > 20 * 1024 * 1024:  # 20 MiB
        return False
    try:
        with path.open("rb") as f:
            chunk = f.read(4096)
    except OSError:
        return False
    if not chunk:
        return True
    if b"\x00" in chunk:
        return False
    return True


def _attach_inline_chunk_content(chunk, content_bytes: bytes) -> None:
    """Attach exact redacted bytes when no canonical artifact can hydrate them."""
    if "canonical_range" in chunk:
        return

    inline_bytes = content_bytes[chunk["start_byte"]:chunk["end_byte"]]
    inline_sha256 = hashlib.sha256(inline_bytes).hexdigest()
    if inline_sha256 != chunk["sha256"]:
        raise RuntimeError(
            f"Inline chunk hash mismatch for {chunk['chunk_id']}: "
            f"expected {chunk['sha256']}, got {inline_sha256}"
        )
    try:
        chunk["content"] = inline_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise RuntimeError(
            f"Inline chunk is not valid UTF-8 for {chunk['chunk_id']}"
        ) from exc


def _compute_git_blob_sha1(path: Path) -> str | None:
    """Return the Git SHA-1 blob id for the current file bytes, if readable."""
    try:
        data = path.read_bytes()
    except OSError:
        return None
    header = f"blob {len(data)}\0".encode("utf-8")
    return hashlib.sha1(header + data, usedforsecurity=False).hexdigest()


def compute_md5(path: Path, limit_bytes: Optional[int] = None) -> str:
    # MD5 is used for file integrity checking, not cryptographic security
    try:
        h = hashlib.md5(usedforsecurity=False)
    except TypeError:
        # Fallback for Python < 3.9
        h = hashlib.md5()  # nosec B303
    try:
        with path.open("rb") as f:
            remaining = limit_bytes
            while True:
                if remaining is None:
                    chunk = f.read(65536)
                else:
                    chunk = f.read(min(65536, remaining))
                if not chunk:
                    break
                h.update(chunk)
                if remaining is not None:
                    remaining -= len(chunk)
                    if remaining <= 0:
                        break
        return h.hexdigest()
    except OSError as e:
        sys.stderr.write(f"Warning: MD5 computation failed for {path}: {e}\n")
        return "ERROR"


def lang_for(ext: str) -> str:
    return LANG_MAP.get(ext.lower().lstrip("."), "")


def get_repo_sort_index(repo_name: str) -> int:
    """Returns sort index for repo based on REPO_ORDER."""
    try:
        return REPO_ORDER.index(repo_name)
    except ValueError:
        return 999  # Put undefined repos at the end

def extract_purpose(repo_root: Path) -> str:
    """Safe purpose extraction from README or docs/intro.md. No guessing."""
    candidates = ["README.md", "README", "docs/intro.md"]
    for c in candidates:
        p = repo_root / c
        if p.exists():
            try:
                # Read text safely
                with p.open("r", encoding="utf-8", errors="ignore") as f:
                    txt = f.read().strip()
                    # First paragraph is content until double newline
                    first = txt.split("\n\n")[0].strip()
                    # Markdown-Überschrift (#, ##, …) vorne abschneiden
                    first = first.lstrip("#").strip()
                    return first
            except Exception as e:
                sys.stderr.write(f"Warning: Failed to extract purpose from {p}: {e}\n")
                return ""
    return ""

def get_declared_purpose(files: List[FileInfo]) -> str:
    # Deprecated in favor of extract_purpose for consistency with Spec v2.3 patch D logic
    # But kept as fallback or to support .ai-context which spec patch D didn't mention explicitly
    # but patch D implemented it as:
    # try: purpose = extract_purpose(sources[0]); ...
    return "(none)" # Handled in iter_report_blocks via extract_purpose


def classify_file_v2(rel_path: Path, ext: str) -> Tuple[str, List[str]]:
    """
    Returns (category, tags).
    Strict Pattern Matching based on v2.1 Spec.
    """
    # Optimization: Use tuple directly, don't convert to list
    parts = rel_path.parts
    name = rel_path.name.lower()
    tags = []

    # Tag Patterns - Strict match
    # KI-Kontext-Dateien
    if name.endswith(".ai-context.yml"):
        tags.append("ai-context")

    # CI-Workflows
    if ".github" in parts and "workflows" in parts and ext in [".yml", ".yaml"]:
        tags.append("ci")

    # Contracts:
    # Nur als Kategorie, nicht mehr als Tag – Spec sieht kein 'contract'-Tag vor.
    # (Die Zuordnung passiert weiter unten über die Category-Logik.)

    if "docs" in parts and "adr" in parts and ext == ".md":
        tags.append("adr")
    if name.startswith("runbook") and ext == ".md":
        tags.append("runbook")

    # Skripte: Shell und Python unter scripts/ oder bin/ als 'script' markieren
    if (("scripts" in parts) or ("bin" in parts)) and ext in (".sh", ".py"):
        tags.append("script")

    if "export" in parts and ext == ".jsonl":
        tags.append("feed")

    # Lockfiles (package-lock, Cargo.lock, pnpm-lock, etc.)
    if "lock" in name:
        tags.append("lockfile")

    # README: Spec-konform als KI-Kontext markieren, kein eigener 'readme'-Tag
    if name == "readme.md":
        tags.append("ai-context")

    # WGX-Profile
    if ".wgx" in parts and name.startswith("profile"):
        tags.append("wgx-profile")


    # Determine Category - Strict Logic
    # Category ∈ {source, test, doc, config, contract, other}
    category = "other"

    # Order matters: check more specific first
    if name in CONFIG_FILENAMES or "config" in parts or ".github" in parts or ".wgx" in parts or ext in [".toml", ".yaml", ".yml", ".json", ".lock"]:
         # Note: .json could be contract or config, check contract path
         if "contracts" in parts:
             category = "contract"
         else:
             category = "config"
    elif ext in DOC_EXTENSIONS or "docs" in parts:
        category = "doc"
    elif "contracts" in parts: # Fallback if not caught above
        category = "contract"
    elif "tests" in parts or "test" in parts or name.endswith("_test.py") or name.startswith("test_"):
        category = "test"
    elif ext in SOURCE_EXTENSIONS or "src" in parts or "crates" in parts or "scripts" in parts:
        category = "source"

    return category, tags


def _normalize_ext_list(ext_text: str) -> List[str]:
    if not ext_text:
        return []
    parts = [p.strip() for p in ext_text.split(",")]
    cleaned: List[str] = []
    for p in parts:
        if not p:
            continue
        if not p.startswith("."):
            p = "." + p
        cleaned.append(p.lower())
    return cleaned


# --- Repo Scan Logic ---

def is_critical_file(rel_path_str: str) -> bool:
    """
    Checks if a file is critical and should be force-included regardless of filters.
    Rules:
    - README.md (any case)
    - .ai-context.yml
    - .wgx/profile.yml
    - .github/workflows/*guard*
    """
    lower = rel_path_str.lower()
    if lower == "readme.md" or lower.endswith("/readme.md"):
        return True
    if lower == ".ai-context.yml" or lower.endswith("/.ai-context.yml"):
        return True
    if ".wgx/profile.yml" in lower:
        return True
    if ".github/workflows/" in lower and "guard" in lower:
        return True
    return False

def prescan_repo(repo_root: Path, max_depth: int = 10, ignore_globs: Optional[List[str]] = None) -> Dict[str, Any]:
    """
    Lightweight scan for structure visualization (Prescan).
    Returns a nested dict representing the tree.
    """
    repo_root = repo_root.resolve(strict=True)  # lgtm[py/path-injection] codeql-boundary:prescan-source-root
    if not repo_root.is_dir():
        raise ValueError("Prescan root must be an existing directory")
    root_label = repo_root.name

    # Build ignores
    ignore_set = set(SKIP_DIRS)
    import fnmatch

    # Simple tree structure: { "path": ".", "type": "dir", "children": [...] }
    # To build it, we traverse and collect nodes.
    # We can perform a recursive function.

    total_files = 0
    total_bytes = 0
    node_count = 0
    MAX_NODES = 50000

    def _is_ignored(name: str, relpath: str) -> bool:
        if name in ignore_set or name in SKIP_FILES:
            return True
        if name.startswith(".env") and name not in (".env.example", ".env.template", ".env.sample"):
            return True
        if _is_runtime_worktree_path(relpath):
            return True
        if ignore_globs:
            for g in ignore_globs:
                # User request: match against name (basename) OR relpath
                if fnmatch.fnmatch(name, g) or fnmatch.fnmatch(relpath, g):
                    return True
        return False

    def _walk(path: Path, depth: int) -> Dict[str, Any]:
        nonlocal total_files, total_bytes, node_count
        node_count += 1
        if node_count > MAX_NODES:
            # Hard abort signal
            raise RuntimeError(f"Prescan limit reached ({MAX_NODES} nodes). Repo too large.")

        rel_dir = path.relative_to(repo_root).as_posix() if path != repo_root else "."
        node = {
            "path": rel_dir,
            "type": "dir",
            "children": []
        }

        if depth > max_depth:
            return node

        try:
            # Sort for deterministic output
            with os.scandir(path) as it:  # lgtm[py/path-injection] codeql-boundary:prescan-source-root
                entries = sorted(it, key=lambda e: e.name)
        except OSError:
            return node

        for entry in entries:
            name = entry.name
            full = path / name

            # Compute relpath for check
            # if rel_dir is ".", then relpath is name. Else rel_dir/name.
            child_rel = name if rel_dir == "." else f"{rel_dir}/{name}"

            if _is_ignored(name, child_rel):
                continue

            # Symlink Check (Security/Recursion)
            if entry.is_symlink():
                continue

            try:
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue

            if entry.is_dir(follow_symlinks=False):
                 child_node = _walk(full, depth + 1)
                 node["children"].append(child_node)
            else:
                 # File
                 total_files += 1
                 node_count += 1
                 if node_count > MAX_NODES:
                     raise RuntimeError(f"Prescan limit reached ({MAX_NODES} nodes). Repo too large.")

                 total_bytes += st.st_size
                 file_node = {
                     "path": full.relative_to(repo_root).as_posix(),
                     "type": "file",
                     "size": st.st_size
                 }
                 node["children"].append(file_node)

        return node

    tree = _walk(repo_root, 0)

    # Compute a signature (hash of file paths + total bytes)
    # This helps detecting drift between prescan and merge.
    # Collect all file paths and sizes for signature
    sig_items = []

    def _collect_for_sig(node):
        if node["type"] == "file":
            # relpath:size
            sig_items.append(f"{node['path']}:{node.get('size', 0)}")
        if node.get("children"):
            for c in node["children"]:
                _collect_for_sig(c)

    _collect_for_sig(tree)
    sig_items.sort()

    sig_raw = "\n".join(sig_items)
    signature = hashlib.sha256(sig_raw.encode("utf-8")).hexdigest()

    return {
        "root": root_label,
        "tree": tree,
        "signature": signature,
        "file_count": total_files,
        "total_bytes": total_bytes
    }


def _record_excluded_noise_dir(
    repo_root: Path,
    skipped_dir: Path,
    excluded_noise: Dict[str, Any],
) -> None:
    """Record a bounded diagnostic sample for a skipped noise directory.

    Traversal skips must stay cheap even for large vendor/build directories, so this
    function samples/counts only up to a fixed cap.  The scanner exclusion itself
    remains segment-based via SKIP_DIRS; this helper only produces diagnostics.
    """
    count = int(excluded_noise.get("count", 0) or 0)
    samples = excluded_noise.setdefault("samples", [])

    def _rel(path: Path) -> str:
        try:
            return path.relative_to(repo_root).as_posix()
        except ValueError:
            return path.as_posix()

    def _append_dir_sample(path: Path) -> None:
        sample = _rel(path)
        if not sample.endswith("/"):
            sample += "/"
        samples.append(sample)

    if skipped_dir.is_symlink():
        count += 1
        if len(samples) < NOISE_HYGIENE_SAMPLE_LIMIT:
            _append_dir_sample(skipped_dir)
        excluded_noise["count"] = count
        return

    saw_file = False
    try:
        for walk_dir, walk_dirs, walk_files in os.walk(skipped_dir):
            walk_dirs.sort()
            for fn in sorted(walk_files):
                saw_file = True
                count += 1
                if len(samples) < NOISE_HYGIENE_SAMPLE_LIMIT:
                    samples.append(_rel(Path(walk_dir) / fn))
                if count >= NOISE_HYGIENE_COUNT_LIMIT:
                    excluded_noise["count_truncated"] = True
                    excluded_noise["count"] = count
                    return
    except OSError:
        # Still record that a skipped noise directory existed.
        pass

    if not saw_file:
        count += 1
        if len(samples) < NOISE_HYGIENE_SAMPLE_LIMIT:
            _append_dir_sample(skipped_dir)

    excluded_noise["count"] = count

def _validated_excluded_root_dirs(exclude_root_dirs: Optional[List[str]]) -> frozenset[str]:
    """Accept only exact top-level source directory names."""
    names = tuple(exclude_root_dirs or ())
    if any(
        not isinstance(name, str)
        or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name, flags=re.ASCII) is None
        or name in {".", ".."}
        for name in names
    ):
        raise ValueError("exclude_root_dirs requires safe top-level directory names")
    return frozenset(names)


def scan_repo(repo_root: Path, extensions: Optional[List[str]] = None, path_contains: Optional[str] = None, max_bytes: int = DEFAULT_MAX_BYTES, include_paths: Optional[List[str]] = None, calculate_md5: bool = True, include_hidden: bool = True, exclude_root_dirs: Optional[List[str]] = None) -> Dict[str, Any]:
    """
    Scans a repository and returns a summary dict with file info.

    calculate_md5:
        If False, skips all MD5 computation. Intended for plan-only / non-manifest
        operations where file integrity hashes are not required.
    include_hidden:
        If False, skips files and directories starting with '.' (unless explicitly whitelisted).
        Safe .env samples (.example/.template/.sample) are always included regardless of this flag.
    """
    repo_root = repo_root.resolve()
    root_label = repo_root.name
    files = []

    ext_filter = set(e.lower() for e in extensions) if extensions else None
    path_filter = path_contains.strip() if path_contains else None
    excluded_root_set = _validated_excluded_root_dirs(exclude_root_dirs)

    # Optimize include_paths check
    include_set = None
    include_prefixes = []

    # Normalize input: trim and filter empty
    # Handles:
    # - "src" -> "src"
    # - " ./src " -> "src"
    # - "." / "/" / "" -> None (ALL)
    # - [] -> [] (None selected)
    if include_paths is not None:
        normalized = []
        is_root_request = False

        for p in include_paths:
            if p is None: continue
            s = p.strip()

            # Explicit root indicators
            if s in (".", "/", ""):
                is_root_request = True
                continue

            # Remove leading ./ if present (common from UI/find)
            if s.startswith("./"):
                s = s[2:]

            # Check again if it became root (e.g. "./")
            if not s:
                is_root_request = True
                continue

            normalized.append(s)

        if is_root_request:
            include_paths = None
        else:
            include_paths = normalized

    if include_paths is not None:
        include_set = set(include_paths)
        # Store prefixes for directory matching optimization
        for p in include_paths:
            include_prefixes.append(p + "/")

    total_files = 0
    total_bytes = 0
    ext_hist: Dict[str, int] = {}

    root_str = str(repo_root)
    root_len = len(root_str)

    excluded_noise: Dict[str, Any] = {
        "count": 0,
        "samples": [],
        "patterns": list(NOISE_HYGIENE_PATTERNS),
    }

    # Files awaiting MD5 calculation: list of (FileInfo, abs_path, effective_limit)
    files_to_hash: List[Tuple[FileInfo, Path, Optional[int]]] = []
    # 0 oder <0 = "kein Limit" → komplette Textdateien hashen
    limit_bytes: Optional[int] = max_bytes if max_bytes and max_bytes > 0 else None

    # Pre-normalize root for robust containment checks
    root_norm = os.path.normpath(os.path.abspath(root_str))

    for dirpath, dirnames, filenames in os.walk(root_str):
        # Filter directories
        keep_dirs = []
        for d in dirnames:
            if d in SKIP_DIRS or (dirpath == root_str and d in excluded_root_set):
                if d in _BUILD_AND_CACHE_DIRS:
                    _record_excluded_noise_dir(repo_root, Path(dirpath) / d, excluded_noise)
                continue
            if not include_hidden and d.startswith("."):
                continue
            # Exclude agent runtime worktrees by relative path, not just name.
            d_rel = d if dirpath == root_str else (dirpath[root_len:].lstrip(os.sep).replace("\\", "/") + "/" + d)
            if _is_runtime_worktree_path(d_rel):
                continue
            keep_dirs.append(d)
        dirnames[:] = keep_dirs

        # Security Guardrail (Directory Level)
        # We check the directory once. If dirpath is safely inside root_norm,
        # then all its files (which are simple names) are also safe.
        # This avoids repeating expensive commonpath checks for every file.
        dirpath_norm = os.path.normpath(os.path.abspath(dirpath))
        try:
            is_dir_safe = os.path.commonpath([root_norm, dirpath_norm]) == root_norm
        except ValueError:
            # Can happen on Windows if drives differ
            is_dir_safe = False

        if not is_dir_safe:
            # Skip entire directory if it breaks containment (e.g. symlink traversal out)
            # Note: os.walk descends into dirs, so we should arguably clear dirnames to stop recursion,
            # but here we just skip processing files.
            # If safe recursion is desired, we should also clear dirnames[:] here.
            # But strictly speaking, the check is for the files we are about to add.
            dirnames[:] = []
            continue

        # Calculate relative directory once per folder
        if dirpath == root_str:
            rel_dir = ""
        else:
            rel_dir = dirpath[root_len:].lstrip(os.sep).replace("\\", "/")

        for fn in filenames:
            if fn in SKIP_FILES:
                continue

            # Keep safe .env samples even when include_hidden=False
            if fn.startswith(".env"):
                if fn not in (".env.example", ".env.template", ".env.sample"):
                    continue
            elif not include_hidden and fn.startswith("."):
                continue

            if rel_dir:
                rel_path_str = f"{rel_dir}/{fn}"
            else:
                rel_path_str = fn

            # Optimization: Defer Path object creation until we confirm the file should be processed
            abs_path_str = os.path.join(dirpath, fn)

            # Filter Logic with Force Include
            is_critical = is_critical_file(rel_path_str)
            inclusion_reason = "normal"

            if is_critical:
                _, ext = os.path.splitext(fn)
                ext = ext.lower()
                inclusion_reason = "force_include"
            else:
                # Include Paths Check (Whitelist)
                if include_paths is not None:
                     # If file is explicitly in include_set or under an included directory
                     matched = False
                     if rel_path_str in include_set:
                         matched = True
                     else:
                         for prefix in include_prefixes:
                             if rel_path_str.startswith(prefix):
                                 matched = True
                                 break
                     if not matched:
                         continue

                # Normal filtering
                if path_filter and path_filter not in rel_path_str:
                    continue

                _, ext = os.path.splitext(fn)
                ext = ext.lower()
                if ext_filter is not None and ext not in ext_filter:
                    continue

            # Now create Path objects for further processing
            abs_path = Path(abs_path_str)
            rel_path = Path(rel_path_str)

            try:
                st = abs_path.stat()
            except OSError:
                continue

            size = st.st_size
            total_files += 1
            total_bytes += size
            ext_hist[ext] = ext_hist.get(ext, 0) + 1

            is_text = is_probably_text(abs_path, size)
            category, tags = classify_file_v2(rel_path, ext)

            # MD5 calculation logic (deferred):
            # - Textdateien: immer kompletter MD5 (effective_limit = None)
            # - Binärdateien:
            #   a) wenn kein Limit gesetzt ist (unlimited) -> hashen
            #   b) wenn Limit gesetzt ist -> nur hashen, wenn size <= Limit
            should_hash = False
            effective_limit: Optional[int] = limit_bytes

            if calculate_md5:
                if is_text:
                    should_hash = True
                    effective_limit = None  # Force full hash for text
                else:
                    # Fix v2.4: Allow binary hashing if unlimited (limit_bytes is None)
                    if limit_bytes is None or size <= limit_bytes:
                        should_hash = True
                        # effective_limit remains limit_bytes

            fi = FileInfo(
                root_label=root_label,
                abs_path=abs_path,
                rel_path=rel_path,
                size=size,
                is_text=is_text,
                md5="",  # Placeholder, computed in parallel below
                category=category,
                tags=tags,
                ext=ext,
                inclusion_reason=inclusion_reason
            )
            fi.lens = lenses.infer_lens(rel_path)
            files.append(fi)
            if should_hash:
                files_to_hash.append((fi, abs_path, effective_limit))

    # Parallel MD5 computation
    if files_to_hash:
        # Use a reasonable number of workers (CPU count + 4 usually handles I/O mixed loads well)
        max_workers = min(32, (os.cpu_count() or 1) + 4)
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
            paths = [p for _, p, _ in files_to_hash]
            limits = [l for _, _, l in files_to_hash]

            # Note: compute_md5 captures exceptions and returns "ERROR", so this is safe
            results = executor.map(compute_md5, paths, limits)

            for (fi, _, _), result_md5 in zip(files_to_hash, results):
                fi.md5 = result_md5

    # Sort files: first by repo order (if multi-repo context handled outside,
    # but here root_label is constant per scan_repo call unless we merge lists later),
    # then by path.
    files.sort(key=lambda fi: str(fi.rel_path).lower())

    return {
        "root": repo_root,
        "name": root_label,
        "files": files,
        "total_files": total_files,
        "total_bytes": total_bytes,
        "ext_hist": ext_hist,
        "excluded_noise": excluded_noise,
        **({"excluded_root_dirs": sorted(excluded_root_set)} if excluded_root_set else {}),
    }

def parse_human_size(text: str) -> int:
    text = str(text).upper().strip()
    if not text: return 0
    if text.isdigit(): return int(text)

    units = {"K": 1024, "M": 1024**2, "G": 1024**3}
    for u, m in units.items():
        if text.endswith(u) or text.endswith(u+"B"):
            val = text.rstrip(u+"B").rstrip(u)
            try:
                return int(float(val) * m)
            except ValueError:
                return 0
    return 0

def get_repo_snapshot(repo_root: Path) -> Dict[str, Tuple[int, str, str]]:
    """
    Liefert einen Snapshot des Repos für Diff-Zwecke.

    Rückgabe:
      Dict[rel_path] -> (size, md5, category)

    Wichtig:
      - nutzt scan_repo, d. h. dieselben Ignore-Regeln wie der Merger
      - Category stammt direkt aus classify_file_v2 und ist damit
        kompatibel zum Manifest (source/doc/config/test/contract/ci/other)
    """
    snapshot: Dict[str, Tuple[int, str, str]] = {}
    summary = scan_repo(
        repo_root, extensions=None, path_contains=None, max_bytes=100_000_000, calculate_md5=True
    )  # großes Limit, damit wir verlässliche MD5s haben
    for fi in summary["files"]:
        snapshot[fi.rel_path.as_posix()] = (fi.size, fi.md5, fi.category or "other")
    return snapshot


def _plan_only_epistemic_metrics(files: List[FileInfo], processed_files: List[Tuple[FileInfo, str]]) -> Dict[str, Any]:
    """Plan-only adjusted epistemic metrics: emitted=0, contact_ratio=0, risk=high.

    When plan_only is active no content is examined so the risk must reflect
    unread content rather than a potentially misleading 'low' risk derived
    from the raw file statuses.
    """
    base = compute_epistemic_metrics(files, processed_files)
    base["counts"]["full"] = 0
    base["counts"]["snippet"] = 0
    base["counts"]["text_contact"] = 0
    base["ratios"]["contact_ratio"] = 0.0
    base["ratios"]["text_coverage_ratio"] = 0.0
    base["risk"]["level"] = "high"
    base["risk"]["uncertainty_score"] = 1.0
    base["risk"]["inputs"]["contact_ratio_all_files"] = 0.0
    base["risk"]["inputs"]["text_coverage_ratio"] = 0.0
    base["risk"]["inputs"]["snippet_count"] = 0
    return base


def compute_epistemic_metrics(files: List[FileInfo], processed_files: List[Tuple[FileInfo, str]]) -> Dict[str, Any]:
    """
    Compute epistemic metrics (counts, ratios, risks) in one place.
    Single Source of Truth for JSON and Markdown.
    """
    total_files_count = len(files)

    # Calculate counts from processed status
    full_count = sum(1 for _, s in processed_files if s == "full")
    snippet_count = sum(1 for _, s in processed_files if s == "truncated")
    # Meta is everything else (meta-only, omitted, etc)
    meta_count = sum(1 for _, s in processed_files if s not in ("full", "truncated"))

    # Text-Files specific metrics
    text_files_total = sum(1 for f in files if f.is_text)
    text_files_contact = sum(1 for f, s in processed_files if f.is_text and s in ("full", "truncated"))

    # Ratios
    contact_ratio = round(((full_count + snippet_count) / total_files_count) if total_files_count else 0.0, 2)
    meta_ratio = round((meta_count / total_files_count) if total_files_count else 0.0, 2)
    text_coverage_ratio = round((text_files_contact / text_files_total) if text_files_total else 0.0, 2)

    # Risk Level Logic
    risk_level = "low"
    if text_files_total > 0:
        if text_coverage_ratio < 0.1:
            risk_level = "high"
        elif text_coverage_ratio < 0.5:
            risk_level = "medium"
    else:
        risk_level = "low" # No text files? Low risk of missing text.

    if snippet_count > 0 and risk_level == "low":
        risk_level = "medium"

    risk_rationale = {
        "low_if": "text_coverage_ratio >= 0.5 and snippet_count == 0",
        "medium_if": "text_coverage_ratio < 0.5 or snippet_count > 0",
        "high_if": "text_coverage_ratio < 0.1"
    }

    risk_inputs = {
        "contact_ratio_all_files": contact_ratio,
        "text_coverage_ratio": text_coverage_ratio,
        "snippet_count": snippet_count
    }

    # Uncertainty Score: based on text coverage gap
    # 1.0 - text_coverage_ratio
    uncertainty_score = round(1.0 - text_coverage_ratio, 2)

    return {
        "counts": {
            "total": total_files_count,
            "full": full_count,
            "snippet": snippet_count,
            "meta": meta_count,
            "text_total": text_files_total,
            "text_contact": text_files_contact
        },
        "ratios": {
            "contact_ratio": contact_ratio,
            "meta_ratio": meta_ratio,
            "text_coverage_ratio": text_coverage_ratio
        },
        "risk": {
            "level": risk_level,
            "rationale": risk_rationale,
            "inputs": risk_inputs,
            "uncertainty_score": uncertainty_score
        }
    }


# --- Reporting Logic V2 ---

def _effective_render_mode(plan_only: bool, code_only: bool, meta_none: bool = False) -> str:
    """Return the effective render mode based on flags."""

    if meta_none:
        return "none"

    plan_only = bool(plan_only)
    code_only = bool(code_only)

    # plan_only wins – avoid conflicting content policies.
    if plan_only:
        return "plan-only"
    if code_only:
        return "code-only"
    return "full"


def _normalize_mode_flags(plan_only: bool, code_only: bool, meta_none: bool = False) -> Tuple[bool, bool, bool, Dict[str, bool]]:
    """Normalize plan/code/meta flags and retain the original user request."""

    requested_flags = {
        "plan_only": bool(plan_only),
        "code_only": bool(code_only),
        "meta_none": bool(meta_none),
    }

    meta_none = requested_flags["meta_none"]

    if meta_none:
        # meta: none implies raw content view, so plan_only is strictly False.
        # code_only is allowed as a filter, but we treat it as orthogonal.
        plan_only = False
        code_only = requested_flags["code_only"]
    else:
        plan_only = requested_flags["plan_only"]
        code_only = False if plan_only else requested_flags["code_only"]

    return plan_only, code_only, meta_none, requested_flags


def _resolve_effective_meta_density(
    meta_density: str,
    path_filter: Optional[str] = None,
    ext_filter: Optional[List[str]] = None,
    meta_none: bool = False,
) -> str:
    """
    Resolves the effective meta density based on filters and flags.
    Standardizes logic between Markdown and JSON sidecar.
    """
    if meta_none:
        return "min"  # Interpretation disabled implies minimal metadata overhead

    if meta_density == "auto":
        # Auto-Throttling: resolve to standard if filters are active, otherwise full.
        if path_filter or ext_filter:
            return "standard"
        return "full"

    return meta_density


def _normalize_ext_filter(ext_filter: Optional[List[str]]) -> Optional[List[str]]:
    """Normalize extension filter: casefold, ensure leading dot, deduplicate, sort."""
    if not ext_filter:
        return None
    seen: set[str] = set()
    normalized: list[str] = []
    for ext in ext_filter:
        if not isinstance(ext, str) or not ext.strip():
            continue
        e = ext.strip().casefold()
        if not e.startswith("."):
            e = "." + e
        if e not in seen:
            seen.add(e)
            normalized.append(e)
    return sorted(normalized) if normalized else None


def _file_matches_ext_filter(fi: "FileInfo", ext_filter: Optional[List[str]]) -> bool:
    """Check whether a FileInfo matches the normalized ext_filter."""
    if not ext_filter:
        return True
    file_ext = (fi.ext or "").casefold()
    if not file_ext.startswith("."):
        file_ext = "." + file_ext
    return file_ext in ext_filter


def _generate_run_id(
    repo_names: List[str],
    detail: str,
    path_filter: Optional[str],
    ext_filter: Optional[str],
    plan_only: bool = False,
    code_only: bool = False,
    timestamp: Optional[str] = None,
    meta_none: bool = False,
) -> str:
    """
    Generate a deterministic run_id for consistent primary artifact naming.

    Args:
        repo_names: List of repository names
        detail: Profile level (dev, max, summary, etc.)
        path_filter: Optional path filter
        ext_filter: Optional extension filter
        timestamp: Optional timestamp string (if None, uses current time)
        meta_none: meta: none mode

    Returns:
        A deterministic run_id string
    """
    if timestamp is None:
        timestamp = clock.now_utc().strftime("%y%m%d-%H%M")

    components: List[str] = []

    plan_only, code_only, meta_none, _ = _normalize_mode_flags(plan_only, code_only, meta_none)

    # Path block first (stable anchor).
    if path_filter:
        path_slug = path_filter.strip().strip("/").replace("/", "-")
        if path_slug:
            components.append(path_slug)

    # Repo block
    if not repo_names:
        components.append("no-repo")
    elif len(repo_names) == 1:
        components.append(repo_names[0].replace("/", "-"))
    else:
        repo_str = "-".join(sorted(repo_names))
        repo_hash = hashlib.md5(repo_str.encode("utf-8"), usedforsecurity=False).hexdigest()[:6]  # nosec B303
        components.append(f"multi-{repo_hash}")

    # Mode + profile blocks
    components.append(_effective_render_mode(plan_only, code_only, meta_none))
    components.append(detail)

    # Optional filters (makes run_id unique per filter combination)
    if ext_filter:
        ext_clean = ext_filter.replace(".", "").replace(",", "+").replace(" ", "")
        if ext_clean:
            components.append(f"ext-{ext_clean}")

    # Timestamp always last
    components.append(timestamp)

    return "-".join(components)


def _append_tree_lines(node: Dict[str, Any], indent: str, lines: List[str]) -> None:
    dirs = []
    files = []
    for k, v in node.items():
        if v:
            dirs.append(k)
        else:
            files.append(k)
    for d in sorted(dirs):
        lines.append(f"{indent}📁 {d}/")
        _append_tree_lines(node[d], indent + "    ", lines)
    for f in sorted(files):
        # Optional: Hyperlinking in Tree
        # Needs rel path reconstruction which is tricky in this recursive walk without passing it down
        # For v2.3 Spec 6.3: 📄 [filename](#file-…)
        # We need to construct the full relative path to generate the anchor.
        # Since we don't pass the path down easily here, let's skip tree linking for this iteration
        # to keep it robust, or do a simple approximation if needed.
        # Actually, we can use a lookup if we want, but "optional" in spec allows skipping.
        # Let's stick to plain text for now to avoid complexity in build_tree.
        lines.append(f"{indent}📄 {f}")


def build_tree(file_infos: List[FileInfo]) -> str:
    by_root: Dict[str, List[Path]] = {}

    # Sort roots first
    sorted_files = sorted(file_infos, key=lambda fi: (get_repo_sort_index(fi.root_label), fi.root_label.lower()))

    for fi in sorted_files:
        by_root.setdefault(fi.root_label, []).append(fi.rel_path)

    lines = ["```"]
    # Keys are already sorted by insertion order in py3.7+, which matches our sorted_files loop,
    # but let's be safe and sort keys based on REPO_ORDER.
    sorted_roots = sorted(by_root.keys(), key=lambda r: (get_repo_sort_index(r), r.lower()))

    for root in sorted_roots:
        rels = by_root[root]
        lines.append(f"📁 {root}/")

        tree: Dict[str, Any] = {}
        for r in rels:
            parts = list(r.parts)
            node = tree
            for p in parts:
                if p not in node:
                    node[p] = {}
                node = node[p]

        _append_tree_lines(tree, "    ", lines)
    lines.append("```")
    return "\n".join(lines)

def make_output_filename(
    merges_dir: Path,
    repo_names: List[str],
    detail: str,
    part_suffix: str,
    path_filter: Optional[str],
    ext_filter: Optional[str],
    run_id: Optional[str] = None,
    plan_only: bool = False,
    code_only: bool = False,
    timestamp: Optional[str] = None,
    meta_none: bool = False,
    suffix: str = "_merge.md",
) -> Path:
    """
    Erzeugt den endgültigen Dateinamen für den Merge-Report.

    If run_id is provided, uses it as the base stem (deterministic).
    Otherwise, generates filename from components (legacy behavior).

    Neuer Wunsch:
    - Zuerst der Block aus dem Pfad-Filter (ohne 'path-'-Präfix)
    - Danach der bisherige Rest (Repo-Block, Detail, Timestamp, evtl. Filter/Part)
    """

    plan_only, code_only, meta_none, _ = _normalize_mode_flags(plan_only, code_only, meta_none)
    render_mode = _effective_render_mode(plan_only, code_only, meta_none)

    # Normalize "no path filter" sentinels coming from UI/config.
    # If the UI stores "root" (or "/") to mean "no specific subpath selected",
    # we must *not* leak that into the filename.
    if isinstance(path_filter, str):
        pf = path_filter.strip()
        if pf in ("", "root", "/"):
            path_filter = None

    # Phase 1.3: If run_id is provided and mode != single, use simple filename:
    # <run_id>[_partxofy]_merge.md
    #
    # NOTE: We intentionally *disable* the run_id-as-filename shortcut.
    # Reason: it produces opaque stems like "9f75ad" which are bad for humans,
    # and it also hides useful context (mode/detail/timestamp).
    # The run_id can still live in metadata; filenames stay descriptive.

    # Legacy behavior: build filename from components
    # 1. Timestamp (jetzt immer am Ende)
    ts = timestamp if timestamp else clock.now_utc().strftime("%y%m%d-%H%M")

    # 2. Repo-Block
    if not repo_names:
        repo_block = "no-repo"
    elif len(repo_names) == 1:
        repo_block = repo_names[0]
    else:
        repo_block = "multi"
    repo_block = repo_block.replace("/", "-")

    # 3. Detail-Block (overview/summary/dev/max)
    detail_block = detail

    # 4. Pfad-Block: aus path_filter, aber OHNE 'path-' Präfix
    # Wichtig: Wenn KEIN spezifischer Pfad gewählt ist, soll hier gar nichts stehen.
    path_block = None
    if path_filter:
        slug = path_filter.strip().strip("/")
        if slug:
            path_block = slug.replace("/", "-")

    # 5. Mode-Block (Kollisionen vermeiden)
    # Optimization: Omit default 'full' mode to shorten filename
    mode_block = None if render_mode == "full" else render_mode

    # 6. Optional: Extension-Filter-Block (nur, wenn bewusst gesetzt)
    ext_block = None
    if ext_filter:
        cleaned = ext_filter.replace(" ", "").replace(".", "").replace(",", "+")
        if cleaned:
            ext_block = f"ext-{cleaned}"

    # 7. Optional: Part-Suffix (_partXofY o. ä.) – kommt schon fertig rein
    part_block = part_suffix.lstrip("_") if part_suffix else ""

    # 8. Reihenfolge bauen:
    #    1. path_block
    #    2. repo_block
    #    3. mode_block
    #    4. detail_block
    #    5. ext_block (falls vorhanden)
    #    6. part_block (falls vorhanden)
    #    7. ts (am Ende)
    parts: List[str] = []

    if path_block:
        parts.append(path_block)

    parts.append(repo_block)
    if mode_block:
        parts.append(mode_block)
    parts.append(detail_block)

    if ext_block:
        parts.append(ext_block)

    if part_block:
        parts.append(part_block)

    parts.append(ts)

    filename = "-".join(parts) + suffix
    return merges_dir / filename

def read_smart_content(fi: FileInfo, max_bytes: int, encoding="utf-8") -> Tuple[str, bool, str]:
    """
    Reads content.
    Returns (content, truncated, truncation_msg).
    Truncation is disabled in v2.3+ per user request (files are split across parts if needed).
    max_bytes is ignored here, effectively reading the full file.
    """
    try:
        with fi.abs_path.open("r", encoding=encoding, errors="replace") as f:
            return f.read(), False, ""
    except OSError as e:
        return f"_Error reading file: {e}_", False, ""

def is_priority_file(fi: FileInfo) -> bool:
    if "ai-context" in (fi.tags or []): return True
    if "runbook" in (fi.tags or []): return True
    if fi.rel_path.name.lower() == "readme.md": return True
    return False

def _render_delta_block(delta_meta: Dict[str, Any]) -> str:
    """
    Render Delta Report block from delta metadata.
    Shows what changed between base and current import.

    Supports both formats:
    1. Schema-compliant (base_import, current_timestamp, summary.files_*)
    2. Detailed format (base_timestamp, files_added/removed/changed as arrays)
    """
    lines = []
    lines.append("<!-- @delta:start -->")
    lines.append("## ♻ Delta Report")
    lines.append("")

    # Extract timestamps - support both schema (base_import) and legacy (base_timestamp)
    base_ts = delta_meta.get("base_import") or delta_meta.get("base_timestamp", "unknown")
    current_ts = delta_meta.get("current_timestamp", "unknown")

    lines.append(f"- **Base Import:** {base_ts}")
    lines.append(f"- **Current:** {current_ts}")
    lines.append("")

    def _safe_list_len(val):
        """Helper: safely get length of value if it's a list, else 0."""
        return len(val) if isinstance(val, list) else 0

    # Check for schema-compliant summary object
    summary = delta_meta.get("summary", {})
    if summary and isinstance(summary, dict):
        # Schema-compliant format with counts
        added_count = summary.get("files_added", 0)
        removed_count = summary.get("files_removed", 0)
        changed_count = summary.get("files_changed", 0)

        lines.append("**Summary:**")
        lines.append(f"- Files added: {added_count}")
        lines.append(f"- Files removed: {removed_count}")
        lines.append(f"- Files changed: {changed_count}")
        lines.append("")

        # Check for detailed lists (optional extension to schema)
        added = delta_meta.get("files_added", [])
        removed = delta_meta.get("files_removed", [])
        changed = delta_meta.get("files_changed", [])
    else:
        # Legacy detailed format with arrays
        added = delta_meta.get("files_added", [])
        removed = delta_meta.get("files_removed", [])
        changed = delta_meta.get("files_changed", [])

        lines.append("**Summary:**")
        lines.append(f"- Files added: {_safe_list_len(added)}")
        lines.append(f"- Files removed: {_safe_list_len(removed)}")
        lines.append(f"- Files changed: {_safe_list_len(changed)}")
        lines.append("")

    # Detail sections (only if we have lists)
    if isinstance(added, list) and added:
        lines.append("### Added Files")
        for f in added[:MAX_DELTA_FILES]:
            lines.append(f"- `{f}`")
        if len(added) > MAX_DELTA_FILES:
            lines.append(f"- _(and {len(added) - MAX_DELTA_FILES} more)_")
        lines.append("")

    if isinstance(removed, list) and removed:
        lines.append("### Removed Files")
        for f in removed[:MAX_DELTA_FILES]:
            lines.append(f"- `{f}`")
        if len(removed) > MAX_DELTA_FILES:
            lines.append(f"- _(and {len(removed) - MAX_DELTA_FILES} more)_")
        lines.append("")

    if isinstance(changed, list) and changed:
        lines.append("### Changed Files")
        for f in changed[:MAX_DELTA_FILES]:
            if isinstance(f, dict):
                path = f.get("path", "unknown")
                size_delta = f.get("size_delta", 0)
                if size_delta > 0:
                    lines.append(f"- `{path}` (+{size_delta} bytes)")
                elif size_delta < 0:
                    lines.append(f"- `{path}` ({size_delta} bytes)")
                else:
                    lines.append(f"- `{path}`")
            else:
                lines.append(f"- `{f}`")
        if len(changed) > MAX_DELTA_FILES:
            lines.append(f"- _(and {len(changed) - MAX_DELTA_FILES} more)_")
        lines.append("")

    lines.append("<!-- @delta:end -->")
    lines.append("")
    return "\n".join(lines)

def check_fleet_consistency(files: List[FileInfo]) -> List[str]:
    """
    Checks for objective inconsistencies specified in the spec.
    """
    warnings = []

    # Check for hausKI casing
    roots = set(f.root_label for f in files)

    # Check for missing .wgx/profile.yml in repos
    for root in roots:
        has_profile = any(
            f.root_label == root and "wgx-profile" in (f.tags or []) for f in files
        )
        if not has_profile:
             if root in REPO_ORDER:
                 warnings.append(f"- {root}: missing .wgx/profile.yml")

    return warnings


def _render_reading_lenses(files: List[FileInfo], active_lenses: List[str] = None, meta_density: str = "full") -> List[str]:
    """
    Renders the 'Reading Lenses' block.
    Shows recommended subset (focus overlay) per lens.
    """
    if meta_density == "min":
        return []

    limit = 3 if meta_density == "standard" else 8

    if active_lenses is None:
        active_lenses = lenses.LENS_IDS

    lines = []
    lines.append("## Reading Lenses")
    lines.append("")
    lines.append("Active lenses: " + ", ".join(f"`{l}`" for l in active_lenses))
    lines.append("")
    lines.append("### Recommended subset (focus, not exclusion)")
    lines.append("")

    # Simple heuristic for recommended subset:
    # Take top N files per active lens.
    # Criteria: included (full/truncated), prioritized by shortness of path and specific roles.

    # Sort candidates
    def score_candidate(fi: FileInfo):
        # Shorter paths are usually higher level / more important entry points
        score = -len(fi.rel_path.parts)
        if is_priority_file(fi):
            score += 5
        if fi.inclusion_reason == "force_include":
            score += 3
        return score

    displayed_any = False

    for lens_id in active_lenses:
        candidates = [f for f in files if f.lens == lens_id and f.inclusion_reason != "omitted"] # Include meta-only in recommendation? Maybe.
        # Focus mainly on content available files for reading
        candidates = [f for f in candidates if f.anchor]

        if not candidates:
            continue

        # Sort and take top 5-10
        candidates.sort(key=score_candidate, reverse=True)
        top = candidates[:limit]

        lines.append(f"**({lens_id})**")
        for f in top:
            lines.append(f"- [`{f.rel_path}`](#{f.anchor})")
        lines.append("")
        displayed_any = True

    if not displayed_any:
        lines.append("_No specific recommendations found._")
        lines.append("")

    lines.append("> All files are included below. This subset is a focus suggestion, not a filter.")
    lines.append("")
    return lines

def _render_epistemic_status(
    files: List[FileInfo],
    active_lenses: List[str],
    metrics: Dict[str, Any]
) -> List[str]:
    """
    Renders 'Epistemic Status' block.
    Self-report on text contact and risks.
    """
    lines = []
    lines.append("## Epistemic Status")
    lines.append("")

    counts = metrics["counts"]
    ratios = metrics["ratios"]
    risk = metrics["risk"]

    contact_ratio_pct = int(ratios["contact_ratio"] * 100)
    text_coverage_pct = int(ratios["text_coverage_ratio"] * 100)

    lines.append(f"- **Active Lenses:** {', '.join(active_lenses) if active_lenses else 'none'}")

    lines.append("- **Text Contact Breakdown:**")
    lines.append(f"  - full: {counts['full']}")
    lines.append(f"  - snippet: {counts['snippet']}")
    lines.append(f"  - meta: {counts['meta']}")

    lines.append(f"- **Contact Ratio (all files):** {contact_ratio_pct}%")
    lines.append(f"- **Text Coverage (text files):** {text_coverage_pct}%")
    lines.append(f"- **Truncated Files:** {counts['snippet']}")

    lines.append(f"- **Risk Level:** `{risk['level']}`")

    if risk["level"] == "high":
        lines.append("  - ⚠️ **High Risk:** Low text coverage. Relying heavily on metadata/structure.")
    elif risk["level"] == "medium":
         if counts["snippet"] > 0:
             lines.append("  - ⚠️ **Medium Risk:** Truncation occurred. Some files are incomplete.")
         else:
             lines.append("  - ⚠️ **Medium Risk:** Partial text coverage. Some context might be missing.")

    lines.append("")
    return lines


class ValidationException(Exception):
    pass


class ReportValidator:
    """
    Validates report structure incrementally (Stream Validation).
    Enforces Spec v2.4 Invariant Structure (Section 2).
    """

    # Normalized signatures for required sections in order
    REQUIRED_ORDER = [
        "header",               # # RepoGround Report ... (legacy repoLens accepted)
        "source_profile",       # ## Source & Profile
        "profile_desc",         # ## Profile Description
        "reading_plan",         # ## Reading Plan
        "plan",                 # ## Plan
        # Extras come here (Health, Delta, etc) -> no strict check except they are between Plan and Structure
        # Structure is optional (machine-lean)
        # Manifest is required
        # Content is required
    ]

    def __init__(self, plan_only: bool = False, code_only: bool = False, machine_lean: bool = False):
        self.plan_only = plan_only
        self.code_only = code_only
        self.machine_lean = machine_lean
        self.state_idx = 0
        self.seen_sections = set()
        self.buffer = ""
        self.in_code_block = False
        self.fence_len = 0

    def feed(self, chunk: str):
        """
        Feed a chunk of the report (e.g. a block from iter_report_blocks).
        Validates headings found in the chunk.
        """
        # We process line by line to reliably catch headings
        self.buffer += chunk
        while "\n" in self.buffer:
            line, self.buffer = self.buffer.split("\n", 1)
            self._check_line(line)

    def close(self):
        """Finalize validation."""
        # Process remaining buffer
        if self.buffer:
            self._check_line(self.buffer)

        # Check if we missed required sections
        # Note: We can't strictly enforce "Content" presence here because of split-parts (last part might just be content)
        # But for single-file generation it matters.
        # However, since this validator is used in write_reports_v2 which might write partial files,
        # strict "completeness" check at the end is tricky for splits.
        # We assume if the stream finished without order violation, it's OK.
        # Real completeness check is done via internal state logic if needed.
        pass

    def _check_line(self, line: str):
        stripped = line.strip()

        # Track code blocks to avoid false positives in file content
        # Spec v2.4 fix: Support variable fence length (CommonMark)
        if stripped.startswith("```"):
            # Determine length of this fence
            match = re.match(r"^(`+)", stripped)
            current_len = len(match.group(1)) if match else 0

            if not self.in_code_block:
                # Opening a block
                self.in_code_block = True
                self.fence_len = current_len
            else:
                # Closing? Only if length >= opening length
                if current_len >= self.fence_len:
                    self.in_code_block = False
                    self.fence_len = 0
                else:
                    # It's a nested fence (shorter), ignore it (treat as content)
                    pass
            return

        if self.in_code_block:
            return

        if not stripped.startswith("#"):
            return

        # Identify section
        lower = stripped.lower()

        # Map headings to logical steps
        current_step = None

        # Helper: only treat *level-2* headings ("## ") as report sections.
        # NOTE: "### ..." starts with "##" as a prefix, so we must exclude it explicitly.
        is_h2 = stripped.startswith("## ") and not stripped.startswith("###")

        if stripped.startswith(REPORT_HEADINGS):
            current_step = "header"
        elif "source & profile" in lower:
            current_step = "source_profile"
        elif "profile description" in lower:
            current_step = "profile_desc"
        elif "reading plan" in lower:
            current_step = "reading_plan"
        elif stripped == "## Plan":
            current_step = "plan"
        elif "structure" in lower and is_h2:
            current_step = "structure"
        elif "manifest" in lower and is_h2:
            # Could be "## 🧾 Manifest"
            current_step = "manifest"
        elif "content" in lower and (stripped.startswith("## ") or stripped.startswith("# ")):
            # Accept "# Content" (legacy/lean) or "## 📄 Content" (spec strict)
            current_step = "content"
        elif is_h2 and "organism" not in lower:
            # Main Index (Patch B)
            #
            # IMPORTANT:
            # The old check used a substring match ("index" in lower), which
            # false-positives on headings like "Navigation-Indexe", "Indexierung",
            # "Indexe", etc. Those can appear inside repo docs and would break
            # the invariant structure ordering.
            #
            # We only treat it as the report's main Index if it strictly matches
            # "## Index" or "## 🧭 Index".
            #
            # Additionally: never treat "### file-...index..." anchors as the main Index.
            # Those are file section headings and may appear after Content has started,
            # especially in multi-repo merges where many repos contain index.* files.
            if re.search(r"^##\s*(?:🧭\s*)?index\s*$", lower):
                current_step = "index"

        if current_step:
            self._enforce_order(current_step)

    def _enforce_order(self, step: str):
        # Define the strict sequence indices
        # We allow gaps (skipping optional sections), but not backtracking.

        sequence = {
            "header": 0,
            "source_profile": 10,
            "profile_desc": 20,
            "reading_plan": 30,
            "plan": 40,
            # Extras range: 41-49
            "structure": 50,
            "index": 55, # Spec v2.4 Section 8: Index before Manifest
            "manifest": 60,
            "content": 70
        }

        # Plan-only stops after Plan (roughly)
        if self.plan_only and sequence.get(step, 0) > 40:
             # Plan-only might have headers? Usually not Structure/Manifest/Content.
             # But if it does (e.g. meta info formatted as header), we might need to be careful.
             # Standard iter_report_blocks breaks early for plan_only.
             pass

        if step not in sequence:
            return

        new_idx = sequence[step]

        # Special case: Structure is optional.
        # Index is optional.

        if new_idx < self.state_idx:
            # Violation!
            raise ValidationException(
                f"Structure Violation: Found section '{step}' (order {new_idx}) "
                f"after reaching order {self.state_idx}. "
                "Invariant Structure (Spec v2.4) violated."
            )

        self.state_idx = new_idx
        self.seen_sections.add(step)

    def validate_full(self, report_content: str):
        """Validate a full string report."""
        self.feed(report_content)
        self.close()

        # For full validation, we can check required presence
        required = ["header", "source_profile", "profile_desc", "reading_plan", "plan"]
        if not self.plan_only:
            required.append("manifest")
            if not self.machine_lean:
                # Structure optional in machine-lean
                pass
                # Note: Manifest and Content are mandatory for full merge
            required.append("content")

        for req in required:
            if req not in self.seen_sections:
                 # Be lenient if plan_only and we check content
                 if self.plan_only and req in ("manifest", "content"):
                     continue
                 raise ValidationException(f"Missing required section: {req}")


@dataclass(frozen=True, slots=True)
class _ReportEmission:
    """Canonical projection of selection and actual content emission."""

    selected_files: int
    selected_text_files: int
    includable_files: int
    emitted_files: int
    metadata_only_files: int
    includable_by_root: Tuple[Tuple[str, int], ...]
    emitted_by_root: Tuple[Tuple[str, int], ...]

    def emitted_for_root(self, root: str) -> int:
        return dict(self.emitted_by_root).get(root, 0)

    def includable_root_counts(self) -> Dict[str, int]:
        return dict(self.includable_by_root)


@dataclass
class _ReportRenderState:
    files: List[FileInfo]
    level: str
    max_file_bytes: int
    sources: List[Path]
    plan_only: bool
    code_only: bool
    debug: bool
    path_filter: Optional[str]
    ext_filter: Optional[List[str]]
    extras: ExtrasConfig
    delta_meta: Optional[Dict[str, Any]]
    artifact_refs: Optional[Dict[str, str]]
    requested_meta_density: str
    effective_meta_density: str
    meta_none: bool
    redactor: Optional[Redactor]
    nav: NavStyle
    now: datetime.datetime
    processed_files: List[Tuple[FileInfo, str]]
    processed_by_root: Dict[str, List[Tuple[FileInfo, str]]]
    roots: Set[str]
    total_size: int
    text_files: List[FileInfo]
    emission: _ReportEmission
    ep_metrics: Dict[str, Any]
    declared_purpose: str
    repo_purpose: str
    infra_folders: Set[str]
    code_folders: Set[str]
    doc_folders: Set[str]
    organism_ai_ctx: List[FileInfo]
    organism_contracts: List[FileInfo]
    organism_pipelines: List[FileInfo]
    organism_wgx_profiles: List[FileInfo]
    files_by_root: Dict[str, List[FileInfo]]
    repo_stats: Dict[str, Dict[str, Any]]
    health_collector: Optional[HealthCollector]
    # Structured optional warnings: tuple of {"code": str, "message": str, "detail": str|None}
    structured_warnings: Tuple[Dict[str, Any], ...] = ()



def _append_report_header_intro(header: List[str], state: _ReportRenderState) -> str:
    header.append('<!-- READING_POLICY canonical="merge_md" navigation="dump_index,chunk_index,sidecar_json" -->')
    header.append(READING_POLICY_BANNER)
    header.append(f"{CANONICAL_REPORT_HEADING} (v{SPEC_VERSION.split('.')[0]}.x)")
    header.append("")
    header.extend([
        "> **Kanonischer Hinweis**",
        ">",
        "> Dieses Markdown-Dokument ist die vollständige und verbindliche Darstellung des RepoGround-Bundles.",
        "> Alle Inhalte, Strukturen, Dateien und Kontexte sind hier vollständig enthalten.",
        ">",
        "> Begleitende JSON-Dateien dienen ausschließlich der maschinellen Navigation,",
        "> Filterung und Metainformation.",
        "> **Kein inhaltlich relevanter Aspekt ist ausschließlich im JSON enthalten.**",
        "",
        "**Human Contract:** `repolens-report` (v2.4)",
        f"**Primary Contract (Agent):** `{AGENT_CONTRACT_NAME}` ({AGENT_CONTRACT_VERSION}) — siehe `artifacts.index_json`",
        "",
    ])
    render_mode = _effective_render_mode(state.plan_only, state.code_only, state.meta_none)
    if state.meta_none:
        header.extend(["**Meta-Mode:** `none` (Interpretation disabled)", ""])
    elif state.effective_meta_density != "full":
        header.append(f"**Meta-Density:** `{state.effective_meta_density}` (Reduzierter Overhead)")
        if state.requested_meta_density == "auto" and state.effective_meta_density == "standard":
            header.append("⚠️ **Auto-Drosselung:** Wegen aktiver Filter wurde der Meta-Overhead reduziert.")
        header.append("")
    if render_mode == "meta-only":
        header.extend([
            "**META-ONLY Modus:** Dieser Merge enthält ausschließlich Meta-, Struktur-, Index- und Analyse-Informationen.",
            "**Kein Code, keine Planinhalte. Gedacht als Entscheidungs- und Steuerungsartefakt für Agenten.**",
            "",
        ])
    else:
        if state.code_only:
            header.extend([
                "**Profil: CODE-ONLY – dieser Merge enthält bewusst nur Source-Code, Tests, technische Configs und Contracts.**",
                "**Keine Beschreibungs-Dokus; nutze Manifest, Roles und Hotspots als Einstiegspunkte.**",
                "",
            ])
        if state.plan_only:
            header.extend([
                "**Profil: PLAN-ONLY – dieser Merge enthält nur Plan-/Doku-/Struktur-Kontext (kein Code, keine Tests).**",
                "**Nutze ihn als Token-sparenden Vorab-Scan; fehlender Code ist Absicht (Modus), nicht „vergessen“.**",
                "",
            ])
    return render_mode


def _append_artifact_links(header: List[str], artifact_refs: Optional[Dict[str, str]]) -> None:
    if not artifact_refs:
        return
    header.append("## 📦 Artifacts")
    if artifact_refs.get("index_json_basename"):
        basename = artifact_refs["index_json_basename"]
        header.append(f'<!-- artifact:index_json basename="{basename}" -->')
        header.append(f"- Index JSON: [{basename}]({basename})")
    if artifact_refs.get("augment_sidecar_basename"):
        basename = artifact_refs["augment_sidecar_basename"]
        header.append(f'<!-- artifact:augment_sidecar basename="{basename}" -->')
        header.append(f"- Augment Sidecar: [{basename}]({basename})")
    header.append("")


def _append_scope_filters(header: List[str], state: _ReportRenderState) -> str:
    allows_negative_claims = state.level == "max" and not state.path_filter and not state.ext_filter
    if not allows_negative_claims:
        header.extend([EPISTEMIC_HUMILITY_WARNING, ""])
    header.append(f"- **Declared Purpose:** {state.declared_purpose}")
    if state.repo_purpose and state.repo_purpose != "(none)":
        header.append(f"- **Repo Purpose:** {state.repo_purpose}")
    scope_desc = describe_scope(state.files)
    header.append(f"- **Scope:** {scope_desc}")
    header.append(
        f"- **Path Filter:** `{state.path_filter}`"
        if state.path_filter
        else "- **Path Filter:** `none (full tree)`"
    )
    if state.ext_filter:
        header.append("- **Extension Filter:** " + ", ".join(f"`{ext}`" for ext in sorted(state.ext_filter)))
    else:
        header.append("- **Extension Filter:** `none (all text types)`")
    if state.text_files:
        header.append(f"- **Selected Text Files:** {state.emission.selected_text_files}")
        header.append(f"- **Included Content:** {state.emission.emitted_files} files")
        header.append(
            f"- **Coverage:** {state.emission.emitted_files}/{state.emission.selected_text_files} Dateien mit vollem Inhalt"
        )
    header.append("")
    return scope_desc


def _append_report_source_profile(
    header: List[str], state: _ReportRenderState, render_mode: str
) -> str:
    header.append("## Source & Profile")
    source_names = sorted(source.name for source in state.sources)
    header.extend([
        f"- **Source:** {', '.join(source_names)}",
        f"- **Profile:** `{state.level}`",
        f"- **Generated At:** {state.now.strftime('%Y-%m-%d %H:%M:%S')} (UTC)",
    ])
    if state.max_file_bytes and state.max_file_bytes > 0:
        header.append(f"- **Max File Bytes:** {human_size(state.max_file_bytes)}")
    else:
        header.append("- **Max File Bytes:** unlimited")
    header.extend([
        f"- **Spec-Version:** {SPEC_VERSION}",
        f"- **Contract:** {MERGE_CONTRACT_NAME}",
        f"- **Contract-Version:** {MERGE_CONTRACT_VERSION}",
        f"- **Plan Only:** {str(bool(state.plan_only)).lower()}",
        f"- **Code Only:** {str(bool(state.code_only)).lower()}",
        f"- **Render Mode:** `{render_mode}`",
    ])
    _append_artifact_links(header, state.artifact_refs)
    header.extend([
        "### Navigation",
        "- **Index:** [#index](#index) · **Manifest:** [#manifest](#manifest)",
        "- Wenn dein Viewer nicht springt: nutze die Suche nach `manifest`, `index` oder `file-...`.",
        "",
    ])
    return _append_scope_filters(header, state)


def _coverage_percentage(included_count: int, text_files_count: int) -> float:
    if not text_files_count:
        return 0.0
    return round((included_count / text_files_count) * 100.0, 1)


def _report_health_meta(health_collector: Any) -> Dict[str, Any]:
    all_health = health_collector.get_all_health()
    if any(health.status == "critical" for health in all_health):
        overall = "critical"
    elif any(health.status == "warn" for health in all_health):
        overall = "warning"
    else:
        overall = "ok"
    missing = set()
    for health in all_health:
        if not health.has_contracts:
            missing.add("contracts")
        if not health.has_ci_workflows:
            missing.add("ci")
        if not health.has_wgx_profile:
            missing.add("wgx-profile")
    return {"status": overall, "missing": sorted(missing)}


def _base_report_meta(
    state: _ReportRenderState, render_mode: str, scope_desc: str
) -> Dict[str, Any]:
    has_roles = any(file_info.roles for file_info in state.files)
    text_files_count = state.emission.selected_text_files
    content_present = state.emission.emitted_files > 0
    emitted_count = state.emission.emitted_files
    manifest_present = not state.plan_only
    structure_present = not state.plan_only and state.level != "machine-lean"
    if state.debug:
        print(
            "[lenskit] meta flags:",
            state.plan_only,
            state.level,
            content_present,
            manifest_present,
            structure_present,
            file=sys.stderr,
        )
    return {
        "merge": {
            "spec_version": SPEC_VERSION,
            "profile": state.level,
            "contract": MERGE_CONTRACT_NAME,
            "contract_version": MERGE_CONTRACT_VERSION,
            **({"role_semantics": "heuristic"} if has_roles else {}),
            "depends_semantics": "placeholder",
            "plan_only": state.plan_only,
            "code_only": state.code_only,
            "render_mode": render_mode,
            **({"mode": "none", "warning": "interpretation_disabled"} if state.meta_none else {}),
            "max_file_bytes": state.max_file_bytes,
            "scope": scope_desc,
            "source_repos": sorted(source.name for source in state.sources),
            "path_filter": state.path_filter,
            "ext_filter": sorted(state.ext_filter) if state.ext_filter else None,
            "meta_density": state.effective_meta_density,
            "requested_meta_density": state.requested_meta_density,
            "generated_at": state.now.strftime('%Y-%m-%dT%H:%M:%SZ'),
            "total_files": len(state.files),
            "total_size_bytes": state.total_size,
            "content_present": content_present,
            "manifest_present": manifest_present,
            "structure_present": structure_present,
            "selection": {
                "selected_files": len(state.files),
                "text_files": text_files_count,
            },
            "content": {
                "present": content_present,
                "emitted_files": emitted_count,
            },
            "coverage": {
                "included_files": emitted_count,
                "text_files": text_files_count,
                "coverage_pct": _coverage_percentage(emitted_count, text_files_count),
            },
        }
    }


def _extend_report_meta(meta_dict: Dict[str, Any], state: _ReportRenderState) -> None:
    extras_meta = _build_extras_meta(state.extras, len(state.roots))
    if extras_meta:
        meta_dict["merge"]["extras"] = extras_meta
    if state.extras.health and state.health_collector:
        meta_dict["merge"]["health"] = _report_health_meta(state.health_collector)
    if state.extras.delta_reports:
        meta_dict["merge"]["delta"] = state.delta_meta or {"enabled": True}
    if state.extras.augment_sidecar:
        augment_meta = _build_augment_meta(state.sources)
        if augment_meta:
            meta_dict["merge"]["augment"] = augment_meta
    if state.structured_warnings:
        meta_dict["diagnostics"] = {
            "warnings": [dict(w) for w in state.structured_warnings],
        }


def _append_report_meta(
    header: List[str], state: _ReportRenderState, render_mode: str, scope_desc: str
) -> None:
    meta_lines = [
        '<!-- zone:begin type="meta" id="meta" -->',
        "<!-- @meta:start -->",
        "```yaml",
    ]
    meta_dict = _base_report_meta(state, render_mode, scope_desc)
    _extend_report_meta(meta_dict, state)
    if yaml:
        meta_lines.extend(yaml.safe_dump(meta_dict).rstrip("\n").splitlines())
    else:
        meta_lines.append("# YAML support missing")
    meta_lines.extend([
        "```",
        "<!-- @meta:end -->",
        '<!-- zone:end type="meta" id="meta" -->',
        "",
    ])
    header.extend(meta_lines)


def _append_report_charter(header: List[str], state: _ReportRenderState) -> None:
    if not state.meta_none:
        risk_level = state.ep_metrics["risk"]["level"]
        contact_ratio_pct = int(state.ep_metrics["ratios"]["contact_ratio"] * 100)
        header.extend([
            _CHARTER_FALLBACK,
            "",
            "## Epistemic Declaration",
            "",
            "- **Charter:** epistemic_reading_charter v1",
            "- **Claim Language Guard:** active",
            f"- **Risk Level:** {risk_level}",
            f"- **Contact Ratio:** {contact_ratio_pct}%",
            "",
        ])
    if not state.plan_only and not state.meta_none:
        active_lenses = lenses.LENS_IDS
        header.extend(
            _render_reading_lenses(
                state.files,
                active_lenses,
                meta_density=state.effective_meta_density,
            )
        )
        header.extend(_render_epistemic_status(state.files, active_lenses, state.ep_metrics))


def _append_profile_description(header: List[str], level: str) -> None:
    header.append("## Profile Description")
    descriptions = {
        "overview": [
            "`overview`",
            "- Nur: README (voll), Runbook (voll), ai-context (voll)",
            "- Andere Dateien: Included = meta-only",
        ],
        "summary": [
            "`summary`",
            "- Voll: README, Runbooks, ai-context, docs/, .wgx/, .github/workflows/, zentrale Config, Contracts",
            "- Code & Tests: Manifest + Struktur; nur Prioritätsdateien (README, Runbooks, ai-context) voll",
        ],
        "dev": [
            "`dev`",
            "- Code, Tests, Config, CI, Contracts, ai-context, wgx-profile → voll",
            "- Doku nur für Prioritätsdateien voll (README, Runbooks, ai-context), sonst Manifest",
            "- Lockfiles / Artefakte: ab bestimmter Größe meta-only",
        ],
        "machine-lean": [
            "`machine-lean`",
            "- Lean Snapshot: volle Inhalte, reduzierter Baum/Decorations",
            "- Manifest + Index + Content für Maschinen-Parsing optimiert",
        ],
        "max": [
            "`max`",
            "- alle Textdateien → voll",
            "- keine Kürzung (Dateien werden ggf. gesplittet)",
        ],
    }
    header.extend(descriptions.get(level, [f"`{level}` (custom)"]))
    header.append("")


def _append_reading_plan(header: List[str], state: _ReportRenderState) -> None:
    header.extend(["## Reading Plan", ""])
    if state.plan_only:
        header.extend([
            "1. Hinweis: Dieser Merge wurde im **PLAN-ONLY** Modus erzeugt.",
            "   - Enthält nur: Profilbeschreibung, Plan und Meta (`@meta`).",
            "   - Enthält **nicht**: `Structure`, `Manifest` oder `Content`-Blöcke.",
            "",
            "2. Nutze diesen Merge, um schnell zu entscheiden, ob sich ein Voll-Merge lohnt,",
            "   ohne Tokens für Dateiinhalte zu verbrauchen.",
        ])
    else:
        header.append("1. Lies zuerst: `README.md`, `docs/runbook*.md`, `*.ai-context.yml`")
        header.append(
            "2. Danach: `Manifest` -> `Content`"
            if state.level == "machine-lean"
            else "2. Danach: `Structure` -> `Manifest` -> `Content`"
        )
        header.append("3. Hinweis: „Multi-Repo-Merges: jeder Repo hat eigenen Block 📦“")
    header.append("")


def _render_report_header(state: _ReportRenderState) -> str:
    header: List[str] = []
    render_mode = _append_report_header_intro(header, state)
    scope_desc = _append_report_source_profile(header, state, render_mode)
    _append_report_meta(header, state, render_mode, scope_desc)
    _append_report_charter(header, state)
    _append_profile_description(header, state.level)
    _append_reading_plan(header, state)
    return "\n".join(header) + "\n"


def _append_plan_delta(plan: List[str], state: _ReportRenderState) -> None:
    if not (state.extras.delta_reports and isinstance(state.delta_meta, dict)):
        return
    summary = state.delta_meta.get("summary", {})
    if not isinstance(summary, dict):
        return
    plan.extend([
        "### Delta Summary",
        "",
        f"- Files added: {summary.get('files_added', 0)}",
        f"- Files removed: {summary.get('files_removed', 0)}",
        f"- Files changed: {summary.get('files_changed', 0)}",
        "",
    ])


def _relevant_text_count(files: List[FileInfo]) -> int:
    categories = {"source", "doc", "config", "test", "contract"}
    return sum(1 for file_info in files if file_info.is_text and file_info.category in categories)


def _append_plan_repo_snapshots(plan: List[str], state: _ReportRenderState) -> None:
    if not state.files_by_root:
        return
    plan.extend(["### Repo Snapshots", ""])
    for root in sorted(state.files_by_root):
        root_files = state.files_by_root[root]
        root_bytes = sum(file_info.size for file_info in root_files)
        plan.append(
            f"- `{root}` → {len(root_files)} files "
            f"({_relevant_text_count(root_files)} relevant text, {human_size(root_bytes)}, "
            f"{state.emission.emitted_for_root(root)} with content)"
        )
    plan.append("")


def _hotspots_limit(meta_density: str) -> int:
    return {"standard": 3, "full": 8}.get(meta_density, 0)


def _append_plan_hotspots_and_folders(plan: List[str], state: _ReportRenderState) -> None:
    if not state.plan_only:
        limit = _hotspots_limit(state.effective_meta_density)
        if limit:
            hotspots = build_hotspots(state.processed_files, limit=limit)
            if hotspots:
                plan.extend(hotspots)
                plan.append("")
    plan.append("**Folder Highlights:**")
    folder_lines = (
        (state.code_folders, "Code"),
        (state.doc_folders, "Docs"),
        (state.infra_folders, "Infra"),
    )
    for folders, label in folder_lines:
        if folders:
            plan.append(f"- {label}: `{', '.join(sorted(folders))}`")
    plan.append("")


def _append_plan_organism_overview(plan: List[str], state: _ReportRenderState) -> None:
    plan.extend([
        "### Organism Overview",
        "",
        f"- AI-Kontext-Organe: {len(state.organism_ai_ctx)} Datei(en) (`ai-context`)",
        f"- Contracts: {len(state.organism_contracts)} Datei(en) (category = `contract`)",
        f"- Pipelines (CI/CD): {len(state.organism_pipelines)} Datei(en) (Tag `ci`)",
        f"- Fleet-/WGX-Profile: {len(state.organism_wgx_profiles)} Datei(en) (Tag `wgx-profile`)",
        "",
    ])


def _render_report_plan(state: _ReportRenderState) -> str:
    plan = [
        "## Plan",
        "",
        f"- **Total Files:** {len(state.files)} (Text: {len(state.text_files)})",
        f"- **Total Size:** {human_size(state.total_size)}",
        f"- **Included Content:** {state.emission.emitted_files} files (full)",
    ]
    if state.text_files:
        plan.append(
            f"- **Coverage:** {state.emission.emitted_files}/{len(state.text_files)} Dateien mit vollem Inhalt"
        )
    plan.append("")
    _append_plan_delta(plan, state)
    _append_plan_repo_snapshots(plan, state)
    _append_plan_hotspots_and_folders(plan, state)
    _append_plan_organism_overview(plan, state)
    return "\n".join(plan) + "\n"


def _render_health_analysis(state: _ReportRenderState) -> Optional[str]:
    if not (state.extras.health and state.health_collector):
        return None
    return state.health_collector.render_markdown() or None


def _render_delta_analysis(state: _ReportRenderState) -> Optional[str]:
    if not (state.extras.delta_reports and state.delta_meta):
        return None
    try:
        return _render_delta_block(state.delta_meta) or None
    except Exception as exc:
        return f"\n<!-- delta-error: {exc} -->\n"


def _render_fleet_analysis(state: _ReportRenderState) -> Optional[str]:
    if not state.extras.fleet_panorama:
        return None
    return _render_fleet_panorama(state.sources, state.files) or None


def _append_organism_detail(
    lines: List[str], title: str, files: List[FileInfo], empty_message: str
) -> None:
    lines.append(f"### {title}")
    if files:
        lines.extend(f"- `{file_info.rel_path}`" for file_info in files)
    else:
        lines.append(empty_message)
    lines.append("")


def _render_organism_analysis(state: _ReportRenderState) -> Optional[str]:
    if not (state.extras.organism_index and len(state.roots) == 1):
        return None
    repo_name = next(iter(state.roots))
    lines = [
        "<!-- @organism-index:start -->",
        "## 🧬 Organism Index",
        "",
        f"**Repo:** `{repo_name}`",
        f"**Rolle:** {infer_repo_role(repo_name, state.files)}",
        "",
        "**Organ-Status:**",
        f"- AI-Kontext: {len(state.organism_ai_ctx)} Datei(en)",
        f"- Verträge (Contracts): {len(state.organism_contracts)} Datei(en)",
        f"- Pipelines (CI/CD): {len(state.organism_pipelines)} Workflow(s)",
        f"- WGX / Fleet-Profile: {len(state.organism_wgx_profiles)} Profil(e)",
        "",
    ]
    details = (
        ("AI-Kontext", state.organism_ai_ctx, "_Keine AI-Kontext-Dateien gefunden._"),
        ("Verträge (Contracts)", state.organism_contracts, "_Keine Contract-Dateien gefunden._"),
        ("Pipelines (CI/CD)", state.organism_pipelines, "_Keine CI/CD-Workflows gefunden._"),
        ("WGX / Fleet-Profile", state.organism_wgx_profiles, "_Kein WGX-/Fleet-Profil gefunden._"),
    )
    for title, files, empty_message in details:
        _append_organism_detail(lines, title, files, empty_message)
    lines.extend(["<!-- @organism-index:end -->", ""])
    return "\n".join(lines)


def _render_heatmap_analysis(state: _ReportRenderState) -> Optional[str]:
    if not state.extras.heatmap:
        return None
    return HeatmapCollector(state.files).render_markdown() or None


def _render_augment_analysis(state: _ReportRenderState) -> Optional[str]:
    if not state.extras.augment_sidecar:
        return None
    return _render_augment_block(
        state.sources, meta_density=state.effective_meta_density
    ) or None


def _iter_report_analysis_blocks(state: _ReportRenderState) -> Iterator[str]:
    renderers = (
        _render_health_analysis,
        _render_delta_analysis,
        _render_fleet_analysis,
        _render_organism_analysis,
        _render_heatmap_analysis,
        _render_augment_analysis,
    )
    for renderer in renderers:
        block = renderer(state)
        if block:
            yield block


def _render_report_structure(state: _ReportRenderState) -> Optional[str]:
    if state.level == "machine-lean":
        return None
    structure = [
        '<!-- zone:begin type="structure" id="structure" -->',
        "## 📁 Structure",
        "",
        build_tree(state.files),
        "",
        '<!-- zone:end type="structure" id="structure" -->',
    ]
    return "\n".join(structure) + "\n"


def _index_files_by_category(files: List[FileInfo]) -> Dict[str, List[FileInfo]]:
    categories = ("source", "doc", "config", "contract", "test")
    grouped: Dict[str, List[FileInfo]] = {category: [] for category in categories}
    for file_info in files:
        if file_info.category in grouped:
            grouped[file_info.category].append(file_info)
    return {category: grouped[category] for category in categories if grouped[category]}


def _append_index_file_section(
    lines: List[str], token: str, title: str, files: List[FileInfo], nav: NavStyle
) -> None:
    lines.extend(_heading_block(2, token, title, nav=nav))
    lines.extend(f"- [`{file_info.rel_path}`](#{file_info.anchor})" for file_info in files)
    lines.append("")


def _append_full_report_index(lines: List[str], state: _ReportRenderState) -> None:
    category_files = _index_files_by_category(state.files)
    ci_files = [file_info for file_info in state.files if "ci" in (file_info.tags or [])]
    wgx_files = [
        file_info
        for file_info in state.files
        if "wgx-profile" in (file_info.tags or [])
    ]
    lines.extend(
        f"- [{category.capitalize()}](#cat-{_slug_token(category)})"
        for category in category_files
    )
    if ci_files:
        lines.append("- [CI Pipelines](#tag-ci)")
    if wgx_files:
        lines.append("- [WGX Profiles](#tag-wgx-profile)")
    lines.append("")
    for category, files in category_files.items():
        _append_index_file_section(
            lines,
            f"cat-{_slug_token(category)}",
            f"Category: {category}",
            files,
            state.nav,
        )
    if ci_files:
        _append_index_file_section(lines, "tag-ci", "Tag: ci", ci_files, state.nav)
    if wgx_files:
        _append_index_file_section(
            lines, "tag-wgx-profile", "Tag: wgx-profile", wgx_files, state.nav
        )


def _render_report_index(state: _ReportRenderState) -> str:
    lines = ['<!-- zone:begin type="index" id="index" -->']
    lines.extend(_heading_block(2, "index", "🧭 Index", nav=state.nav))
    if state.effective_meta_density == "min":
        lines.extend(["_Index reduced (meta=min)_", ""])
    else:
        _append_full_report_index(lines, state)
    lines.append('<!-- zone:end type="index" id="index" -->')
    return "\n".join(lines) + "\n"


def _manifest_row(file_info: FileInfo, status: str) -> str:
    tags = ", ".join(file_info.tags) if file_info.tags else "-"
    roles = ", ".join(file_info.roles) if file_info.roles else "-"
    included = f"{status} (noise)" if is_noise_file(file_info) else status
    stable_anchor = _stable_file_id(file_info).replace("FILE:", "file-")
    path = f"[`{file_info.rel_path}`](#{stable_anchor})"
    return (
        f"| {path} | `{file_info.category}` | {tags} | {roles} | - | "
        f"{human_size(file_info.size)} | `{included}` | `{file_info.md5}` |"
    )


def _append_manifest_root(lines: List[str], state: _ReportRenderState, root: str) -> None:
    root_files = state.files_by_root[root]
    stats = state.repo_stats.get(root, {})
    lines.extend(
        _heading_block(3, f"manifest-{_slug_token(root)}", f"Repo `{root}`", nav=state.nav)
    )
    lines.append(f"- Rolle: {infer_repo_role(root, root_files)}")
    if stats:
        lines.append(
            f"- Umfang: {stats.get('total', 0)} Dateien "
            f"({stats.get('text_files', 0)} Text), {human_size(stats.get('bytes', 0))}; "
            f"Inhalt: {stats.get('included', 0)} mit Content"
        )
    lines.extend([
        "",
        "| Path | Category | Tags | Role? | Depends? | Size | Included | MD5 |",
        "| --- | --- | --- | --- | --- | ---: | --- | --- |",
    ])
    lines.extend(
        _manifest_row(file_info, status)
        for file_info, status in state.processed_by_root.get(root, [])
    )
    lines.append("")


def _render_manifest_block(state: _ReportRenderState) -> str:
    lines = ['<!-- zone:begin type="manifest" id="manifest" -->']
    title = "🧾 Manifest (Code-Only)" if state.code_only else "🧾 Manifest"
    lines.extend(_heading_block(2, "manifest", title, nav=state.nav))
    roots = sorted(state.files_by_root)
    if roots:
        navigation = " · ".join(
            f"[{root}](#manifest-{_slug_token(root)})" for root in roots
        )
        lines.extend([f"**Repos im Merge:** {navigation}", ""])
    if state.code_only:
        lines.extend([
            "_Profil: CODE-ONLY – nur Source/Tests/Config/Contracts. Rollen-Shortcut: "
            "`entrypoint`=CLIs/Starts, `config`=zentral, `ci`=Workflows, `test`=Tests._",
            "",
        ])
    if not roots:
        lines.extend(["_Keine Dateien im Manifest._", ""])
        lines.append('<!-- zone:end type="manifest" id="manifest" -->')
        return "\n".join(lines) + "\n"
    for root in roots:
        _append_manifest_root(lines, state, root)
    lines.append('<!-- zone:end type="manifest" id="manifest" -->')
    return "\n".join(lines) + "\n"


def _render_consistency_block(files: List[FileInfo]) -> Optional[str]:
    warnings = check_fleet_consistency(files)
    if not warnings:
        return None
    return "\n".join(["## Fleet Consistency", "", *warnings, ""]) + "\n"


def _iter_report_manifest_blocks(state: _ReportRenderState) -> Iterator[str]:
    yield _render_manifest_block(state)
    consistency = _render_consistency_block(state.files)
    if consistency:
        yield consistency


def _visible_content_roots(processed_files: List[Tuple[FileInfo, str]]) -> Set[str]:
    return {
        file_info.root_label
        for file_info, status in processed_files
        if status in ("full", "truncated")
    }


def _render_content_header(state: _ReportRenderState) -> str:
    lines = ["## 📄 Content", ""]
    visible_roots = _visible_content_roots(state.processed_files)
    if visible_roots:
        navigation = " · ".join(
            f"[{root}](#repo-{_slug_token(root)})" for root in sorted(visible_roots)
        )
        lines.extend([f"**Repos im Merge:** {navigation}", ""])
    return "\n".join(lines)


def _append_content_summary(
    block: List[str], file_info: FileInfo, status: str, meta_density: str
) -> None:
    if meta_density == "min":
        return
    block.append(f"- Category: {file_info.category}")
    block.append(f"- Tags: {', '.join(file_info.tags)}" if file_info.tags else "- Tags: -")
    block.extend([
        f"- Size: {human_size(file_info.size)}",
        f"- Included: {status}",
    ])
    if meta_density == "full":
        block.append(f"- MD5: {file_info.md5}")


def _show_file_meta(status: str, meta_density: str) -> bool:
    return meta_density == "full" or status != "full"


def _encode_machine_marker(payload: Dict[str, Any]) -> str:
    """Return canonical single-line Base64url JSON without padding."""
    raw = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _append_content_file_meta(
    block: List[str], file_info: FileInfo, status: str, content: str
) -> None:
    payload: Dict[str, Any] = {
        "included": status,
        "lines": len(content.splitlines()),
        "path": str(file_info.rel_path),
        "repo": file_info.root_label,
    }
    if getattr(file_info, "inclusion_reason", "normal") != "normal":
        payload["inclusion_reason"] = file_info.inclusion_reason
    block.append(f'<!-- file_meta meta="{_encode_machine_marker(payload)}" -->')


def _html_attr_escape(value: str) -> str:
    """Escape a string for safe use inside an HTML attribute value.

    Prevents injection of quotes, ``-->`` (HTML comment close), and
    ALL control characters (U+0000–U+001F including Tab/CR/LF, U+007F).
    All controls are numeric-escaped to keep the output single-line and
    safe in HTML comment attributes.
    """
    result = (
        value.replace("&", "&amp;")
        .replace('"', "&quot;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace("'", "&#39;")
    )
    result = re.sub(r"[\x00-\x1f\x7f]", lambda m: f"&#{ord(m.group()):d};", result)
    return result


def _content_fence(content: str) -> str:
    ticks = re.findall(r"`{3,}", content) if "```" in content else []
    return "`" * max(3, (max(map(len, ticks)) + 1) if ticks else 3)


def _render_content_file_block(
    state: _ReportRenderState, file_info: FileInfo, status: str
) -> str:
    content, truncated, _truncation_message = read_smart_content(
        file_info, state.max_file_bytes
    )
    if state.redactor:
        content, _ = state.redactor.redact(content)
    encoded = content.encode("utf-8")
    content_sha256 = hashlib.sha256(encoded).hexdigest()
    file_id = _stable_file_id(file_info)
    human_stable_id = file_id.replace("FILE:", "file-")
    safe_path = _html_attr_escape(str(file_info.rel_path))
    start_meta = _encode_machine_marker({
        "content_bytes": len(encoded),
        "content_sha256": content_sha256,
        "file_bytes": file_info.size,
        "path": str(file_info.rel_path),
        "repo": file_info.root_label,
        "truncated": truncated,
    })
    end_meta = _encode_machine_marker({
        "path": str(file_info.rel_path),
        "repo": file_info.root_label,
    })
    block = [
        "---",
        f'<!-- FILE_START path="{safe_path}" meta="{start_meta}" -->',
        f'<!-- file:id="{file_id}" path="{safe_path}" -->',
    ]
    if file_info.anchor_alias and file_info.anchor_alias != file_info.anchor:
        block.append(f'<a id="{file_info.anchor_alias}"></a>')
    block.extend(_heading_block(4, file_info.anchor, str(file_info.rel_path), nav=state.nav))
    block.append(f"**Path:** `{file_info.rel_path}`")
    _append_content_summary(block, file_info, status, state.effective_meta_density)
    if _show_file_meta(status, state.effective_meta_density):
        _append_content_file_meta(block, file_info, status, content)
    fence = _content_fence(content)
    language = lang_for(file_info.ext)
    block.extend([
        f'<!-- zone:begin type="code" lang="{language}" id="{file_id}" -->',
        "",
        f"{fence}{language}",
        content,
        fence,
        "",
        f'<!-- zone:end type="code" id="{file_id}" -->',
        f'<!-- FILE_END path="{safe_path}" meta="{end_meta}" -->',
        "[↑ Manifest](#manifest) · [↑ Index](#index)",
    ])
    return "\n".join(block) + "\n\n"


def _iter_report_content_blocks(state: _ReportRenderState) -> Iterator[str]:
    yield "<!-- START_OF_CONTENT -->\n"
    yield _render_content_header(state)
    current_root = None
    for file_info, status in state.processed_files:
        if status in ("omitted", "meta-only"):
            continue
        if file_info.root_label != current_root:
            repo_slug = _slug_token(file_info.root_label)
            yield "\n".join(
                _heading_block(
                    3, f"repo-{repo_slug}", file_info.root_label, nav=state.nav
                )
            ) + "\n"
            current_root = file_info.root_label
        yield _render_content_file_block(state, file_info, status)


def _normalize_report_files(
    files: List[FileInfo], path_filter: Optional[str], code_only: bool,
    ext_filter: Optional[List[str]] = None,
) -> List[FileInfo]:
    selected = (
        [file_info for file_info in files if path_filter in file_info.rel_path.as_posix()]
        if path_filter
        else list(files)
    )
    if ext_filter:
        selected = [fi for fi in selected if _file_matches_ext_filter(fi, ext_filter)]
    selected.sort(
        key=lambda file_info: (
            get_repo_sort_index(file_info.root_label),
            file_info.root_label.lower(),
            str(file_info.rel_path).lower(),
        )
    )
    if code_only:
        return [
            file_info
            for file_info in selected
            if file_info.category in DEBUG_CONFIG.code_only_categories
        ]
    return selected


@dataclass(frozen=True, slots=True)
class _RenderFileIdentity:
    """Render-local identity projection for a file. Does not mutate FileInfo."""
    file_id: str
    anchor: str
    anchor_alias: str
    roles: Tuple[str, ...]


def _build_render_identity_map(
    files: List[FileInfo],
) -> Dict[Tuple[str, Path], _RenderFileIdentity]:
    """Build a render-local identity map without mutating caller FileInfo objects.

    Anchor (file:id) uses SHA-256 for global uniqueness.
    Legacy alias is a human-readable slug derived from root+path; it is only
    emitted when it is globally unique across all files in the report.  Colliding
    aliases are suppressed (empty string) rather than disambiguated.
    """
    raw: Dict[Tuple[str, Path], _RenderFileIdentity] = {}
    slug_counts: Dict[str, int] = {}
    for fi in files:
        file_id = _stable_file_id(fi)
        human_id = file_id.replace("FILE:", "file-")
        slug_base = f"file-{_slug_token(fi.root_label)}-{_slug_token(str(fi.rel_path))}"
        slug_counts[slug_base] = slug_counts.get(slug_base, 0) + 1
        roles = tuple(compute_file_roles(fi))
        raw[(fi.root_label, fi.rel_path)] = _RenderFileIdentity(
            file_id=file_id,
            anchor=human_id,
            anchor_alias=slug_base,
            roles=roles,
        )
    # Suppress non-unique aliases.
    identity_map: Dict[Tuple[str, Path], _RenderFileIdentity] = {}
    for key, ident in raw.items():
        alias = ident.anchor_alias if slug_counts.get(ident.anchor_alias, 0) == 1 else ""
        identity_map[key] = _RenderFileIdentity(
            file_id=ident.file_id,
            anchor=ident.anchor,
            anchor_alias=alias,
            roles=ident.roles,
        )
    # Uniqueness check: all anchors must be globally unique
    all_anchors = [ident.anchor for ident in identity_map.values()]
    if len(all_anchors) != len(set(all_anchors)):
        dupes = [a for a in set(all_anchors) if all_anchors.count(a) > 1]
        raise AssertionError(f"non-unique anchors detected: {dupes[:5]}")
    return identity_map


def _assign_report_file_identity(file_info: FileInfo, identity: _RenderFileIdentity) -> None:
    """Populate anchor/alias/roles on a FileInfo from a pre-computed identity."""
    file_info.anchor = identity.anchor
    file_info.anchor_alias = identity.anchor_alias
    if file_info.roles is None:
        file_info.roles = list(identity.roles)


def _debug_report_classification(
    file_info: FileInfo,
    unknown_categories: Set[str],
    unknown_tags: Set[str],
) -> None:
    if file_info.category not in DEBUG_CONFIG.allowed_categories:
        unknown_categories.add(file_info.category)
    for tag in file_info.tags or []:
        if tag not in DEBUG_CONFIG.allowed_tags:
            unknown_tags.add(tag)


def _prepare_processed_files(
    files: List[FileInfo], level: str, max_file_bytes: int, debug: bool,
    identity_map: Optional[Dict[Tuple[str, Path], _RenderFileIdentity]] = None,
) -> List[Tuple[FileInfo, str]]:
    processed: List[Tuple[FileInfo, str]] = []
    unknown_categories: Set[str] = set()
    unknown_tags: Set[str] = set()
    for file_info in files:
        ident = identity_map.get((file_info.root_label, file_info.rel_path)) if identity_map else None
        if ident is not None:
            _assign_report_file_identity(file_info, ident)
        else:
            file_info.anchor = _stable_file_id(file_info).replace("FILE:", "file-")
            file_info.anchor_alias = file_info.anchor
            if file_info.roles is None:
                file_info.roles = compute_file_roles(file_info)
        if debug:
            _debug_report_classification(file_info, unknown_categories, unknown_tags)
        processed.append(
            (file_info, determine_inclusion_status(file_info, level, max_file_bytes))
        )
    if debug:
        print("DEBUG: total files:", len(files), file=sys.stderr)
        print("DEBUG: unknown categories:", unknown_categories, file=sys.stderr)
        print("DEBUG: unknown tags:", unknown_tags, file=sys.stderr)
        print(
            "DEBUG: files without anchors:",
            [file_info.rel_path for file_info in files if not hasattr(file_info, "anchor")],
            file=sys.stderr,
        )
    return processed


def _extract_report_repo_purpose(sources: List[Path]) -> str:
    purpose = ""
    try:
        if sources:
            purpose = extract_purpose(sources[0])
    except Exception as exc:
        sys.stderr.write(f"Warning: extract_purpose failed: {exc}\n")
    return purpose or "(none)"


def _report_folders_and_organs(
    files: List[FileInfo],
) -> Tuple[
    Set[str],
    Set[str],
    Set[str],
    List[FileInfo],
    List[FileInfo],
    List[FileInfo],
    List[FileInfo],
]:
    infra_folders: Set[str] = set()
    code_folders: Set[str] = set()
    doc_folders: Set[str] = set()
    ai_context: List[FileInfo] = []
    contracts: List[FileInfo] = []
    pipelines: List[FileInfo] = []
    wgx_profiles: List[FileInfo] = []
    for file_info in files:
        parts = file_info.rel_path.parts
        if ".github" in parts or ".wgx" in parts or "contracts" in parts:
            infra_folders.add(parts[0])
        if "src" in parts or "scripts" in parts:
            code_folders.add(parts[0])
        if "docs" in parts:
            doc_folders.add("docs")
        if file_info.category == "contract":
            contracts.append(file_info)
        if "ai-context" in (file_info.tags or []):
            ai_context.append(file_info)
        if "ci" in (file_info.tags or []):
            pipelines.append(file_info)
        if "wgx-profile" in (file_info.tags or []):
            wgx_profiles.append(file_info)
    return (
        infra_folders,
        code_folders,
        doc_folders,
        ai_context,
        contracts,
        pipelines,
        wgx_profiles,
    )


def _group_report_files(files: List[FileInfo]) -> Dict[str, List[FileInfo]]:
    grouped: Dict[str, List[FileInfo]] = {}
    for file_info in files:
        grouped.setdefault(file_info.root_label, []).append(file_info)
    return grouped


def _group_processed_report_files(
    processed_files: List[Tuple[FileInfo, str]],
) -> Dict[str, List[Tuple[FileInfo, str]]]:
    grouped: Dict[str, List[Tuple[FileInfo, str]]] = {}
    for file_info, status in processed_files:
        grouped.setdefault(file_info.root_label, []).append((file_info, status))
    return grouped


def _included_report_files_by_root(
    processed_files: List[Tuple[FileInfo, str]],
) -> Dict[str, int]:
    included: Dict[str, int] = {}
    for file_info, status in processed_files:
        if status in ("full", "truncated"):
            included[file_info.root_label] = included.get(file_info.root_label, 0) + 1
    return included


def _report_repo_stats(
    files_by_root: Dict[str, List[FileInfo]], included_by_root: Dict[str, int]
) -> Dict[str, Dict[str, Any]]:
    return {
        root: summarize_repo(root_files, included_by_root.get(root, 0))
        for root, root_files in files_by_root.items()
    }


def _report_health_collector(
    extras: ExtrasConfig,
    sources: List[Path],
    files_by_root: Dict[str, List[FileInfo]],
) -> Optional[HealthCollector]:
    if not extras.health:
        return None
    derived_hub = sources[0].parent if sources else None
    collector = HealthCollector(hub_path=derived_hub)
    for root in sorted(files_by_root):
        collector.analyze_repo(root, files_by_root[root])
    return collector


def _collect_structured_warnings(
    path_filter: Optional[str],
    ext_filter: Optional[List[str]],
    plan_only: bool,
    level: str,
) -> Tuple[Dict[str, Any], ...]:
    warnings: List[Dict[str, Any]] = []
    if path_filter or ext_filter:
        warnings.append({
            "code": "scope_filter_active",
            "message": "Filters are active; negative absence claims are not supported.",
            "detail": None,
        })
    if plan_only:
        warnings.append({
            "code": "plan_only_mode",
            "message": "Plan-only mode: no file content is emitted.",
            "detail": None,
        })
    if level != "max":
        warnings.append({
            "code": "non_max_level",
            "message": f"Level '{level}' may omit low-priority files.",
            "detail": None,
        })
    return tuple(warnings)


def _prepare_report_state(
    files: List[FileInfo],
    level: str,
    max_file_bytes: int,
    sources: List[Path],
    plan_only: bool,
    code_only: bool,
    debug: bool,
    path_filter: Optional[str],
    ext_filter: Optional[List[str]],
    extras: Optional[ExtrasConfig],
    delta_meta: Optional[Dict[str, Any]],
    artifact_refs: Optional[Dict[str, str]],
    meta_density: str,
    meta_none: bool,
    redact_secrets: bool,
) -> _ReportRenderState:
    effective_extras = extras if extras is not None else ExtrasConfig.none()
    if debug:
        print("[repoground] merge.py loaded from:", __file__, file=sys.stderr)
    ext_filter = _normalize_ext_filter(ext_filter)
    selected_files = _normalize_report_files(files, path_filter, code_only, ext_filter)
    # Render-local copies: anchor/alias/roles are written to copies only,
    # leaving caller FileInfo objects completely untouched.
    render_files = [_copy_file_info(fi) for fi in selected_files]
    identity_map = _build_render_identity_map(render_files)
    processed_files = _prepare_processed_files(
        render_files, level, max_file_bytes, debug, identity_map
    )
    text_files = [file_info for file_info in render_files if file_info.is_text]
    included_count = sum(
        1 for _file_info, status in processed_files if status in ("full", "truncated")
    )
    processed_by_root = _group_processed_report_files(processed_files)
    included_by_root = _included_report_files_by_root(processed_files)
    emitted_by_root = (
        {root: 0 for root in included_by_root}
        if plan_only
        else dict(included_by_root)
    )
    emission = _ReportEmission(
        selected_files=len(render_files),
        selected_text_files=len(text_files),
        includable_files=included_count,
        emitted_files=0 if plan_only else included_count,
        metadata_only_files=sum(
            1 for _, status in processed_files if status == "meta-only"
        ),
        includable_by_root=tuple(sorted(included_by_root.items())),
        emitted_by_root=tuple(sorted(emitted_by_root.items())),
    )
    files_by_root = _group_report_files(render_files)
    (
        infra_folders,
        code_folders,
        doc_folders,
        organism_ai_ctx,
        organism_contracts,
        organism_pipelines,
        organism_wgx_profiles,
    ) = _report_folders_and_organs(render_files)
    return _ReportRenderState(
        files=render_files,
        level=level,
        max_file_bytes=max_file_bytes,
        sources=sources,
        plan_only=plan_only,
        code_only=code_only,
        debug=debug,
        path_filter=path_filter,
        ext_filter=ext_filter,
        extras=effective_extras,
        delta_meta=delta_meta,
        artifact_refs=artifact_refs,
        requested_meta_density=meta_density,
        effective_meta_density=_resolve_effective_meta_density(
            meta_density, path_filter, ext_filter, meta_none
        ),
        meta_none=meta_none,
        redactor=Redactor() if redact_secrets else None,
        nav=NavStyle(emit_search_markers=False),
        now=clock.now_utc(),
        processed_files=processed_files,
        processed_by_root=processed_by_root,
        roots={file_info.root_label for file_info in render_files},
        total_size=sum(file_info.size for file_info in render_files),
        text_files=text_files,
        emission=emission,
        ep_metrics=_plan_only_epistemic_metrics(render_files, processed_files) if plan_only else compute_epistemic_metrics(render_files, processed_files),
        declared_purpose=PROFILE_USECASE.get(level, "(none)"),
        repo_purpose=_extract_report_repo_purpose(sources),
        infra_folders=infra_folders,
        code_folders=code_folders,
        doc_folders=doc_folders,
        organism_ai_ctx=organism_ai_ctx,
        organism_contracts=organism_contracts,
        organism_pipelines=organism_pipelines,
        organism_wgx_profiles=organism_wgx_profiles,
        files_by_root=files_by_root,
        repo_stats=_report_repo_stats(files_by_root, emission.includable_root_counts()),
        health_collector=_report_health_collector(
            effective_extras, sources, files_by_root
        ),
        structured_warnings=_collect_structured_warnings(
            path_filter, ext_filter, plan_only, level
        ),
    )


def iter_report_blocks(
    files: List[FileInfo],
    level: str,
    max_file_bytes: int,
    sources: List[Path],
    plan_only: bool,
    code_only: bool = False,
    debug: bool = False,
    path_filter: Optional[str] = None,
    ext_filter: Optional[List[str]] = None,
    extras: Optional[ExtrasConfig] = None,
    delta_meta: Optional[Dict[str, Any]] = None,
    artifact_refs: Optional[Dict[str, str]] = None,
    meta_density: str = "auto",
    meta_none: bool = False,
    redact_secrets: bool = False,
) -> Iterator[str]:
    state = _prepare_report_state(
        files,
        level,
        max_file_bytes,
        sources,
        plan_only,
        code_only,
        debug,
        path_filter,
        ext_filter,
        extras,
        delta_meta,
        artifact_refs,
        meta_density,
        meta_none,
        redact_secrets,
    )
    yield _render_report_header(state)
    yield _render_report_plan(state)
    yield from _iter_report_analysis_blocks(state)
    if state.plan_only:
        return
    structure_block = _render_report_structure(state)
    if structure_block is not None:
        yield structure_block
    yield _render_report_index(state)
    yield from _iter_report_manifest_blocks(state)
    yield from _iter_report_content_blocks(state)


def generate_report_content(
    files: List[FileInfo],
    level: str,
    max_file_bytes: int,
    sources: List[Path],
    plan_only: bool,
    code_only: bool = False,
    debug: bool = False,
    path_filter: Optional[str] = None,
    ext_filter: Optional[List[str]] = None,
    extras: Optional[ExtrasConfig] = None,
    delta_meta: Optional[Dict[str, Any]] = None,
    artifact_refs: Optional[Dict[str, str]] = None,
    meta_density: str = "auto",
    meta_none: bool = False,
    redact_secrets: bool = False,
) -> str:
    report = "".join(
        iter_report_blocks(
            files,
            level,
            max_file_bytes,
            sources,
            plan_only,
            code_only,
            debug,
            path_filter,
            ext_filter,
            extras,
            delta_meta,
            artifact_refs,
            meta_density=meta_density,
            meta_none=meta_none,
            redact_secrets=redact_secrets,
        )
    )
    if plan_only:
        return "<!-- MODE:PLAN_ONLY -->\n" + report

    # Use new Validator
    validator = ReportValidator(plan_only=plan_only, code_only=code_only, machine_lean=(level=="machine-lean"))
    validator.validate_full(report)

    return report

def extract_retrieval_metadata(content: str, lang: str) -> Dict[str, Any]:
    meta = {}
    # Shebang
    if content.startswith("#!"):
        meta["shebang"] = content.splitlines()[0].strip()

    # Estimated tokens (rough heuristic)
    meta["estimated_tokens"] = len(content) // 4

    # Simple symbol/import extraction (heuristic)
    if lang == "python":
        imports = re.findall(r"^(?:from|import) [\w.]+", content, re.MULTILINE)
        meta["imports"] = list(set(imports))[:20]  # Limit

        # Top level def/class
        defs = re.findall(r"^def (\w+)", content, re.MULTILINE)
        classes = re.findall(r"^class (\w+)", content, re.MULTILINE)
        meta["top_level_symbols"] = sorted(defs + classes)[:50]

    elif lang in ("javascript", "typescript"):
        imports = re.findall(r"import .* from .*", content, re.MULTILINE)
        meta["imports"] = list(set(imports))[:20]

    # Docker
    if lang == "dockerfile":
        from_imgs = re.findall(r"^FROM\s+(\S+)", content, re.MULTILINE | re.IGNORECASE)
        if from_imgs:
            meta["docker_usage"] = {"base_images": from_imgs}

    return meta


# Concepts are heuristic keyword hints; may include false positives.
MAX_CONCEPTS_PER_FILE = 6

_SOURCE_AUTHORITY_CURRENT_STATE_GAPS = [
    "current_state",
    "current_architecture",
    "current_service_necessity",
    "preferred_access_path",
]
_SOURCE_AUTHORITY_UNCLASSIFIED_GAPS = ["current_state_without_fresh_verification"]
_MAX_FRONTMATTER_BYTES = 64 * 1024
# Bounds for the pre-construction YAML check, derived from the byte cap above.
# Dense flow syntax emits about one token per input byte, so half the byte cap is
# a deliberately conservative token ceiling: ordinary metadata headers stay
# orders of magnitude below it, while token-dense payloads are refused.  Flow
# indicators cost a single byte per nesting level, so the byte cap alone would
# still admit pathological depth in what must be a shallow header.
_MAX_FRONTMATTER_YAML_TOKENS = _MAX_FRONTMATTER_BYTES // 2
_MAX_FRONTMATTER_YAML_DEPTH = 32
_SOURCE_AUTHORITY_LIFECYCLE_FIELDS = (
    "status",
    "canonicality",
    "role",
    "temporal_scope",
    "observed_at",
    "last_reviewed",
)
_YAML_MERGE_KEY = "<<"
if yaml is not None:
    _YAML_COLLECTION_START_TOKENS = (
        yaml.BlockMappingStartToken,
        yaml.BlockSequenceStartToken,
        yaml.FlowMappingStartToken,
        yaml.FlowSequenceStartToken,
    )
    _YAML_COLLECTION_END_TOKENS = (
        yaml.BlockEndToken,
        yaml.FlowMappingEndToken,
        yaml.FlowSequenceEndToken,
    )
else:  # pragma: no cover - PyYAML is optional
    _YAML_COLLECTION_START_TOKENS = ()
    _YAML_COLLECTION_END_TOKENS = ()


def _is_frontmatter_delimiter(line: str) -> bool:
    """Accept a column-zero YAML fence with only trailing horizontal whitespace."""
    return line.rstrip("\r\n").rstrip(" \t") == "---"


def _frontmatter_scalar(value: Any) -> Optional[str]:
    """Normalize one frontmatter scalar without leaking arbitrary YAML structures."""
    if value is None:
        return None
    if isinstance(value, str):
        normalized = value.strip()
        return normalized or None
    if isinstance(value, (bool, int, float)):
        return str(value)
    isoformat = getattr(value, "isoformat", None)
    if callable(isoformat):
        try:
            return str(isoformat())
        except (TypeError, ValueError):
            return None
    return None


def _frontmatter_lifecycle_key_scan_state(
    token: Any,
    *,
    depth: int,
    pending_top_level_key: bool,
    seen_lifecycle_keys: set[str],
) -> tuple[bool, bool]:
    """Track top-level lifecycle keys without constructing YAML nodes."""
    if isinstance(token, yaml.KeyToken):
        return depth == 1, False
    if not pending_top_level_key:
        return False, False
    if isinstance(token, yaml.ScalarToken):
        key = token.value
        if key not in _SOURCE_AUTHORITY_LIFECYCLE_FIELDS:
            return False, False
        duplicate = key in seen_lifecycle_keys
        seen_lifecycle_keys.add(key)
        return False, duplicate
    if isinstance(token, (*_YAML_COLLECTION_START_TOKENS, yaml.ValueToken)):
        return False, False
    return True, False


def _frontmatter_yaml_is_constructible(text: str) -> bool:
    """Reject alias expansion and unbounded structure before any node is built.

    ``yaml.scan`` is lexical only: it never resolves an alias, applies a merge key
    or constructs a node, so this stays bounded by the frontmatter byte cap while
    ``yaml.safe_load`` on the same text would not be.  Anchors are refused
    together with aliases because frontmatter metadata has no use for either.
    """
    tokens = 0
    depth = 0
    seen_lifecycle_keys: set[str] = set()
    pending_top_level_key = False
    try:
        for token in yaml.scan(text, Loader=yaml.SafeLoader):
            tokens += 1
            if tokens > _MAX_FRONTMATTER_YAML_TOKENS:
                return False
            if isinstance(token, (yaml.AliasToken, yaml.AnchorToken)):
                return False
            if isinstance(token, yaml.ScalarToken) and token.value == _YAML_MERGE_KEY:
                return False
            pending_top_level_key, duplicate_lifecycle_key = (
                _frontmatter_lifecycle_key_scan_state(
                    token,
                    depth=depth,
                    pending_top_level_key=pending_top_level_key,
                    seen_lifecycle_keys=seen_lifecycle_keys,
                )
            )
            if duplicate_lifecycle_key:
                return False
            if isinstance(token, _YAML_COLLECTION_START_TOKENS):
                depth += 1
                if depth > _MAX_FRONTMATTER_YAML_DEPTH:
                    return False
            elif isinstance(token, _YAML_COLLECTION_END_TOKENS):
                depth -= 1
    except Exception:
        return False
    return True


def _parse_source_frontmatter(content: str) -> Optional[Dict[str, Any]]:
    """Return bounded Markdown frontmatter, or None when it is unavailable/invalid."""
    if yaml is None or not content.startswith("---"):
        return None

    lines = content.splitlines(keepends=True)
    if not lines or not _is_frontmatter_delimiter(lines[0]):
        return None

    consumed_bytes = len(lines[0].encode("utf-8"))
    for idx, line in enumerate(lines[1:], start=1):
        consumed_bytes += len(line.encode("utf-8"))
        if consumed_bytes > _MAX_FRONTMATTER_BYTES:
            return None
        if not _is_frontmatter_delimiter(line):
            continue
        body = "".join(lines[1:idx])
        try:
            ensure_pyyaml_collections_abc_compat()
            if not _frontmatter_yaml_is_constructible(body):
                return None
            parsed = yaml.safe_load(body)
        except Exception:
            return None
        return parsed if isinstance(parsed, dict) else None
    return None


def _source_authority_from_frontmatter(parsed: Dict[str, Any]) -> Dict[str, Any]:
    """Translate frontmatter into an applicability boundary for retrieval."""
    metadata: Dict[str, Any] = {
        "classification": "current_candidate",
        "frontmatter_present": True,
        "establishes_current_state": None,
        "does_not_establish": list(_SOURCE_AUTHORITY_UNCLASSIFIED_GAPS),
    }
    for key in _SOURCE_AUTHORITY_LIFECYCLE_FIELDS:
        value = _frontmatter_scalar(parsed.get(key))
        if value is not None:
            metadata[key] = value

    classification = source_authority_classification_from_lifecycle(metadata)
    metadata["classification"] = classification
    if classification == "current_candidate":
        return metadata

    metadata["establishes_current_state"] = False
    metadata["does_not_establish"] = list(_SOURCE_AUTHORITY_CURRENT_STATE_GAPS)
    return metadata


def _source_authority_metadata(file_path: str, content: str) -> Dict[str, Any]:
    """Classify source lifecycle without turning repository text into runtime truth."""
    default = {
        "classification": "unclassified",
        "frontmatter_present": False,
        "establishes_current_state": None,
        "does_not_establish": list(_SOURCE_AUTHORITY_UNCLASSIFIED_GAPS),
    }
    if Path(file_path).suffix.lower() not in {".md", ".mdx", ".markdown"}:
        return default
    parsed = _parse_source_frontmatter(content)
    if parsed is None:
        return default
    return source_authority_projection(_source_authority_from_frontmatter(parsed))


def _redact_source_authority_metadata(
    metadata: Dict[str, Any], redactor: Redactor
) -> Dict[str, Any]:
    """Redact copied frontmatter scalars without changing lifecycle classification."""
    redacted = dict(metadata)
    for key, value in metadata.items():
        if isinstance(value, str):
            redacted[key] = redactor.redact(value)[0]
        elif isinstance(value, list):
            redacted[key] = [
                redactor.redact(item)[0] if isinstance(item, str) else item
                for item in value
            ]
    return source_authority_projection(redacted)


def get_semantic_metadata_path_only(file_path: str) -> Dict[str, Any]:
    """
    Derives deterministic semantic metadata from file structure only (no content reading).
    Optimized for architecture summary generation.
    """
    p = Path(file_path)
    parts = p.parts

    # 1. Section (Filename without extension)
    section = p.stem

    # 2. Layer (Path based)
    layer = "unknown"
    # Prioritize specific folders
    if "core" in parts:
        layer = "core"
    elif "tests" in parts or "test" in parts:
        layer = "test"
    elif "cli" in parts:
        layer = "cli"
    elif "docs" in parts:
        layer = "docs"
    elif "scripts" in parts:
        layer = "infra"

    # 3. Artifact Type (Extension based)
    ext = p.suffix.lower()
    artifact_type = "other"
    if ext == ".py":
        artifact_type = "code"
    elif ext == ".json":
        artifact_type = "data"
    elif ext in (".md", ".txt", ".rst"):
        artifact_type = "documentation"
    elif ext in (".sh", ".bash", ".zsh"):
        artifact_type = "script"

    return {
        "section": section,
        "layer": layer,
        "artifact_type": artifact_type,
    }


def get_semantic_metadata(file_path: str, content: str) -> Dict[str, Any]:
    """
    Derives deterministic semantic metadata from file structure and content.
    """
    # Reuse path-only logic
    base_meta = get_semantic_metadata_path_only(file_path)

    # 4. Concepts (Keyword based, lightweight)
    concepts = []
    content_lower = content.lower()

    # Heuristic mapping: simple substring matching (not a tokenizer).
    # This is a lightweight way to tag concepts without full parsing.
    mapping = {
        "sha256": "hashing",
        "error": "error_policy",
        "bundle": "bundling",
        "merge": "merge_logic",
        "extract": "extraction",
        "policy": "policy",
    }

    for keyword, concept in mapping.items():
        if keyword in content_lower:
            concepts.append(concept)
            if len(concepts) >= MAX_CONCEPTS_PER_FILE:
                break

    base_meta["concepts"] = concepts
    return base_meta


def generate_architecture_summary(files: List[FileInfo]) -> str:
    """
    Generates a high-level architecture snapshot based on file metadata.
    """
    layer_counts = {}
    core_modules = set()
    test_files = []

    for fi in files:
        meta = get_semantic_metadata_path_only(fi.rel_path.as_posix())
        layer = meta["layer"]
        section = meta["section"]

        layer_counts[layer] = layer_counts.get(layer, 0) + 1

        if layer == "core":
            core_modules.add(section)
        elif layer == "test":
            test_files.append(fi.rel_path.as_posix())

    lines = []
    # Sentinel Header for Machine Readability
    lines.append("<!-- ARTIFACT:architecture_summary CONTRACT:architecture-summary VERSION:v1 -->")
    lines.append("# RepoGround Architecture Snapshot")
    lines.append("")

    lines.append("## LAYER_DISTRIBUTION")
    for layer, count in sorted(layer_counts.items(), key=lambda x: x[1], reverse=True):
        lines.append(f"{layer}: {count}")
    lines.append("")

    lines.append("## KEY_MODULES")
    if core_modules:
        for mod in sorted(core_modules):
            lines.append(f"- {mod}")
    else:
        lines.append("_No core modules detected._")
    lines.append("")

    lines.append("## TEST_COVERAGE_MAP")
    lines.append(f"total_test_files: {len(test_files)}")
    # Summarize test coverage by parent directory to keep the map compact.
    test_dirs = {}
    for tf in test_files:
        p = Path(tf).parent.as_posix()
        test_dirs[p] = test_dirs.get(p, 0) + 1

    for d, c in sorted(test_dirs.items()):
        unit = "test" if c == 1 else "tests"
        lines.append(f"{d}/: {c} {unit}")

    lines.append("")
    return "\n".join(lines)

def generate_json_sidecar(
    files: List[FileInfo],
    level: str,
    max_file_bytes: int,
    sources: List[Path],
    plan_only: bool,
    code_only: bool = False,
    path_filter: Optional[str] = None,
    ext_filter: Optional[List[str]] = None,
    total_size: int = 0,
    delta_meta: Optional[Dict[str, Any]] = None,
    requested_flags: Optional[Dict[str, bool]] = None,
    requested_meta_density: str = "auto",
    meta_none: bool = False,
    generator_info: Optional[Dict[str, Any]] = None,
    output_mode: str = "dual",
    redact_secrets: bool = False,
    split_size_bytes: int = 0,
    include_hidden: bool = True,
) -> Dict[str, Any]:
    """
    Generate a JSON sidecar structure for machine consumption.
    Contains meta, files array, and minimal verification guards.
    """
    now = clock.now_utc()
    requested_flags = requested_flags or {"plan_only": plan_only, "code_only": code_only, "meta_none": meta_none}
    ext_filter = _normalize_ext_filter(ext_filter)
    plan_only, code_only, meta_none, normalized_requested = _normalize_mode_flags(
        requested_flags.get("plan_only", False),
        requested_flags.get("code_only", False),
        requested_flags.get("meta_none", False),
    )
    render_mode = _effective_render_mode(plan_only, code_only, meta_none)

    requested_flags = {
        "plan_only": bool(normalized_requested["plan_only"]),
        "code_only": bool(normalized_requested["code_only"]),
        "meta_none": bool(normalized_requested["meta_none"]),
    }

    if code_only:
        files = [fi for fi in files if fi.category in DEBUG_CONFIG.code_only_categories]

    scope_desc = describe_scope(files)

    total_size = sum(fi.size for fi in files)

    processed = []
    text_files = [f for f in files if f.is_text]
    for fi in files:
        status = determine_inclusion_status(fi, level, max_file_bytes)
        processed.append((fi, status))

    # Calculate metrics early (Single Source of Truth)
    ep_metrics = compute_epistemic_metrics(files, processed)

    # Extract values for legacy/existing fields
    included_count = ep_metrics["counts"]["full"] + ep_metrics["counts"]["snippet"]
    text_files_count = ep_metrics["counts"]["text_total"]

    coverage_pct = 0.0
    if text_files_count > 0:
        coverage_pct = round((ep_metrics["counts"]["text_contact"] / text_files_count) * 100, 1)

    # Resolve Effective Meta Density (Consistency Fix)
    effective_meta_density = _resolve_effective_meta_density(
        requested_meta_density, path_filter, ext_filter, meta_none
    )

    # Determine features based on output mode and enabled logic
    active_features = []
    if output_mode in ("retrieval", "dual"):
        active_features.append("semantic_chunk_fields")
    if output_mode in ("archive", "dual"):
        active_features.append("architecture_summary")

    # Build meta block (agent-first contract)
    meta = {
        "contract": AGENT_CONTRACT_NAME,
        "contract_version": AGENT_CONTRACT_VERSION,
        "dump_index_contract": {
            "name": "dump-index",
            "version": "v1"
        },
        # keep existing useful fields for compatibility/traceability
        "spec_version": SPEC_VERSION,
        "generator": generator_info or {"name": "repoground", "platform": "unknown"},
        "features": sorted(active_features),
        "profile": level,
        "output_mode": output_mode,
        "include_hidden": include_hidden,
        "redact_secrets": redact_secrets,
        "split_size_bytes": split_size_bytes,
        "max_bytes": max_file_bytes,
        "schema_ids": [AGENT_CONTRACT_NAME, "dump-index"],
        "generated_at": now.strftime('%Y-%m-%dT%H:%M:%SZ'),
        **({"mode": "none", "warning": "interpretation_disabled"} if meta_none else {}),
        "plan_only": plan_only,
        "code_only": code_only,
        "requested_flags": {
            "plan_only": bool(requested_flags["plan_only"]),
            "code_only": bool(requested_flags["code_only"]),
            "meta_none": bool(requested_flags.get("meta_none", False)),
        },
        "max_file_bytes": max_file_bytes,
        "meta_density": effective_meta_density,
        "requested_meta_density": requested_meta_density,
        "total_files": len(files),
        "total_size_bytes": total_size,
        "source_repos": sorted([s.name for s in sources]) if sources else [],
        # explicit include/exclude semantics (negation available even if None)
        "filters": {
            "path_filter": (path_filter or "").strip(),
            "ext_filter": ",".join(sorted(ext_filter)) if ext_filter else "",
            # explicit negation sets (agent-safe): empty list means "no restriction" / "none excluded"
            "included_categories": sorted(list(DEBUG_CONFIG.code_only_categories)) if code_only else [],
            "excluded_categories": [],
            "included_globs": [],
            "excluded_globs": [],
            "binary_policy": "ignore",
            "content_policy": render_mode,
        },
    }

    if "semantic_chunk_fields" in active_features:
        meta["chunk_index_contract"] = {
            "name": "chunk-index",
            "version": "v2",
            "legacy_aliases": True
        }
        meta["schema_ids"].append("chunk-index")

    if not meta_none:
        meta["epistemic_charter"] = {
            "applied": True,
            "location": "document_header",
            "version": "1.0",
            "claim_language_guard": "active"
        }
        meta["epistemic_declaration"] = {
            "charter": "epistemic_reading_charter v1",
            "claim_language_guard": "active",
            "risk_level": ep_metrics["risk"]["level"],
            "contact_ratio": ep_metrics["ratios"]["contact_ratio"]
        }

    files_out = []
    contact_list = []
    lens_index = []

    for fi, status in processed:
        fid = _stable_file_id(fi)

        # Populate lens index
        if fi.lens:
            lens_index.append({
                "path": fi.rel_path.as_posix(),
                "lens": fi.lens
            })

        file_obj = {
            "id": fid,
            "path": fi.rel_path.as_posix(),
            "repo": fi.root_label,
            "size_bytes": fi.size,
            "is_text": fi.is_text,
            "category": fi.category,
            "tags": fi.tags or [],
            "included": status in ("full", "truncated"),
            "inclusion_status": status,
            "content_ref": {
                # Markdown marker search is more robust than anchors/links.
                # Patch 1: align JSON marker with quoted MD emitter
                "marker": f'file:id="{fid}"',
                # Patch 2: Structured Selector (robust, future-proof)
                "selector": {
                    "kind": "html_comment_attr",
                    "tag": "file",
                    "attr": "id",
                    "value": fid,
                },
            },
            "md_ref": {
                "anchor": fid.replace("FILE:", "file-"),
                # Patch 3: Full fragment (sanity)
                "fragment": "#" + fid.replace("FILE:", "file-"),
            }
        }
        files_out.append(file_obj)

        # Self Report Contact
        evidence = "meta"
        chars_seen = None

        if status == "full":
            evidence = "full"
        elif status == "truncated":
            evidence = "snippet"

        contact_entry = {
            "path": fi.rel_path.as_posix(),
            "evidence_type": evidence,
        }

        if evidence in ("full", "snippet"):
             # Read content to get truthful char count (Task T-Fix1)
             content, _, _ = read_smart_content(fi, max_file_bytes)
             chars_seen = len(content)
             contact_entry["chars_seen"] = chars_seen

             # Retrieval optimized metadata
             lang = lang_for(fi.ext)
             retrieval_meta = extract_retrieval_metadata(content, lang)
             file_obj.update(retrieval_meta)

             # SHA256 (computed from content)
             file_obj["sha256"] = hashlib.sha256(content.encode("utf-8")).hexdigest()
             file_obj["language"] = lang

        contact_list.append(contact_entry)

    # Metrics construction for self_report
    contact_metrics = {
        "total_files": ep_metrics["counts"]["total"],
        "full": ep_metrics["counts"]["full"],
        "snippet": ep_metrics["counts"]["snippet"],
        "meta": ep_metrics["counts"]["meta"],
        "contact_ratio": ep_metrics["ratios"]["contact_ratio"],
        "meta_ratio": ep_metrics["ratios"]["meta_ratio"],
        "text_files_total": ep_metrics["counts"]["text_total"],
        "text_files_contact": ep_metrics["counts"]["text_contact"],
        "text_coverage_ratio": ep_metrics["ratios"]["text_coverage_ratio"],
    }

    out = {
        "meta": meta,
        "reading_policy": {
            "canonical_content_artifact": "merge_md",
            "navigation_artifacts": ["dump_index", "chunk_index", "sidecar_json"],
            "do_not_assume_json_contains_full_content": True,
            "preferred_retrieval": ["chunk_index(byte_ranges)", "merge_md(byte_ranges)"],
            # Legacy fields for backward compatibility
            "canonical_source": "md",
            "md_required": True,
            "json_role": "index_and_metadata_only",
            "md_contains_full_information": True,
            "lenses_applied": not meta_none,
        },
        "artifacts": {
            # filled by writer (paths)
            "index_json": None,
            "canonical_md": None,
            "md_parts": [],
            # basenames for portable linking (filled by writer)
            "index_json_basename": None,
            "canonical_md_basename": None,
            "md_parts_basenames": [],
        },
        "coverage": {
            "included_text_files": included_count,
            "total_text_files": len(text_files),
            "coverage_pct": coverage_pct,
        },
        "scope": scope_desc,
        "reading_lenses": {
            "active": lenses.LENS_IDS,
            "file_index": lens_index,
            "recommended_files": [], # Populated in MD, optional here
        },
        "self_report": {
             "active_lenses": lenses.LENS_IDS,
             "text_contact": contact_list,
             "contact_metrics": contact_metrics,
             "risk_level": ep_metrics["risk"]["level"],
             "risk_rationale": ep_metrics["risk"]["rationale"],
             "risk_inputs": ep_metrics["risk"]["inputs"],
             "uncertainty_score": ep_metrics["risk"]["uncertainty_score"],
        },
        "files": files_out,
        "delta": delta_meta or None,
    }
    _validate_agent_json_dict(out, allow_empty_primary=True)
    return out

# Helper for derived manifest
def generate_derived_manifest(base_name_func, run_id, dump_sha256, artifacts_map, generator_info, repo_names):
    out_path = base_name_func(part_suffix="").with_suffix(".derived_index.json")
    artifacts_block = {}
    for role, path in artifacts_map.items():
        if path and path.exists():
            name = path.name
            ctype = "application/json" if name.endswith(".json") else "application/octet-stream"
            entry = {
                "path": name,
                "role": role,
                "content_type": ctype,
                "bytes": path.stat().st_size,
                "sha256": _compute_file_sha256(path)
            }
            artifacts_block[role] = entry

    now_str = clock.now_utc().strftime('%Y-%m-%dT%H:%M:%SZ')
    data = {
        "contract": "derived-index",
        "contract_version": "v1",
        "run_id": run_id,
        "created_at": now_str,
        "generated_at": now_str,
        "canonical_dump_index_sha256": dump_sha256,
        "config_sha256": generator_info.get("config_sha256", ""),
        "generator": generator_info,
        "repos": repo_names,
        "artifacts": dict(sorted(artifacts_block.items()))
    }
    out_path.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
    return out_path


def _handle_snapshot_retrieval_measurement_error(exc, *, debug: bool) -> None:
    """Degrade only an unavailable optional validator; re-raise all data errors."""

    if exc.code != "canonical_validation_unavailable":
        raise exc
    if debug:
        print(
            "Skipping canonical retrieval evaluation: jsonschema is unavailable",
            file=sys.stderr,
        )


def build_derived_artifacts(dump_index_path, chunk_path, base_name_func, run_id, hub_path, generator_info, repo_names, debug, repo_summaries=None) -> List[Path]:
    derived_paths = []
    sqlite_index_path = None
    eval_json_path = None

    try:
        from ..retrieval.index_db import build_index
        from ..retrieval.review_eval import (
            SnapshotRetrievalMeasurementError,
            run_snapshot_retrieval_evaluation,
        )

        sqlite_index_path = chunk_path.with_suffix(".index.sqlite")
        try:
            config_payload = {
                "config_sha256": generator_info.get("config_sha256", ""),
                "lenskit_version": generator_info.get("version", "unknown")
            }
            build_index(dump_path=dump_index_path, chunk_path=chunk_path, db_path=sqlite_index_path, config_payload=config_payload)
            derived_paths.append(sqlite_index_path)

            # Evaluate. A repository-local review goldset is canonical; the
            # generic sample is retained only as an explicitly noncanonical
            # diagnostic fallback. The established lexical ranking remains the
            # measured default.
            eval_json_path = base_name_func(part_suffix="").with_suffix(".retrieval_eval.json")
            generic_queries_path = hub_path / "docs" / "retrieval" / "queries.md"
            if not generic_queries_path.exists():
                generic_queries_path = (
                    Path(__file__).resolve().parents[3]
                    / "docs"
                    / "retrieval"
                    / "queries.md"
                )
            repo_root = None
            if repo_summaries and len(repo_summaries) == 1:
                repo_root = Path(repo_summaries[0]["root"])

            eval_res = run_snapshot_retrieval_evaluation(
                sqlite_index_path,
                repo_root=repo_root,
                generic_queries_path=(
                    generic_queries_path if generic_queries_path.exists() else None
                ),
                k=10,
                chunk_index_path=chunk_path,
            )
            if eval_res:
                eval_json_path.write_text(
                    json.dumps(eval_res, indent=2, sort_keys=True),
                    encoding="utf-8",
                )
                derived_paths.append(eval_json_path)
        except SnapshotRetrievalMeasurementError as exc:
            _handle_snapshot_retrieval_measurement_error(exc, debug=debug)
        except Exception as e:
            if debug:
                print(f"Error building derived index or evaluating: {e}", file=sys.stderr)
    except ImportError as e:
        if debug:
            print(f"Skipping retrieval artifacts: retrieval modules not available ({e})", file=sys.stderr)

    # Generate bundle-bound Graph source artifacts and compile the Graph Index.
    architecture_graph_path = None
    entrypoints_path = None
    relationship_projection_path = None
    graph_index_path = None
    source_result = None
    try:
        from ..architecture.bundle_sources import (
            BundleGraphSourceError,
            ensure_bundle_graph_sources,
        )
        from ..architecture.graph_index import (
            GraphIndexCompilationError,
            compile_graph_index,
        )

        base_path = base_name_func(part_suffix="")
        dump_sha256 = _compute_file_sha256(dump_index_path)
        source_result = ensure_bundle_graph_sources(
            base_path=base_path,
            chunk_index_path=chunk_path,
            repo_summaries=repo_summaries,
            run_id=run_id,
            canonical_dump_index_sha256=dump_sha256,
            generated_at=clock.now_utc().strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        architecture_graph_path = source_result.graph_path
        entrypoints_path = source_result.entrypoints_path
        relationship_projection_path = source_result.relationships_path
        if debug and source_result.reason:
            print(
                f"Graph source production {source_result.status}: "
                f"{source_result.reason}",
                file=sys.stderr,
            )


        if architecture_graph_path.exists() or entrypoints_path.exists():
            graph_index_data = compile_graph_index(
                architecture_graph_path,
                entrypoints_path,
                expected_run_id=run_id,
                expected_canonical_sha256=dump_sha256,
            )
            graph_index_path = base_path.with_suffix(".graph_index.json")
            graph_index_path.write_text(
                json.dumps(graph_index_data, indent=2, sort_keys=True),
                encoding="utf-8",
            )
            for source_path in (architecture_graph_path, entrypoints_path, relationship_projection_path):
                if source_path is not None and source_path.exists() and source_path not in derived_paths:
                    derived_paths.append(source_path)
            derived_paths.append(graph_index_path)
    except ImportError as e:
        if debug:
            print(
                f"Skipping graph artifacts: architecture modules not available ({e})",
                file=sys.stderr,
            )
    except GraphIndexCompilationError as e:
        if getattr(e, "code", None) == "validation_unavailable":
            if debug:
                print(
                    "Skipping graph artifacts: graph index validation unavailable "
                    f"({e})",
                    file=sys.stderr,
                )
            if source_result is not None and source_result.produced:
                for source_path in (architecture_graph_path, entrypoints_path, relationship_projection_path):
                    if source_path is None:
                        continue
                    try:
                        source_path.unlink(missing_ok=True)
                    except OSError:
                        pass
            architecture_graph_path = None
            entrypoints_path = None
            relationship_projection_path = None
            graph_index_path = None
        else:
            raise
    except BundleGraphSourceError:
        raise
    except Exception as e:
        if debug:
            print(f"Error producing graph artifacts: {e}", file=sys.stderr)
        raise

    # Write Derived Manifest
    derived_map = {
        role.value: path
        for role, path in (
            (ArtifactRole.SQLITE_INDEX, sqlite_index_path),
            (ArtifactRole.RETRIEVAL_EVAL_JSON, eval_json_path),
            (ArtifactRole.ARCHITECTURE_GRAPH_JSON, architecture_graph_path),
            (ArtifactRole.ENTRYPOINTS_JSON, entrypoints_path),
            (ArtifactRole.GRAPH_INDEX_JSON, graph_index_path),
            (ArtifactRole.RELATIONSHIP_PROJECTION_JSON, relationship_projection_path),
        )
        if path is not None and path.exists()
    }

    if derived_map:
        derived_manifest_path = generate_derived_manifest(
            base_name_func, run_id, _compute_file_sha256(dump_index_path),
            derived_map, generator_info, repo_names
        )
        derived_paths.append(derived_manifest_path)
    return derived_paths


def _advance_file_offset_marker(
    line_str: str, current_id: Optional[str]
) -> Tuple[Optional[str], Optional[str], bool]:
    """Advance the legacy code-zone marker state for one decoded line."""
    if "<!-- zone:begin" in line_str and re.search(r'type="?code"?', line_str):
        # Dual-read: extract id regardless of quotes.
        # Handles id="FILE:..." or id=FILE:...
        # Tighter regex ensures we don't grab the trailing -->
        match = re.search(r'id=(?:"([^"]+)"|([a-zA-Z0-9._:-]+))', line_str)
        if match:
            return match.group(1) or match.group(2), None, False
        return current_id, None, False
    if current_id and line_str.strip().startswith("```"):
        return None, current_id, False
    if current_id and "<!-- zone:end" in line_str:
        return None, None, True
    return current_id, None, False


def extract_file_offsets(md_paths: List[Path], debug: bool = False) -> Dict[str, Tuple[str, int]]:
    offsets = {}
    for md_path in md_paths:
        if not md_path or not md_path.exists():
            continue
        try:
            with md_path.open("rb") as f:
                pos = 0
                current_id = None

                while True:
                    line = f.readline()
                    if not line:
                        break

                    line_len = len(line)
                    line_str = line.decode("utf-8", errors="ignore")
                    current_id, captured_id, malformed_zone = _advance_file_offset_marker(
                        line_str, current_id
                    )

                    if captured_id is not None:
                        offsets[captured_id] = (md_path.name, pos + line_len)
                    if malformed_zone and debug:
                        print(f"warning: malformed zone marker in {md_path.name}", file=sys.stderr)

                    pos += line_len
        except Exception as e:
            if debug:
                print(f"Error extracting offsets from {md_path}: {e}")
    return offsets


_DUMP_INDEX_CONTENT_TYPES = (
    (".json", "application/json"),
    (".jsonl", "application/x-ndjson"),
    (".md", "text/markdown"),
)

_DUMP_INDEX_CONTRACTS = {
    ArtifactRole.CHUNK_INDEX_JSONL.value: ("chunk-index", "v2"),
    ArtifactRole.ARCHITECTURE_SUMMARY.value: ("architecture-summary", "v1"),
}


def _dump_index_content_type(name: str) -> str:
    for extension, content_type in _DUMP_INDEX_CONTENT_TYPES:
        if name.endswith(extension):
            return content_type
    return "application/octet-stream"


def _dump_index_contract(role: str) -> Optional[Tuple[str, str]]:
    """Return (contract, version) for roles that carry a declared contract."""
    if role == ArtifactRole.INDEX_SIDECAR_JSON.value:
        return AGENT_CONTRACT_NAME, AGENT_CONTRACT_VERSION
    if role == ArtifactRole.CANONICAL_MD.value:
        return MERGE_CONTRACT_NAME, MERGE_CONTRACT_VERSION
    return _DUMP_INDEX_CONTRACTS.get(role)


def _dump_index_entry(role: str, path: Path) -> Dict[str, Any]:
    entry = {
        "path": path.name,
        "role": role,
        "content_type": _dump_index_content_type(path.name),
        "bytes": path.stat().st_size,
        "sha256": _compute_file_sha256(path),
    }
    contract = _dump_index_contract(role)
    if contract is not None:
        entry["contract"], entry["contract_version"] = contract
    return entry


def generate_dump_index(base_name_func, run_id, artifacts_map, generator_info, repo_names):
    """Write the canonical dump index that lists every materialized artifact."""
    out_path = base_name_func(part_suffix="").with_suffix(".dump_index.json")

    artifacts_block = {
        role: _dump_index_entry(role, path)
        for role, path in artifacts_map.items()
        if path and path.exists()
    }

    now_str = clock.now_utc().strftime('%Y-%m-%dT%H:%M:%SZ')
    data = {
        "contract": "dump-index",
        "contract_version": "v1",
        "run_id": run_id,
        "created_at": now_str,
        "generated_at": now_str,
        "generator": generator_info,
        "repos": repo_names,
        # Sort artifacts by key for determinism
        "artifacts": dict(sorted(artifacts_block.items())),
    }

    out_path.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
    return out_path


@dataclass(frozen=True)
class _ReportRunConfig:
    """Immutable rendering configuration shared by the report writers.

    ``write_reports_v2`` normalizes its arguments once and hands this object to
    the block renderers so that they stay independently testable instead of
    closing over the caller's locals.
    """

    detail: str
    max_file_bytes: int
    plan_only: bool
    code_only: bool
    split_size: int
    path_filter: Optional[str]
    ext_filter: Optional[List[str]]
    extras: Optional["ExtrasConfig"]
    delta_meta: Optional[Dict[str, Any]]
    meta_density: str
    meta_none: bool
    output_mode: str
    redact_secrets: bool
    debug: bool


def _chunk_record(
    chunk,
    *,
    fi: "FileInfo",
    lang: str,
    status: str,
    truncated: bool,
    trunc_msg: Optional[str],
    sem_meta: Dict[str, Any],
    source_authority: Dict[str, Any],
) -> Dict[str, Any]:
    """Build the machine-readable chunk row, including legacy field aliases."""
    d = asdict(chunk)
    d["path"] = fi.rel_path.as_posix()
    d["repo"] = fi.root_label
    d["language"] = lang
    d["source_status"] = status
    d["truncated"] = truncated
    # Semantic Extension
    d["section"] = sem_meta["section"]
    d["layer"] = sem_meta["layer"]
    d["artifact_type"] = sem_meta["artifact_type"]
    d["concepts"] = sem_meta["concepts"]
    d["source_authority"] = source_authority

    if trunc_msg:
        d["truncation_msg"] = trunc_msg

    # Legacy Aliases (Backward Compatibility for v2 transition)
    d["byte_offset_start"] = d["start_byte"]
    d["byte_offset_end"] = d["end_byte"]
    d["line_start"] = d["start_line"]
    d["line_end"] = d["end_line"]
    d["content_sha256"] = d["sha256"]
    d["size_bytes"] = d["size"]

    # Extended machine-readable fields (v2.4)
    d["source_file"] = fi.rel_path.as_posix()
    d["content_artifact"] = "merge_md"
    d["content_range"] = {
        "start_byte": d["start_byte"],
        "end_byte": d["end_byte"],
        "start_line": d["start_line"],
        "end_line": d["end_line"]
    }
    d["search_keys"] = {
        "repo_id": fi.root_label,
        "path_norm": fi.rel_path.as_posix().lower(),
        "ext": fi.ext.lower().lstrip("."),
        "layer": sem_meta["layer"],
        "artifact_type": sem_meta["artifact_type"]
    }
    return d


def _attach_canonical_range(
    d: Dict[str, Any],
    *,
    repo_label: str,
    md_file_name: str,
    md_start_byte: int,
    canonical_md_bytes: Optional[bytes],
    canonical_newline_offsets: Optional[array] = None,
) -> None:
    """Point the chunk at its canonical Markdown byte range.

    V2.4 Range Ref Propagation: refs address the canonical_md bytes directly.
    The resolver only accepts the primary canonical_md artifact defined in the
    manifest, so full bundle-backed refs stay limited to the first part.
    """
    abs_start = md_start_byte + d["start_byte"]
    abs_end = md_start_byte + d["end_byte"]

    if canonical_md_bytes is not None:
        # Compute canonical-local values once; share across both fields.
        # can_sha256 is the exact range hash for canonical_md_bytes[abs_start:abs_end].
        can_chunk = canonical_md_bytes[abs_start:abs_end]
        can_sha256 = hashlib.sha256(can_chunk).hexdigest()
        can_start_line = _line_for_byte(
            canonical_md_bytes, abs_start, newline_offsets=canonical_newline_offsets,
        )
        can_end_line = _line_for_byte(
            canonical_md_bytes, max(abs_start, abs_end - 1),
            newline_offsets=canonical_newline_offsets,
        )
    else:
        # Fall back to source-local values when canonical bytes unavailable.
        can_sha256 = d["sha256"]
        can_start_line = d["start_line"]
        can_end_line = d["end_line"]

    d["content_range_ref"] = build_explicit_range_ref(
        artifact_role=ArtifactRole.CANONICAL_MD.value,
        repo_id=repo_label,
        file_path=md_file_name,
        start_byte=abs_start,
        end_byte=abs_end,
        start_line=can_start_line,
        end_line=can_end_line,
        content_sha256=can_sha256,
    )

    if canonical_md_bytes is not None:
        d["canonical_range"] = {
            "artifact_role": ArtifactRole.CANONICAL_MD.value,
            "repo_id": repo_label,
            "file_path": md_file_name,
            "start_byte": abs_start,
            "end_byte": abs_end,
            "start_line": can_start_line,
            "end_line": can_end_line,
            "content_sha256": can_sha256,
        }


def _attach_source_range(
    d: Dict[str, Any],
    *,
    fi: "FileInfo",
    was_redacted: bool,
    truncated: bool,
    source_git_blob_sha1: Optional[str],
) -> None:
    """Attach source-space coordinates.

    ``source_range`` is always present. Status taxonomy: ``declared`` (source
    coordinates claimed, not externally verified) or ``unavailable`` (redacted
    or truncated).
    """
    if was_redacted or truncated:
        d["source_range"] = {
            "file_path": fi.rel_path.as_posix(),
            "repo_id": fi.root_label,
            "status": "unavailable",
        }
        return

    d["source_range"] = {
        "file_path": fi.rel_path.as_posix(),
        "repo_id": fi.root_label,
        "start_byte": d["start_byte"],
        "end_byte": d["end_byte"],
        "start_line": d["start_line"],
        "end_line": d["end_line"],
        "content_sha256": d["sha256"],
        "status": "declared",
    }
    if source_git_blob_sha1:
        d["source_range"]["git_blob_sha1"] = source_git_blob_sha1
        d["source_range"]["git_blob_sha1_basis"] = "source_worktree_file_content"


def _file_chunk_records(
    fi: "FileInfo",
    *,
    config: "_ReportRunConfig",
    chunker: "Chunker",
    redactor: Optional["Redactor"],
    status: str,
    md_offsets: Dict[str, Tuple[str, int]],
    canonical_md_name: Optional[str],
    canonical_md_bytes: Optional[bytes],
    canonical_newline_offsets: Optional[array],
) -> List[Dict[str, Any]]:
    """Chunk one included text file into fully annotated chunk rows."""
    # Read content for chunking using the same limit as report to ensure coherence
    content, truncated, trunc_msg = read_smart_content(fi, config.max_file_bytes)
    source_authority = _source_authority_metadata(fi.rel_path.as_posix(), content)

    was_redacted = False
    if redactor:
        content, _redacted_items = redactor.redact(content)
        was_redacted = bool(_redacted_items)
        source_authority = _redact_source_authority_metadata(source_authority, redactor)

    content_bytes = content.encode("utf-8")
    source_git_blob_sha1 = (
        _compute_git_blob_sha1(fi.abs_path)
        if not was_redacted and not truncated
        else None
    )

    sem_meta = get_semantic_metadata(fi.rel_path.as_posix(), content)
    fid = _stable_file_id(fi)
    # Pass file_path for deterministic chunk ID
    chunks = chunker.chunk_file(fid, content, file_path=fi.rel_path.as_posix())
    lang = lang_for(fi.ext)

    records: List[Dict[str, Any]] = []
    for c in chunks:
        d = _chunk_record(
            c,
            fi=fi,
            lang=lang,
            status=status,
            truncated=truncated,
            trunc_msg=trunc_msg,
            sem_meta=sem_meta,
            source_authority=source_authority,
        )
        offset = md_offsets.get(fid)
        if offset is not None and offset[0] == canonical_md_name:
            _attach_canonical_range(
                d,
                repo_label=fi.root_label,
                md_file_name=offset[0],
                md_start_byte=offset[1],
                canonical_md_bytes=canonical_md_bytes,
                canonical_newline_offsets=canonical_newline_offsets,
            )
        elif (
            offset is not None
            and canonical_md_name is not None
            and offset[0] != canonical_md_name
            and was_redacted
            and not truncated
        ):
            # A secondary Markdown part is outside canonical citation authority.
            # Redaction removes source coordinates, not this placement evidence.
            d["canonical_range_status"] = "noncanonical_split"

        # Retrieval-only and noncanonical split chunks must carry
        # their exact redacted text because no canonical artifact exists.
        _attach_inline_chunk_content(d, content_bytes)
        _attach_source_range(
            d,
            fi=fi,
            was_redacted=was_redacted,
            truncated=truncated,
            source_git_blob_sha1=source_git_blob_sha1,
        )
        records.append(d)
    return records


def generate_chunk_artifacts(
    config: "_ReportRunConfig",
    target_files,
    output_filename_base_func,
    md_paths: Optional[List[Path]] = None,
):
    """Emit the chunk index for retrieval-capable output modes."""
    if config.output_mode not in ("retrieval", "dual"):
        return None

    chunker = Chunker()
    redactor = Redactor() if config.redact_secrets else None

    # Build offset map from all generated markdown parts
    md_offsets = extract_file_offsets(md_paths, config.debug) if md_paths else {}
    can_md = resolve_canonical_md(md_paths) if md_paths else None
    canonical_md_name = can_md.name if can_md else None
    canonical_md_bytes = can_md.read_bytes() if (can_md and can_md.exists()) else None
    canonical_newline_offsets = (
        _canonical_newline_offsets(canonical_md_bytes)
        if canonical_md_bytes is not None else None
    )

    all_chunks: List[Dict[str, Any]] = []

    # Sort files same as report
    target_files.sort(key=lambda fi: (get_repo_sort_index(fi.root_label), fi.root_label.lower(), str(fi.rel_path).lower()))

    for fi in target_files:
        # Only process included text files
        status = determine_inclusion_status(fi, config.detail, config.max_file_bytes)
        if not fi.is_text or status not in ("full", "truncated"):
            continue
        all_chunks.extend(
            _file_chunk_records(
                fi,
                config=config,
                chunker=chunker,
                redactor=redactor,
                status=status,
                md_offsets=md_offsets,
                canonical_md_name=canonical_md_name,
                canonical_md_bytes=canonical_md_bytes,
                canonical_newline_offsets=canonical_newline_offsets,
            )
        )

    if not all_chunks:
        return None

    out_path = output_filename_base_func(part_suffix="").with_suffix(".chunk_index.jsonl")
    try:
        with out_path.open("w", encoding="utf-8") as f:
            for c in all_chunks:
                f.write(json.dumps(c) + "\n")
        return out_path
    except Exception as e:
        if config.debug:
            print(f"Error writing chunk index: {e}")
        return None


# --- Split-Mode Contract ---
# By architectural mandate (Phase 1, Schwerpunkt D), only the FIRST part of a split
# bundle is considered fully `bundle-backed` and canonically referenceable.
# Subsequent parts are transient artifacts and do NOT receive `content_range_ref` provenance.
# The chunker and the JSON sidecar exclusively refer to `md_parts[0]` as the canonical representation.


class _SplitReportBuffer:
    """Accumulate report blocks and flush them into temporary part files."""

    def __init__(self, output_filename_base_func) -> None:
        self._base_name = output_filename_base_func
        self.part_paths: List[Path] = []
        self.parts_meta: List[Dict[str, Optional[str]]] = []
        self._part_num = 1
        self._size = 0
        self._lines: List[str] = []
        self._part_block_paths: List[str] = []

    @property
    def size(self) -> int:
        return self._size

    @property
    def buffered_blocks(self) -> int:
        return len(self._lines)

    def append(self, block: str, block_len: int, block_path: Optional[str]) -> None:
        self._lines.append(block)
        self._size += block_len
        if block_path:
            self._part_block_paths.append(block_path)

    def flush(self, is_last: bool = False) -> None:
        if not self._lines:
            return

        # Record metadata for this part
        first = self._part_block_paths[0] if self._part_block_paths else None
        last = self._part_block_paths[-1] if self._part_block_paths else None
        self.parts_meta.append({"first": first, "last": last})
        self._part_block_paths = []

        # Temporärer Name während der Generierung
        # Wir nutzen _tmp_partX, um es später sauber umzubenennen
        out_path = self._base_name(part_suffix=f"_tmp_part{self._part_num}")
        out_path.write_text("".join(self._lines), encoding="utf-8")
        self.part_paths.append(out_path)

        self._part_num += 1
        self._lines = []
        # Add continuation header for next part
        if not is_last:
            header = f"{CANONICAL_REPORT_HEADING} (Part {self._part_num})\n\n"
            # Note: we don't feed continuation headers to validator as they are technical split artifacts,
            # not part of the logical report structure.
            self._lines.append(header)
            self._size = len(header.encode('utf-8'))
        else:
            self._size = 0


def _part_signature_block(
    idx: int,
    total_parts: int,
    parts_meta: List[Dict[str, Optional[str]]],
    output_filename_base_func,
) -> str:
    meta = parts_meta[idx - 1]
    p_start = meta["first"]
    p_end = meta["last"]
    range_str = f"{p_start} ... {p_end}" if p_start else "Meta/Structure/Index"

    prev_name = "none"
    if idx > 1:
        # calculate name of part idx-1
        prev_suffix = f"_part{idx - 1}of{total_parts}"
        prev_name = output_filename_base_func(part_suffix=prev_suffix).name

    return (
        f"<!-- part_signature:\n"
        f"  part_index: {idx}\n"
        f"  part_total: {total_parts}\n"
        f"  continuation_of: \"{prev_name}\"\n"
        f"  range: \"{range_str}\"\n"
        f"-->\n"
        f"**[Part {idx}/{total_parts}]** continuation_of: `{prev_name}` · range: `{range_str}`\n\n"
    )


def _rewrite_part_heading(
    text: str,
    idx: int,
    total_parts: int,
    parts_meta: List[Dict[str, Optional[str]]],
    output_filename_base_func,
) -> str:
    """Normalize the part heading and inject the part signature."""
    lines = text.splitlines(True)
    prefix_part = f"{CANONICAL_REPORT_HEADING} (Part "
    prefix_main = CANONICAL_REPORT_HEADING
    for i, line in enumerate(lines):
        stripped = line.lstrip("\ufeff")
        if stripped.startswith(prefix_part) or stripped.startswith(prefix_main):
            lines[i] = f"{CANONICAL_REPORT_HEADING} (Part {idx}/{total_parts})\n"
            if total_parts > 1:
                lines.insert(
                    i + 1,
                    _part_signature_block(idx, total_parts, parts_meta, output_filename_base_func),
                )
            break
    return "".join(lines)


def _finalize_split_parts(
    output_filename_base_func,
    part_paths: List[Path],
    parts_meta: List[Dict[str, Optional[str]]],
) -> List[Path]:
    """Nachlauf: Header normalisieren UND Dateien umbenennen (Part X of Y)."""
    total_parts = len(part_paths)
    final_paths: List[Path] = []

    for idx, path in enumerate(part_paths, start=1):
        # 1. Header Rewrite
        try:
            text = _rewrite_part_heading(
                path.read_text(encoding="utf-8"),
                idx,
                total_parts,
                parts_meta,
                output_filename_base_func,
            )
        except Exception:
            text = None  # Skip rewrite if read fails, but still rename

        # 2. Rename File
        # If total_parts == 1, no part suffix.
        # If total_parts > 1, _partXofY.
        new_suffix = "" if total_parts == 1 else f"_part{idx}of{total_parts}"
        new_path = output_filename_base_func(part_suffix=new_suffix)

        if text is not None:
            new_path.write_text(text, encoding="utf-8")
            # Delete old tmp file
            try:
                path.unlink()
            except OSError:
                pass
        else:
            # Just replace/move if we couldn't read/edit content
            try:
                path.replace(new_path)
            except OSError as e:
                raise OSError(f"Failed to replace '{path}' with '{new_path}'") from e

        final_paths.append(new_path)

    return final_paths


def _report_artifact_refs(
    config: "_ReportRunConfig",
    target_sources,
    output_filename_base_func,
) -> Dict[str, str]:
    """Pre-calculate artifact basenames for linking in MD (Recommendation 1)."""
    artifact_refs: Dict[str, str] = {}
    if config.extras and config.extras.json_sidecar:
        # We predict the JSON filename.
        # Note: We rely on the fact that single-file mode uses part_suffix="".
        # For split mode, JSON usually follows the base name.
        artifact_refs["index_json_basename"] = (
            output_filename_base_func(part_suffix="").with_suffix('.json').name
        )

    if config.extras and config.extras.augment_sidecar:
        # Find augment file to get name
        _aug = _find_augment_file_for_sources(target_sources)
        if _aug:
            artifact_refs["augment_sidecar_basename"] = _aug.name
    return artifact_refs


def _iter_configured_report_blocks(
    config: "_ReportRunConfig",
    target_files,
    target_sources,
    artifact_refs: Dict[str, str],
) -> Iterator[str]:
    return iter_report_blocks(
        target_files,
        config.detail,
        config.max_file_bytes,
        target_sources,
        config.plan_only,
        config.code_only,
        config.debug,
        config.path_filter,
        config.ext_filter,
        config.extras,
        config.delta_meta,
        artifact_refs=artifact_refs,
        meta_density=config.meta_density,
        meta_none=config.meta_none,
        redact_secrets=config.redact_secrets,
    )


def _write_split_report(
    config: "_ReportRunConfig",
    target_files,
    target_sources,
    output_filename_base_func,
    validator: "ReportValidator",
    artifact_refs: Dict[str, str],
) -> List[Path]:
    """Stream the report into size-bounded parts and finalize their names."""
    buffer = _SplitReportBuffer(output_filename_base_func)

    for block in _iter_configured_report_blocks(
        config, target_files, target_sources, artifact_refs
    ):
        # Validate the block before writing
        validator.feed(block)
        block_len = len(block.encode('utf-8'))

        # Detect path in block using regex to track range for signatures
        m = re.search(r"\*\*Path:\*\* `(.+?)`", block)
        block_path = m.group(1) if m else None

        if buffer.size + block_len > config.split_size and buffer.buffered_blocks > 1:
            # After flush, the block belongs to the next part.
            buffer.flush()

        buffer.append(block, block_len, block_path)

    buffer.flush(is_last=True)
    validator.close()
    return _finalize_split_parts(
        output_filename_base_func, buffer.part_paths, buffer.parts_meta
    )


def _force_single_part_heading(block: str) -> str:
    """Enforce the Part 1/1 header strictly on the first yielded block."""
    lines = block.splitlines(True)
    for line_idx, line in enumerate(lines):
        stripped = line.lstrip("\ufeff")
        if stripped.startswith(REPORT_HEADINGS):
            lines[line_idx] = f"{CANONICAL_REPORT_HEADING} (Part 1/1)\n"
            break
    return "".join(lines)


def _write_single_report(
    config: "_ReportRunConfig",
    target_files,
    target_sources,
    output_filename_base_func,
    validator: "ReportValidator",
    artifact_refs: Dict[str, str],
) -> Path:
    """Stream the whole report into one file."""
    out_path = output_filename_base_func(part_suffix="")

    with out_path.open("w", encoding="utf-8") as f:
        if config.plan_only:
            f.write("<!-- MODE:PLAN_ONLY -->\n")

        iterator = _iter_configured_report_blocks(
            config, target_files, target_sources, artifact_refs
        )
        for i, block in enumerate(iterator):
            if i == 0:
                block = _force_single_part_heading(block)
            validator.feed(block)
            f.write(block)

    validator.close()
    return out_path


def process_and_write(
    config: "_ReportRunConfig",
    target_files,
    target_sources,
    output_filename_base_func,
    out_paths: List[Path],
) -> List[Path]:
    """Render the canonical report, honouring the configured split size."""
    artifact_refs = _report_artifact_refs(config, target_sources, output_filename_base_func)

    # Instantiate stream validator
    validator = ReportValidator(
        plan_only=config.plan_only,
        code_only=config.code_only,
        machine_lean=(config.detail == "machine-lean"),
    )

    if config.split_size > 0:
        generated_paths = _write_split_report(
            config, target_files, target_sources, output_filename_base_func,
            validator, artifact_refs,
        )
    else:
        generated_paths = [
            _write_single_report(
                config, target_files, target_sources, output_filename_base_func,
                validator, artifact_refs,
            )
        ]

    out_paths.extend(generated_paths)
    return generated_paths


def _bundle_artifact_entry(
    path: Path,
    role: ArtifactRole,
    content_type: str,
    merges_dir: Path,
) -> Optional[Dict[str, Any]]:
    """Describe one materialized bundle artifact, or ``None`` if unreadable."""
    sha = _compute_file_sha256(path)
    if not sha:
        return None
    try:
        rel_path = path.relative_to(merges_dir).as_posix()
    except ValueError:
        rel_path = path.name

    entry: Dict[str, Any] = {
        "role": role.value,
        "path": rel_path,
        "content_type": content_type,
        "bytes": path.stat().st_size,
        "sha256": sha,
    }
    if role in ARTIFACT_CONTRACT_REGISTRY:
        entry["contract"] = ARTIFACT_CONTRACT_REGISTRY[role]
        entry["interpretation"] = {"mode": "contract"}
    else:
        entry["interpretation"] = {"mode": "role_only"}
    entry.update(ARTIFACT_AUTHORITY_REGISTRY.get(role, {}))
    return entry


def _collect_bundle_artifact(
    artifacts_list: List[Dict[str, Any]],
    merges_dir: Path,
    path: Optional[Path],
    role: ArtifactRole,
    content_type: str,
) -> None:
    """Append the manifest entry for ``path`` when the artifact exists."""
    if path is None or not path.exists():
        return
    entry = _bundle_artifact_entry(path, role, content_type, merges_dir)
    if entry is not None:
        artifacts_list.append(entry)


def _write_architecture_summary(
    files,
    merges_dir,
    repo_names,
    detail,
    path_filter,
    ext_filter_str,
    run_id,
    plan_only,
    code_only,
    timestamp,
    meta_none,
    out_paths
):
    # Helper to generate and write the architecture summary.
    arch_path = make_output_filename(
        merges_dir,
        repo_names,
        detail,
        "",
        path_filter,
        ext_filter_str,
        run_id,
        plan_only=plan_only,
        code_only=code_only,
        timestamp=timestamp,
        meta_none=meta_none,
        suffix="_architecture.md"
    )
    arch_path.write_text(generate_architecture_summary(files), encoding="utf-8")
    out_paths.append(arch_path)
    return arch_path


def _source_scope_config_fields(generator_info: Dict[str, Any]) -> Dict[str, Any]:
    """Include the scope fingerprint only for deliberately reduced snapshots."""
    scope = generator_info.get("source_scope_exclusions")
    return {"source_scope_exclusions": scope} if scope else {}


def write_reports_v2(
    merges_dir: Path,
    hub: Path,
    repo_summaries: List[Dict],
    detail: str,
    mode: str,
    max_bytes: int,
    plan_only: bool,
    code_only: bool = False,
    split_size: int = 0,
    debug: bool = False,
    path_filter: Optional[str] = None,
    ext_filter: Optional[List[str]] = None,
    extras: Optional[ExtrasConfig] = None,
    delta_meta: Optional[Dict[str, Any]] = None,
    meta_density: str = "auto",
    meta_none: bool = False,
    output_mode: str = "dual",  # archive, retrieval, dual
    redact_secrets: bool = False,
    include_hidden: bool = True,
    generator_info: Optional[Dict[str, Any]] = None,
    publish_generation: bool = True,
) -> MergeArtifacts:
    out_paths = []

    plan_only, code_only, meta_none, requested_flags = _normalize_mode_flags(plan_only, code_only, meta_none)

    ext_filter_str = ",".join(sorted(ext_filter)) if ext_filter else None

    # Global consistent timestamp for this run (all parts/formats must share it)
    global_ts = clock.now_utc().strftime("%y%m%d-%H%M")

    # Phase 1.3: Generate deterministic run_id once for this merge
    repo_names = [s["name"] for s in repo_summaries]
    run_id = _generate_run_id(
        repo_names, detail, path_filter, ext_filter_str,
        plan_only=plan_only, code_only=code_only, timestamp=global_ts, meta_none=meta_none
    )

    # Define consistent limit for both report and chunks
    # max_bytes is a per-file read limit (historical naming).
    max_file_bytes = max_bytes

    # Ensure generator_info is safe
    if generator_info is None:
        generator_info = {
            "name": "repoground",
            "platform": "unknown",
            "version": os.getenv("REPOGROUND_VERSION", CORE_VERSION)
        }
    elif not isinstance(generator_info, dict):
        try:
            generator_info = dict(generator_info)
        except Exception:
            generator_info = {
                "name": "repoground",
                "platform": "unknown",
                "version": os.getenv("REPOGROUND_VERSION", CORE_VERSION)
            }

    # Calculate config_sha256 for parity checks and bundle manifest provenance
    extras_dict = None
    if extras:
        try:
            extras_dict = asdict(extras)
        except (TypeError, ValueError):
            # Fallback if extras is not a dataclass instance (e.g. mocked object or type)
            extras_dict = getattr(extras, "__dict__", None)
            if extras_dict is None:
                 extras_dict = str(extras)

    # Ensure extras_dict is JSON safe
    extras_dict = _json_safe(extras_dict)

    config_payload = {
        "detail": detail,
        "mode": mode,
        "max_bytes_arg": max_bytes,
        "max_file_bytes_effective": max_file_bytes,
        "plan_only": plan_only,
        "code_only": code_only,
        "split_size": split_size,
        "path_filter": path_filter,
        "ext_filter": sorted(ext_filter) if ext_filter else None,
        "extras": extras_dict,
        "meta_density": meta_density,
        "meta_none": meta_none,
        "output_mode": output_mode,
        "redact_secrets": redact_secrets,
        "include_hidden": include_hidden,
        **_source_scope_config_fields(generator_info),
    }
    config_str = json.dumps(config_payload, sort_keys=True, separators=(",", ":"))
    config_sha256 = hashlib.sha256(config_str.encode("utf-8")).hexdigest()

    # Inject the computed config_sha256 into generator_info
    if "config_sha256" not in generator_info:
        generator_info["config_sha256"] = config_sha256

    run_config = _ReportRunConfig(
        detail=detail,
        max_file_bytes=max_file_bytes,
        plan_only=plan_only,
        code_only=code_only,
        split_size=split_size,
        path_filter=path_filter,
        ext_filter=ext_filter,
        extras=extras,
        delta_meta=delta_meta,
        meta_density=meta_density,
        meta_none=meta_none,
        output_mode=output_mode,
        redact_secrets=redact_secrets,
        debug=debug,
    )


    last_chunk_index_path = None
    last_dump_index_path = None

    if mode == "gesamt":
        all_files = []
        repo_names = []
        sources = []
        for s in repo_summaries:
            all_files.extend(s["files"])
            repo_names.append(s["name"])
            sources.append(s["root"])

        # Create base filename lambda
        base_name_func = lambda part_suffix="": make_output_filename(
            merges_dir,
            repo_names,
            detail,
            part_suffix,
            path_filter,
            ext_filter_str,
            run_id,
            plan_only=plan_only,
            code_only=code_only,
            timestamp=global_ts,
            meta_none=meta_none,
        )

        generated_paths = []
        arch_path = None
        if output_mode in ("archive", "dual"):
            generated_paths = process_and_write(
                run_config, all_files, sources, base_name_func, out_paths
            )

            arch_path = _write_architecture_summary(
                all_files,
                merges_dir,
                repo_names,
                detail,
                path_filter,
                ext_filter_str,
                run_id,
                plan_only,
                code_only,
                global_ts,
                meta_none,
                out_paths
            )

        chunk_path = None
        if output_mode in ("retrieval", "dual"):
            # Pass all generated MD parts to support split_size > 0
            md_parts = [p for p in generated_paths if p.suffix.lower() == ".md"]
            chunk_path = generate_chunk_artifacts(
                run_config, all_files, base_name_func, md_paths=md_parts
            )
            if chunk_path:
                out_paths.append(chunk_path)
                last_chunk_index_path = chunk_path

        # Write JSON sidecar if enabled (agent-first: also for plan_only)
        # JSON must be written when json_sidecar is active - no conditions like "and not plan_only"
        json_path = None
        if extras and extras.json_sidecar:
            total_size = sum(
                f.size for f in all_files if (not code_only or f.category in DEBUG_CONFIG.code_only_categories)
            )
            json_data = generate_json_sidecar(
                all_files,
                detail,
                max_bytes,
                sources,
                plan_only,
                code_only,
                path_filter,
                ext_filter,
                total_size,
                delta_meta,
                requested_flags=requested_flags,
                requested_meta_density=meta_density,
                meta_none=meta_none,
                generator_info=generator_info,
                output_mode=output_mode,
                    redact_secrets=redact_secrets,
                    split_size_bytes=split_size,
                    include_hidden=include_hidden,
                )
            # Generate JSON filename using deterministic base name (via base_name_func)
            md_parts = [p for p in generated_paths if p.suffix.lower() == ".md"]  # lenskit:authority=derived_projection

            json_path = base_name_func(part_suffix="").with_suffix('.json')

            json_data["artifacts"]["index_json"] = str(json_path)
            json_data["artifacts"]["index_json_basename"] = json_path.name

            json_data["artifacts"]["md_parts"] = [str(p) for p in md_parts]
            json_data["artifacts"]["md_parts_basenames"] = [p.name for p in md_parts]

            can_md = resolve_canonical_md(md_parts)
            json_data["artifacts"]["canonical_md"] = str(can_md) if can_md else None
            json_data["artifacts"]["canonical_md_basename"] = can_md.name if can_md else None

            if chunk_path:
                json_data["artifacts"]["chunk_index"] = str(chunk_path)
                json_data["artifacts"]["chunk_index_basename"] = chunk_path.name

            _validate_agent_json_dict(json_data)
            json_path.write_text(json.dumps(json_data, indent=2, ensure_ascii=False), encoding="utf-8")
            out_paths.append(json_path)

        # Generate Dump Index
        md_parts = [p for p in generated_paths if p.suffix.lower() == ".md"]
        artifacts_map = {
            ArtifactRole.CANONICAL_MD.value: resolve_canonical_md(md_parts),
            ArtifactRole.INDEX_SIDECAR_JSON.value: json_path,
            ArtifactRole.CHUNK_INDEX_JSONL.value: chunk_path,
            ArtifactRole.ARCHITECTURE_SUMMARY.value: arch_path
        }
        dump_index_path = generate_dump_index(base_name_func, run_id, artifacts_map, generator_info, repo_names)
        out_paths.append(dump_index_path)
        last_dump_index_path = dump_index_path

        if output_mode in ("retrieval", "dual") and chunk_path:
            # Build derived/transient retrieval artifacts AFTER dump_index is finalized
            derived_paths = build_derived_artifacts(
                dump_index_path, chunk_path, base_name_func, run_id, hub, generator_info, repo_names, debug, repo_summaries=repo_summaries
            )
            out_paths.extend(derived_paths)

    else:
        for s in repo_summaries:
            s_name = s["name"]
            s_files = s["files"]
            s_root = s["root"]

            # Generate per-repo run_id for deterministic naming
            repo_run_id = _generate_run_id(
                [s_name], detail, path_filter, ext_filter_str,
                plan_only=plan_only, code_only=code_only, timestamp=global_ts
            )

            # Fix: Explicitly capture loop variables (s_name, repo_run_id) as default args
            # to avoid lazy binding issues in the lambda.
            base_name_func = lambda part_suffix="", _name=s_name, _rid=repo_run_id: make_output_filename(
                merges_dir,
                [_name],
                detail,
                part_suffix,
                path_filter,
                ext_filter_str,
                _rid,
                plan_only=plan_only,
                code_only=code_only,
                timestamp=global_ts,
                meta_none=meta_none,
            )

            generated_paths = []
            arch_path = None
            if output_mode in ("archive", "dual"):
                generated_paths = process_and_write(
                    run_config, s_files, [s_root], base_name_func, out_paths
                )

                arch_path = _write_architecture_summary(
                    s_files,
                    merges_dir,
                    [s_name],
                    detail,
                    path_filter,
                    ext_filter_str,
                    repo_run_id,
                    plan_only,
                    code_only,
                    global_ts,
                    meta_none,
                    out_paths
                )

            chunk_path = None
            if output_mode in ("retrieval", "dual"):
                md_parts = [p for p in generated_paths if p.suffix.lower() == ".md"]
                chunk_path = generate_chunk_artifacts(
                    run_config, s_files, base_name_func, md_paths=md_parts
                )
                if chunk_path:
                    out_paths.append(chunk_path)
                    last_chunk_index_path = chunk_path

            # Write JSON sidecar if enabled (agent-first: also for plan_only)
            # JSON must be written when json_sidecar is active - no conditions like "and not plan_only"
            json_path = None
            if extras and extras.json_sidecar:
                total_size = sum(
                    f.size for f in s_files if (not code_only or f.category in DEBUG_CONFIG.code_only_categories)
                )
                json_data = generate_json_sidecar(
                    s_files,
                    detail,
                    max_bytes,
                    [s_root],
                    plan_only,
                    code_only,
                    path_filter,
                    ext_filter,
                    total_size,
                    delta_meta,
                    requested_flags=requested_flags,
                    requested_meta_density=meta_density,
                    meta_none=meta_none,
                    generator_info=generator_info,
                    output_mode=output_mode,
                    redact_secrets=redact_secrets,
                    split_size_bytes=split_size,
                    include_hidden=include_hidden,
                )
                # Generate JSON filename using deterministic base name (via base_name_func)
                md_parts = [p for p in generated_paths if p.suffix.lower() == ".md"]

                json_path = base_name_func(part_suffix="").with_suffix('.json')

                json_data["artifacts"]["index_json"] = str(json_path)
                json_data["artifacts"]["index_json_basename"] = json_path.name

                json_data["artifacts"]["md_parts"] = [str(p) for p in md_parts]
                json_data["artifacts"]["md_parts_basenames"] = [p.name for p in md_parts]

                can_md = resolve_canonical_md(md_parts)
                if can_md:
                    json_data["artifacts"]["canonical_md"] = str(can_md)
                    json_data["artifacts"]["canonical_md_basename"] = can_md.name
                else:
                    json_data["artifacts"]["canonical_md"] = None
                    json_data["artifacts"]["canonical_md_basename"] = None

                if chunk_path:
                    json_data["artifacts"]["chunk_index"] = str(chunk_path)
                    json_data["artifacts"]["chunk_index_basename"] = chunk_path.name

                _validate_agent_json_dict(json_data)
                json_path.write_text(json.dumps(json_data, indent=2, ensure_ascii=False), encoding="utf-8")
                out_paths.append(json_path)

            # Generate Dump Index
            md_parts = [p for p in generated_paths if p.suffix.lower() == ".md"]
            artifacts_map = {
                ArtifactRole.CANONICAL_MD.value: resolve_canonical_md(md_parts),
                ArtifactRole.INDEX_SIDECAR_JSON.value: json_path,
                ArtifactRole.CHUNK_INDEX_JSONL.value: chunk_path,
                ArtifactRole.ARCHITECTURE_SUMMARY.value: arch_path
            }
            dump_index_path = generate_dump_index(base_name_func, repo_run_id, artifacts_map, generator_info, [s_name])
            out_paths.append(dump_index_path)
            last_dump_index_path = dump_index_path

            if output_mode in ("retrieval", "dual") and chunk_path:
                # Build derived/transient retrieval artifacts AFTER dump_index is finalized
                derived_paths = build_derived_artifacts(
                    dump_index_path, chunk_path, base_name_func, repo_run_id, hub, generator_info, [s_name], debug,
                    repo_summaries=[s] if len(repo_summaries) == 1 else None,
                )
                out_paths.extend(derived_paths)

    # --- Post-check & deterministic ordering (primary artifact first) ---
    md_paths = [p for p in out_paths if p.suffix.lower() == ".md"]

    # Sidecar json / Canonical JSONs (exclude derived manifests and evals)
    json_paths = [
        p for p in out_paths
        if p.suffix.lower() == ".json"
        and not p.name.endswith(".dump_index.json")
        and not p.name.endswith(".derived_index.json")
        and not p.name.endswith(".retrieval_eval.json")
        and not p.name.endswith(".architecture_graph.json")
        and not p.name.endswith(".entrypoints.json")
        and not p.name.endswith(".graph_index.json")
        and not p.name.endswith(".relationship_projection.json")
    ]

    dump_indices = [p for p in out_paths if p.name.endswith(".dump_index.json")]

    # Extract specific derived artifacts
    sqlite_indices = sorted([p for p in out_paths if p.name.endswith(".index.sqlite")], key=lambda p: p.name)
    retrieval_evals = sorted([p for p in out_paths if p.name.endswith(".retrieval_eval.json")], key=lambda p: p.name)
    architecture_graphs = sorted([p for p in out_paths if p.name.endswith(".architecture_graph.json")], key=lambda p: p.name)
    entrypoint_documents = sorted([p for p in out_paths if p.name.endswith(".entrypoints.json")], key=lambda p: p.name)
    graph_indices = sorted([p for p in out_paths if p.name.endswith(".graph_index.json")], key=lambda p: p.name)
    relationship_projections = sorted([p for p in out_paths if p.name.endswith(".relationship_projection.json")], key=lambda p: p.name)
    derived_manifests = sorted([p for p in out_paths if p.name.endswith(".derived_index.json")], key=lambda p: p.name)

    # Everything else goes to other_paths (but exclude the ones explicitly extracted)
    other_paths = [
        p for p in out_paths
        if p not in md_paths
        and p not in json_paths
        and p not in dump_indices
        and p not in sqlite_indices
        and p not in retrieval_evals
        and p not in graph_indices
        and p not in derived_manifests
    ]

    # Verify that reported .md outputs really exist and are non-empty.
    # This prevents "generated" messages when the file did not land where expected.
    verified_md: List[Path] = []
    for p in md_paths:
        try:
            if p.exists() and p.is_file() and p.stat().st_size > 0:
                verified_md.append(p)
        except Exception as exc:
            logger.warning("Failed to verify reported markdown artifact %s: %s", p, exc)

    if md_paths and not verified_md:
        # We *expected* at least one markdown output, but none is actually usable.
        # Make this a hard error so callers don't display a success message.
        raise RuntimeError(
            "RepoGround: Report was announced as written, but no non-empty .md output exists on disk. "
            "Check merges_dir / permissions / rename logic."
        )

    # If json_sidecar is enabled, JSON is the primary artifact: verify it exists & is non-empty.
    verified_json: List[Path] = []
    if extras and extras.json_sidecar:
        for p in json_paths:
            try:
                if p.exists() and p.is_file() and p.stat().st_size > 0:
                    # sanity: load + minimal validate
                    d = json.loads(p.read_text(encoding="utf-8"))
                    _validate_agent_json_dict(d)
                    verified_json.append(p)
            except Exception as exc:
                logger.warning("Failed to verify reported JSON artifact %s: %s", p, exc)
        if json_paths and not verified_json:
            raise RuntimeError(
                "RepoGround: JSON primary artifact was announced as written, but no valid non-empty .json exists on disk."
            )

    # Primary ordering: JSON (if enabled) first, then Markdown, then other artifacts.
    # Return structured MergeArtifacts object instead of flat list

    # Fix: In pro-repo mode, we generate multiple sidecars and indices.
    # Avoid returning an arbitrary last index in the global summary object.
    # The authoritative references are in the per-repo JSON sidecars.
    # However, for single-repo usage (common in tests), we populate fields to allow assertions.
    final_chunk_index = last_chunk_index_path
    final_index_json = (verified_json[0] if verified_json else None)
    final_canonical_md = (verified_md[0] if verified_md else None)
    final_dump_index = last_dump_index_path

    # Determine the dump index sha for links
    canonical_dump_index_sha256 = None
    if final_dump_index and final_dump_index.exists():
        canonical_dump_index_sha256 = _compute_file_sha256(final_dump_index)

    # Build the bundle manifest
    bundle_manifest_path = None
    # We generate the manifest regardless of is_gesamt, to ensure it exists
    # as the deterministic root of navigation for every merge job.
    bundle_manifest_path = make_output_filename(
        merges_dir,
        repo_names,
        detail,
        "",
        path_filter,
        ext_filter_str,
        run_id,
        plan_only=plan_only,
        code_only=code_only,
        timestamp=global_ts,
        meta_none=meta_none,
        ).with_suffix(".bundle.manifest.json")

    artifacts_list: List[Dict[str, Any]] = []
    _add_artifact = functools.partial(
        _collect_bundle_artifact, artifacts_list, merges_dir
    )

    _add_artifact(final_canonical_md, ArtifactRole.CANONICAL_MD, "text/markdown")
    if extras and extras.json_sidecar:
        _add_artifact(final_index_json, ArtifactRole.INDEX_SIDECAR_JSON, "application/json")
    _add_artifact(final_chunk_index, ArtifactRole.CHUNK_INDEX_JSONL, "application/x-ndjson")
    _add_artifact(final_dump_index, ArtifactRole.DUMP_INDEX_JSON, "application/json")
    if sqlite_indices:
        _add_artifact(sqlite_indices[-1], ArtifactRole.SQLITE_INDEX, "application/octet-stream")
    if retrieval_evals:
        _add_artifact(retrieval_evals[-1], ArtifactRole.RETRIEVAL_EVAL_JSON, "application/json")
    if architecture_graphs:
        _add_artifact(
            architecture_graphs[-1],
            ArtifactRole.ARCHITECTURE_GRAPH_JSON,
            "application/json",
        )
    if entrypoint_documents:
        _add_artifact(
            entrypoint_documents[-1],
            ArtifactRole.ENTRYPOINTS_JSON,
            "application/json",
        )
    if graph_indices:
        _add_artifact(graph_indices[-1], ArtifactRole.GRAPH_INDEX_JSON, "application/json")
    _add_artifact(
        relationship_projections[-1] if relationship_projections else None,
        ArtifactRole.RELATIONSHIP_PROJECTION_JSON, "application/json",
    )
    if derived_manifests:
        _add_artifact(derived_manifests[-1], ArtifactRole.DERIVED_MANIFEST_JSON, "application/json")

    python_symbol_index_path = _register_optional_artifact(
        bundle_sidecars.write_python_symbol_index_json(
            base_manifest_path=bundle_manifest_path,
            repo_summaries=repo_summaries,
            final_dump_index=final_dump_index,
            run_id=run_id,
        ),
        role=ArtifactRole.PYTHON_SYMBOL_INDEX_JSON,
        content_type="application/json",
        out_paths=out_paths,
        other_paths=other_paths,
        add_artifact=_add_artifact,
    )

    python_call_graph_path = _register_optional_artifact(
        bundle_sidecars.write_python_call_graph_json(
            base_manifest_path=bundle_manifest_path,
            repo_summaries=repo_summaries,
            final_dump_index=final_dump_index,
            run_id=run_id,
        ),
        role=ArtifactRole.PYTHON_CALL_GRAPH_JSON,
        content_type="application/json",
        out_paths=out_paths,
        other_paths=other_paths,
        add_artifact=_add_artifact,
    )

    language_structure_path = _register_optional_artifact(
        _write_language_structure_artifact(
            enabled=bool(getattr(extras, "language_structure", False)),
            base_manifest_path=bundle_manifest_path,
            repo_summaries=repo_summaries,
            final_dump_index=final_dump_index,
            run_id=run_id,
            exclude_root_dirs=tuple(
                (generator_info.get("source_scope_exclusions") or {}).get("root_dirs", ())
            ),
        ),
        role=ArtifactRole.LANGUAGE_STRUCTURE_JSON,
        content_type="application/json",
        out_paths=out_paths,
        other_paths=other_paths,
        add_artifact=_add_artifact,
    )

    lens_cards_path = _register_optional_artifact(
        bundle_sidecars.write_lens_cards_jsonl(
            base_manifest_path=bundle_manifest_path,
            repo_summaries=repo_summaries,
        ),
        role=ArtifactRole.LENS_CARDS_JSONL,
        content_type="application/x-ndjson",
        out_paths=out_paths,
        other_paths=other_paths,
        add_artifact=_add_artifact,
    )

    concept_cards_path = _register_optional_artifact(
        bundle_sidecars.write_concept_cards_jsonl(
            base_manifest_path=bundle_manifest_path,
        ),
        role=ArtifactRole.CONCEPT_CARDS_JSONL,
        content_type="application/x-ndjson",
        out_paths=out_paths,
        other_paths=other_paths,
        add_artifact=_add_artifact,
    )

    relation_cards_path = _register_optional_artifact(
        bundle_sidecars.write_relation_cards_jsonl(
            base_manifest_path=bundle_manifest_path,
            graph_path=architecture_graphs[-1] if architecture_graphs else None,
        ),
        role=ArtifactRole.RELATION_CARDS_JSONL,
        content_type="application/x-ndjson",
        out_paths=out_paths,
        other_paths=other_paths,
        add_artifact=_add_artifact,
    )

    delta_json_path = None
    pr_delta_cards_path = None
    if delta_meta is not None:
        from .pr_delta_cards import produce_pr_delta_cards

        pr_delta_cards = produce_pr_delta_cards(delta_meta)
        delta_json_path = bundle_sidecars.write_delta_json(
            base_manifest_path=bundle_manifest_path,
            source_delta=delta_meta,
        )
        _register_optional_artifact(
            delta_json_path,
            role=ArtifactRole.PR_DELTA_JSON,
            content_type="application/json",
            out_paths=out_paths,
            other_paths=other_paths,
            add_artifact=_add_artifact,
        )

        pr_delta_cards_path = bundle_sidecars.write_pr_delta_cards_jsonl(
            base_manifest_path=bundle_manifest_path,
            cards=pr_delta_cards,
        )
        _register_optional_artifact(
            pr_delta_cards_path,
            role=ArtifactRole.PR_DELTA_CARDS_JSONL,
            content_type="application/x-ndjson",
            out_paths=out_paths,
            other_paths=other_paths,
            add_artifact=_add_artifact,
        )

    # Write output health report BEFORE the bundle manifest is finalized.
    # In this implementation, health checks are anchored to already-materialized primary artifacts
    # (especially dump_index), not to the final bundle manifest entry itself.
    output_health_path = bundle_manifest_path.with_name(
        bundle_manifest_path.name.replace(".bundle.manifest.json", ".output_health.json")
    )
    _output_health_stem = bundle_manifest_path.name.replace(".bundle.manifest.json", "")
    from .output_health import write_output_health
    # Collect expected SHAs from already-computed artifacts_list entries
    _exp_md_sha = next(
        (e["sha256"] for e in artifacts_list if e["role"] == ArtifactRole.CANONICAL_MD.value), None
    )
    _exp_chunk_sha = next(
        (e["sha256"] for e in artifacts_list if e["role"] == ArtifactRole.CHUNK_INDEX_JSONL.value), None
    )
    _exp_eval_sha = next(
        (e["sha256"] for e in artifacts_list if e["role"] == ArtifactRole.RETRIEVAL_EVAL_JSON.value), None
    )
    expected_sqlite_index_path = sqlite_indices[-1] if sqlite_indices else (
        final_chunk_index.with_suffix(".index.sqlite")
        if output_mode in ("retrieval", "dual") and final_chunk_index
        else None
    )
    excluded_noise_count = 0
    excluded_noise_samples: List[str] = []
    excluded_noise_truncated = False
    for summary in repo_summaries:
        noise = summary.get("excluded_noise") if isinstance(summary, dict) else None
        if not isinstance(noise, dict):
            continue
        excluded_noise_count += int(noise.get("count", 0) or 0)
        excluded_noise_truncated = excluded_noise_truncated or bool(noise.get("count_truncated"))
        for sample in noise.get("samples", []) or []:
            if isinstance(sample, str) and len(excluded_noise_samples) < NOISE_HYGIENE_SAMPLE_LIMIT:
                excluded_noise_samples.append(sample)
    excluded_noise = {
        "count": excluded_noise_count,
        "samples": excluded_noise_samples,
        "patterns": list(NOISE_HYGIENE_PATTERNS),
        "count_truncated": excluded_noise_truncated,
    }
    write_output_health(
        output_health_path,
        run_id=run_id,
        stem=_output_health_stem,
        primary_manifest_path=final_dump_index,
        canonical_md_path=final_canonical_md,
        chunk_index_path=final_chunk_index,
        dump_index_path=final_dump_index,
        sqlite_index_path=expected_sqlite_index_path,
        redact_secrets=redact_secrets,
        canonical_md_required=(output_mode in ("archive", "dual") or _exp_md_sha is not None),
        chunk_index_required=(output_mode in ("retrieval", "dual") or _exp_chunk_sha is not None),
        sqlite_index_required=bool(output_mode in ("retrieval", "dual") and final_chunk_index),
        expected_canonical_md_sha256=_exp_md_sha,
        expected_chunk_index_sha256=_exp_chunk_sha,
        retrieval_eval_path=retrieval_evals[-1] if retrieval_evals else None,
        retrieval_eval_sha256=_exp_eval_sha,
        excluded_noise=excluded_noise,
    )
    out_paths.append(output_health_path)
    _add_artifact(output_health_path, ArtifactRole.OUTPUT_HEALTH, "application/json")

    links = {}
    if canonical_dump_index_sha256:
        links["canonical_dump_index_sha256"] = canonical_dump_index_sha256

    config_sha256 = generator_info.get("config_sha256")
    if not config_sha256 or not re.fullmatch(r"[a-f0-9]{64}", config_sha256):
        raise ValueError("generator_info.config_sha256 (64 hex lowercase) is required for bundle manifest provenance")

    # Ensure deterministic artifact ordering for stable machine diffs
    artifacts_list.sort(key=lambda a: (a["role"], a["path"]))

    # Runtime provenance makes runtime/entry-point drift diagnosable from the
    # bundle itself (e.g. a service emitting from a stale build that no longer
    # matches the repository code). Absolute paths are nulled when redacting.
    from .bundle_identity import CANONICAL_BUNDLE_KIND, CANONICAL_BUNDLE_VERSION
    from .runtime_provenance import build_runtime_provenance
    from .snapshot_provenance import build_snapshot_provenance

    generator_block = {
        "name": generator_info.get("name", "repoground"),
        "version": generator_info.get("version", "unknown"),
        "config_sha256": config_sha256,
        "runtime": build_runtime_provenance(redact=redact_secrets),
    }
    snapshot_provenance = build_snapshot_provenance(repo_summaries, redact=redact_secrets)

    bundle_manifest = {
        "kind": CANONICAL_BUNDLE_KIND,
        "version": CANONICAL_BUNDLE_VERSION,
        "run_id": run_id,
        "created_at": clock.now_utc().strftime("%Y-%m-%dT%H:%M:%SZ"),
        "generator": generator_block,
        "snapshot_provenance": snapshot_provenance,
        "artifacts": artifacts_list,
        "links": links,
        "capabilities": {
            "fts5_bm25": bool(sqlite_indices),
            "redaction": redact_secrets
        }
    }
    _write_text_atomic(bundle_manifest_path, json.dumps(bundle_manifest, indent=2))
    out_paths.append(bundle_manifest_path)

    if final_canonical_md and final_chunk_index:
        from .citation_map import (
            produce_citation_map,
            check_manifest_coherence_for_citation_map,
        )

        # Guard: emit citation_map only for coherent canonical_md/chunk_index pairs.
        # Known pro-repo mismatch is a deliberate skip; malformed artifacts remain hard errors.
        coherence = check_manifest_coherence_for_citation_map(bundle_manifest_path)
        if coherence.coherent:
            citation_map_report = produce_citation_map(str(bundle_manifest_path))
            if citation_map_report.get("status") != "ok":
                raise RuntimeError(
                    "Failed to produce citation_map_jsonl: "
                    + "; ".join(citation_map_report.get("errors", []) or ["unknown error"])
                )

            citation_map_path = Path(citation_map_report["output_path"])
            out_paths.append(citation_map_path)
            if citation_map_path not in other_paths:
                other_paths.append(citation_map_path)
            _add_artifact(
                citation_map_path,
                ArtifactRole.CITATION_MAP_JSONL,
                "application/x-ndjson",
            )
            artifacts_list.sort(key=lambda a: (a["role"], a["path"]))
            bundle_manifest["artifacts"] = artifacts_list
            _write_text_atomic(bundle_manifest_path, json.dumps(bundle_manifest, indent=2))
        elif not coherence.skip_allowed:
            raise RuntimeError(
                "Cannot evaluate citation_map_jsonl coherence: "
                f"{coherence.reason}"
            )

    # Claim-evidence map: derived reference-only navigation/evidence index from
    # doc-freshness registry. Optional: production may fail if registry invalid.
    #
    # Registry path is derived from the *source repo context*, not from the
    # package install path. For single-repo bundles we use the scanned repo's
    # own docs/doc-freshness-registry.yml. Multi-repo aggregation is out of
    # scope for this implementation; when multiple repos are present we skip
    # claim-evidence-map production and leave the epistemic gap visible.
    claim_evidence_map_path = None
    claim_evidence_absence_reason: Optional[str] = None
    claim_evidence_registry_exists = False
    if len(repo_summaries) == 1:
        claim_evidence_registry_path = Path(repo_summaries[0]["root"]) / "docs" / "doc-freshness-registry.yml"
        claim_evidence_registry_exists = claim_evidence_registry_path.is_file()
        if not claim_evidence_registry_exists:
            claim_evidence_absence_reason = "no_registry"
    else:
        # Multi-repo claim_evidence_map aggregation remains out of scope.
        claim_evidence_registry_path = None
        claim_evidence_absence_reason = "multi_repo_out_of_scope"

    if claim_evidence_registry_path is not None and claim_evidence_registry_exists:
        from .claim_evidence_map import produce_claim_evidence_map

        claim_evidence_map_path = bundle_manifest_path.with_name(
            bundle_manifest_path.name.replace(
                ".bundle.manifest.json", ".claim_evidence_map.json"
            )
        )
        try:
            produce_claim_evidence_map(
                claim_evidence_registry_path,
                claim_evidence_map_path,
            )
        except Exception as exc:
            raise RuntimeError(
                "Failed to produce claim_evidence_map_json: " + str(exc)
            ) from exc
        else:
            if not claim_evidence_map_path.is_file():
                claim_evidence_absence_reason = "unexpected_missing_with_registry"
                claim_evidence_map_path = None
            else:
                claim_evidence_absence_reason = None
            if claim_evidence_map_path is not None:
                out_paths.append(claim_evidence_map_path)
                if claim_evidence_map_path not in other_paths:
                    other_paths.append(claim_evidence_map_path)
                _add_artifact(
                    claim_evidence_map_path,
                    ArtifactRole.CLAIM_EVIDENCE_MAP_JSON,
                    "application/json",
                )
                artifacts_list.sort(key=lambda a: (a["role"], a["path"]))
                bundle_manifest["artifacts"] = artifacts_list

    if claim_evidence_map_path is None:
        if claim_evidence_absence_reason is None:
            claim_evidence_absence_reason = "unexpected_missing_with_registry"
        links[CLAIM_EVIDENCE_MAP_ABSENCE_REASON_LINK_KEY] = claim_evidence_absence_reason
    else:
        links.pop(CLAIM_EVIDENCE_MAP_ABSENCE_REASON_LINK_KEY, None)
    bundle_manifest["links"] = links
    _write_text_atomic(bundle_manifest_path, json.dumps(bundle_manifest, indent=2))

    # Agent reading pack: compact navigation entry-point for LLM agents.
    # Produced LAST, from the finalized manifest, so it can reflect every other
    # artifact (including citation_map and output_health). Like output_health it
    # is emitted for every bundle; the producer adapts to whichever artifacts
    # are present.
    agent_reading_pack_path = None
    agent_entry_manifest_path = None
    from .agent_reading_pack import produce_agent_reading_pack

    pack_report = produce_agent_reading_pack(str(bundle_manifest_path))
    if pack_report.get("status") != "ok":
        raise RuntimeError(
            "Failed to produce agent_reading_pack: "
            + "; ".join(pack_report.get("errors", []) or ["unknown error"])
        )
    agent_reading_pack_path = Path(pack_report["output_path"])
    out_paths.append(agent_reading_pack_path)
    if agent_reading_pack_path not in other_paths:
        other_paths.append(agent_reading_pack_path)
    _add_artifact(
        agent_reading_pack_path,
        ArtifactRole.AGENT_READING_PACK,
        "text/markdown",
    )
    artifacts_list.sort(key=lambda a: (a["role"], a["path"]))
    bundle_manifest["artifacts"] = artifacts_list
    _write_text_atomic(bundle_manifest_path, json.dumps(bundle_manifest, indent=2))

    # ── Post-emit health + surface self-check (real-dump gate) ───────────────
    # output_health (above) is a PRE-emit signal anchored to the dump_index; it
    # cannot see the finalized surface (agent pack, claim map) and never implies
    # forensic-readiness. Persist post_emit_health and run a surface self-check
    # against the FINAL manifest so a stale runtime cannot silently emit a bundle
    # that lacks the claim-evidence-map surface while still looking healthy.
    #
    # Two-phase finalization: surface_links_coherent requires that the manifest
    # already carries the surface link pointers when the validator runs. We
    # therefore write an initial sidecar (links absent → surface_links_coherent
    # skipped), stamp the links into the manifest, then run a second validation
    # pass against the link-bearing manifest so the final persisted sidecar
    # actually validates the truly finished artifact.
    from .post_emit_health import (
        bind_post_emit_health_to_final_manifest,
        write_post_emit_health,
    )
    from .bundle_surface_validate import write_bundle_surface_validation

    post_health_path, _ = write_post_emit_health(str(bundle_manifest_path))
    out_paths.append(post_health_path)
    if post_health_path not in other_paths:
        other_paths.append(post_health_path)

    # A coherent claim-evidence-map surface is REQUIRED exactly when the bundle
    # is a single-repo dump whose source repo ships docs/doc-freshness-registry.yml.
    require_claim_surface = len(repo_summaries) == 1 and claim_evidence_registry_exists

    # ── Phase 1: initial surface validation (links not yet in manifest) ───────
    surface_path, surface_report_initial = write_bundle_surface_validation(
        str(bundle_manifest_path),
        require_claim_evidence_map=require_claim_surface,
    )
    out_paths.append(surface_path)
    if surface_path not in other_paths:
        other_paths.append(surface_path)

    # Record machine-readable pointers + initial verdict in links. The sidecars
    # are intentionally UNregistered as artifacts: a self-check must not verify
    # its own hash, and post_emit_health must not create manifest hash circularity.
    links["post_emit_health_path"] = post_health_path.name
    links["bundle_surface_validation_path"] = surface_path.name
    links["bundle_surface_validation_status"] = surface_report_initial["status"]
    bundle_manifest["links"] = links
    _write_text_atomic(bundle_manifest_path, json.dumps(bundle_manifest, indent=2))


    # Agent Entry Manifest: machine-readable navigation front door.
    # Produced after surface links are stamped but before the final surface
    # validation pass, so it can expose post_emit_health and
    # bundle_surface_validation links while the validator still sees the final
    # artifact-bearing manifest. The payload is intentionally self-excluding to
    # avoid a circular sha256 claim.
    from .agent_entry_manifest import produce_agent_entry_manifest

    if final_canonical_md:
        entry_report = produce_agent_entry_manifest(str(bundle_manifest_path))
        if entry_report.get("status") != "ok":
            raise RuntimeError(
                "Failed to produce agent_entry_manifest: "
                + "; ".join(entry_report.get("errors", []) or ["unknown error"])
            )
        agent_entry_manifest_path = Path(entry_report["output_path"])
        out_paths.append(agent_entry_manifest_path)
        if agent_entry_manifest_path not in other_paths:
            other_paths.append(agent_entry_manifest_path)
        _add_artifact(
            agent_entry_manifest_path,
            ArtifactRole.AGENT_ENTRY_MANIFEST,
            "application/json",
        )
        artifacts_list.sort(key=lambda a: (a["role"], a["path"]))
        bundle_manifest["artifacts"] = artifacts_list
        _write_text_atomic(bundle_manifest_path, json.dumps(bundle_manifest, indent=2))

    # ── Phase 2: final surface validation (links now present in manifest) ─────
    # The second pass runs against the link-bearing manifest, enabling
    # surface_links_coherent to resolve. Overwrite the sidecar in-place.
    _, surface_report = write_bundle_surface_validation(
        str(bundle_manifest_path),
        output_path=surface_path,
        require_claim_evidence_map=require_claim_surface,
    )

    # If the final status differs from the initial stamp, update the link so the
    # manifest accurately reflects the sidecar written to disk.
    if surface_report["status"] != surface_report_initial["status"]:
        links["bundle_surface_validation_status"] = surface_report["status"]
        bundle_manifest["links"] = links
        _write_text_atomic(bundle_manifest_path, json.dumps(bundle_manifest, indent=2))

    # Bind only after the last possible manifest rewrite. The sidecar is not a
    # manifest artifact, so this content hash is non-circular and survives a
    # byte-identical copy into an immutable generation.
    bind_post_emit_health_to_final_manifest(
        str(bundle_manifest_path),
        str(post_health_path),
    )
    # Hard, visible gate: when the claim-map surface is required, an active
    # DEFECT of the claim-map invariant — a silently absent claim map (no reason),
    # a present/announced-absent contradiction, or a stale pack placeholder —
    # blocks the run. The gate is deliberately scoped to the claim-map invariant
    # checks: a *declared* gap (claim_evidence_map_surface=blocked, e.g.
    # unexpected_missing_with_registry) is recorded but does not raise, and other
    # surface concerns (e.g. a failed post_emit_health) are recorded loudly via
    # the persisted sidecar + links.bundle_surface_validation_status rather than
    # aborting the whole dump.
    _invariant_checks = ("claim_evidence_map_surface", "agent_reading_pack_consistency")
    _blocking = [
        c for c in surface_report.get("checks", [])
        if c.get("name") in _invariant_checks and c.get("status") == "fail"
    ]
    if require_claim_surface and _blocking:
        failed = "; ".join(f"{c['name']}: {c.get('detail', '')}" for c in _blocking)
        raise RuntimeError(
            "Bundle surface self-check failed for a single-repo dump with a "
            "doc-freshness registry (claim-evidence-map surface required): "
            + failed
        )

    result = MergeArtifacts(
        index_json=final_index_json if extras and extras.json_sidecar else None,
        canonical_md=final_canonical_md,
        chunk_index=final_chunk_index,
        md_parts=verified_md,
        dump_index=final_dump_index,
        sqlite_index=sqlite_indices[-1] if sqlite_indices else None,
        retrieval_eval=retrieval_evals[-1] if retrieval_evals else None,
        derived_manifest=derived_manifests[-1] if derived_manifests else None,
        bundle_manifest=bundle_manifest_path,
        output_health=output_health_path,
        claim_evidence_map=claim_evidence_map_path,
        agent_reading_pack=agent_reading_pack_path,
        agent_entry_manifest=agent_entry_manifest_path,
        lens_cards=lens_cards_path,
        concept_cards=concept_cards_path,
        relation_cards=relation_cards_path,
        delta_json=delta_json_path,
        pr_delta_cards=pr_delta_cards_path,
        python_symbol_index=python_symbol_index_path,
        python_call_graph=python_call_graph_path,
        language_structure=language_structure_path,
        relationship_projection=relationship_projections[-1] if relationship_projections else None,
        other=other_paths,
        legacy_bundle_manifest=bundle_manifest_path,
    )
    if not publish_generation:
        return result
    return _publish_merge_artifact_generation(
        result,
        output_root=merges_dir,
        flat_bundle_manifest=bundle_manifest_path,
        extra_paths=out_paths,
    )
