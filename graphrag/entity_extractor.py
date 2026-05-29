"""
Entity extraction for GraphRAG.

Identifies people, technologies, and concepts from vault note content using
lightweight heuristics (no ML models).  Designed for a VPS with limited
resources -- relies on pattern matching and curated word lists instead of
transformer-based NER.
"""

from __future__ import annotations

import re
import logging
from dataclasses import dataclass, field

logger = logging.getLogger("openclaw.graphrag.entity_extractor")

# ── Known technology patterns ────────────────────────────────────────────────
# Lowercased canonical names.  Extend this set as the vault grows.
KNOWN_TECHNOLOGIES: set[str] = {
    # Languages
    "python", "swift", "swiftui", "javascript", "typescript", "rust", "go",
    "java", "kotlin", "ruby", "php", "c", "c++", "c#", "lua", "r", "sql",
    # Frameworks / libraries
    "react", "nextjs", "next.js", "vue", "angular", "svelte", "django",
    "flask", "fastapi", "express", "nestjs", "spring", "rails",
    "tailwind", "tailwindcss", "bootstrap",
    "langchain", "llamaindex", "autogen",
    # Data / ML
    "pytorch", "tensorflow", "scikit-learn", "pandas", "numpy",
    "sentence-transformers", "huggingface", "ollama", "openai", "anthropic",
    "claude", "gemini", "gpt-4", "gpt-4o", "mistral",
    # Databases
    "neo4j", "memgraph", "postgresql", "postgres", "mysql", "sqlite",
    "redis", "mongodb", "supabase", "firebase",
    "chroma", "chromadb", "pinecone", "weaviate", "qdrant", "milvus",
    # Infra / DevOps
    "docker", "kubernetes", "k8s", "terraform", "ansible", "nginx", "caddy",
    "aws", "gcp", "azure", "hetzner", "vercel", "netlify", "fly.io",
    "github", "gitlab", "git",
    # Tools
    "obsidian", "notion", "n8n", "playwright", "selenium", "puppeteer",
    "grafana", "prometheus", "datadog",
    "npm", "pip", "cargo", "homebrew",
    # Platforms
    "ios", "android", "linux", "macos", "windows",
    # Formats / protocols
    "graphql", "rest", "grpc", "websocket",
    "html", "css", "json", "yaml", "markdown",
    # Specific to this vault
    "graphrag", "openclaw", "exocortex",
}

# Compile a regex that matches any known technology as a whole word (case-insensitive).
# We sort by length descending so "next.js" is matched before "next".
_TECH_SORTED = sorted(KNOWN_TECHNOLOGIES, key=len, reverse=True)
_TECH_PATTERN = re.compile(
    r"\b(" + "|".join(re.escape(t) for t in _TECH_SORTED) + r")\b",
    re.IGNORECASE,
)

# ── Person-detection heuristics ──────────────────────────────────────────────
# French-context keywords that often precede a person's name.
_PERSON_CONTEXT_FR = re.compile(
    r"(?:avec|par|de|pour|chez|Prof\.?|Dr\.?|M\.?|Mme\.?|Mr\.?|Mrs\.?|Ms\.?)"
    r"\s+"
    r"([A-Z\u00C0-\u00FF][a-z\u00E0-\u00FF]+(?:\s+[A-Z\u00C0-\u00FF][a-z\u00E0-\u00FF]+){0,2})",
    re.UNICODE,
)

# Standalone capitalized multi-word sequences that look like names (2-3 words).
# Intentionally conservative to reduce false positives.
_CAPITALIZED_NAME = re.compile(
    r"(?<![#\[])"  # Not after Markdown heading or wikilink bracket
    r"\b([A-Z\u00C0-\u00FF][a-z\u00E0-\u00FF]{2,}"
    r"(?:\s+[A-Z\u00C0-\u00FF][a-z\u00E0-\u00FF]{2,}){1,2})\b",
    re.UNICODE,
)

# Words that look like capitalized names but are not people.
_NAME_STOPWORDS: set[str] = {
    # Common Markdown / document terms
    "Table", "Figure", "Section", "Chapter", "Part", "Note", "Notes",
    "See Also", "Read More", "Quick Start", "Getting Started",
    "Last Update", "Next Steps", "Action Items", "Key Points",
    "Daily Log", "Weekly Review", "Monthly Review",
    # French common words that can be capitalized
    "Le", "La", "Les", "Un", "Une", "Des", "Du", "Au", "Aux",
    "Ce", "Cette", "Ces", "Mon", "Ma", "Mes", "Ton", "Ta", "Tes",
    "Son", "Sa", "Ses", "Notre", "Nos", "Votre", "Vos", "Leur", "Leurs",
    # English common words
    "The", "This", "That", "These", "Those", "Some", "Any", "All",
    "New", "Old", "Big", "Small",
}

