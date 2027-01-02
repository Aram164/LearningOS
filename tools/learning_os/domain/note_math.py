"""Mathematical notation check, conservative round-trip converter and note-form repair.

Pure domain leaf (no filesystem I/O, no external dependencies):
- ``check_note_math`` detects plain-character formulas and ``\\( ... \\)`` / ``\\[ ... \\]``
  delimiters outside code, links and existing math, returning the exact corrected line.
- ``convert_note_math`` converts plain-character formulas to LaTeX only when turning the
  result back yields the exact same plain characters (rule 6).
- ``join_broken_sentences`` rejoins hard-wrapped prose lines while preserving Markdown
  structure, code, display math and FILING 2.1 headers/footers.
- ``link_page_mentions`` turns verified page references into native material deep links.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Literal

from learning_os.domain.vocabulary import FRONTMATTER_RE

_SUP: dict[str, str] = dict(zip("⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾ⁿⁱᵀᵗᵏᵐᵈˣ", "0123456789+−=()niTtkmdx", strict=True))
_SUB: dict[str, str] = dict(
    zip("₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎ₙᵢⱼₖₘₜₐₑₒₓₕₗₚₛᵣᵤᵥ", "0123456789+−=()nijkmtaeoxhlpsruv", strict=True)
)
_SYM: dict[str, str] = {
    "α": r"\alpha", "β": r"\beta", "γ": r"\gamma", "δ": r"\delta", "ε": r"\varepsilon",
    "ϵ": r"\epsilon", "ζ": r"\zeta", "η": r"\eta", "θ": r"\theta", "κ": r"\kappa",
    "λ": r"\lambda", "μ": r"\mu", "ν": r"\nu", "ξ": r"\xi", "π": r"\pi",
    "ρ": r"\rho", "σ": r"\sigma", "τ": r"\tau", "φ": r"\varphi", "ϕ": r"\phi",
    "χ": r"\chi", "ψ": r"\psi", "ω": r"\omega",
    "Γ": r"\Gamma", "Δ": r"\Delta", "Θ": r"\Theta", "Λ": r"\Lambda", "Σ": r"\Sigma",
    "Φ": r"\Phi", "Ψ": r"\Psi", "Ω": r"\Omega", "Π": r"\Pi",
    "∪": r"\cup", "∩": r"\cap", "∈": r"\in", "∉": r"\notin", "⊆": r"\subseteq",
    "⊂": r"\subset", "∅": r"\varnothing", "∖": r"\setminus", "≤": r"\le", "≥": r"\ge",
    "≠": r"\ne", "≈": r"\approx", "≡": r"\equiv", "∝": r"\propto", "∼": r"\sim",
    "→": r"\to", "⇒": r"\Rightarrow", "⇔": r"\Leftrightarrow", "←": r"\leftarrow",
    "·": r"\cdot", "×": r"\times", "∞": r"\infty", "∂": r"\partial", "∇": r"\nabla",
    "∑": r"\sum", "∏": r"\prod", "∫": r"\int", "∧": r"\wedge", "∨": r"\vee",
    "¬": r"\neg", "∀": r"\forall", "∃": r"\exists", "±": r"\pm", "…": r"\dots",
    "⋅": r"\cdot ", "ℝ": r"\mathbb{R}", "ℕ": r"\mathbb{N}", "ℤ": r"\mathbb{Z}",
    "ℚ": r"\mathbb{Q}", "ℂ": r"\mathbb{C}", "⟨": r"\langle", "⟩": r"\rangle",
    "⊥": r"\perp", "⊙": r"\odot", "∘": r"\circ", "⌊": r"\lfloor", "⌋": r"\rfloor",
    "⌈": r"\lceil", "⌉": r"\rceil", "‖": r"\|", "ℓ": r"\ell", "⊤": r"\top",
    "∥": r"\parallel", "½": r"\tfrac12", "⅓": r"\tfrac13",
    "−": "-", "′": "'", "%": r"\%", "{": r"\{", "}": r"\}", "&": r"\&", "#": r"\#",
}
_FUN: frozenset[str] = frozenset({
    "log", "ln", "exp", "max", "min", "sin", "cos", "tan",
    "lim", "sup", "inf", "det", "dim", "arg", "Pr", "ker",
})
_OPN: frozenset[str] = frozenset({
    "Var", "Cov", "argmax", "argmin", "sign", "rank", "Cor",
    "softmax", "ReLU", "sgn", "tr", "diag", "Bin", "Poi", "span",
})
_GREEK: frozenset[str] = frozenset(c for c in _SYM if "Α" <= c <= "ϖ")
#: Strong mathematical signs for full offline conversion (includes arrows and =).
_STRONG_CONVERT: frozenset[str] = (
    frozenset("∪∩∈∉⊆⊂∅∖≤≥≠≈≡∝∼∞∂∇∑∏∫∧∨¬∀∃±ℝℕℤℚℂ⟨⟩⊥⊙∘‖√=→⇒·×")
    | frozenset(_SUP) | frozenset(_SUB) | _GREEK
)
#: Unmistakable mathematical signs for save-time refusal (excludes prose arrows and bare =).
_STRONG_CHECK: frozenset[str] = (
    frozenset("∪∩∈∉⊆⊂∅∖≤≥≠≈≡∝∼∞∂∇∑∏∫∧∨¬∀∃±ℝℕℤℚℂ⟨⟩⊥⊙∘‖√")
    | frozenset(_SUP) | frozenset(_SUB) | _GREEK
)

_TOK = re.compile(
    r"(?P<bold>\*\*)"
    r"|(?P<word>[A-Za-zÄÖÜäöüß]{2,})"
    r"|(?P<acc>[A-Za-z]\u0304|[A-Za-z]\u0302|[ĀāŷŵēŌō])"
    r"|(?P<let>[A-Za-zΑ-ϖℓ])"
    r"|(?P<num>\d{1,3}(?:,\d{3})+(?!\d)(?:\.\d+)?|\d+(?:\.\d+)?)"
    r"|(?P<sup>[" + re.escape("".join(_SUP)) + r"]+)"
    r"|(?P<sub>[" + re.escape("".join(_SUB)) + r"]+|_(?:\{[^{}]*\}|[A-Za-z0-9]))"
    r"|(?P<hat>\^(?:\{[^{}]*\}|\([^()]{1,12}\)|[A-Za-z0-9]))"
    r"|(?P<root>√(?:\([^()]*\)|\d+|[A-Za-z]))"
    r"|(?P<op>[=<>+\-−*/|(),;:!\[\]{}%]|["
    + re.escape("".join(k for k in _SYM if k not in "{}%&#" and not ("Α" <= k <= "ϖ")))
    + r"])"
    r"|(?P<sp> +)"
    r"|(?P<oth>.)",
    re.S,
)
_BACK: list[tuple[str, str]] = sorted(
    ((v.strip(), k) for k, v in _SYM.items() if k != "⋅"),
    key=lambda item: -len(item[0]),
)
_INLINE_PROTECTED = re.compile(
    r"(<!--.*?-->|\$\$.*?\$\$|(?<!\\)\$[^$\n]+?(?<!\\)\$"
    r"|!?\[\[[^\]]*\]\]|\]\([^)]*\)|https?://\S+|obsidian://\S+|material://\S+|<[^>\n]+>)",
)
_PROTECTED = re.compile(
    r"(```.*?```|~~~.*?~~~|<!--.*?-->|\$\$.*?\$\$|(?<!\\)\$[^$\n]+?(?<!\\)\$"
    r"|!?\[\[[^\]]*\]\]|\]\([^)]*\)|https?://\S+|obsidian://\S+|material://\S+|<[^>\n]+>)",
    re.S,
)
_CODEY = re.compile(
    r"[A-Za-z]{2,}[._/][A-Za-z]|[a-z]+_[a-z]{2,}|\w+\(\)|;|==|\.py|\\|^\s*[-/.]"
    r"|[a-z]{3,}\(|\"|^[A-Za-z]{3,}$|//"
)
_PAREN_DELIM_RE = re.compile(r"\\\((.+?)\\\)", re.S)
_BRACKET_DELIM_RE = re.compile(r"\\\[(.+?)\\\]", re.S)
_HANDLE_PAGE_RE = re.compile(r"(?<![A-Za-z0-9/:])([0-9a-f]{12}):([1-9][0-9]{0,4})(?:-([1-9][0-9]{0,4}))?\b")


@dataclass(frozen=True)
class MathIssue:
    """One line containing plain-character math or unsupported LaTeX delimiters."""

    line_no: int
    kind: Literal["delimiter", "plain"]
    original: str
    corrected: str


@dataclass(frozen=True)
class ConversionResult:
    """Outcome of conservatively converting plain-character formulas on one note."""

    text: str
    converted: int
    left_alone: int
    left_samples: tuple[str, ...]


def _tokens_to_latex(source: str) -> str | None:
    parts: list[str] = []
    for match in _TOK.finditer(source):
        kind = match.lastgroup
        val = match.group(0)
        if kind == "word":
            if val in _FUN and val != "arg":
                parts.append("\\" + val + " ")
            elif val in _OPN:
                parts.append(rf"\operatorname{{{val}}}")
            else:
                parts.append(rf"\text{{{val}}}")
        elif kind == "acc":
            decomposed = unicodedata.normalize("NFD", val)
            macro = r"\bar" if decomposed[1] == "\u0304" else r"\hat"
            parts.append(f"{macro}{{{decomposed[0]}}}")
        elif kind == "let":
            parts.append(_SYM[val] + " " if val in _SYM else val)
        elif kind == "num":
            parts.append(val.replace(",", "{,}"))
        elif kind == "sup":
            inner = "".join("-" if _SUP[c] == "−" else _SUP[c] for c in val)
            parts.append(f"^{{{inner}}}")
        elif kind == "sub":
            if val[0] == "_":
                inner = val[1:].strip("{}")
            else:
                inner = "".join("-" if _SUB[c] == "−" else _SUB[c] for c in val)
            parts.append(f"_{{{inner}}}")
        elif kind == "hat":
            inner_src = val[1:].strip("{}") if val[1] == "{" else val[1:]
            inner_tex = _tokens_to_latex(inner_src)
            if inner_tex is None:
                return None
            parts.append(f"^{{{inner_tex}}}")
        elif kind == "root":
            inner_src = val[1:].strip("()") if val[1] == "(" else val[1:]
            inner_tex = _tokens_to_latex(inner_src)
            if inner_tex is None:
                return None
            parts.append(rf"\sqrt{{{inner_tex}}}")
        elif kind == "op":
            if (
                val == "|"
                and re.search(r"\w\s*$", source[:match.start()])
                and re.match(r"\s*\w", source[match.end():])
                and source.count("|") % 2 == 1
            ):
                parts.append(r"\mid ")
            elif val == "*":
                parts.append("*")
            elif val in _SYM:
                mapped = _SYM[val]
                parts.append(mapped + (" " if mapped.startswith("\\") else ""))
            else:
                parts.append(val)
        elif kind == "sp":
            if re.search(r"\w{2,}$", source[:match.start()]) and re.match(r"\w{2,}", source[match.end():]):
                parts.append(r"\ ")
            else:
                parts.append(" ")
        else:
            return None
    joined = "".join(parts)
    joined = re.sub(
        r"\\text\{([^{}]*)\}(?:(?:\\ | )\\text\{([^{}]*)\})+",
        lambda m: r"\text{" + " ".join(re.findall(r"\\text\{([^{}]*)\}", m.group(0))) + "}",
        joined,
    )
    return re.sub(r" +", " ", joined).strip()


def normalize_plain(text: str) -> str:
    """Canonical plain-character comparison form for round-trip verification."""
    nfc = unicodedata.normalize("NFC", text)
    out: list[str] = []
    prev: str | None = None
    for ch in nfc:
        if ch in _SUP:
            out.append(("" if prev == "^" else "^") + _SUP[ch])
            prev = "^"
        elif ch in _SUB:
            out.append(("" if prev == "_" else "_") + _SUB[ch])
            prev = "_"
        else:
            out.append(ch)
            prev = None
    merged = "".join(out)
    merged = re.sub(r"([\^_])\{([^{}]*)\}", r"\1\2", merged)
    merged = re.sub(r"√\(([^()]*)\)", r"√\1", merged)
    return re.sub(r"\s+", "", merged).replace("−", "-").replace("'", "′").replace("⋅", "·").replace("\u2212", "-")


def roundtrip_plain(latex: str) -> str:
    """Turn converted LaTeX back into normalized plain characters."""
    text = latex
    for _ in range(3):
        text = re.sub(r"([\^_])\{([^{}]*)\}", r"\1\2", text)
        text = re.sub(r"\\(?:text|operatorname)\{([^{}]*)\}", r"\1", text)
        text = re.sub(r"\\bar\{(\w)\}", lambda m: unicodedata.normalize("NFC", m.group(1) + "\u0304"), text)
        text = re.sub(r"\\hat\{(\w)\}", lambda m: unicodedata.normalize("NFC", m.group(1) + "\u0302"), text)
        text = re.sub(r"\\sqrt\{([^{}]*)\}", lambda m: "√" + m.group(1), text)
    text = text.replace(r"\mid", "|").replace(r"\vert", "|").replace(r"\ ", "").replace("{,}", ",")
    for func in _FUN:
        text = re.sub(r"\\" + func + r"(?![A-Za-z])", func, text)
    text = text.replace(r"\{", "\ue001").replace(r"\}", "\ue002")
    for macro, plain in _BACK:
        if macro not in (r"\{", r"\}", "-", "'"):
            suffix = r"(?![A-Za-z])" if macro[-1].isalpha() else ""
            text = re.sub(re.escape(macro) + suffix, plain, text)
    text = re.sub(r"([\^_])\{([^{}]*)\}", r"\1\2", text)
    return normalize_plain(text.replace("\ue001", "{").replace("\ue002", "}"))


def convert_formula(source: str, *, in_table: bool = False) -> str | None:
    """Convert one plain formula to LaTeX only when its round-trip matches identically."""
    latex = _tokens_to_latex(source)
    if latex is None or normalize_plain(source) != roundtrip_plain(latex):
        return None
    if in_table and "|" in source:
        latex = latex.replace("|", r"\vert ")
    return latex


def _math_runs(text: str, *, strict_check: bool) -> list[tuple[int, int]]:
    tokens = [(m.lastgroup or "oth", m.group(0), m.start(), m.end()) for m in _TOK.finditer(text)]
    out: list[tuple[int, int]] = []
    idx = 0
    strong = _STRONG_CHECK if strict_check else _STRONG_CONVERT

    def is_mathy(pos: int, depth: int, stack: list[bool]) -> bool:
        kind, val, _, _ = tokens[pos]
        if kind == "word":
            return val in _FUN or val in _OPN or depth > 0
        if kind in ("oth", "bold"):
            return False
        if kind == "op" and val in ";:!" and not stack:
            return False
        return True

    def balanced(lo: int, hi: int) -> bool:
        snippet = "".join(tokens[q][1] for q in range(lo, hi))
        return (
            snippet.count("(") == snippet.count(")")
            and snippet.count("[") == snippet.count("]")
            and snippet.count("{") == snippet.count("}")
        )

    while idx < len(tokens):
        j = idx
        depth = 0
        stack: list[bool] = []
        while j < len(tokens) and is_mathy(j, depth, stack):
            val = tokens[j][1]
            if tokens[j][0] == "op" and val in "([{":
                prev = tokens[j - 1] if j > idx else None
                stack.append(
                    prev is not None
                    and prev[0] in ("let", "sub", "sup", "hat", "acc", "word")
                )
                depth = sum(stack)
            elif tokens[j][0] == "op" and val in ")]}":
                if not stack:
                    break
                stack.pop()
                depth = sum(stack)
            j += 1
        a, b = idx, j
        while a < b and (
            tokens[a][0] == "sp"
            or (tokens[a][0] == "op" and tokens[a][1] in ",;:!)]}/*+=→·<>×")
            or (
                tokens[a][0] == "let"
                and a + 1 < b
                and tokens[a + 1][0] == "sp"
                and not (a + 2 < b and tokens[a + 2][0] == "op" and tokens[a + 2][1] in "=<>≤≥≠≈∈∝∼+−-·×→⊆∩∪∖|")
            )
        ):
            a += 1
        while b > a and (
            tokens[b - 1][0] == "sp"
            or (tokens[b - 1][0] == "op" and tokens[b - 1][1] in ",;:!([{/*+-−=<>→·×⇒")
            or (
                tokens[b - 1][0] == "let"
                and b - 2 >= a
                and tokens[b - 2][0] == "sp"
                and not (b - 3 >= a and tokens[b - 3][0] == "op")
            )
        ):
            b -= 1
        while b > a and not balanced(a, b):
            b -= 1
        while b > a and tokens[b - 1][0] == "sp":
            b -= 1
        snippet = text[tokens[a][2]:tokens[b - 1][3]] if b > a else ""
        kinds = [tokens[q][0] for q in range(a, b)]
        has_operand = any(k in ("let", "num", "acc", "sub", "sup", "hat", "root") for k in kinds)
        qualifies = (
            bool(snippet)
            and not re.fullmatch(r"[\d.,/%=\s→+\-−×·:]+", snippet)
            and not re.match(r"^\w+(, \w+)*$", snippet)
            and (
                (any(ch in strong for ch in snippet) and has_operand and len(snippet) > 1)
                or (
                    not strict_check
                    and (
                        bool(re.match(r"^(P|E)\(.+\)$", snippet))
                        or ("sub" in kinds and "let" in kinds)
                    )
                )
            )
        )
        if qualifies:
            out.append((tokens[a][2], tokens[b - 1][3]))
        idx = max(j, idx + 1)
    return out


def _replace_delimiters(segment: str) -> tuple[str, bool]:
    changed = False

    def repl_paren(match: re.Match[str]) -> str:
        nonlocal changed
        inner = match.group(1).strip()
        if not inner:
            return match.group(0)
        changed = True
        return f"${inner}$"

    def repl_bracket(match: re.Match[str]) -> str:
        nonlocal changed
        inner = match.group(1).strip()
        if not inner:
            return match.group(0)
        changed = True
        return f"$${inner}$$"

    updated = _PAREN_DELIM_RE.sub(repl_paren, segment)
    updated = _BRACKET_DELIM_RE.sub(repl_bracket, updated)
    return updated, changed


def _transform_plain_segment(
    segment: str,
    *,
    strict_check: bool,
    in_table: bool,
    is_heading: bool,
    is_line_start: bool = True,
) -> tuple[str, int, int, list[str]]:
    converted = 0
    left_alone = 0
    left_samples: list[str] = []
    parts = re.split(r"(`[^`\n]+`)", segment)
    out: list[str] = []
    for index, part in enumerate(parts):
        if part.startswith("`") and part.endswith("`") and len(part) > 2:
            inner = part[1:-1]
            strong = _STRONG_CHECK if strict_check else _STRONG_CONVERT
            stripped_ops = re.sub("|".join(_FUN | _OPN), "", inner)
            if (
                not strict_check
                and any(ch in strong for ch in inner)
                and not _CODEY.search(inner)
                and not re.search(r"[A-Za-zäöü]{3,}", stripped_ops)
            ):
                latex = convert_formula(inner, in_table=in_table)
                if latex is not None:
                    converted += 1
                    out.append(f"${latex}$")
                    continue
                left_alone += 1
                left_samples.append(inner)
            out.append(part)
            continue
        if is_heading:
            out.append(part)
            continue
        prefix = ""
        rest = part
        if is_line_start and index == 0:
            lead = re.match(r"[\s>]*(?:[-*+]|\d+[.)])\s+", rest)
            if lead is not None:
                prefix = lead.group(0)
                rest = rest[lead.end():]
        cells = re.split(r"((?<!\\)\|)", rest) if in_table else [rest]
        cell_out: list[str] = [prefix]
        for cell in cells:
            if in_table and cell == "|":
                cell_out.append(cell)
                continue
            cursor = 0
            for start, end in _math_runs(cell, strict_check=strict_check):
                raw = cell[start:end].replace(r"\|", "|")
                latex = convert_formula(raw, in_table=in_table)
                if latex is not None:
                    converted += 1
                    cell_out.append(cell[cursor:start] + f"${latex}$")
                else:
                    left_alone += 1
                    left_samples.append(raw)
                    cell_out.append(cell[cursor:end])
                cursor = end
            cell_out.append(cell[cursor:])
        out.append("".join(cell_out))
    return "".join(out), converted, left_alone, left_samples


def _split_frontmatter(text: str) -> tuple[str, str, int]:
    match = FRONTMATTER_RE.match(text)
    if match is None:
        return "", text, 0
    head = match.group(0)
    return head, text[len(head):], head.count("\n")


def _process_note(text: str, *, strict_check: bool) -> tuple[str, list[MathIssue], int, int, list[str]]:
    head, body, line_offset = _split_frontmatter(text)
    lines = body.split("\n")
    new_lines: list[str] = []
    converted = 0
    left_alone = 0
    left_samples: list[str] = []
    issues: list[MathIssue] = []
    fence_marker: str | None = None
    in_comment = False
    in_display_math = False

    for idx, line in enumerate(lines):
        lineno = line_offset + idx + 1
        stripped = line.strip()
        if fence_marker is not None:
            new_lines.append(line)
            if stripped.startswith(fence_marker):
                fence_marker = None
            continue
        if in_comment:
            new_lines.append(line)
            if "-->" in line:
                in_comment = False
            continue
        if in_display_math:
            new_lines.append(line)
            if "$$" in line:
                in_display_math = False
            continue
        if stripped.startswith(("```", "~~~")):
            fence_marker = stripped[:3]
            new_lines.append(line)
            continue
        if stripped.startswith("<!--") and "-->" not in stripped:
            in_comment = True
            new_lines.append(line)
            continue
        if stripped == "$$" or (stripped.startswith("$$") and stripped.count("$$") == 1):
            in_display_math = True
            new_lines.append(line)
            continue

        in_table = line.lstrip().startswith("|")
        is_heading = line.lstrip().startswith("#")
        chunks = _INLINE_PROTECTED.split(line)
        line_parts: list[str] = []
        had_delim = False
        line_plain = 0
        for c_idx, chunk in enumerate(chunks):
            if c_idx % 2 == 1:
                line_parts.append(chunk)
                continue
            step1, seg_delim = _replace_delimiters(chunk)
            if seg_delim:
                had_delim = True
            sub_chunks = _INLINE_PROTECTED.split(step1)
            for s_idx, sub in enumerate(sub_chunks):
                if s_idx % 2 == 1:
                    line_parts.append(sub)
                    continue
                fixed, conv_n, left_n, samples = _transform_plain_segment(
                    sub,
                    strict_check=strict_check,
                    in_table=in_table,
                    is_heading=is_heading,
                    is_line_start=(c_idx == 0 and s_idx == 0),
                )
                line_parts.append(fixed)
                converted += conv_n
                left_alone += left_n
                left_samples.extend(samples)
                line_plain += conv_n
        rebuilt = "".join(line_parts)
        new_lines.append(rebuilt)
        if (had_delim or line_plain) and rebuilt != line:
            kind: Literal["delimiter", "plain"] = "delimiter" if had_delim else "plain"
            issues.append(MathIssue(lineno, kind, line, rebuilt))
    return head + "\n".join(new_lines), issues, converted, left_alone, left_samples


def check_note_math(body: str) -> list[MathIssue]:
    """Return every line with ``\\( \\)``/``\\[ \\]`` delimiters or plain-character formulas."""
    _, issues, _, _, _ = _process_note(body, strict_check=True)
    return issues


def format_math_refusal(issues: Sequence[MathIssue]) -> str:
    """Plain, actionable refusal naming the first lines to fix with exact replacements."""
    shown = issues[:3]
    parts = ["write mathematical formulas with $...$ or $$...$$ instead of plain characters or \\( \\):"]
    for issue in shown:
        parts.append(f"  line {issue.line_no}: {issue.corrected}")
    if len(issues) > len(shown):
        parts.append(f"  ... and {len(issues) - len(shown)} more line(s)")
    return "\n".join(parts)


def convert_note_math(text: str) -> ConversionResult:
    """Conservatively convert plain-character formulas using exact round-trip verification."""
    new_text, _, converted, left_alone, left_samples = _process_note(text, strict_check=False)
    return ConversionResult(new_text, converted, left_alone, tuple(left_samples[:20]))


def join_broken_sentences(text: str) -> tuple[str, int]:
    """Rejoin hard-wrapped prose sentences while preserving Markdown structure."""
    head, body, _ = _split_frontmatter(text)
    lines = body.split("\n")
    out: list[str] = []
    joined = 0
    in_fence = False
    in_display_math = False
    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        if stripped.startswith(("```", "~~~")):
            in_fence = not in_fence
            out.append(line)
            i += 1
            continue
        if not in_fence and stripped.startswith("$$"):
            if stripped == "$$" or not stripped.endswith("$$") or len(stripped) == 2:
                in_display_math = not in_display_math
            out.append(line)
            i += 1
            continue
        if in_fence or in_display_math:
            out.append(line)
            i += 1
            continue
        current = line
        while i + 1 < len(lines):
            nxt = lines[i + 1]
            cur_strip = re.sub(r"^[\s>]*(?:[-*+]|\d+[.)])?\s*", "", current)
            nxt_strip = re.sub(r"^[\s>]*", "", nxt)
            cur_quote = re.match(r"^(\s*>+\s*)", current)
            nxt_quote = re.match(r"^(\s*>+\s*)", nxt)
            same_quote = (cur_quote.group(1).strip() if cur_quote else "") == (
                nxt_quote.group(1).strip() if nxt_quote else ""
            )
            can_join = (
                same_quote
                and len(cur_strip) > 55
                and bool(nxt_strip)
                and not current.lstrip().startswith(("#", "|", "<!--", "- **"))
                and not nxt_strip.startswith(("#", "|", "```", "~~~", "$$", "<!--", "[!"))
                and not re.match(r"^(?:[-*+]|\d+[.)])\s+", nxt_strip)
                and not current.endswith("  ")
                and not re.search(r"[.!?:;)*]$", cur_strip.rstrip())
            )
            if not can_join:
                break
            current = current.rstrip() + " " + nxt_strip
            joined += 1
            i += 1
        out.append(current)
        i += 1
    return head + "\n".join(out), joined


def link_page_mentions(
    text: str,
    *,
    resolve_handle: Callable[[str, int], tuple[str, int] | None],
) -> tuple[str, int]:
    """Turn verified ``HANDLE:PAGE`` mentions outside code/math/links into material links.

    ``resolve_handle(prefix12, last_page)`` returns ``(full_sha256, pages_total)`` when the
    handle resolves uniquely and ``last_page <= pages_total``, otherwise ``None``.
    """
    head, body, _ = _split_frontmatter(text)
    chunks = _PROTECTED.split(body)
    linked = 0
    out: list[str] = []

    def replace_in_plain(seg: str) -> str:
        nonlocal linked
        parts = re.split(r"(`[^`\n]+`)", seg)
        rebuilt: list[str] = []
        for part in parts:
            if part.startswith("`") and part.endswith("`"):
                rebuilt.append(part)
                continue

            def _sub(match: re.Match[str]) -> str:
                nonlocal linked
                prefix = match.group(1)
                first = int(match.group(2))
                last = int(match.group(3) or match.group(2))
                if last < first:
                    return match.group(0)
                resolved = resolve_handle(prefix, last)
                if resolved is None:
                    return match.group(0)
                sha, total = resolved
                if last > total:
                    return match.group(0)
                span = f"p. {first}" if first == last else f"pp. {first}–{last}"
                linked += 1
                return f"[pdf {span}](obsidian://learningos-material?sha256={sha}&page={first})"

            rebuilt.append(_HANDLE_PAGE_RE.sub(_sub, part))
        return "".join(rebuilt)

    for idx, chunk in enumerate(chunks):
        out.append(chunk if idx % 2 == 1 else replace_in_plain(chunk))
    return head + "".join(out), linked
