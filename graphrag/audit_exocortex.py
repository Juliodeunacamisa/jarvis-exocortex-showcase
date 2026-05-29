"""Read-only Obsidian vault audit for EXOCORTEX.

The script scans a vault and writes a Markdown diagnostic report. It does not
move, rename, delete, or modify existing notes/resources. The only write is the
report file requested by ``--output``.

Checks included:
- orphan notes: 0 valid incoming note links and 0 valid outgoing note links;
- ghost resource links: PDF/PPTX/DOCX/etc. links that do not resolve locally;
- missing note links and links that point to directories;
- unreadable Markdown files;
- unreferenced resources that may be valuable ingestion candidates.

Usage:
    python3 -m graphrag.audit_exocortex \
      --vault /path/to/EXOCORTEX \
      --output /tmp/diagnostic_exocortex.md
"""

from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import unicodedata
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable
from urllib.parse import unquote, urlparse


IGNORED_DIRS = {
    ".git",
    ".obsidian",
    ".trash",
    "__pycache__",
    "node_modules",
}

RESOURCE_EXTENSIONS = {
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
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".gif",
    ".svg",
    ".mp3",
    ".mp4",
    ".mov",
    ".zip",
}

WIKILINK_RE = re.compile(r"(!?)\[\[([^\]]+)\]\]")
MARKDOWN_LINK_RE = re.compile(r"(!?)\[([^\]]*)\]\((<[^>]+>|[^)\n]+)\)")
TAG_RE = re.compile(r"(?<!\w)#([A-Za-z0-9_\-/]+)")


@dataclass(frozen=True)
class LinkOccurrence:
    source: str
    line: int
    syntax: str
    raw_target: str
    target: str
    label: str


@dataclass
class ResolvedLink:
    occurrence: LinkOccurrence
    status: str
    target_kind: str
    resolved_path: str = ""
    reason: str = ""
    candidates: list[str] = field(default_factory=list)


@dataclass
class NoteAudit:
    path: str
    title: str
    word_count: int
    tags: list[str]
    incoming: set[str] = field(default_factory=set)
    outgoing: set[str] = field(default_factory=set)
    links: list[ResolvedLink] = field(default_factory=list)
    suggested_neighbors: list[str] = field(default_factory=list)


@dataclass
class VaultAudit:
    vault_path: str
    generated_at: str
    notes: dict[str, NoteAudit]
    resources: list[str]
    unreadable_markdown: list[dict[str, str]]
    broken_resource_links: list[ResolvedLink]
    broken_note_links: list[ResolvedLink]
    directory_links: list[ResolvedLink]
    ambiguous_note_links: list[ResolvedLink]
    unreferenced_resources: list[str]
    duplicate_note_titles: dict[str, list[str]]


def normalize_text(value: str) -> str:
    value = unicodedata.normalize("NFC", unquote(value))
    return value.strip().replace("\\", "/")


