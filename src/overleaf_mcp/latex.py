"""Lightweight LaTeX section parsing.

Pure-function string utilities for locating ``\\section{...}``-style
macros and slicing a document into section bodies. No file I/O, no
dependencies on the rest of the project — safe to reuse standalone.
"""

from __future__ import annotations

import re
from typing import Any

# Finds \part ... \subparagraph, starred or not, up to the "[" or "{" that follows,
# and \end{document}. What comes first is skipped, so that nothing inside it counts:
# escapes (\\, \%), code listings, URLs (where % is literal) and comments.
_TOKEN_PATTERN = re.compile(
    r"\\[\\%]"
    r"|\\begin\{(?P<env>verbatim\*?|Verbatim|lstlisting|minted|comment)\}(?s:.*?)\\end\{(?P=env)\}"
    r"|\\(?:verb\*?|lstinline)(?P<quote>[^\w\s*\[{]).*?(?P=quote)"
    r"|\\(?:url|path|nolinkurl|href)\s*\{(?:[^{}\n]|\{[^{}\n]*\})*\}"
    r"|%[^\n]*"
    r"|(?P<end>\\end\{document\})"
    r"|\\(?P<type>part|chapter|section|subsection|subsubsection|paragraph|subparagraph)\*?\s*(?=[\[{])"
)
_GROUP_PATTERN = re.compile(r"\\.|[{}\]]|\n[ \t]*\n", re.DOTALL)


def _group_end(content: str, start: int) -> int:
    """Return the index of the bracket closing the ``{`` or ``[`` at *start*.

    If it is never closed, return the end of the line, so that a half-typed
    heading still separates its neighbours.
    """
    close = "]" if content[start] == "[" else "}"
    depth = 0
    for match in _GROUP_PATTERN.finditer(content, start + 1):
        found = match.group()
        if depth == 0 and found == close:
            return match.start()
        if found == "{":
            depth += 1
        elif found == "}":
            depth -= 1
        if depth < 0 or found[0] == "\n":  # LaTeX forbids a blank line in a title
            break
    line_end = content.find("\n", start)
    return len(content) if line_end == -1 else line_end


def parse_sections(content: str) -> list[dict[str, Any]]:
    """Parse LaTeX content and return the sections it contains.

    Each section dict has: ``type`` (e.g. "section"), ``title``, ``preview``
    (first 200 chars of the body), ``start_pos`` (offset of the section
    header), ``body_pos`` (offset just after the header), ``end_pos`` (offset
    of the next section, ``\\end{document}``, or the end of content).
    """
    sections: list[dict[str, Any]] = []
    end = len(content)

    for match in _TOKEN_PATTERN.finditer(content):
        if match["end"]:
            end = match.start()
            break
        if not match["type"]:
            continue
        title_start = match.end()
        if content[title_start] == "[":  # \section[short title]{title}
            title_start = _group_end(content, title_start) + 1
            while content[title_start : title_start + 1].isspace():
                title_start += 1
            if content[title_start : title_start + 1] != "{":
                continue
        title_end = _group_end(content, title_start)
        sections.append(
            {
                "type": match["type"],
                "title": content[title_start + 1 : title_end],
                "start_pos": match.start(),
                "body_pos": title_end + 1,
            }
        )

    for section in reversed(sections):
        section["end_pos"] = end
        # An unclosed title can run into the next section; never overlap it.
        section["body_pos"] = min(section["body_pos"], end)
        body = content[section["body_pos"] : end].strip()
        section["preview"] = body[:200] + "..." if len(body) > 200 else body
        end = section["start_pos"]

    return sections


def get_section_by_title(content: str, title: str) -> str | None:
    """Return the full content of a section matched by case-insensitive title."""
    sections = parse_sections(content)

    for section in sections:
        if section["title"].lower() == title.lower():
            return content[section["start_pos"] : section["end_pos"]]

    return None
