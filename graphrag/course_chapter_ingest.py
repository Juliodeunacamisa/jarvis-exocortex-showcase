"""Create chapter-level Obsidian notes from a downloaded course folder.

This importer is intentionally local and deterministic. It reads PPTX files
with the Python standard library, extracts slide titles/themes, copies course
resources into chapter-scoped attachment folders, creates one Obsidian note per
chapter, and updates the course index.

Default mode is dry-run. Use ``--apply`` to write notes and copy files.

Example:
    python3 -B -m graphrag.course_chapter_ingest \
      --source-course "/path/to/course/folder" \
      --target-course /path/to/EXOCORTEX/30_Resources/Res_Laval_Courses/Approvisionnement_Partenariats \
      --course-code GSO6115 \
      --course-title "Approvisionnement et Partenariats Stratégiques" \
      --output /tmp/approvisionnement_chapters.md
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import shutil
import unicodedata
import zipfile
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable
from urllib.parse import quote
import xml.etree.ElementTree as ET


SUPPORTED_RESOURCE_EXTENSIONS = {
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
}

PPTX_EXTENSIONS = {".pptx"}
CHAPTER_RE = re.compile(r"chapitre\s+(\d+)(?:\s*[-–—]\s*(.+))?", re.IGNORECASE)
CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
SPACE_RE = re.compile(r"\s+")


@dataclass
class ResourceCopy:
    source_path: str
    source_rel: str
    target_path: str
    note_link: str
    status: str = "planned"
    error: str = ""


@dataclass
class PptxExtraction:
    path: str
    title: str = ""
    slide_count: int = 0
    slide_titles: list[str] = field(default_factory=list)
    key_terms: list[str] = field(default_factory=list)
    error: str = ""


@dataclass
class ChapterPlan:
    number: int
    source_dir: str
    title: str
    title_source: str
    note_path: str
    attachment_dir: str
    pptx: list[PptxExtraction]
    resources: list[ResourceCopy]
    warnings: list[str] = field(default_factory=list)


@dataclass
class CoursePlan:
    generated_at: str
    source_course: str
    target_course: str
    course_code: str
    course_title: str
    mode: str
    chapters: list[ChapterPlan]
    tp_resources: list[ResourceCopy]
    tp_note_path: str
    ignored_files: list[str]
    index_path: str


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def normalize_text(value: str) -> str:
    value = unicodedata.normalize("NFC", value)
    value = value.replace("\u00a0", " ")
    value = value.replace("\u2019", "'")
    value = CONTROL_CHAR_RE.sub(" ", value)
    value = SPACE_RE.sub(" ", value)
    return value.strip()


def slugify(value: str, max_len: int = 80) -> str:
    value = unicodedata.normalize("NFKD", normalize_text(value))
    value = "".join(ch for ch in value if not unicodedata.combining(ch))
    value = value.replace("&", " et ")
    value = re.sub(r"[^A-Za-z0-9]+", "_", value).strip("_")
    value = re.sub(r"_+", "_", value)
    if not value:
        return "untitled"
    return value[:max_len].strip("_")


def safe_filename(name: str) -> str:
    name = normalize_text(name)
    name = name.replace("/", "-").replace(":", "-")
    if not name or name in {".", ".."}:
        return "untitled"
    return name


def markdown_escape(value: str) -> str:
    return value.replace("|", "\\|").replace("\n", " ")


def markdown_link(label: str, target: str) -> str:
    label = label.replace("[", "\\[").replace("]", "\\]")
    target = target.replace(">", "%3E")
    return f"[{label}](<{target}>)"


def rel_link(from_note: Path, target: Path) -> str:
    rel = os.path.relpath(target, from_note.parent)
    return "./" + Path(rel).as_posix() if not rel.startswith(".") else Path(rel).as_posix()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def unique_or_same_destination(source: Path, destination: Path) -> tuple[Path, str]:
    if not destination.exists():
        return destination, "planned_copy"
    try:
        if sha256_file(source) == sha256_file(destination):
            return destination, "already_present"
    except OSError:
        pass
    stem = destination.stem
    suffix = destination.suffix
    for index in range(1, 1000):
        candidate = destination.with_name(f"{stem} ({index}){suffix}")
        if not candidate.exists():
            return candidate, "planned_copy_renamed"
    raise FileExistsError(f"no free destination near {destination}")


def iter_resource_files(root: Path) -> Iterable[Path]:
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [name for name in dirnames if not name.startswith(".")]
        for filename in filenames:
            if filename.startswith(".") or filename.startswith("~$"):
                continue
            path = Path(dirpath) / filename
            if path.suffix.lower() in SUPPORTED_RESOURCE_EXTENSIONS:
                yield path


def sorted_slide_paths(zip_file: zipfile.ZipFile) -> list[str]:
    names = set(zip_file.namelist())
    pres_name = "ppt/presentation.xml"
    rels_name = "ppt/_rels/presentation.xml.rels"
    if pres_name in names and rels_name in names:
        try:
            pres = ET.fromstring(zip_file.read(pres_name))
            rels = ET.fromstring(zip_file.read(rels_name))
            rel_map = {
                rel.attrib.get("Id"): rel.attrib.get("Target", "")
                for rel in rels
                if rel.attrib.get("Id")
            }
            ordered: list[str] = []
            for node in pres.findall(
                ".//{http://schemas.openxmlformats.org/presentationml/2006/main}sldId"
            ):
                rid = node.attrib.get("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id")
                target = rel_map.get(rid, "")
                if target:
                    normalized = f"ppt/{target}" if not target.startswith("ppt/") else target
                    normalized = str(Path(normalized))
                    if normalized in names:
                        ordered.append(normalized)
            if ordered:
                return ordered
        except ET.ParseError:
            pass

    slides = [name for name in names if re.match(r"ppt/slides/slide\d+\.xml$", name)]
    return sorted(slides, key=lambda name: int(re.search(r"slide(\d+)\.xml", name).group(1)))


def shape_texts(slide_xml: bytes) -> list[str]:
    try:
        tree = ET.fromstring(slide_xml)
    except ET.ParseError:
        return []

    texts: list[str] = []
    for shape in tree.findall(".//{http://schemas.openxmlformats.org/presentationml/2006/main}sp"):
        chunks = [
            node.text or ""
            for node in shape.findall(".//{http://schemas.openxmlformats.org/drawingml/2006/main}t")
        ]
        text = normalize_text(" ".join(chunks))
        if text:
            texts.append(text)
    return texts


def is_generic_pptx_line(text: str, course_title: str, course_code: str) -> bool:
    low = normalize_text(text).lower()
    compact = re.sub(r"[^a-z0-9]+", "", unicodedata.normalize("NFKD", low))
    course_compact = re.sub(r"[^a-z0-9]+", "", unicodedata.normalize("NFKD", course_title.lower()))
    generic_bits = [
        "approvisionnements",
        "partenariats strategiques",
        "angel ruiz",
        "departement",
        "operations et systemes",
        "ulaval",
        "universite laval",
    ]
    if course_code.lower() in low:
        return True
    if course_compact and course_compact in compact:
        return True
    return any(bit in low for bit in generic_bits)


def strip_generic_course_prefix(text: str, course_title: str) -> str:
    candidate = normalize_text(text)
    generic_titles = [
        course_title,
        "Approvisionnements et partenariats stratégiques",
        "Approvisionnement et partenariats stratégiques",
    ]
    for title in generic_titles:
        candidate = re.sub(re.escape(title), " ", candidate, flags=re.IGNORECASE)
    candidate = re.split(
        r"\b(?:Angel|Ruiz|Département|Departement|Opérations et systèmes|Operations et systemes)\b",
        candidate,
        maxsplit=1,
        flags=re.IGNORECASE,
    )[0]
    return normalize_text(candidate.strip(" -–—:|"))


def choose_pptx_theme(
    first_slide_shapes: list[str],
    fallback: str,
    course_title: str,
    course_code: str,
) -> tuple[str, str]:
    for text in first_slide_shapes:
        candidate = normalize_text(text)
        if len(candidate) < 5:
            continue
        stripped = strip_generic_course_prefix(candidate, course_title)
        if stripped and len(stripped) >= 5:
            return stripped[:140], "pptx_title_slide"
        if is_generic_pptx_line(candidate, course_title, course_code):
            continue
        return candidate[:140], "pptx_title_slide"
    return normalize_text(fallback), "folder_or_filename"


def tokenize_for_terms(text: str) -> list[str]:
    normalized = unicodedata.normalize("NFKD", text.lower())
    normalized = "".join(ch for ch in normalized if not unicodedata.combining(ch))
    tokens = re.findall(r"[a-z][a-z0-9]{3,}", normalized)
    stop = {
        "avec",
        "dans",
        "pour",
        "plus",
        "leur",
        "cours",
        "chapitre",
        "approvisionnement",
        "approvisionnements",
        "partenariats",
        "strategiques",
        "angel",
        "ruiz",
        "departement",
        "operations",
        "systemes",
        "decision",
        "slide",
        "session",
        "seance",
        "presentation",
    }
    return [token for token in tokens if token not in stop]


def extract_pptx(path: Path, course_title: str, course_code: str, fallback_title: str) -> PptxExtraction:
    try:
        with zipfile.ZipFile(path) as archive:
            slide_paths = sorted_slide_paths(archive)
            slide_titles: list[str] = []
            all_text: list[str] = []
            first_slide_shapes: list[str] = []

            for index, slide_path in enumerate(slide_paths):
                shapes = shape_texts(archive.read(slide_path))
                if index == 0:
                    first_slide_shapes = shapes
                for shape in shapes:
                    all_text.append(shape)
                title = ""
                for shape in shapes:
                    cleaned = normalize_text(shape)
                    if len(cleaned) < 5:
                        continue
                    if is_generic_pptx_line(cleaned, course_title, course_code):
                        continue
                    title = cleaned[:160]
                    break
                if title:
                    slide_titles.append(title)

            title, _ = choose_pptx_theme(first_slide_shapes, fallback_title, course_title, course_code)
            terms = [
                term
                for term, _ in Counter(tokenize_for_terms(" ".join(all_text))).most_common(12)
            ]
            return PptxExtraction(
                path=str(path),
                title=title,
                slide_count=len(slide_paths),
                slide_titles=dedupe_keep_order(slide_titles)[:40],
                key_terms=terms,
            )
    except (OSError, zipfile.BadZipFile, KeyError, ET.ParseError) as exc:
        return PptxExtraction(path=str(path), error=f"{type(exc).__name__}: {exc}")


def dedupe_keep_order(values: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    output: list[str] = []
    for value in values:
        key = normalize_text(value).lower()
        if not key or key in seen:
            continue
        seen.add(key)
        output.append(value)
    return output


def primary_pptx_for_chapter(pptx_files: list[Path], chapter_number: int) -> Path | None:
    if not pptx_files:
        return None
    scored: list[tuple[int, str, Path]] = []
    for path in pptx_files:
        name = path.name.lower()
        score = 0
        if re.search(rf"(s|seance|séance|session)[\s_-]*0?{chapter_number}\b", name):
            score += 10
        if "exercice" in name or "exercise" in name:
            score -= 5
        if path.suffix.lower() == ".pptx":
            score += 2
        scored.append((score, path.name, path))
    scored.sort(key=lambda item: (-item[0], item[1]))
    return scored[0][2]


def fallback_title_from_resources(chapter_number: int, chapter_dir_name: str, resources: list[Path]) -> tuple[str, str]:
    match = CHAPTER_RE.search(chapter_dir_name)
    if match and match.group(2):
        return normalize_text(match.group(2)), "folder_name"

    filenames = " ".join(path.stem for path in resources)
    low = filenames.lower()
    if "s&op" in low or "sop" in low:
        return "Processus S&OP et performance de la chaîne d'approvisionnement", "resource_filenames"
    if "risk" in low or "risque" in low:
        return "Gestion des risques", "resource_filenames"
    if "tco" in low:
        return "Coût total de possession", "resource_filenames"
    return f"Thème à confirmer - Chapitre {chapter_number}", "needs_review"


def discover_chapter_dirs(source_course: Path) -> list[tuple[int, Path]]:
    chapters: list[tuple[int, Path]] = []
    for child in source_course.iterdir():
        if not child.is_dir():
            continue
        match = CHAPTER_RE.search(child.name)
        if match:
            chapters.append((int(match.group(1)), child))
    chapters.sort(key=lambda item: item[0])
    return chapters


def resource_copies_for_scope(
    source_dir: Path,
    target_attachment_dir: Path,
    note_path: Path,
    apply: bool,
) -> list[ResourceCopy]:
    copies: list[ResourceCopy] = []
    for source in sorted(iter_resource_files(source_dir)):
        rel_parts = [safe_filename(part) for part in source.relative_to(source_dir).parts]
        destination = target_attachment_dir.joinpath(*rel_parts)
        destination, planned_status = unique_or_same_destination(source, destination)
        copy = ResourceCopy(
            source_path=str(source),
            source_rel=source.relative_to(source_dir).as_posix(),
            target_path=str(destination),
            note_link=rel_link(note_path, destination),
            status=planned_status,
        )
        if apply and planned_status != "already_present":
            try:
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, destination)
                copy.status = "copied"
            except OSError as exc:
                copy.status = "error"
                copy.error = f"{type(exc).__name__}: {exc}"
        copies.append(copy)
    return copies


def build_chapter_plan(
    chapter_number: int,
    chapter_dir: Path,
    target_course: Path,
    course_code: str,
    course_title: str,
    apply: bool,
) -> ChapterPlan:
    resources = sorted(iter_resource_files(chapter_dir))
    pptx_files = [path for path in resources if path.suffix.lower() in PPTX_EXTENSIONS]
    fallback_title, fallback_source = fallback_title_from_resources(chapter_number, chapter_dir.name, resources)
    primary_pptx = primary_pptx_for_chapter(pptx_files, chapter_number)

    pptx_extractions: list[PptxExtraction] = []
    title = fallback_title
    title_source = fallback_source
    if primary_pptx:
        primary_extract = extract_pptx(primary_pptx, course_title, course_code, fallback_title)
        pptx_extractions.append(primary_extract)
        if primary_extract.title and not primary_extract.error:
            title = primary_extract.title
            title_source = "pptx_title_slide"

    for pptx in pptx_files:
        if primary_pptx and pptx == primary_pptx:
            continue
        pptx_extractions.append(extract_pptx(pptx, course_title, course_code, fallback_title))

    note_name = f"Chapitre_{chapter_number:02d}_{slugify(title)}.md"
    attachment_folder = f"Chapitre_{chapter_number:02d}_{slugify(title)}"
    note_path = target_course / note_name
    attachment_dir = target_course / "_attachments" / attachment_folder
    copies = resource_copies_for_scope(chapter_dir, attachment_dir, note_path, apply=apply)

    warnings: list[str] = []
    if not primary_pptx:
        warnings.append("No PPTX found; title inferred from folder/resources.")
    if any(extraction.error for extraction in pptx_extractions):
        warnings.append("At least one PPTX could not be extracted.")
    if title_source == "needs_review":
        warnings.append("Chapter title needs human review.")

    return ChapterPlan(
        number=chapter_number,
        source_dir=str(chapter_dir),
        title=title,
        title_source=title_source,
        note_path=str(note_path),
        attachment_dir=str(attachment_dir),
        pptx=pptx_extractions,
        resources=copies,
        warnings=warnings,
    )


def render_chapter_note(chapter: ChapterPlan, course_code: str, course_title: str, target_course: Path) -> str:
    primary_pptx = next((item for item in chapter.pptx if not item.error), None)
    date = datetime.now().strftime("%Y-%m-%d")
    tags = [
        "kedge",
        "laval",
        "course/chapter",
        "procurement",
        "supply-chain",
        f"{course_code.lower()}",
        f"chapitre-{chapter.number:02d}",
    ]
    lines: list[str] = []
    lines.append("---")
    lines.append(f"id: {course_code.lower()}-chapitre-{chapter.number:02d}")
    lines.append("type: course_chapter")
    lines.append(f"course: {course_code}")
    lines.append(f"course_title: {json.dumps(course_title, ensure_ascii=False)}")
    lines.append(f"chapter: {chapter.number}")
    lines.append(f"theme: {json.dumps(chapter.title, ensure_ascii=False)}")
    lines.append(f"title_source: {chapter.title_source}")
    lines.append(f"source_folder: {json.dumps(chapter.source_dir, ensure_ascii=False)}")
    lines.append(f"generated: {date}")
    lines.append("tags: [" + ", ".join(tags) + "]")
    lines.append("---")
    lines.append("")
    lines.append(f"# Chapitre {chapter.number} — {chapter.title}")
    lines.append("")
    lines.append(f"> Cours: [[00_Index|{course_title}]]")
    lines.append("")
    lines.append("## Synthèse locale")
    lines.append("")
    if primary_pptx:
        lines.append(
            f"- Thème extrait du PPT: **{primary_pptx.title or chapter.title}**."
        )
        lines.append(f"- Nombre de slides détectées: **{primary_pptx.slide_count}**.")
        if primary_pptx.key_terms:
            lines.append("- Mots-clés dominants: " + ", ".join(f"`{term}`" for term in primary_pptx.key_terms[:10]) + ".")
    else:
        lines.append("- Aucun PPTX principal n'a été détecté pour ce chapitre.")
        lines.append("- Le titre est inféré à partir du nom du dossier ou des fichiers présents.")
    if chapter.warnings:
        for warning in chapter.warnings:
            lines.append(f"- Attention: {warning}")
    lines.append("")
    lines.append("## Plan détecté dans les slides")
    lines.append("")
    if primary_pptx and primary_pptx.slide_titles:
        for index, title in enumerate(primary_pptx.slide_titles[:30], start=1):
            lines.append(f"{index}. {title}")
        if len(primary_pptx.slide_titles) > 30:
            lines.append(f"{31}. ... {len(primary_pptx.slide_titles) - 30} autres titres détectés")
    else:
        lines.append("- À enrichir après ajout ou extraction d'un support principal.")
    lines.append("")
    lines.append("## Ressources du chapitre")
    lines.append("")
    for copy in chapter.resources:
        target = Path(copy.target_path)
        label = target.name
        icon = resource_icon(target.suffix.lower())
        lines.append(f"- {icon} {markdown_link(label, copy.note_link)}")
    if not chapter.resources:
        lines.append("- Aucune ressource détectée.")
    lines.append("")
    lines.append("## Liens de connaissance")
    lines.append("")
    lines.append("- [[Strategic_Sourcing]]")
    lines.append("- [[Supplier_Relationship_Management]]")
    lines.append("- [[Supply_Chain_Management]]")
    lines.append("- [[Procurement_Process]]")
    lines.append("")
    lines.append("---")
    lines.append(f"[[00_Index|Retour index {course_code}]]")
    lines.append("")
    return "\n".join(lines)


def resource_icon(suffix: str) -> str:
    if suffix in {".ppt", ".pptx"}:
        return "📊"
    if suffix == ".pdf":
        return "📄"
    if suffix in {".doc", ".docx"}:
        return "📝"
    if suffix in {".xls", ".xlsx", ".csv"}:
        return "📈"
    return "📎"


def render_tp_note(
    tp_resources: list[ResourceCopy],
    tp_note_path: Path,
    course_code: str,
    course_title: str,
    source_course: Path,
) -> str:
    date = datetime.now().strftime("%Y-%m-%d")
    lines = [
        "---",
        f"id: {course_code.lower()}-travaux-pratiques",
        "type: course_work_index",
        f"course: {course_code}",
        f"course_title: {json.dumps(course_title, ensure_ascii=False)}",
        f"source_folder: {json.dumps(str(source_course / 'TP'), ensure_ascii=False)}",
        f"generated: {date}",
        f"tags: [kedge, laval, {course_code.lower()}, travaux-pratiques, procurement]",
        "---",
        "",
        f"# Travaux pratiques — {course_title}",
        "",
        "## Ressources",
        "",
    ]
    for copy in tp_resources:
        target = Path(copy.target_path)
        lines.append(f"- {resource_icon(target.suffix.lower())} {markdown_link(target.name, copy.note_link)}")
    if not tp_resources:
        lines.append("- Aucune ressource détectée.")
    lines.extend(["", "---", f"[[00_Index|Retour index {course_code}]]", ""])
    return "\n".join(lines)


def render_index_sections(plan: CoursePlan) -> tuple[str, str]:
    structure: list[str] = []
    structure.append("## Structure du Cours")
    structure.append("")
    structure.append(f"Le cours est organisé en **{len(plan.chapters)} chapitres** et un espace travaux pratiques.")
    structure.append("")
    for chapter in plan.chapters:
        note_name = Path(chapter.note_path).name
        structure.append(
            f"- [[{Path(note_name).stem}|Chapitre {chapter.number} — {chapter.title}]]"
        )
    if plan.tp_resources:
        structure.append("- [[TP_Index|Travaux pratiques et projets]]")
    structure.append("")

    resources: list[str] = []
    resources.append("## Ressources Disponibles")
    resources.append("")
    resources.append("### Catalogue par chapitre")
    resources.append("")
    for chapter in plan.chapters:
        note_name = Path(chapter.note_path).name
        resources.append(f"#### Chapitre {chapter.number} — [[{Path(note_name).stem}|{chapter.title}]]")
        if chapter.pptx:
            for pptx in chapter.pptx:
                if pptx.error:
                    resources.append(f"- PPTX non extrait: `{Path(pptx.path).name}` ({pptx.error})")
                else:
                    resources.append(
                        f"- PPTX: `{Path(pptx.path).name}` — {pptx.slide_count} slides"
                    )
        if chapter.resources:
            for copy in chapter.resources:
                target = Path(copy.target_path)
                rel = rel_link(Path(plan.index_path), target)
                resources.append(f"- {resource_icon(target.suffix.lower())} {markdown_link(target.name, rel)}")
        resources.append("")
    if plan.tp_resources:
        resources.append("### Travaux Pratiques")
        resources.append("")
        resources.append("- [[TP_Index|Index des travaux pratiques]]")
        for copy in plan.tp_resources:
            target = Path(copy.target_path)
            rel = rel_link(Path(plan.index_path), target)
            resources.append(f"- {resource_icon(target.suffix.lower())} {markdown_link(target.name, rel)}")
        resources.append("")
    return "\n".join(structure), "\n".join(resources)


def replace_section(text: str, section_title: str, next_title: str, replacement: str) -> str:
    pattern = re.compile(
        rf"^## {re.escape(section_title)}\n.*?(?=^## {re.escape(next_title)}\n)",
        re.MULTILINE | re.DOTALL,
    )
    if pattern.search(text):
        return pattern.sub(replacement.rstrip() + "\n\n", text)
    marker = f"## {next_title}"
    if marker in text:
        return text.replace(marker, replacement.rstrip() + "\n\n" + marker, 1)
    return text.rstrip() + "\n\n" + replacement.rstrip() + "\n"


def update_index(plan: CoursePlan, apply: bool) -> None:
    index_path = Path(plan.index_path)
    if index_path.exists():
        text = index_path.read_text(encoding="utf-8", errors="replace")
    else:
        text = f"# {plan.course_title} — Index\n\n## Concepts Clés\n\n## Liens\n"
    structure, resources = render_index_sections(plan)
    text = replace_section(text, "Structure du Cours", "Ressources Disponibles", structure)
    text = replace_section(text, "Ressources Disponibles", "Concepts Clés", resources)
    if apply:
        index_path.write_text(text, encoding="utf-8")


def build_plan(
    source_course: Path,
    target_course: Path,
    course_code: str,
    course_title: str,
    apply: bool,
) -> CoursePlan:
    target_course.mkdir(parents=True, exist_ok=True) if apply else None
    chapters = [
        build_chapter_plan(number, chapter_dir, target_course, course_code, course_title, apply=apply)
        for number, chapter_dir in discover_chapter_dirs(source_course)
    ]

    tp_dir = source_course / "TP"
    tp_note_path = target_course / "TP_Index.md"
    tp_resources: list[ResourceCopy] = []
    if tp_dir.exists() and tp_dir.is_dir():
        tp_resources = resource_copies_for_scope(
            tp_dir,
            target_course / "_attachments" / "TP",
            tp_note_path,
            apply=apply,
        )

    ignored: list[str] = []
    for path in source_course.iterdir():
        if path.is_file() and path.suffix.lower() not in SUPPORTED_RESOURCE_EXTENSIONS:
            ignored.append(path.name)

    plan = CoursePlan(
        generated_at=utc_now(),
        source_course=str(source_course),
        target_course=str(target_course),
        course_code=course_code,
        course_title=course_title,
        mode="apply" if apply else "dry-run",
        chapters=chapters,
        tp_resources=tp_resources,
        tp_note_path=str(tp_note_path),
        ignored_files=ignored,
        index_path=str(target_course / "00_Index.md"),
    )

    if apply:
        for chapter in chapters:
            note_path = Path(chapter.note_path)
            note_path.parent.mkdir(parents=True, exist_ok=True)
            note_path.write_text(
                render_chapter_note(chapter, course_code, course_title, target_course),
                encoding="utf-8",
            )
        if tp_resources:
            tp_note_path.write_text(
                render_tp_note(tp_resources, tp_note_path, course_code, course_title, source_course),
                encoding="utf-8",
            )
        update_index(plan, apply=True)
    return plan


def render_report(plan: CoursePlan, max_rows: int = 120) -> str:
    copied = [
        copy
        for chapter in plan.chapters
        for copy in chapter.resources
        if copy.status in {"copied", "planned_copy", "planned_copy_renamed"}
    ]
    copied.extend(copy for copy in plan.tp_resources if copy.status in {"copied", "planned_copy", "planned_copy_renamed"})
    already = [
        copy
        for chapter in plan.chapters
        for copy in chapter.resources
        if copy.status == "already_present"
    ]
    errors = [
        copy
        for chapter in plan.chapters
        for copy in chapter.resources
        if copy.status == "error"
    ]
    errors.extend(copy for copy in plan.tp_resources if copy.status == "error")

    lines: list[str] = []
    lines.append("# Import chapitres cours")
    lines.append("")
    lines.append(f"- Generated: `{plan.generated_at}`")
    lines.append(f"- Mode: `{plan.mode}`")
    lines.append(f"- Source: `{plan.source_course}`")
    lines.append(f"- Target: `{plan.target_course}`")
    lines.append(f"- Course: `{plan.course_code}` — {plan.course_title}")
    lines.append("")
    lines.append("## Synthèse")
    lines.append("")
    lines.append(f"- Chapters detected: {len(plan.chapters)}")
    lines.append(f"- Resources copied/planned: {len(copied)}")
    lines.append(f"- Resources already present: {len(already)}")
    lines.append(f"- Copy errors: {len(errors)}")
    lines.append(f"- TP resources: {len(plan.tp_resources)}")
    lines.append("")
    lines.append("## Chapitres")
    lines.append("")
    lines.append("| Chapter | Title | Source | PPTX | Resources | Note |")
    lines.append("| --- | --- | --- | --- | --- | --- |")
    for chapter in plan.chapters:
        pptx_count = len(chapter.pptx)
        resource_count = len(chapter.resources)
        lines.append(
            f"| {chapter.number} | {markdown_escape(chapter.title)} | `{chapter.title_source}` | {pptx_count} | {resource_count} | `{chapter.note_path}` |"
        )
    lines.append("")
    lines.append("## PPTX extraits")
    lines.append("")
    for chapter in plan.chapters:
        lines.append(f"### Chapitre {chapter.number} — {chapter.title}")
        if not chapter.pptx:
            lines.append("- Aucun PPTX.")
            lines.append("")
            continue
        for pptx in chapter.pptx:
            if pptx.error:
                lines.append(f"- `{Path(pptx.path).name}`: {pptx.error}")
                continue
            lines.append(f"- `{Path(pptx.path).name}`: {pptx.slide_count} slides; thème `{pptx.title}`")
            if pptx.slide_titles:
                preview = "; ".join(pptx.slide_titles[:5])
                lines.append(f"  - Aperçu: {preview}")
        lines.append("")
    lines.append("## Ressources")
    lines.append("")
    lines.append("| Source | Target | Status |")
    lines.append("| --- | --- | --- |")
    row_count = 0
    for copy in [
        *(copy for chapter in plan.chapters for copy in chapter.resources),
        *plan.tp_resources,
    ]:
        if row_count >= max_rows:
            break
        lines.append(f"| `{markdown_escape(copy.source_rel)}` | `{markdown_escape(copy.target_path)}` | `{copy.status}` |")
        row_count += 1
    if len(copied) + len(already) > max_rows:
        lines.append(f"\n_Only first {max_rows} resource rows shown._")
    if errors:
        lines.append("")
        lines.append("## Erreurs")
        lines.append("")
        for copy in errors:
            lines.append(f"- `{copy.source_path}`: {copy.error}")
    lines.append("")
    return "\n".join(lines)


def write_manifest(plan: CoursePlan, output: Path) -> None:
    output.write_text(json.dumps(asdict(plan), ensure_ascii=False, indent=2), encoding="utf-8")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Import course chapters into Obsidian.")
    parser.add_argument("--source-course", required=True)
    parser.add_argument("--target-course", required=True)
    parser.add_argument("--course-code", default="GSO6115")
    parser.add_argument("--course-title", default="Approvisionnement et Partenariats Stratégiques")
    parser.add_argument("--output", required=True)
    parser.add_argument("--manifest-json", default="")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--max-rows", type=int, default=120)
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    source = Path(args.source_course).expanduser().resolve()
    target = Path(args.target_course).expanduser().resolve()
    output = Path(args.output).expanduser().resolve()
    if not source.exists() or not source.is_dir():
        raise SystemExit(f"source course folder does not exist: {source}")
    if not target.exists() and not args.apply:
        raise SystemExit(f"target course folder does not exist: {target}")

    plan = build_plan(
        source_course=source,
        target_course=target,
        course_code=args.course_code,
        course_title=args.course_title,
        apply=args.apply,
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(render_report(plan, max_rows=args.max_rows), encoding="utf-8")
    manifest = Path(args.manifest_json).expanduser().resolve() if args.manifest_json else output.with_suffix(".json")
    write_manifest(plan, manifest)

    print(f"Chapter import report written to: {output}")
    print(f"JSON manifest written to: {manifest}")
    print(f"Mode: {plan.mode}")
    print(f"Chapters: {len(plan.chapters)}")
    print(f"TP resources: {len(plan.tp_resources)}")
    print(f"Index: {plan.index_path}")


if __name__ == "__main__":
    main()