def normalize_key(value: str) -> str:
    value = unicodedata.normalize("NFKD", unquote(value).lower())
    value = "".join(ch for ch in value if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", value.strip().replace("\\", "/"))


def compact_key(value: str) -> str:
    value = Path(value).stem
    value = re.sub(r"\s+\(\d+\)$", "", value)
    value = normalize_key(value)
    return re.sub(r"[^a-z0-9]+", "", value)


def strip_obsidian_suffix(target: str) -> str:
    target = target.split("|", 1)[0]
    target = target.split("#", 1)[0]
    target = target.split("^", 1)[0]
    return normalize_text(target)


def clean_markdown_target(target: str) -> str:
    target = target.strip()
    is_angle_wrapped = target.startswith("<") and target.endswith(">")
    if target.startswith("<") and target.endswith(">"):
        target = target[1:-1]
    # Drop optional Markdown title for common quoted-title form.
    if not is_angle_wrapped:
        for marker in (' "', " '"):
            if marker in target:
                target = target.split(marker, 1)[0]
    target = target.split("#", 1)[0]
    return normalize_text(target)


def is_external_target(target: str) -> bool:
    parsed = urlparse(target)
    return parsed.scheme in {"http", "https", "mailto", "obsidian", "app"}


def is_ignored(path: Path, vault: Path) -> bool:
    try:
        rel_parts = path.relative_to(vault).parts
    except ValueError:
        rel_parts = path.parts
    return any(part in IGNORED_DIRS for part in rel_parts)


def iter_files(vault: Path) -> Iterable[Path]:
    for path in vault.rglob("*"):
        if is_ignored(path, vault):
            continue
        if path.is_file():
            yield path


def relpath(path: Path, vault: Path) -> str:
    return path.relative_to(vault).as_posix()


def safe_read_text(path: Path) -> tuple[str, str]:
    try:
        return path.read_text(encoding="utf-8", errors="replace"), ""
    except OSError as exc:
        return "", f"{type(exc).__name__}: {exc}"


def extract_tags(text: str) -> list[str]:
    return sorted(set(TAG_RE.findall(text)))


def extract_links(note_path: str, text: str) -> list[LinkOccurrence]:
    links: list[LinkOccurrence] = []
    in_code_fence = False

    for line_no, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            in_code_fence = not in_code_fence
            continue
        if in_code_fence:
            continue

        for match in WIKILINK_RE.finditer(line):
            raw = match.group(2).strip()
            target = strip_obsidian_suffix(raw)
            label = raw.split("|", 1)[1].strip() if "|" in raw else ""
            links.append(
                LinkOccurrence(
                    source=note_path,
                    line=line_no,
                    syntax="embed_wikilink" if match.group(1) else "wikilink",
                    raw_target=raw,
                    target=target,
                    label=label,
                )
            )

        for match in MARKDOWN_LINK_RE.finditer(line):
            raw = match.group(3).strip()
            target = clean_markdown_target(raw)
            links.append(
                LinkOccurrence(
                    source=note_path,
                    line=line_no,
                    syntax="embed_markdown" if match.group(1) else "markdown",
                    raw_target=raw,
                    target=target,
                    label=match.group(2).strip(),
                )
            )

    return links


class VaultIndexes:
    def __init__(self, vault: Path) -> None:
        self.vault = vault
        self.note_paths: list[str] = []
        self.resource_paths: list[str] = []
        self.all_file_paths: set[str] = set()
        self.path_to_file: dict[str, str] = {}
        self.note_stems: dict[str, list[str]] = defaultdict(list)
        self.resource_names: dict[str, list[str]] = defaultdict(list)
        self.directory_keys: set[str] = set()

    def add_file(self, path: Path) -> None:
        rel = relpath(path, self.vault)
        norm_rel = normalize_key(rel)
        self.all_file_paths.add(rel)
        self.path_to_file[norm_rel] = rel

        suffix = path.suffix.lower()
        if suffix == ".md":
            self.note_paths.append(rel)
            self.note_stems[normalize_key(path.stem)].append(rel)
            self.note_stems[normalize_key(str(Path(rel).with_suffix("")))].append(rel)
        elif suffix in RESOURCE_EXTENSIONS:
            self.resource_paths.append(rel)
            self.resource_names[normalize_key(path.name)].append(rel)
            self.resource_names[compact_key(path.name)].append(rel)

    def add_directory(self, path: Path) -> None:
        if path == self.vault or is_ignored(path, self.vault):
            return
        self.directory_keys.add(normalize_key(relpath(path, self.vault)))

    def duplicate_titles(self) -> dict[str, list[str]]:
        return {
            title: sorted(set(paths))
            for title, paths in self.note_stems.items()
            if len(set(paths)) > 1 and "/" not in title
        }


def build_indexes(vault: Path) -> VaultIndexes:
    indexes = VaultIndexes(vault)
    for path in vault.rglob("*"):
        if is_ignored(path, vault):
            continue
        if path.is_dir():
            indexes.add_directory(path)
        elif path.is_file():
            indexes.add_file(path)
    indexes.note_paths.sort()
    indexes.resource_paths.sort()
    return indexes


def candidate_absolute_paths(source_rel: str, target: str, vault: Path) -> list[Path]:
    target = target.lstrip("/")
    source_dir = Path(source_rel).parent
    candidates: list[Path] = []
    if target.startswith("./") or target.startswith("../"):
        candidates.append((vault / source_dir / target).resolve(strict=False))
    else:
        candidates.append((vault / source_dir / target).resolve(strict=False))
        candidates.append((vault / target).resolve(strict=False))
    return candidates


def inside_vault(path: Path, vault: Path) -> bool:
    try:
        path.relative_to(vault)
        return True
    except ValueError:
        return False


def close_candidates(
    target: str,
    source_rel: str,
    indexes: VaultIndexes,
    kind: str,
    limit: int = 5,
) -> list[str]:
    target_name = Path(target).name
    source_dir = Path(source_rel).parent.as_posix()
    pool = indexes.resource_paths if kind == "resource" else indexes.note_paths

    scored: list[tuple[float, str]] = []
    compact_target = compact_key(target_name)
    normalized_target = normalize_key(target_name)
    for candidate in pool:
        candidate_name = Path(candidate).name
        compact_candidate = compact_key(candidate_name)
        score = difflib.SequenceMatcher(None, compact_target, compact_candidate).ratio()
        score = max(
            score,
            difflib.SequenceMatcher(None, normalized_target, normalize_key(candidate_name)).ratio(),
        )
        if Path(candidate).parent.as_posix() == source_dir:
            score += 0.15
        if Path(candidate).suffix.lower() == Path(target_name).suffix.lower():
            score += 0.1
        scored.append((score, candidate))

    scored.sort(key=lambda item: item[0], reverse=True)
    return [candidate for score, candidate in scored[:limit] if score >= 0.45]


def resolve_link(occ: LinkOccurrence, vault: Path, indexes: VaultIndexes) -> ResolvedLink:
    target = occ.target
    if not target:
        return ResolvedLink(occ, status="ignored", target_kind="empty", reason="empty target")
    if is_external_target(target):
        return ResolvedLink(occ, status="ok", target_kind="external", resolved_path=target)

    suffix = Path(target).suffix.lower()
    looks_like_resource = suffix in RESOURCE_EXTENSIONS
    looks_like_note = suffix == ".md" or not suffix

    for candidate_abs in candidate_absolute_paths(occ.source, target, vault):
        if not inside_vault(candidate_abs, vault):
            continue
        candidate_rel = relpath(candidate_abs, vault)
        norm_candidate = normalize_key(candidate_rel)
        if norm_candidate in indexes.directory_keys:
            return ResolvedLink(
                occ,
                status="broken",
                target_kind="directory",
                resolved_path=candidate_rel,
                reason="target points to a directory, not a file",
            )
        if norm_candidate in indexes.path_to_file:
            resolved = indexes.path_to_file[norm_candidate]
            kind = "note" if resolved.endswith(".md") else "resource"
            return ResolvedLink(occ, status="ok", target_kind=kind, resolved_path=resolved)

        if not suffix:
            md_rel = f"{candidate_rel}.md"
            if normalize_key(md_rel) in indexes.path_to_file:
                resolved = indexes.path_to_file[normalize_key(md_rel)]
                return ResolvedLink(occ, status="ok", target_kind="note", resolved_path=resolved)

    if looks_like_note and not looks_like_resource:
        key = normalize_key(Path(target).with_suffix("").as_posix())
        matches = indexes.note_stems.get(key) or indexes.note_stems.get(normalize_key(Path(target).stem))
        if matches:
            unique = sorted(set(matches))
            if len(unique) == 1:
                return ResolvedLink(occ, status="ok", target_kind="note", resolved_path=unique[0])
            return ResolvedLink(
                occ,
                status="ambiguous",
                target_kind="note",
                reason="multiple notes match this title",
                candidates=unique[:8],
            )

    kind = "resource" if looks_like_resource else "note"
    reason = "resource file not found" if kind == "resource" else "note not found"
    return ResolvedLink(
        occ,
        status="broken",
        target_kind=kind,
        reason=reason,
        candidates=close_candidates(target, occ.source, indexes, kind=kind),
    )


def word_count(text: str) -> int:
    return len(re.findall(r"\b\w+\b", text))


def suggest_neighbors(note: NoteAudit, all_notes: dict[str, NoteAudit], limit: int = 5) -> list[str]:
    note_dir = Path(note.path).parent
    note_tokens = set(re.findall(r"[a-z0-9]{3,}", normalize_key(note.title)))
    scored: list[tuple[int, str]] = []
    for other in all_notes.values():
        if other.path == note.path:
            continue
        score = 0
        if Path(other.path).parent == note_dir:
            score += 3
        if set(other.tags) & set(note.tags):
            score += 2
        other_tokens = set(re.findall(r"[a-z0-9]{3,}", normalize_key(other.title)))
        score += len(note_tokens & other_tokens)
        if score:
            scored.append((score, other.path))
    scored.sort(key=lambda item: (-item[0], item[1]))
    return [path for _, path in scored[:limit]]


def audit_vault(vault: Path) -> VaultAudit:
    vault = vault.expanduser().resolve()
    indexes = build_indexes(vault)
    notes: dict[str, NoteAudit] = {}
    unreadable: list[dict[str, str]] = []
    referenced_resources: set[str] = set()
    broken_resource_links: list[ResolvedLink] = []
    broken_note_links: list[ResolvedLink] = []
    directory_links: list[ResolvedLink] = []
    ambiguous_note_links: list[ResolvedLink] = []

    for note_rel in indexes.note_paths:
        note_abs = vault / note_rel
        text, error = safe_read_text(note_abs)
        if error:
            unreadable.append({"path": note_rel, "error": error})
            text = ""

        note = NoteAudit(
            path=note_rel,
            title=Path(note_rel).stem,
            word_count=word_count(text),
            tags=extract_tags(text),
        )
        notes[note_rel] = note

        for occ in extract_links(note_rel, text):
            resolved = resolve_link(occ, vault, indexes)
            note.links.append(resolved)
            if resolved.status == "ok" and resolved.target_kind == "note" and resolved.resolved_path != note_rel:
                note.outgoing.add(resolved.resolved_path)
            elif resolved.status == "ok" and resolved.target_kind == "resource":
                referenced_resources.add(resolved.resolved_path)
            elif resolved.status == "broken" and resolved.target_kind == "resource":
                broken_resource_links.append(resolved)
            elif resolved.status == "broken" and resolved.target_kind == "note":
                broken_note_links.append(resolved)
            elif resolved.status == "broken" and resolved.target_kind == "directory":
                directory_links.append(resolved)
            elif resolved.status == "ambiguous":
                ambiguous_note_links.append(resolved)

    for source in notes.values():
        for target in source.outgoing:
            if target in notes:
                notes[target].incoming.add(source.path)

    for note in notes.values():
        note.suggested_neighbors = suggest_neighbors(note, notes)

    unreferenced = sorted(set(indexes.resource_paths) - referenced_resources)
    return VaultAudit(
        vault_path=str(vault),
        generated_at=datetime.now(timezone.utc).isoformat(),
        notes=notes,
        resources=indexes.resource_paths,
        unreadable_markdown=unreadable,
        broken_resource_links=broken_resource_links,
        broken_note_links=broken_note_links,
        directory_links=directory_links,
        ambiguous_note_links=ambiguous_note_links,
        unreferenced_resources=unreferenced,
        duplicate_note_titles=indexes.duplicate_titles(),
    )


def link_line(link: ResolvedLink) -> str:
    occ = link.occurrence
    candidates = ", ".join(link.candidates[:5]) if link.candidates else ""
    return (
        f"| `{occ.source}:{occ.line}` | `{occ.target}` | {link.reason} | "
        f"{candidates or '-'} |"
    )


def markdown_table_header(columns: list[str]) -> str:
    return "| " + " | ".join(columns) + " |\n" + "| " + " | ".join("---" for _ in columns) + " |"


def render_report(audit: VaultAudit, max_rows: int = 80) -> str:
    notes = list(audit.notes.values())
    orphans = sorted(
        (note for note in notes if not note.incoming and not note.outgoing),
        key=lambda note: note.path,
    )
    weak_notes = sorted((note for note in notes if note.word_count < 40), key=lambda note: note.path)
    folder_counts = Counter(Path(note.path).parent.as_posix() for note in orphans)

    lines: list[str] = []
    lines.append("# Diagnostic EXOCORTEX")
    lines.append("")
    lines.append(f"- Generated: `{audit.generated_at}`")
    lines.append(f"- Vault: `{audit.vault_path}`")
    lines.append("- Mode: audit read-only. Existing notes/resources were not modified.")
    lines.append("")
    lines.append("## Summary")
    lines.append("")
    lines.append(markdown_table_header(["Metric", "Count"]))
    lines.append(f"| Markdown notes | {len(audit.notes)} |")
    lines.append(f"| Resource files | {len(audit.resources)} |")
    lines.append(f"| Orphan notes, 0 incoming and 0 outgoing | {len(orphans)} |")
    lines.append(f"| Broken resource links | {len(audit.broken_resource_links)} |")
    lines.append(f"| Broken note links | {len(audit.broken_note_links)} |")
    lines.append(f"| Links pointing to directories | {len(audit.directory_links)} |")
    lines.append(f"| Ambiguous note links | {len(audit.ambiguous_note_links)} |")
    lines.append(f"| Unreferenced resources | {len(audit.unreferenced_resources)} |")
    lines.append(f"| Unreadable Markdown files | {len(audit.unreadable_markdown)} |")
    lines.append(f"| Weak notes, < 40 words | {len(weak_notes)} |")
    lines.append("")

    lines.append("## Orphan Notes")
    lines.append("")
    if not orphans:
        lines.append("No strict orphan notes detected.")
    else:
        lines.append(markdown_table_header(["Note", "Words", "Suggested neighbors"]))
        for note in orphans[:max_rows]:
            suggestions = ", ".join(f"`{path}`" for path in note.suggested_neighbors[:3])
            lines.append(f"| `{note.path}` | {note.word_count} | {suggestions or '-'} |")
        if len(orphans) > max_rows:
            lines.append(f"\n_... {len(orphans) - max_rows} more orphan notes omitted._")
    lines.append("")

    lines.append("## Orphan Hotspots")
    lines.append("")
    if folder_counts:
        lines.append(markdown_table_header(["Folder", "Orphans"]))
        for folder, count in folder_counts.most_common(30):
            lines.append(f"| `{folder}` | {count} |")
    else:
        lines.append("No orphan hotspots.")
    lines.append("")

    lines.append("## Broken Resource Links")
    lines.append("")
    if audit.broken_resource_links:
        lines.append(markdown_table_header(["Source", "Target", "Reason", "Closest candidates"]))
        for link in audit.broken_resource_links[:max_rows]:
            lines.append(link_line(link))
        if len(audit.broken_resource_links) > max_rows:
            lines.append(f"\n_... {len(audit.broken_resource_links) - max_rows} more broken resource links omitted._")
    else:
        lines.append("No broken resource links detected.")
    lines.append("")

    lines.append("## Links Pointing To Directories")
    lines.append("")
    if audit.directory_links:
        lines.append(markdown_table_header(["Source", "Target", "Reason", "Closest candidates"]))
        for link in audit.directory_links[:max_rows]:
            lines.append(link_line(link))
    else:
        lines.append("No links pointing to directories detected.")
    lines.append("")

    lines.append("## Broken Note Links")
    lines.append("")
    if audit.broken_note_links:
        lines.append(markdown_table_header(["Source", "Target", "Reason", "Closest candidates"]))
        for link in audit.broken_note_links[:max_rows]:
            lines.append(link_line(link))
    else:
        lines.append("No broken note links detected.")
    lines.append("")

    lines.append("## Unreferenced Resources")
    lines.append("")
    if audit.unreferenced_resources:
        lines.append("These files exist locally but no Markdown note links to them yet.")
        lines.append("")
        lines.append(markdown_table_header(["Resource"]))
        for resource in audit.unreferenced_resources[:max_rows]:
            lines.append(f"| `{resource}` |")
        if len(audit.unreferenced_resources) > max_rows:
            lines.append(f"\n_... {len(audit.unreferenced_resources) - max_rows} more unreferenced resources omitted._")
    else:
        lines.append("No unreferenced resources detected.")
    lines.append("")

    lines.append("## Unreadable Markdown Files")
    lines.append("")
    if audit.unreadable_markdown:
        lines.append(markdown_table_header(["File", "Error"]))
        for item in audit.unreadable_markdown[:max_rows]:
            lines.append(f"| `{item['path']}` | {item['error']} |")
    else:
        lines.append("No unreadable Markdown files detected.")
    lines.append("")

    lines.append("## Duplicate Note Titles")
    lines.append("")
    if audit.duplicate_note_titles:
        lines.append(markdown_table_header(["Title", "Matching notes"]))
        for title, paths in list(audit.duplicate_note_titles.items())[:max_rows]:
            lines.append(f"| `{title}` | {', '.join(f'`{path}`' for path in paths[:8])} |")
    else:
        lines.append("No duplicate note titles detected.")
    lines.append("")

    lines.append("## Reading This Report")
    lines.append("")
    lines.append("- Orphan notes need semantic enrichment: at least one backlink, one outlink, or a parent index relationship.")
    lines.append("- Broken resource links are the priority for course material: the note points to a file that is not where the note says it is.")
    lines.append("- Unreferenced resources are ingestion opportunities: PDFs/PPTX/DOCX that exist but are not connected to the knowledge graph.")
    lines.append("- Directory links often explain Obsidian errors like `folder already exists`.")
    lines.append("")
    return "\n".join(lines)


def serializable_audit(audit: VaultAudit) -> dict:
    payload = asdict(audit)
    for note in payload["notes"].values():
        note["incoming"] = sorted(note["incoming"])
        note["outgoing"] = sorted(note["outgoing"])
    return payload


def default_vault() -> Path:
    env_vault = os.getenv("VAULT_PATH")
    if env_vault:
        return Path(env_vault)
    here = Path(__file__).resolve()
    if len(here.parents) > 4:
        return here.parents[4]
    return Path.cwd()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Audit an Obsidian vault without modifying existing files.")
    parser.add_argument("--vault", default=str(default_vault()), help="Path to the Obsidian vault.")
    parser.add_argument(
        "--output",
        default="diagnostic_exocortex.md",
        help="Markdown report path. Relative paths are resolved from the current directory.",
    )
    parser.add_argument("--json-output", default="", help="Optional JSON output path for machine processing.")
    parser.add_argument("--max-rows", type=int, default=80, help="Maximum rows per report section.")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    vault = Path(args.vault).expanduser().resolve()
    if not vault.exists():
        raise SystemExit(f"Vault path does not exist: {vault}")
    if not vault.is_dir():
        raise SystemExit(f"Vault path is not a directory: {vault}")

    audit = audit_vault(vault)
    output = Path(args.output).expanduser()
    if not output.is_absolute():
        output = Path.cwd() / output
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(render_report(audit, max_rows=args.max_rows), encoding="utf-8")

    if args.json_output:
        json_output = Path(args.json_output).expanduser()
        if not json_output.is_absolute():
            json_output = Path.cwd() / json_output
        json_output.parent.mkdir(parents=True, exist_ok=True)
        json_output.write_text(
            json.dumps(serializable_audit(audit), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    orphan_count = sum(1 for note in audit.notes.values() if not note.incoming and not note.outgoing)
    print(f"Diagnostic written to: {output}")
    print(f"Notes: {len(audit.notes)}")
    print(f"Resources: {len(audit.resources)}")
    print(f"Orphan notes: {orphan_count}")
    print(f"Broken resource links: {len(audit.broken_resource_links)}")
    print(f"Unreferenced resources: {len(audit.unreferenced_resources)}")
    print(f"Unreadable Markdown files: {len(audit.unreadable_markdown)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
