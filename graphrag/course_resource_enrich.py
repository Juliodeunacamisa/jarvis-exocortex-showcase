"""Enrich course resources for Obsidian and GraphRAG.

The goal is to turn opaque course attachments into durable memory:

- PPTX files become full slide-by-slide Markdown extracts.
- PPT/PPTX files can be converted to PDF previews when a local converter is
  available.
- PDFs and DOCX files become page/paragraph Markdown extracts.
- Chapter notes receive a managed block linking to the extracted source text
  and, when available, embedding the PDF preview.

Default mode is dry-run. Use ``--apply`` to write Markdown extracts and update
notes. Use ``--convert-pdf`` to attempt PPT/PPTX to PDF conversion.

Example:
    python3 -B -m graphrag.course_resource_enrich \
      --course-dir /path/to/EXOCORTEX/30_Resources/Res_Laval_Courses/Approvisionnement_Partenariats \
      --output /tmp/approvisionnement_resource_enrich.md \
      --apply --convert-pdf
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import tempfile
import unicodedata
import zipfile
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable
import xml.etree.ElementTree as ET

try:  # pragma: no cover - package execution.
    from .course_chapter_ingest import (
        markdown_link,
        normalize_text,
        rel_link,
        resource_icon,
        safe_filename,
        shape_texts,
        slugify,
        sorted_slide_paths,
    )
except ImportError:  # pragma: no cover - direct local execution.
    from course_chapter_ingest import (  # type: ignore
        markdown_link,
        normalize_text,
        rel_link,
        resource_icon,
        safe_filename,
        shape_texts,
        slugify,
        sorted_slide_paths,
    )


RESOURCE_EXTENSIONS = {".ppt", ".pptx", ".pdf", ".doc", ".docx"}
TEXT_EXTRACT_DIR = "Text_Extracts"
MANAGED_BLOCK_START = "<!-- JARVIS_SOURCE_ENRICHMENT_START -->"
MANAGED_BLOCK_END = "<!-- JARVIS_SOURCE_ENRICHMENT_END -->"


@dataclass
class LinkedResource:
    path: str
    notes: list[str]


@dataclass
class ExtractResult:
    source_path: str
    source_type: str
    notes: list[str]
    text_extract_path: str = ""
    text_status: str = "planned"
    text_error: str = ""
    text_chars: int = 0
    units: int = 0
    pdf_preview_path: str = ""
    pdf_status: str = "not_requested"
    pdf_error: str = ""


@dataclass
class EnrichmentPlan:
    generated_at: str
    mode: str
    course_dir: str
    output_dir: str
    converter: str
    results: list[ExtractResult]
    ignored_links: list[str]
    note_updates: dict[str, list[str]]
    archived_stale_extracts: list[str] = field(default_factory=list)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def markdown_escape(value: str) -> str:
    return value.replace("|", "\\|").replace("\n", " ")


def path_key(path: Path) -> str:
    return unicodedata.normalize("NFC", path.resolve(strict=False).as_posix())


def is_generated_extract(path: Path, course_dir: Path) -> bool:
    try:
        return path.relative_to(course_dir).parts[0] == TEXT_EXTRACT_DIR
    except (ValueError, IndexError):
        return False


def strip_markdown_target(target: str) -> str:
    target = target.strip()
    if target.startswith("<") and target.endswith(">"):
        target = target[1:-1]
    if "#" in target:
        target = target.split("#", 1)[0]
    return target.strip()


def markdown_targets(text: str) -> Iterable[str]:
    for match in re.finditer(r"!?\[[^\]]*\]\((<[^>]+>|[^)\n]+)\)", text):
        yield strip_markdown_target(match.group(1))
    for match in re.finditer(r"!?\[\[([^\]]+)\]\]", text):
        raw = match.group(1).split("|", 1)[0]
        raw = raw.split("#", 1)[0]
        yield raw.strip()


def resolve_target(note_path: Path, target: str, course_dir: Path) -> Path | None:
    if not target or re.match(r"^[a-z]+:", target, flags=re.IGNORECASE):
        return None
    target = target.replace("\\", "/")
    candidates: list[Path] = []
    if target.startswith("/"):
        candidates.append(course_dir.anchor and Path(target) or course_dir / target.lstrip("/"))
    else:
        candidates.append(note_path.parent / target)
        candidates.append(course_dir / target)
    for candidate in candidates:
        resolved = candidate.resolve(strict=False)
        if resolved.exists() and resolved.suffix.lower() in RESOURCE_EXTENSIONS:
            return resolved
    return None


def discover_linked_resources(course_dir: Path) -> tuple[list[LinkedResource], list[str]]:
    resources: dict[str, set[str]] = defaultdict(set)
    ignored: list[str] = []

    for note in sorted(course_dir.rglob("*.md")):
        if is_generated_extract(note, course_dir):
            continue
        try:
            text = note.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            ignored.append(f"{note}: {type(exc).__name__}: {exc}")
            continue
        for target in markdown_targets(text):
            resolved = resolve_target(note, target, course_dir)
            if resolved:
                resources[path_key(resolved)].add(path_key(note))

    # Also include orphan attachments, because the whole point is to make
    # source files discoverable even when a note forgot to link them.
    attachments = course_dir / "_attachments"
    if attachments.exists():
        for path in sorted(attachments.rglob("*")):
            if path.is_file() and path.suffix.lower() in RESOURCE_EXTENSIONS:
                resources.setdefault(path_key(path), set())

    return [
        LinkedResource(path=path, notes=sorted(notes))
        for path, notes in sorted(resources.items())
    ], ignored


def relationship_targets(zip_file: zipfile.ZipFile, rels_path: str) -> dict[str, str]:
    if rels_path not in zip_file.namelist():
        return {}
    try:
        tree = ET.fromstring(zip_file.read(rels_path))
    except ET.ParseError:
        return {}
    targets: dict[str, str] = {}
    for rel in tree:
        rel_type = rel.attrib.get("Type", "")
        target = rel.attrib.get("Target", "")
        if target:
            targets[rel_type] = target
    return targets


def normalize_zip_target(base: str, target: str) -> str:
    base_path = Path(base).parent
    normalized = (base_path / target).as_posix()
    parts: list[str] = []
    for part in normalized.split("/"):
        if part == "..":
            if parts:
                parts.pop()
        elif part and part != ".":
            parts.append(part)
    return "/".join(parts)


def speaker_notes_for_slide(zip_file: zipfile.ZipFile, slide_path: str) -> list[str]:
    slide_name = Path(slide_path).name
    rels_path = f"ppt/slides/_rels/{slide_name}.rels"
    targets = relationship_targets(zip_file, rels_path)
    notes_target = ""
    for rel_type, target in targets.items():
        if rel_type.endswith("/notesSlide"):
            notes_target = target
            break
    if not notes_target:
        return []
    notes_path = normalize_zip_target(slide_path, notes_target)
    if notes_path not in zip_file.namelist():
        return []
    return shape_texts(zip_file.read(notes_path))


def extract_pptx_payload(path: Path) -> tuple[str, int, list[dict[str, object]]]:
    with zipfile.ZipFile(path) as archive:
        slides: list[dict[str, object]] = []
        for index, slide_path in enumerate(sorted_slide_paths(archive), start=1):
            shape_lines = shape_texts(archive.read(slide_path))
            notes = speaker_notes_for_slide(archive, slide_path)
            title = ""
            for line in shape_lines:
                cleaned = normalize_text(line)
                if len(cleaned) >= 4:
                    title = cleaned[:160]
                    break
            slides.append(
                {
                    "number": index,
                    "title": title or f"Slide {index}",
                    "text": shape_lines,
                    "notes": notes,
                }
            )
    all_text = "\n".join(
        "\n".join([*(slide["text"] or []), *(slide["notes"] or [])])
        for slide in slides
    )
    return all_text, len(slides), slides


def extract_docx_payload(path: Path) -> tuple[str, int, list[str]]:
    with zipfile.ZipFile(path) as archive:
        if "word/document.xml" not in archive.namelist():
            raise ValueError("word/document.xml not found")
        tree = ET.fromstring(archive.read("word/document.xml"))
    paragraphs: list[str] = []
    for paragraph in tree.findall(".//{http://schemas.openxmlformats.org/wordprocessingml/2006/main}p"):
        chunks = [
            node.text or ""
            for node in paragraph.findall(".//{http://schemas.openxmlformats.org/wordprocessingml/2006/main}t")
        ]
        text = normalize_text("".join(chunks))
        if text:
            paragraphs.append(text)
    return "\n".join(paragraphs), len(paragraphs), paragraphs


def extract_pdf_payload(path: Path) -> tuple[str, int, list[str]]:
    try:
        import fitz  # type: ignore
    except ImportError as exc:
        raise RuntimeError("PyMuPDF/fitz is not installed, PDF extraction unavailable") from exc

    pages: list[str] = []
    with fitz.open(path) as document:
        for page in document:
            pages.append(normalize_text(page.get_text("text")))
    return "\n\n".join(pages), len(pages), pages


def text_extract_path(course_dir: Path, source: Path) -> Path:
    rel = source.relative_to(course_dir).with_suffix("")
    ext_token = source.suffix.lower().lstrip(".") or "file"
    slug = slugify(f"{rel.as_posix()}_{ext_token}", max_len=140)
    return course_dir / TEXT_EXTRACT_DIR / f"{slug}_extract.md"


def render_pptx_extract(
    source: Path,
    course_dir: Path,
    linked_notes: list[str],
    slide_count: int,
    slides: list[dict[str, object]],
) -> str:
    title = source.stem
    lines: list[str] = []
    lines.append("---")
    lines.append("type: source_extract")
    lines.append("source_type: pptx")
    lines.append(f"source_file: {json.dumps(source.relative_to(course_dir).as_posix(), ensure_ascii=False)}")
    lines.append(f"slide_count: {slide_count}")
    lines.append(f"generated: {datetime.now().strftime('%Y-%m-%d')}")
    lines.append("tags: [source-extract, pptx, course-memory]")
    lines.append("---")
    lines.append("")
    lines.append(f"# Transcription PPTX — {title}")
    lines.append("")
    lines.append("## Source")
    lines.append("")
    rel_source = rel_link(course_dir / TEXT_EXTRACT_DIR / "dummy.md", source)
    lines.append(f"- Fichier original: {markdown_link(source.name, rel_source)}")
    for note in linked_notes:
        note_path = Path(note)
        lines.append(f"- Note liée: {markdown_link(note_path.stem, rel_link(course_dir / TEXT_EXTRACT_DIR / 'dummy.md', note_path))}")
    lines.append("")
    lines.append("## Texte complet des slides")
    lines.append("")
    for slide in slides:
        number = slide["number"]
        slide_title = normalize_text(str(slide["title"]))
        lines.append(f"### Slide {number} — {slide_title}")
        lines.append("")
        text_lines = [normalize_text(str(item)) for item in (slide["text"] or [])]
        if text_lines:
            for item in text_lines:
                lines.append(f"- {item}")
        else:
            lines.append("- Aucun texte extractible sur cette slide.")
        notes = [normalize_text(str(item)) for item in (slide["notes"] or [])]
        if notes:
            lines.append("")
            lines.append("Notes présentateur:")
            for item in notes:
                lines.append(f"- {item}")
        lines.append("")
    return "\n".join(lines)


def render_docx_extract(
    source: Path,
    course_dir: Path,
    linked_notes: list[str],
    paragraphs: list[str],
) -> str:
    lines: list[str] = []
    lines.append("---")
    lines.append("type: source_extract")
    lines.append("source_type: docx")
    lines.append(f"source_file: {json.dumps(source.relative_to(course_dir).as_posix(), ensure_ascii=False)}")
    lines.append(f"paragraph_count: {len(paragraphs)}")
    lines.append(f"generated: {datetime.now().strftime('%Y-%m-%d')}")
    lines.append("tags: [source-extract, docx, course-memory]")
    lines.append("---")
    lines.append("")
    lines.append(f"# Transcription DOCX — {source.stem}")
    lines.append("")
    for note in linked_notes:
        note_path = Path(note)
        lines.append(f"- Note liée: {markdown_link(note_path.stem, rel_link(course_dir / TEXT_EXTRACT_DIR / 'dummy.md', note_path))}")
    lines.append("")
    lines.append("## Texte complet")
    lines.append("")
    for index, paragraph in enumerate(paragraphs, start=1):
        lines.append(f"{index}. {paragraph}")
    lines.append("")
    return "\n".join(lines)


def render_pdf_extract(
    source: Path,
    course_dir: Path,
    linked_notes: list[str],
    pages: list[str],
) -> str:
    lines: list[str] = []
    lines.append("---")
    lines.append("type: source_extract")
    lines.append("source_type: pdf")
    lines.append(f"source_file: {json.dumps(source.relative_to(course_dir).as_posix(), ensure_ascii=False)}")
    lines.append(f"page_count: {len(pages)}")
    lines.append(f"generated: {datetime.now().strftime('%Y-%m-%d')}")
    lines.append("tags: [source-extract, pdf, course-memory]")
    lines.append("---")
    lines.append("")
    lines.append(f"# Transcription PDF — {source.stem}")
    lines.append("")
    rel_source = rel_link(course_dir / TEXT_EXTRACT_DIR / "dummy.md", source)
    lines.append(f"- Fichier original: {markdown_link(source.name, rel_source)}")
    for note in linked_notes:
        note_path = Path(note)
        lines.append(f"- Note liée: {markdown_link(note_path.stem, rel_link(course_dir / TEXT_EXTRACT_DIR / 'dummy.md', note_path))}")
    lines.append("")
    lines.append("## Texte complet par page")
    lines.append("")
    for index, page in enumerate(pages, start=1):
        lines.append(f"### Page {index}")
        lines.append("")
        lines.append(page or "_Aucun texte extractible sur cette page._")
        lines.append("")
    return "\n".join(lines)


def powerpoint_converter_available() -> bool:
    return Path("/Applications/Microsoft PowerPoint.app").exists()


def libreoffice_command() -> str:
    for candidate in ("soffice", "libreoffice"):
        path = shutil.which(candidate)
        if path:
            return path
    app = Path("/Applications/LibreOffice.app/Contents/MacOS/soffice")
    return str(app) if app.exists() else ""


def choose_converter(requested: str) -> str:
    if requested == "none":
        return "none"
    if requested == "libreoffice":
        return "libreoffice" if libreoffice_command() else "none"
    if requested == "powerpoint":
        return "powerpoint" if powerpoint_converter_available() else "none"
    if libreoffice_command():
        return "libreoffice"
    if powerpoint_converter_available():
        return "powerpoint"
    return "none"


def convert_with_libreoffice(source: Path, target_pdf: Path) -> tuple[str, str]:
    command = libreoffice_command()
    if not command:
        return "error", "LibreOffice/soffice not found"
    target_pdf.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as temp_dir:
        result = subprocess.run(
            [
                command,
                "--headless",
                "--convert-to",
                "pdf",
                "--outdir",
                temp_dir,
                str(source),
            ],
            capture_output=True,
            text=True,
            timeout=180,
        )
        if result.returncode != 0:
            return "error", (result.stderr or result.stdout).strip()
        produced = Path(temp_dir) / f"{source.stem}.pdf"
        if not produced.exists():
            candidates = list(Path(temp_dir).glob("*.pdf"))
            if not candidates:
                return "error", "LibreOffice did not produce a PDF"
            produced = candidates[0]
        shutil.move(str(produced), str(target_pdf))
    return "converted", ""


def convert_with_powerpoint(source: Path, target_pdf: Path) -> tuple[str, str]:
    if not powerpoint_converter_available():
        return "error", "Microsoft PowerPoint.app not found"
    target_pdf.parent.mkdir(parents=True, exist_ok=True)
    script = r'''
on run argv
    set inputPath to item 1 of argv
    set outputPath to item 2 of argv
    set inputFile to POSIX file inputPath
    set outputFile to POSIX file outputPath
    tell application "Microsoft PowerPoint"
        activate
        open inputFile
        delay 1
        set deckRef to active presentation
        save deckRef in outputFile as save as PDF
        close deckRef saving no
    end tell
end run
'''
    result = subprocess.run(
        ["osascript", "-e", script, str(source), str(target_pdf)],
        capture_output=True,
        text=True,
        timeout=240,
    )
    if result.returncode != 0:
        return "error", (result.stderr or result.stdout).strip()
    if not target_pdf.exists():
        return "error", "PowerPoint command finished but PDF was not created"
    return "converted", ""


def convert_to_pdf(source: Path, converter: str, apply: bool) -> tuple[str, str, str]:
    if source.suffix.lower() not in {".ppt", ".pptx"}:
        return "", "not_applicable", ""
    target_pdf = source.with_suffix(".pdf")
    if target_pdf.exists():
        return str(target_pdf), "already_present", ""
    if converter == "none":
        return str(target_pdf), "converter_unavailable", "No local PPT/PPTX to PDF converter available"
    if not apply:
        return str(target_pdf), f"planned_{converter}", ""
    if converter == "libreoffice":
        status, error = convert_with_libreoffice(source, target_pdf)
    elif converter == "powerpoint":
        status, error = convert_with_powerpoint(source, target_pdf)
    else:
        status, error = "converter_unavailable", f"Unsupported converter: {converter}"
    return str(target_pdf), status, error


def extract_resource(
    resource: LinkedResource,
    course_dir: Path,
    output_dir: Path,
    converter: str,
    convert_pdf: bool,
    apply: bool,
) -> ExtractResult:
    source = Path(resource.path)
    suffix = source.suffix.lower()
    result = ExtractResult(
        source_path=str(source),
        source_type=suffix.lstrip("."),
        notes=resource.notes,
    )

    if convert_pdf:
        pdf_path, pdf_status, pdf_error = convert_to_pdf(source, converter, apply=apply)
        result.pdf_preview_path = pdf_path
        result.pdf_status = pdf_status
        result.pdf_error = pdf_error

    extract_path = text_extract_path(course_dir, source)
    result.text_extract_path = str(extract_path)
    try:
        if suffix == ".pptx":
            full_text, units, slides = extract_pptx_payload(source)
            result.units = units
            result.text_chars = len(full_text)
            content = render_pptx_extract(source, course_dir, resource.notes, units, slides)
        elif suffix == ".docx":
            full_text, units, paragraphs = extract_docx_payload(source)
            result.units = units
            result.text_chars = len(full_text)
            content = render_docx_extract(source, course_dir, resource.notes, paragraphs)
        elif suffix == ".pdf":
            full_text, units, pages = extract_pdf_payload(source)
            result.units = units
            result.text_chars = len(full_text)
            content = render_pdf_extract(source, course_dir, resource.notes, pages)
        elif suffix == ".ppt":
            result.text_status = "unsupported_binary_ppt"
            result.text_error = "Legacy .ppt text extraction is not supported without conversion/OCR"
            return result
        elif suffix == ".doc":
            result.text_status = "unsupported_binary_doc"
            result.text_error = "Legacy .doc text extraction is not supported without conversion"
            return result
        else:
            result.text_status = "unsupported"
            result.text_error = f"Unsupported extension: {suffix}"
            return result
        if apply:
            extract_path.parent.mkdir(parents=True, exist_ok=True)
            extract_path.write_text(content, encoding="utf-8")
            result.text_status = "written"
        else:
            result.text_status = "planned"
    except Exception as exc:  # noqa: BLE001 - report per-file failures, do not abort batch.
        result.text_status = "error"
        result.text_error = f"{type(exc).__name__}: {exc}"
    return result


def note_managed_entries(note: Path, results: list[ExtractResult]) -> list[str]:
    lines: list[str] = []
    for result in sorted(results, key=lambda item: item.source_path):
        source = Path(result.source_path)
        if result.text_extract_path and result.text_status in {"written", "planned"}:
            extract = Path(result.text_extract_path)
            lines.append(
                f"- {resource_icon(source.suffix.lower())} Source indexée: "
                f"{markdown_link(source.name, rel_link(note, extract))}"
            )
        if result.pdf_preview_path and result.pdf_status in {"converted", "already_present", "planned_powerpoint", "planned_libreoffice"}:
            pdf_path = Path(result.pdf_preview_path)
            if pdf_path.exists() or result.pdf_status.startswith("planned"):
                rel_pdf = rel_link(note, pdf_path).removeprefix("./")
                lines.append(f"  - Aperçu Obsidian: ![[{rel_pdf}]]")
    return lines


def replace_managed_block(note_text: str, block: str) -> str:
    pattern = re.compile(
        rf"\n?{re.escape(MANAGED_BLOCK_START)}.*?{re.escape(MANAGED_BLOCK_END)}\n?",
        flags=re.DOTALL,
    )
    if pattern.search(note_text):
        return pattern.sub("\n" + block.rstrip() + "\n\n", note_text)
    marker = "\n## Liens de connaissance"
    if marker in note_text:
        return note_text.replace(marker, "\n" + block.rstrip() + "\n" + marker, 1)
    marker = "\n---"
    if marker in note_text:
        return note_text.replace(marker, "\n" + block.rstrip() + "\n" + marker, 1)
    return note_text.rstrip() + "\n\n" + block.rstrip() + "\n"


def update_notes_with_results(results: list[ExtractResult], apply: bool) -> dict[str, list[str]]:
    by_note: dict[str, list[ExtractResult]] = defaultdict(list)
    for result in results:
        for note in result.notes:
            by_note[note].append(result)

    updates: dict[str, list[str]] = {}
    for note_str, note_results in sorted(by_note.items()):
        note = Path(note_str)
        entries = note_managed_entries(note, note_results)
        if not entries:
            continue
        block_lines = [MANAGED_BLOCK_START, "## Sources indexées", ""]
        block_lines.extend(entries)
        block_lines.extend(["", MANAGED_BLOCK_END])
        block = "\n".join(block_lines)
        updates[note_str] = entries
        if apply:
            text = note.read_text(encoding="utf-8", errors="replace")
            note.write_text(replace_managed_block(text, block), encoding="utf-8")
    return updates


def archive_stale_extracts(course_dir: Path, results: list[ExtractResult], apply: bool) -> list[str]:
    extract_dir = course_dir / TEXT_EXTRACT_DIR
    if not extract_dir.exists():
        return []
    expected = {
        path_key(Path(result.text_extract_path))
        for result in results
        if result.text_extract_path and result.text_status in {"written", "planned"}
    }
    stale = [
        path
        for path in sorted(extract_dir.glob("*.md"))
        if path_key(path) not in expected
    ]
    if not stale:
        return []
    archive_dir = (
        course_dir
        / ".trash"
        / TEXT_EXTRACT_DIR
        / f"_Archive_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
    )
    archived: list[str] = []
    if apply:
        archive_dir.mkdir(parents=True, exist_ok=True)
    for path in stale:
        destination = archive_dir / path.name
        archived.append(str(destination if apply else path))
        if apply:
            shutil.move(str(path), str(destination))
    return archived


def build_plan(
    course_dir: Path,
    converter_request: str,
    convert_pdf: bool,
    apply: bool,
    prune_stale: bool,
) -> EnrichmentPlan:
    resources, ignored = discover_linked_resources(course_dir)
    converter = choose_converter(converter_request) if convert_pdf else "none"
    output_dir = course_dir / TEXT_EXTRACT_DIR
    results = [
        extract_resource(
            resource,
            course_dir=course_dir,
            output_dir=output_dir,
            converter=converter,
            convert_pdf=convert_pdf,
            apply=apply,
        )
        for resource in resources
    ]
    note_updates = update_notes_with_results(results, apply=apply)
    archived = archive_stale_extracts(course_dir, results, apply=apply) if prune_stale else []
    return EnrichmentPlan(
        generated_at=utc_now(),
        mode="apply" if apply else "dry-run",
        course_dir=str(course_dir),
        output_dir=str(output_dir),
        converter=converter,
        results=results,
        ignored_links=ignored,
        note_updates=note_updates,
        archived_stale_extracts=archived,
    )


def render_report(plan: EnrichmentPlan, max_rows: int) -> str:
    text_counts = defaultdict(int)
    pdf_counts = defaultdict(int)
    for result in plan.results:
        text_counts[result.text_status] += 1
        pdf_counts[result.pdf_status] += 1

    lines: list[str] = []
    lines.append("# Enrichissement ressources cours")
    lines.append("")
    lines.append(f"- Generated: `{plan.generated_at}`")
    lines.append(f"- Mode: `{plan.mode}`")
    lines.append(f"- Course dir: `{plan.course_dir}`")
    lines.append(f"- Extract dir: `{plan.output_dir}`")
    lines.append(f"- PDF converter: `{plan.converter}`")
    lines.append("")
    lines.append("## Statistiques")
    lines.append("")
    lines.append("| Metric | Value |")
    lines.append("| --- | --- |")
    lines.append(f"| Resources analysed | {len(plan.results)} |")
    lines.append(f"| Notes updated/planned | {len(plan.note_updates)} |")
    lines.append(f"| Ignored/broken links | {len(plan.ignored_links)} |")
    lines.append(f"| Stale extracts archived/planned | {len(plan.archived_stale_extracts)} |")
    lines.append("")
    lines.append("### Extraction texte")
    lines.append("")
    lines.append("| Status | Count |")
    lines.append("| --- | --- |")
    for status, count in sorted(text_counts.items()):
        lines.append(f"| `{status}` | {count} |")
    lines.append("")
    lines.append("### Conversion PDF")
    lines.append("")
    lines.append("| Status | Count |")
    lines.append("| --- | --- |")
    for status, count in sorted(pdf_counts.items()):
        lines.append(f"| `{status}` | {count} |")
    lines.append("")
    lines.append("## Ressources")
    lines.append("")
    lines.append("| Source | Type | Text | Chars | Units | PDF | Notes |")
    lines.append("| --- | --- | --- | --- | --- | --- | --- |")
    for result in plan.results[:max_rows]:
        notes = "<br>".join(f"`{Path(note).name}`" for note in result.notes[:4]) or "-"
        text = result.text_status
        if result.text_error:
            text += f": {result.text_error}"
        pdf = result.pdf_status
        if result.pdf_error:
            pdf += f": {result.pdf_error}"
        lines.append(
            "| "
            + " | ".join(
                [
                    f"`{markdown_escape(Path(result.source_path).name)}`",
                    f"`{result.source_type}`",
                    markdown_escape(text),
                    str(result.text_chars),
                    str(result.units),
                    markdown_escape(pdf),
                    notes,
                ]
            )
            + " |"
        )
    if len(plan.results) > max_rows:
        lines.append(f"\n_Only first {max_rows} rows shown._")
    if plan.ignored_links:
        lines.append("")
        lines.append("## Liens ignorés")
        lines.append("")
        for item in plan.ignored_links[:max_rows]:
            lines.append(f"- `{item}`")
    if plan.archived_stale_extracts:
        lines.append("")
        lines.append("## Extraits obsolètes archivés")
        lines.append("")
        for item in plan.archived_stale_extracts[:max_rows]:
            lines.append(f"- `{item}`")
    lines.append("")
    return "\n".join(lines)


def write_manifest(plan: EnrichmentPlan, output: Path) -> None:
    output.write_text(json.dumps(asdict(plan), ensure_ascii=False, indent=2), encoding="utf-8")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Enrich course attachments into Markdown memory.")
    parser.add_argument("--course-dir", required=True, help="Obsidian course folder.")
    parser.add_argument("--output", required=True, help="Markdown report path.")
    parser.add_argument("--manifest-json", default="", help="Optional JSON manifest path.")
    parser.add_argument("--apply", action="store_true", help="Write extracts/update notes.")
    parser.add_argument("--convert-pdf", action="store_true", help="Convert PPT/PPTX resources to PDF previews.")
    parser.add_argument(
        "--prune-stale",
        action="store_true",
        help="Archive generated extracts that are no longer referenced by the current manifest.",
    )
    parser.add_argument(
        "--converter",
        choices=["auto", "powerpoint", "libreoffice", "none"],
        default="auto",
        help="PDF converter to use when --convert-pdf is enabled.",
    )
    parser.add_argument("--max-rows", type=int, default=120)
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    course_dir = Path(args.course_dir).expanduser().resolve()
    output = Path(args.output).expanduser().resolve()
    if not course_dir.exists() or not course_dir.is_dir():
        raise SystemExit(f"course dir does not exist: {course_dir}")

    plan = build_plan(
        course_dir=course_dir,
        converter_request=args.converter,
        convert_pdf=args.convert_pdf,
        apply=args.apply,
        prune_stale=args.prune_stale,
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(render_report(plan, max_rows=args.max_rows), encoding="utf-8")
    manifest = Path(args.manifest_json).expanduser().resolve() if args.manifest_json else output.with_suffix(".json")
    write_manifest(plan, manifest)

    print(f"Resource enrichment report written to: {output}")
    print(f"JSON manifest written to: {manifest}")
    print(f"Mode: {plan.mode}")
    print(f"Resources: {len(plan.results)}")
    print(f"Notes updated/planned: {len(plan.note_updates)}")
    print(f"Converter: {plan.converter}")


if __name__ == "__main__":
    main()