# Lowercased set for fast lookup
_NAME_STOPWORDS_LOWER: set[str] = {w.lower() for w in _NAME_STOPWORDS}


@dataclass
class ExtractedEntities:
    """Container for entities extracted from a single note."""

    people: list[str] = field(default_factory=list)
    technologies: list[str] = field(default_factory=list)
    concepts: list[str] = field(default_factory=list)


class EntityExtractor:
    """Extract named entities from Markdown text using lightweight heuristics.

    No ML models are loaded -- this is designed to run on a constrained VPS.
    Accuracy is traded for speed and low resource usage.
    """

    def extract(
        self,
        text: str,
        tags: list[str] | None = None,
        wikilinks: list[str] | None = None,
    ) -> ExtractedEntities:
        """Extract people, technologies, and concepts from note content.

        Args:
            text: Body text of the Markdown note (frontmatter already stripped).
            tags: Optional list of tags from YAML frontmatter.
            wikilinks: Optional list of ``[[wikilink]]`` targets found in the note.

        Returns:
            An ``ExtractedEntities`` instance with deduplicated entity lists.
        """
        technologies = self._extract_technologies(text, tags)
        people = self._extract_people(text)
        concepts = self._extract_concepts(wikilinks, technologies, people)

        return ExtractedEntities(
            people=sorted(set(people)),
            technologies=sorted(set(technologies)),
            concepts=sorted(set(concepts)),
        )

    # ── Private helpers ──────────────────────────────────────────────────────

    def _extract_technologies(
        self, text: str, tags: list[str] | None
    ) -> list[str]:
        """Identify technologies from tags and body text."""
        found: set[str] = set()

        # 1. Tags from YAML frontmatter are strong signals.
        if tags:
            for tag in tags:
                tag_lower = tag.lower().strip()
                if tag_lower in KNOWN_TECHNOLOGIES:
                    found.add(tag_lower)

        # 2. Scan body text for known technology names.
        for match in _TECH_PATTERN.finditer(text):
            found.add(match.group(1).lower())

        return list(found)

    def _extract_people(self, text: str) -> list[str]:
        """Identify person names via French/English contextual patterns."""
        candidates: set[str] = set()

        # 1. Context-based extraction (keyword + capitalized name).
        for match in _PERSON_CONTEXT_FR.finditer(text):
            name = match.group(1).strip()
            if self._is_plausible_name(name):
                candidates.add(name)

        # 2. Standalone capitalized multi-word names (lower confidence).
        #    Only keep if 2+ words and not a stopword sequence.
        for match in _CAPITALIZED_NAME.finditer(text):
            name = match.group(1).strip()
            words = name.split()
            if len(words) >= 2 and self._is_plausible_name(name):
                candidates.add(name)

        return list(candidates)

    def _extract_concepts(
        self,
        wikilinks: list[str] | None,
        technologies: list[str],
        people: list[str],
    ) -> list[str]:
        """Derive concepts from wikilinks that are neither techs nor people."""
        if not wikilinks:
            return []

        tech_lower = {t.lower() for t in technologies}
        people_lower = {p.lower() for p in people}
        concepts: list[str] = []

        for link in wikilinks:
            clean = link.strip()
            # Skip links that contain path separators (file references)
            if "/" in clean:
                continue
            # Skip if already classified as technology or person
            if clean.lower() in tech_lower or clean.lower() in people_lower:
                continue
            # Skip very short or empty links
            if len(clean) < 2:
                continue
            concepts.append(clean)

        return concepts

    @staticmethod
    def _is_plausible_name(name: str) -> bool:
        """Heuristic check: does this string look like a person's name?"""
        # Must have at least 2 characters
        if len(name) < 3:
            return False
        # Check against stopwords
        words = name.split()
        if any(w.lower() in _NAME_STOPWORDS_LOWER for w in words):
            return False
        # Each word should start with uppercase
        if not all(w[0].isupper() for w in words):
            return False
        # Reject if any word is all-caps (likely an acronym, not a name)
        if any(w.isupper() and len(w) > 1 for w in words):
            return False
        return True
