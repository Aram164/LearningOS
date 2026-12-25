"""The form of a note: four lines at the top, the sources at the end.

Between "Leaves out" and "Made by" a note may say with what it disagrees, one line each.

This is the one pure description of the note form in FILING 2.1. Renderers
write headings, dates and links; checks name what to repair; ``lead`` returns
the one sentence lists and replies show.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence

HEAD = ("Shows", "Needs", "Leaves out", "Made by")
FOOT = ("Pages", "Also used", "Checked")
LIMIT = {"Shows": 200, "Needs": 120, "Leaves out": 160}
MONTH = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
_HEAD_LINE_RE = re.compile(r"^- \*\*(Shows|Needs|Leaves out|Made by):\*\*", re.M)
_FOOT_LINE_RE = re.compile(r"^- \*\*(Pages|Also used|Checked|History):\*\*")
_DISAGREES_RE = re.compile(r"^- \*\*Disagrees:\*\*\s*(.+?)\s*$", re.M)


def body_without_form(body: str) -> str:
    """Return substantive note text without the four header lines or ``## Sources`` footer.

    Adding or editing the FILING 2.1 header (Shows / Needs / Leaves out / Made by)
    or its trailing ``## Sources`` block does not change this text, so housekeeping
    passes never read as updated explanations.
    """
    lines = [line.rstrip() for line in body.splitlines()]
    # Strip trailing ## Sources section when it holds only standard footer lines.
    sources_idx: int | None = None
    for idx in range(len(lines) - 1, -1, -1):
        stripped = lines[idx].strip()
        if stripped == "## Sources":
            tail = [ln.strip() for ln in lines[idx + 1:] if ln.strip()]
            if all(_FOOT_LINE_RE.match(ln) for ln in tail):
                sources_idx = idx
            break
        if stripped.startswith("#"):
            break
    if sources_idx is not None:
        lines = lines[:sources_idx]
    kept = [
        line for line in lines
        if line.strip() and not _HEAD_LINE_RE.match(line)
    ]
    return "\n".join(kept)
_SHOWS_PREFIX_RE = re.compile(r"(this note|notes? on|über|an? (overview|introduction))", re.I)
#: A quote counts as the author's own sentence only when it starts like one:
#: no emoji, no bold label ("**Build note:**").
SENTENCE = re.compile(r"^(?!\*\*[^*]+[.:)]\*\*)(?!\*\*[^*]+\*\*:)[A-Za-zÄÖÜäöü`\"„(*]")


def day(iso: str) -> str:
    """Turn an ISO date into the form a reader sees: ``24 Dec 2026``."""
    year, month, date = iso.split("-")
    return f"{int(date)} {MONTH[int(month) - 1]} {year}"


def page_words(texts: Mapping[int, str], n: int) -> str:
    """Six to eight letters-only words that stand on page n and on no other page."""
    flat = {
        key: " " + " ".join(re.findall(r"\w+", text.lower())) + " "
        for key, text in texts.items()
    }
    words = flat[n].split()
    for index in range(len(words) - 5):
        for size in (8, 7, 6):
            run = words[index:index + size]
            if (
                len(run) == size
                and all(re.fullmatch(r"[a-zäöüß]{2,}", word) for word in run)
                and sum(f" {' '.join(run)} " in page for page in flat.values()) == 1
            ):
                return " ".join(run)
    return ""


def _text(value: object) -> str:
    return "" if value is None else str(value)


def render(head: Mapping[str, object], body: str, foot: Mapping[str, object]) -> str:
    """Render a note body in the form of FILING 2.1.

    ``head`` carries title, shows, needs, leaves_out, by and date. ``foot``
    carries either the material page fields of the prototype (source, file,
    pages, sha, also, words) or the direct lines pages_text, also_text and
    checked_text when the caller has no material binding yet.

    Rendering is display-only: the Sources lines never create or replace
    canonical evidence. Only a caller that has verified the binding through
    the existing material admission (`store.practice.verified_binding` for a
    quote, `store.practice.verified_page` for a page that exists and has
    readable text) may pass the structured verified footer. The generic
    ``note.create`` path passes ``checked_text="not checked by the program"``.
    """
    title = _text(head.get("title"))
    shows = _text(head.get("shows"))
    needs = _text(head.get("needs"))
    leaves_out = _text(head.get("leaves_out"))
    disagrees = head.get("disagrees")
    by = _text(head.get("by", "the agent"))
    date = _text(head.get("date"))
    lines = [
        f"# {title}", "",
        f"- **Shows:** {shows}",
        f"- **Needs:** {needs}",
        f"- **Leaves out:** {leaves_out}",
        *(f"- **Disagrees:** {line}" for line in (disagrees if isinstance(disagrees, list) else ())),
        f"- **Made by:** {by}, {day(date)}, from the pages named at the end.",
        "", body.strip(), "", "## Sources", "",
    ]
    if "pages_text" in foot:
        lines.append(f"- **Pages:** {_text(foot.get('pages_text'))}")
        lines.append(f"- **Also used:** {_text(foot.get('also_text')) or 'nothing else'}")
        lines.append(
            f"- **Checked:** {_text(foot.get('checked_text')) or 'not checked by the program'}"
        )
    else:
        source = _text(foot.get("source"))
        filename = _text(foot.get("file"))
        raw_pages = foot.get("pages")
        pages = (
            [int(page) for page in raw_pages]
            if isinstance(raw_pages, Sequence) and not isinstance(raw_pages, (str, bytes))
            else []
        )
        if not pages:
            raise ValueError("a structured Sources footer needs at least one page")
        pages = sorted(set(pages))
        first = pages[0]
        if len(pages) == 1:
            span = f"p. {first}"
        elif pages == list(range(first, pages[-1] + 1)):
            span = f"pp. {first}–{pages[-1]}"
        else:
            span = "pp. " + ", ".join(str(page) for page in pages)
        sha = _text(foot.get("sha")).removeprefix("sha256:")
        link = f"obsidian://learningos-material?sha256={sha}&page={first}"
        raw_also = foot.get("also")
        also_items = (
            [str(item) for item in raw_also]
            if isinstance(raw_also, Sequence) and not isinstance(raw_also, (str, bytes))
            else []
        )
        words = _text(foot.get("words"))
        lines.append(f"- **Pages:** {source}, {filename}, [pdf {span}]({link})")
        lines.append(
            "- **Also used:** " + ("; ".join(also_items) if also_items else "nothing else")
        )
        checked = _text(foot.get("checked_text"))
        if not checked:
            checked = (
                f"the pages exist and have text, {day(date)}, file version {sha[:12]}"
                + (f', words "{words}"' if words else "")
            )
        lines.append(f"- **Checked:** {checked}")
    history = _text(foot.get("history"))
    if history:
        lines.append(f"- **History:** {history}")
    return "\n".join(lines) + "\n"


def check(body: str) -> list[str]:
    """Every sentence names what to repair. Empty list: the form is right."""
    out: list[str] = []
    lines = [line.rstrip() for line in body.strip().split("\n")]
    if not lines or not lines[0].startswith("# "):
        return ["the note does not begin with its title"]
    rest = [line for line in lines[1:] if line and not _DISAGREES_RE.match(line)]
    for index, name in enumerate(HEAD):
        match = re.match(r"- \*\*(.+?):\*\*\s*(.*)", rest[index]) if index < len(rest) else None
        if not match or match.group(1) != name:
            out.append(f"line {index + 1} under the title must be `- **{name}:** …`")
            break
        value = match.group(2).strip()
        if not value:
            out.append(f"**{name}:** is empty")
        if name in LIMIT and len(value) > LIMIT[name]:
            out.append(f"**{name}:** has {len(value)} characters, at most {LIMIT[name]}")
        if name == "Shows" and _SHOWS_PREFIX_RE.match(value):
            out.append("**Shows:** must say what one understands afterwards, not that this is a note")
    heads = [index for index, line in enumerate(lines) if re.match(r"#{1,6} ", line)]
    last = [index for index in heads if lines[index] == "## Sources"]
    if not last:
        out.append("the last section `## Sources` is missing")
    elif any(index > last[-1] for index in heads):
        out.append("something stands after `## Sources`")
    else:
        got = re.findall(r"^- \*\*(.+?):\*\*", "\n".join(lines[last[-1]:]), re.M)
        if tuple(got) not in (FOOT, (*FOOT, "History")):
            out.append(
                "`## Sources` must hold the lines " + ", ".join(FOOT)
                + " in this order, and may end with History"
            )
        if not re.search(r"pdf pp?\. \d+", "\n".join(lines[last[-1]:])):
            out.append("**Pages:** names no `pdf p.`")
    return out


def head_problems(body: str) -> list[str]:
    """Warnings for a head that is begun and incomplete; a note with no head is fine."""
    if not _HEAD_LINE_RE.search(body):
        return []
    lines = [line.rstrip() for line in body.strip().split("\n")]
    if not lines or not lines[0].startswith("# "):
        return ["the note does not begin with its title"]
    rest = [line for line in lines[1:] if line and not _DISAGREES_RE.match(line)]
    out: list[str] = []
    for index, name in enumerate(HEAD):
        match = re.match(r"- \*\*(.+?):\*\*\s*(.*)", rest[index]) if index < len(rest) else None
        if not match or match.group(1) != name:
            out.append(f"line {index + 1} under the title must be `- **{name}:** …`")
            continue
        value = match.group(2).strip()
        if not value:
            out.append(f"**{name}:** is empty")
        if name in LIMIT and len(value) > LIMIT[name]:
            out.append(f"**{name}:** has {len(value)} characters, at most {LIMIT[name]}")
        if name == "Shows" and _SHOWS_PREFIX_RE.match(value):
            out.append("**Shows:** must say what one understands afterwards, not that this is a note")
    return out


def lead(body: str) -> str | None:
    """The one sentence lists and replies show: Shows, else a quote under the title."""
    match = re.search(r"^- \*\*Shows:\*\*\s*(.+?)\s*$", body, re.M)
    if match:
        return match.group(1).strip()
    lines = [line.strip() for line in body.strip().split("\n")]
    title_index = next((index for index, line in enumerate(lines) if line.startswith("# ")), None)
    after = [
        line for line in (lines[title_index + 1:] if title_index is not None else lines) if line
    ]
    if after and after[0].startswith(">"):
        quote: list[str] = []
        for line in after:
            if not line.startswith(">"):
                break
            quote.append(line.lstrip("> ").strip())
        joined = " ".join(item for item in quote if item)
        if joined and SENTENCE.match(joined) and len(joined) <= 400:
            return joined
    return None


def disagreements(body: str) -> list[str]:
    """What the note says it disagrees with: where, which kind, and why."""
    return [str(found) for found in _DISAGREES_RE.findall(body)]


def render_exercise(
    label: str, task: str, solution: object, solution_by: object, marker: str,
) -> str:
    """Render one study-saved exercise in FILING 2.2 form.

    Only the visible Markdown owns the task and solution text; ``marker`` is
    the closed provenance comment parsed by the practice domain.
    """
    if isinstance(solution, str) and solution.strip():
        sol = solution.strip()
        if solution_by == "agent" and not sol.startswith("Unchecked, by the agent."):
            sol = "Unchecked, by the agent. " + sol
        sol_lines = sol.splitlines()
    else:
        sol_lines = ["None recorded."]
    quoted = "\n".join("> " + line if line else ">" for line in sol_lines)
    return (
        f"**{label}.** {task.strip()}\n\n"
        f"> [!success]- Solution\n{quoted}\n\n"
        f"{marker}\n"
    )
