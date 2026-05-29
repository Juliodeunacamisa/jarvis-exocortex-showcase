"""Bulk course-folder reconciler for the EXOCORTEX Obsidian vault.

This tool is built for the practical workflow where course material is already
downloaded somewhere on the Mac, often in iCloud Drive. Give it a whole folder;
it compares that folder against the vault, detects duplicates, finds files that
can repair broken Obsidian links, infers a likely course, and writes a Markdown
plan plus an optional JSON manifest.

Default mode is dry-run. Existing notes/resources are not modified unless
``--apply`` is explicitly provided, and even then the default apply target is a
staging batch folder, not the curated course notes.

Usage:
    python3 -B -m graphrag.course_bulk_import \
      --source "/path/to/course/folder" \
      --vault /path/to/EXOCORTEX \
      --output /tmp/import_cours_plan.md

    # Optional, after reviewing the plan:
    python3 -B -m graphrag.course_bulk_import \
      --source "/path/to/course/folder" \
      --vault /path/to/EXOCORTEX \
      --output /tmp/import_cours_plan.md \
      --apply --copy-mode staged

    # More surgical: only copy files that exactly repair existing ghost links.
    python3 -B -m graphrag.course_bulk_import \
      --source "/path/to/course/folder" \
      --vault /path/to/EXOCORTEX \
      --output /tmp/import_cours_repairs.md \
      --apply --copy-mode repairs
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import unicodedata
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

try:  # pragma: no cover - exercised when run as a package.
    from .audit_exocortex import (
        RESOURCE_EXTENSIONS,
        audit_vault,
        compact_key,
        normalize_key,
        relpath,
    )
except ImportError:  # pragma: no cover - allows direct local execution.
    from audit_exocortex import (  # type: ignore
        RESOURCE_EXTENSIONS,
        audit_vault,
        compact_key,
        normalize_key,
        relpath,
    )


IGNORED_DIRS = {
    ".git",
    ".obsidian",
    ".trash",
    "__MACOSX",
    "__pycache__",
    "node_modules",
}

COURSE_FILE_EXTENSIONS = {
    ".pdf",
    ".ppt",
    ".pptx",
    ".doc",
    ".docx",
    ".xls",
    ".xlsx",
    ".csv",
    ".txt",
    ".rtf",
    ".epub",
    ".key",
    ".pages",
    ".numbers",
}

IMAGE_EXTENSIONS = {
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".gif",
    ".svg",
}

STOPWORDS = {
    "and",
    "aux",
    "avec",
    "case",
    "chapter",
    "chapitre",
    "cours",
    "course",
    "courses",
    "des",
    "doc",
    "docs",
    "documents",
    "dossier",
    "final",
    "for",
    "from",
    "gabarit",
    "index",
    "kedge",
    "laval",
    "lecture",
    "module",
    "notes",
    "presentation",
    "projet",
    "project",
    "raw",
    "readings",
    "report",
    "res",
    "ressources",
    "resources",
    "seance",
    "session",
    "slides",
    "team",
    "the",
    "travaux",
}

COURSE_CODE_RE = re.compile(r"\b[A-Z]{2,6}[\s_-]?\d{3,5}[A-Z]?\b")
CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
UNSAFE_FILENAME_RE = re.compile(r"[/:]")


@dataclass
class HashResult:
    sha256: str = ""
    error: str = ""
    skipped: str = ""


@dataclass
class SourceFile:
    abs_path: str
    rel_path: str
    name: str
    extension: str
    size_bytes: int
    modified_at: str
    sha256: str = ""
    read_error: str = ""
    hash_skipped: str = ""
    sanitized_name: str = ""
    warnings: list[str] = field(default_factory=list)


@dataclass
class CourseProfile:
    name: str
    managed_dir: str
    attachment_dir: str
    raw_dirs: list[str]
    tokens: list[str]
    course_codes: list[str]


@dataclass
class BrokenResourceTarget:
    source_note: str
    line: int
    wanted_target: str
    expected_path: str
    compact_name: str


@dataclass
class ImportDecision:
    source: SourceFile
    action: str
    reason: str
    course: str = ""
    confidence: str = ""
    score: float = 0.0
    suggested_destination: str = ""
    duplicate_candidates: list[str] = field(default_factory=list)
    repair_targets: list[BrokenResourceTarget] = field(default_factory=list)
    applied_path: str = ""
    apply_error: str = ""


@dataclass
class ImportPlan:
    generated_at: str
    source_path: str
    vault_path: str
    mode: str
    batch_id: str
    decisions: list[ImportDecision]
    unreadable_source_files: list[SourceFile]
    unsupported_files: list[str]
    vault_hash_errors: list[dict[str, str]]
    staging_root: str


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def batch_id() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def normalize_filename(name: str) -> str:
    name = unicodedata.normalize("NFC", name).strip()
    name = CONTROL_CHAR_RE.sub(" ", name)
    name = UNSAFE_FILENAME_RE.sub("-", name)
    name = re.sub(r"\s+", " ", name)
    if not name:
        return "untitled"
    if name in {".", ".."}:
        return f"file_{name.replace('.', '_')}"
    return name


def markdown_escape(value: str) -> str:
    return value.replace("|", "\\|").replace("\n", " ")


def tokens_for(value: str) -> set[str]:
    normalized = normalize_key(value)
    raw_tokens = re.findall(r"[a-z0-9]{3,}", normalized)
    return {token for token in raw_tokens if token not in STOPWORDS}


def course_codes_for(value: str) -> set[str]:
    codes = COURSE_CODE_RE.findall(value.upper())
    return {re.sub(r"[\s_-]+", "", code) for code in codes}


def resource_match_key(name: str) -> str:
    """Match renamed copies like ``file (1).pptx`` without mixing extensions."""

    return f"{compact_key(name)}::{Path(name).suffix.lower()}"


def is_ignored(path: Path, root: Path) -> bool:
    try:
        parts = path.relative_to(root).parts
    except ValueError:
        parts = path.parts
    return any(part in IGNORED_DIRS or part.startswith(".") for part in parts)


def iter_files(root: Path) -> Iterable[Path]:
    for dirpath, dirnames, filenames in os.walk(root):
        current = Path(dirpath)
        dirnames[:] = [
            name
            for name in dirnames
            if not is_ignored(current / name, root)
        ]
        for filename in filenames:
            path = current / filename
            if is_ignored(path, root):
                continue
            yield path


def hash_file(path: Path, max_hash_mb: int) -> HashResult:
    try:
        size = path.stat().st_size
    except OSError as exc:
        return HashResult(error=f"{type(exc).__name__}: {exc}")

    max_bytes = max_hash_mb * 1024 * 1024
    if max_hash_mb >= 0 and size > max_bytes:
        return HashResult(skipped=f"larger than {max_hash_mb} MB")

    digest = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError as exc:
        return HashResult(error=f"{type(exc).__name__}: {exc}")
    return HashResult(sha256=digest.hexdigest())


def source_file_from_path(source_root: Path, path: Path, max_hash_mb: int) -> SourceFile:
    try:
        stat = path.stat()
        size = stat.st_size
        modified_at = datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat()
    except OSError as exc:
        size = 0
        modified_at = ""
        return SourceFile(
            abs_path=str(path),
            rel_path=path.name,
            name=path.name,
            extension=path.suffix.lower(),
            size_bytes=size,
            modified_at=modified_at,
            read_error=f"{type(exc).__name__}: {exc}",
            sanitized_name=normalize_filename(path.name),
        )

    hash_result = hash_file(path, max_hash_mb=max_hash_mb)
    rel = path.relative_to(source_root).as_posix()
    sanitized = normalize_filename(path.name)
    warnings: list[str] = []
    if sanitized != path.name:
        warnings.append(f"filename would be normalized to `{sanitized}`")
    if hash_result.error:
        warnings.append("file could not be read or hashed")
    if hash_result.skipped:
        warnings.append(hash_result.skipped)

    return SourceFile(
        abs_path=str(path),
        rel_path=rel,
        name=path.name,
        extension=path.suffix.lower(),
        size_bytes=size,
        modified_at=modified_at,
        sha256=hash_result.sha256,
        read_error=hash_result.error,
        hash_skipped=hash_result.skipped,
        sanitized_name=sanitized,
        warnings=warnings,
    )


def build_source_inventory(
    source_root: Path,
    include_images: bool,
    max_hash_mb: int,
) -> tuple[list[SourceFile], list[str]]:
    supported_exts = set(COURSE_FILE_EXTENSIONS)
    if include_images:
        supported_exts |= IMAGE_EXTENSIONS

    files: list[SourceFile] = []
    unsupported: list[str] = []
    for path in iter_files(source_root):
        ext = path.suffix.lower()
        if ext not in supported_exts:
            unsupported.append(path.relative_to(source_root).as_posix())
            continue
        files.append(source_file_from_path(source_root, path, max_hash_mb=max_hash_mb))
    files.sort(key=lambda item: item.rel_path)
    unsupported.sort()
    return files, unsupported


def build_vault_resource_indexes(
    vault: Path,
    max_hash_mb: int,
) -> tuple[
    dict[str, list[str]],
    dict[str, list[str]],
    dict[str, list[str]],
    list[dict[str, str]],
]:
    by_hash: dict[str, list[str]] = defaultdict(list)
    by_name: dict[str, list[str]] = defaultdict(list)
    by_compact: dict[str, list[str]] = defaultdict(list)
    hash_errors: list[dict[str, str]] = []

    resource_exts = set(RESOURCE_EXTENSIONS) | COURSE_FILE_EXTENSIONS | IMAGE_EXTENSIONS
    for path in iter_files(vault):
        if path.suffix.lower() not in resource_exts:
            continue
        rel = relpath(path, vault)
        by_name[normalize_key(path.name)].append(rel)
        by_compact[compact_key(path.name)].append(rel)
        hash_result = hash_file(path, max_hash_mb=max_hash_mb)
        if hash_result.sha256:
            by_hash[hash_result.sha256].append(rel)
        elif hash_result.error:
            hash_errors.append({"path": rel, "error": hash_result.error})

    return by_hash, by_name, by_compact, hash_errors


def safe_read_excerpt(path: Path, max_chars: int = 20000) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")[:max_chars]
    except OSError:
        return ""


def discover_course_profiles(vault: Path) -> list[CourseProfile]:
    managed_root = vault / "30_Resources" / "Res_Laval_Courses"
    raw_root = vault / "30_Resources" / "Res_Raw_Courses"
    if not managed_root.exists():
        return []

    raw_dirs = [path for path in raw_root.iterdir() if path.is_dir()] if raw_root.exists() else []
    profiles: list[CourseProfile] = []
    for course_dir in sorted(path for path in managed_root.iterdir() if path.is_dir()):
        course_name = course_dir.name
        token_source_parts = [course_name]
        code_source_parts = [course_name]

        for md_path in course_dir.rglob("*.md"):
            token_source_parts.append(md_path.name)
            excerpt = safe_read_excerpt(md_path)
            token_source_parts.append(excerpt[:3000])
            code_source_parts.append(excerpt)

        raw_matches: list[str] = []
        course_tokens = tokens_for(course_name)
        for raw_dir in raw_dirs:
            raw_tokens = tokens_for(raw_dir.name)
            if course_tokens & raw_tokens:
                raw_matches.append(relpath(raw_dir, vault))
                token_source_parts.append(raw_dir.name)

        tokens = sorted(tokens_for(" ".join(token_source_parts)))
        codes = sorted(course_codes_for(" ".join(code_source_parts)))
        profiles.append(
            CourseProfile(
                name=course_name,
                managed_dir=relpath(course_dir, vault),
                attachment_dir=relpath(course_dir / "_attachments", vault),
                raw_dirs=raw_matches,
                tokens=tokens,
                course_codes=codes,
            )
        )
    return profiles


def infer_course(
    source_file: SourceFile,
    profiles: list[CourseProfile],
) -> tuple[str, float, str]:
    haystack = f"{source_file.rel_path} {source_file.name}"
    file_tokens = tokens_for(haystack)
    file_codes = course_codes_for(haystack)

    scored: list[tuple[float, str]] = []
    compact_haystack = compact_key(haystack)
    for profile in profiles:
        score = 0.0
        profile_tokens = set(profile.tokens)
        profile_codes = set(profile.course_codes)
        code_overlap = file_codes & profile_codes
        if code_overlap:
            score += 12.0 + 4.0 * len(code_overlap)

        token_overlap = file_tokens & profile_tokens
        score += len(token_overlap) * 1.4

        if compact_key(profile.name) and compact_key(profile.name) in compact_haystack:
            score += 6.0

        for raw_dir in profile.raw_dirs:
            if compact_key(Path(raw_dir).name) in compact_haystack:
                score += 6.0

        if score:
            scored.append((score, profile.name))

    if not scored:
        return "", 0.0, ""
    scored.sort(reverse=True)
    score, course = scored[0]
    confidence = "high" if score >= 10 else "medium" if score >= 4 else "low"
    if score < 2.5:
        return "", score, ""
    return course, score, confidence


def expected_path_for_broken_target(vault: Path, source_note: str, wanted_target: str) -> str:
    source_parent = Path(source_note).parent
    target = wanted_target.lstrip("/")
    if target.startswith("./") or target.startswith("../"):
        expected_abs = (vault / source_parent / target).resolve(strict=False)
    else:
        expected_abs = (vault / source_parent / target).resolve(strict=False)
    try:
        return expected_abs.relative_to(vault).as_posix()
    except ValueError:
        return ""


def collect_broken_resource_targets(vault: Path, skip_audit: bool) -> dict[str, list[BrokenResourceTarget]]:
    if skip_audit:
        return {}
    audit = audit_vault(vault)
    targets: dict[str, list[BrokenResourceTarget]] = defaultdict(list)
    for broken in audit.broken_resource_links:
        occ = broken.occurrence
        expected = expected_path_for_broken_target(vault, occ.source, occ.target)
        if not expected:
            continue
        target = BrokenResourceTarget(
            source_note=occ.source,
            line=occ.line,
            wanted_target=occ.target,
            expected_path=expected,
            compact_name=resource_match_key(Path(occ.target).name),
        )
        targets[target.compact_name].append(target)
    return targets


def suggested_stage_destination(
    staging_root: Path,
    batch: str,
    course: str,
    source_file: SourceFile,
) -> str:
    course_part = course or "_Unsorted"
    clean_rel_parts = [normalize_filename(part) for part in Path(source_file.rel_path).parts[:-1]]
    clean_name = source_file.sanitized_name or normalize_filename(source_file.name)
    return (staging_root / batch / course_part / Path(*clean_rel_parts) / clean_name).as_posix()


def choose_decision(
    source_file: SourceFile,
    profiles: list[CourseProfile],
    vault_hashes: dict[str, list[str]],
    vault_names: dict[str, list[str]],
    vault_compact: dict[str, list[str]],
    broken_targets: dict[str, list[BrokenResourceTarget]],
    staging_root: Path,
    batch: str,
) -> ImportDecision:
    if source_file.read_error:
        return ImportDecision(
            source=source_file,
            action="unreadable",
            reason="source file could not be read; iCloud may not have downloaded it locally, or it is locked/corrupt",
        )

    repair_targets = broken_targets.get(resource_match_key(source_file.name), [])
    if repair_targets:
        course, score, confidence = infer_course(source_file, profiles)
        exact_duplicates = vault_hashes.get(source_file.sha256, []) if source_file.sha256 else []
        return ImportDecision(
            source=source_file,
            action="repair_ghost_link",
            reason=(
                "file name matches one or more broken Obsidian resource links; "
                "copying to the expected path can repair the note without editing Markdown"
            ),
            course=course,
            confidence=confidence,
            score=score,
            suggested_destination=repair_targets[0].expected_path,
            duplicate_candidates=sorted(exact_duplicates)[:8],
            repair_targets=repair_targets[:8],
        )

    exact_duplicates = vault_hashes.get(source_file.sha256, []) if source_file.sha256 else []
    if exact_duplicates:
        return ImportDecision(
            source=source_file,
            action="already_in_vault",
            reason="same SHA-256 hash already exists in the vault",
            duplicate_candidates=sorted(exact_duplicates)[:8],
        )

    name_matches = sorted(set(vault_names.get(normalize_key(source_file.name), [])))
    compact_matches = sorted(set(vault_compact.get(compact_key(source_file.name), [])))
    likely_duplicates = sorted(set(name_matches + compact_matches))
    if likely_duplicates:
        course, score, confidence = infer_course(source_file, profiles)
        return ImportDecision(
            source=source_file,
            action="review_possible_duplicate",
            reason="same or near-same filename exists in the vault, but hash did not prove equality",
            course=course,
            confidence=confidence,
            score=score,
            duplicate_candidates=likely_duplicates[:8],
        )

    course, score, confidence = infer_course(source_file, profiles)
    destination = suggested_stage_destination(staging_root, batch, course, source_file)
    if course:
        return ImportDecision(
            source=source_file,
            action="stage_new_course_resource",
            reason="new file with a likely course match; stage it before curated ingestion",
            course=course,
            confidence=confidence,
            score=score,
            suggested_destination=destination,
        )

    return ImportDecision(
        source=source_file,
        action="stage_unsorted_review",
        reason="new file but course inference is weak; stage for human/JARVIS review",
        suggested_destination=destination,
    )


def unique_destination(path: Path) -> Path:
    if not path.exists():
        return path
    stem = path.stem
    suffix = path.suffix
    parent = path.parent
    for index in range(1, 1000):
        candidate = parent / f"{stem} ({index}){suffix}"
        if not candidate.exists():
            return candidate
    raise FileExistsError(f"could not find a free destination for {path}")


def apply_plan(vault: Path, plan: ImportPlan, copy_mode: str) -> None:
    for decision in plan.decisions:
        if copy_mode == "repairs" and decision.action != "repair_ghost_link":
            continue
        if copy_mode == "staged" and decision.action not in {
            "repair_ghost_link",
            "stage_new_course_resource",
            "stage_unsorted_review",
        }:
            continue

        source = Path(decision.source.abs_path)
        if copy_mode == "repairs" and decision.action == "repair_ghost_link":
            destination_rel = decision.suggested_destination
            destination = vault / destination_rel
        else:
            destination = Path(decision.suggested_destination)

        try:
            destination.parent.mkdir(parents=True, exist_ok=True)
            final_destination = unique_destination(destination)
            shutil.copy2(source, final_destination)
            decision.applied_path = final_destination.as_posix()
        except OSError as exc:
            decision.apply_error = f"{type(exc).__name__}: {exc}"


def build_plan(
    source: Path,
    vault: Path,
    staging_root: Path,
    include_images: bool,
    skip_audit: bool,
    max_hash_mb: int,
    mode: str,
    batch: str,
) -> ImportPlan:
    source_files, unsupported = build_source_inventory(
        source,
        include_images=include_images,
        max_hash_mb=max_hash_mb,
    )
    profiles = discover_course_profiles(vault)
    vault_hashes, vault_names, vault_compact, hash_errors = build_vault_resource_indexes(
        vault,
        max_hash_mb=max_hash_mb,
    )
    broken_targets = collect_broken_resource_targets(vault, skip_audit=skip_audit)

    decisions = [
        choose_decision(
            source_file,
            profiles=profiles,
            vault_hashes=vault_hashes,
            vault_names=vault_names,
            vault_compact=vault_compact,
            broken_targets=broken_targets,
            staging_root=staging_root,
            batch=batch,
        )
        for source_file in source_files
    ]
    unreadable = [decision.source for decision in decisions if decision.action == "unreadable"]
    return ImportPlan(
        generated_at=utc_now(),
        source_path=str(source),
        vault_path=str(vault),
        mode=mode,
        batch_id=batch,
        decisions=decisions,
        unreadable_source_files=unreadable,
        unsupported_files=unsupported,
        vault_hash_errors=hash_errors,
        staging_root=str(staging_root),
    )


def table_header(columns: list[str]) -> list[str]:
    return [
        "| " + " | ".join(columns) + " |",
        "| " + " | ".join("---" for _ in columns) + " |",
    ]


def short_size(size: int) -> str:
    if size >= 1024 * 1024:
        return f"{size / (1024 * 1024):.1f} MB"
    if size >= 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size} B"


def render_decision_table(decisions: list[ImportDecision], max_rows: int) -> list[str]:
    lines = table_header(["File", "Action", "Course", "Reason", "Destination / candidates"])
    for decision in decisions[:max_rows]:
        if decision.repair_targets:
            destination = "<br>".join(
                f"`{target.expected_path}` from `{target.source_note}:{target.line}`"
                for target in decision.repair_targets[:3]
            )
        elif decision.duplicate_candidates:
            destination = "<br>".join(f"`{item}`" for item in decision.duplicate_candidates[:3])
        else:
            destination = f"`{decision.suggested_destination}`" if decision.suggested_destination else "-"
        course = decision.course or "-"
        if decision.confidence:
            course = f"{course} ({decision.confidence}, {decision.score:.1f})"
        lines.append(
            "| "
            + " | ".join(
                [
                    f"`{markdown_escape(decision.source.rel_path)}`<br>{short_size(decision.source.size_bytes)}",
                    f"`{decision.action}`",
                    markdown_escape(course),
                    markdown_escape(decision.reason),
                    destination,
                ]
            )
            + " |"
        )
    return lines


def render_plan(plan: ImportPlan, max_rows: int) -> str:
    action_counts = Counter(decision.action for decision in plan.decisions)
    course_counts = Counter(
        decision.course or "_Unsorted"
        for decision in plan.decisions
        if decision.action in {"repair_ghost_link", "stage_new_course_resource", "stage_unsorted_review"}
    )
    applied = [decision for decision in plan.decisions if decision.applied_path]
    apply_errors = [decision for decision in plan.decisions if decision.apply_error]

    lines: list[str] = []
    lines.append("# Plan d'import cours EXOCORTEX")
    lines.append("")
    lines.append(f"- Generated: `{plan.generated_at}`")
    lines.append(f"- Source folder: `{plan.source_path}`")
    lines.append(f"- Vault: `{plan.vault_path}`")
    lines.append(f"- Mode: `{plan.mode}`")
    lines.append(f"- Batch: `{plan.batch_id}`")
    lines.append(f"- Staging root: `{plan.staging_root}`")
    lines.append("")
    lines.append("## Lecture rapide")
    lines.append("")
    lines.append("- Objectif: transformer un dossier de cours brut en plan d'import vérifiable.")
    lines.append("- Par défaut, ce rapport ne modifie pas le coffre Obsidian.")
    lines.append("- Les fichiers `repair_ghost_link` sont les plus précieux: ils peuvent réparer des liens Obsidian morts sans réécrire les notes.")
    lines.append("- Les fichiers `stage_new_course_resource` sont nouveaux et classables; ils doivent être ingérés ensuite par JARVIS/Claude/Codex.")
    lines.append("- Les fichiers `stage_unsorted_review` demandent une décision humaine ou une meilleure règle de classification.")
    lines.append("")
    lines.append("## Statistiques")
    lines.append("")
    lines.extend(table_header(["Metric", "Value"]))
    lines.append(f"| Source files analysed | {len(plan.decisions)} |")
    lines.append(f"| Unsupported files ignored | {len(plan.unsupported_files)} |")
    lines.append(f"| Unreadable source files | {len(plan.unreadable_source_files)} |")
    lines.append(f"| Vault hash errors | {len(plan.vault_hash_errors)} |")
    lines.append("")
    lines.append("### Actions")
    lines.append("")
    lines.extend(table_header(["Action", "Count"]))
    for action, count in sorted(action_counts.items()):
        lines.append(f"| `{action}` | {count} |")
    lines.append("")
    lines.append("### Cours inférés")
    lines.append("")
    lines.extend(table_header(["Course", "Count"]))
    for course, count in course_counts.most_common():
        lines.append(f"| `{course}` | {count} |")
    lines.append("")

    for title, action in [
        ("Réparations de liens fantômes", "repair_ghost_link"),
        ("Nouvelles ressources classées", "stage_new_course_resource"),
        ("Doublons exacts déjà dans le vault", "already_in_vault"),
        ("Doublons possibles à revoir", "review_possible_duplicate"),
        ("À classer manuellement", "stage_unsorted_review"),
        ("Fichiers illisibles", "unreadable"),
    ]:
        selected = [decision for decision in plan.decisions if decision.action == action]
        lines.append(f"## {title}")
        lines.append("")
        if not selected:
            lines.append("- Aucun.")
            lines.append("")
            continue
        lines.extend(render_decision_table(selected, max_rows=max_rows))
        if len(selected) > max_rows:
            lines.append(f"\n_Only first {max_rows} rows shown._")
        lines.append("")

    if applied:
        lines.append("## Copies effectuées")
        lines.append("")
        lines.extend(table_header(["Source", "Destination"]))
        for decision in applied[:max_rows]:
            lines.append(f"| `{markdown_escape(decision.source.rel_path)}` | `{decision.applied_path}` |")
        if len(applied) > max_rows:
            lines.append(f"\n_Only first {max_rows} rows shown._")
        lines.append("")

    if apply_errors:
        lines.append("## Erreurs de copie")
        lines.append("")
        lines.extend(table_header(["Source", "Error"]))
        for decision in apply_errors[:max_rows]:
            lines.append(f"| `{markdown_escape(decision.source.rel_path)}` | {markdown_escape(decision.apply_error)} |")
        lines.append("")

    if plan.unsupported_files:
        lines.append("## Fichiers ignorés")
        lines.append("")
        for item in plan.unsupported_files[:max_rows]:
            lines.append(f"- `{item}`")
        if len(plan.unsupported_files) > max_rows:
            lines.append(f"- ... {len(plan.unsupported_files) - max_rows} more")
        lines.append("")

    if plan.vault_hash_errors:
        lines.append("## Fichiers du vault non hashables")
        lines.append("")
        lines.extend(table_header(["Path", "Error"]))
        for item in plan.vault_hash_errors[:max_rows]:
            lines.append(f"| `{item['path']}` | {markdown_escape(item['error'])} |")
        lines.append("")

    lines.append("## Prochaine étape recommandée")
    lines.append("")
    lines.append("1. Lire les lignes `repair_ghost_link`; ce sont les victoires rapides.")
    lines.append("2. Si le plan est cohérent, relancer avec `--apply --copy-mode staged` pour créer un batch propre.")
    lines.append("3. Lancer ensuite l'ingestion JARVIS/GraphRAG sur le batch validé.")
    lines.append("4. Ne passer en `--copy-mode repairs` que si tu veux réparer les liens Obsidian existants sans modifier les Markdown.")
    lines.append("")
    return "\n".join(lines)


def write_json_manifest(plan: ImportPlan, output: Path) -> None:
    payload = asdict(plan)
    output.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Plan a bulk course-folder import into EXOCORTEX.")
    parser.add_argument("--source", required=True, help="Downloaded course folder to analyse.")
    parser.add_argument("--vault", default="/path/to/EXOCORTEX", help="Obsidian vault root.")
    parser.add_argument("--output", required=True, help="Markdown report path to write.")
    parser.add_argument(
        "--manifest-json",
        default="",
        help="Optional JSON manifest path. Defaults to the Markdown output with .json suffix.",
    )
    parser.add_argument(
        "--staging-root",
        default="30_Resources/Res_Raw_Courses/_Incoming_Batches",
        help="Vault-relative or absolute staging root for staged apply mode.",
    )
    parser.add_argument(
        "--copy-mode",
        choices=["staged", "repairs"],
        default="staged",
        help="With --apply, copy staged imports or only exact ghost-link repairs.",
    )
    parser.add_argument("--apply", action="store_true", help="Actually copy files. Dry-run by default.")
    parser.add_argument("--include-images", action="store_true", help="Include common image files.")
    parser.add_argument("--skip-audit", action="store_true", help="Skip broken-link matching for a faster run.")
    parser.add_argument(
        "--max-hash-mb",
        type=int,
        default=1024,
        help="Skip SHA-256 hashing for files larger than this size. Use -1 for no limit.",
    )
    parser.add_argument("--max-rows", type=int, default=80, help="Maximum rows per report section.")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    source = Path(args.source).expanduser().resolve()
    vault = Path(args.vault).expanduser().resolve()
    output = Path(args.output).expanduser().resolve()

    if not source.exists() or not source.is_dir():
        raise SystemExit(f"source folder does not exist or is not a directory: {source}")
    if not vault.exists() or not vault.is_dir():
        raise SystemExit(f"vault folder does not exist or is not a directory: {vault}")

    staging_root_arg = Path(args.staging_root).expanduser()
    staging_root = staging_root_arg if staging_root_arg.is_absolute() else vault / staging_root_arg
    batch = batch_id()
    mode = f"apply:{args.copy_mode}" if args.apply else "dry-run"

    plan = build_plan(
        source=source,
        vault=vault,
        staging_root=staging_root,
        include_images=args.include_images,
        skip_audit=args.skip_audit,
        max_hash_mb=args.max_hash_mb,
        mode=mode,
        batch=batch,
    )
    if args.apply:
        apply_plan(vault=vault, plan=plan, copy_mode=args.copy_mode)

    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(render_plan(plan, max_rows=args.max_rows), encoding="utf-8")

    json_output = (
        Path(args.manifest_json).expanduser().resolve()
        if args.manifest_json
        else output.with_suffix(".json")
    )
    write_json_manifest(plan, json_output)

    print(f"Import plan written to: {output}")
    print(f"JSON manifest written to: {json_output}")
    print(f"Mode: {mode}")
    print(f"Files analysed: {len(plan.decisions)}")
    for action, count in sorted(Counter(decision.action for decision in plan.decisions).items()):
        print(f"{action}: {count}")


if __name__ == "__main__":
    main()
