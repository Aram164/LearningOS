"""Pure Markdown citation resolver contracts (Phase 3)."""

from __future__ import annotations

import ast
import threading
from pathlib import Path

import pytest

from learning_os.adapters import obsidian_chat_citations as citations
from learning_os.adapters.obsidian_chat_citations import (
    NOT_VERIFIED_LABEL,
    REASON_CODES,
    resolve_citations,
)
from learning_os.store.materials.presentation import material_open_url

HEX_A = "0123456789abcdef" * 4
HEX_B = "fedcba987654" + "0" * 52
HEX_C = "aaaaaaaaaaaa" + "1" * 52
HEX_D = "aaaaaaaaaaaa" + "2" * 52
DIGEST_A = "sha256:" + HEX_A
DIGEST_B = "sha256:" + HEX_B
DIGEST_C = "sha256:" + HEX_C
DIGEST_D = "sha256:" + HEX_D
DIGEST_A_TYPO = DIGEST_A[:-1] + "e"
DIGEST_A_TYPO_MID = DIGEST_A[:20] + "0" + DIGEST_A[21:]
ALIAS_A = HEX_A[:12]
ALIAS_B = HEX_B[:12]
ALIAS_C = HEX_C[:12]
UNKNOWN_ALIAS = "000000000000"
MATERIAL_PREFIX = "obsidian://learningos-material"


def full(digest: str, page: int) -> str:
    return material_open_url(digest, page)


def alias(prefix: str, page: object) -> str:
    return f"los:{prefix}:{page}"


def resolve(
    markdown: str,
    current: object = (),
    prior: object = (),
    allow_aliases: bool = True,
) -> citations.CitationResolution:
    return resolve_citations(
        markdown,
        frozenset(current),  # type: ignore[arg-type]
        frozenset(prior),  # type: ignore[arg-type]
        allow_aliases,
    )


# --- digest and page identity checks -------------------------------------


def test_one_digest_character_difference_is_never_verified() -> None:
    markdown = f"See [the passage]({material_open_url(DIGEST_A_TYPO, 3)})."

    result = resolve_citations(
        markdown,
        frozenset({(DIGEST_A, 3)}),
        frozenset(),
        False,
    )

    assert result.rendered == "See the passage (page not verified)."
    assert result.resolved == 0
    assert result.unverified == 1
    assert "unknown_digest" in result.reasons
    assert material_open_url(DIGEST_A, 3) not in result.rendered


def test_middle_digest_character_difference_is_never_verified() -> None:
    result = resolve(
        f"[the passage]({full(DIGEST_A_TYPO_MID, 3)})",
        current={(DIGEST_A, 3)},
    )

    assert result.rendered == "the passage (page not verified)"
    assert result.resolved == 0
    assert result.unverified == 1
    assert result.reasons == ("unknown_digest",)


def test_current_full_link_is_preserved_as_canonical_destination() -> None:
    markdown = f"Claim ([p. 3]({full(DIGEST_A, 3)}))."
    result = resolve(markdown, current={(DIGEST_A, 3)})

    assert result.rendered == markdown
    assert result.resolved == 1
    assert result.unverified == 0
    assert result.reasons == ()


def test_prior_full_link_resolves_but_prior_alias_does_not() -> None:
    markdown = f"[prior]({full(DIGEST_A, 3)}) and [old alias]({alias(ALIAS_A, 3)})"
    result = resolve(markdown, prior={(DIGEST_A, 3)})

    assert result.rendered == (
        f"[prior]({full(DIGEST_A, 3)}) and old alias (page not verified)"
    )
    assert result.resolved == 1
    assert result.unverified == 1
    assert result.reasons == ("unknown_prefix",)


def test_unique_current_alias_resolves_to_canonical_deep_link() -> None:
    result = resolve(
        f"See [page three]({alias(ALIAS_A, 3)}).",
        current={(DIGEST_A, 3), (DIGEST_A, 5)},
    )

    assert result.rendered == f"See [page three]({full(DIGEST_A, 3)})."
    assert result.resolved == 1
    assert result.unverified == 0
    assert result.reasons == ()


def test_same_digest_with_many_pages_is_a_unique_prefix() -> None:
    result = resolve(
        f"[five]({alias(ALIAS_A, 5)})",
        current={(DIGEST_A, 3), (DIGEST_A, 5)},
    )

    assert result.rendered == f"[five]({full(DIGEST_A, 5)})"
    assert result.resolved == 1
    assert result.reasons == ()


def test_disabled_aliases_are_unverified_while_full_links_resolve() -> None:
    markdown = (
        f"alias [short]({alias(ALIAS_A, 3)}) and full [long]({full(DIGEST_B, 2)})"
    )
    result = resolve(
        markdown,
        current={(DIGEST_A, 3), (DIGEST_B, 2)},
        allow_aliases=False,
    )

    assert result.rendered == (
        f"alias short (page not verified) and full [long]({full(DIGEST_B, 2)})"
    )
    assert result.resolved == 1
    assert result.unverified == 1
    assert result.reasons == ("aliases_disabled",)
    assert alias(ALIAS_A, 3) not in result.rendered


def test_ambiguous_prefix_is_blocked_even_when_both_digests_share_the_page() -> None:
    result = resolve(
        f"[amb]({alias(ALIAS_C, 3)})",
        current={(DIGEST_C, 3), (DIGEST_D, 3)},
    )

    assert result.rendered == "amb (page not verified)"
    assert result.resolved == 0
    assert result.unverified == 1
    assert result.reasons == ("ambiguous_prefix",)
    assert full(DIGEST_C, 3) not in result.rendered
    assert full(DIGEST_D, 3) not in result.rendered


def test_ambiguous_prefix_is_blocked_even_when_only_one_digest_has_the_page() -> None:
    result = resolve(
        f"[amb]({alias(ALIAS_C, 3)}) and [other]({alias(ALIAS_C, 4)})",
        current={(DIGEST_C, 3), (DIGEST_D, 4)},
    )

    assert result.rendered == "amb (page not verified) and other (page not verified)"
    assert result.resolved == 0
    assert result.unverified == 2
    assert result.reasons == ("ambiguous_prefix",)


def test_prior_digest_sharing_the_prefix_does_not_make_a_current_alias_ambiguous() -> None:
    result = resolve(
        f"[now]({alias(ALIAS_C, 3)})",
        current={(DIGEST_C, 3)},
        prior={(DIGEST_D, 3)},
    )

    assert result.rendered == f"[now]({full(DIGEST_C, 3)})"
    assert result.resolved == 1
    assert result.reasons == ()


def test_prior_page_of_the_same_digest_is_not_eligible_for_an_alias() -> None:
    result = resolve(
        f"[now]({alias(ALIAS_A, 3)}) [was]({alias(ALIAS_A, 4)}) "
        f"[full]({full(DIGEST_A, 4)})",
        current={(DIGEST_A, 3)},
        prior={(DIGEST_A, 4)},
    )

    assert result.rendered == (
        f"[now]({full(DIGEST_A, 3)}) was (page not verified) "
        f"[full]({full(DIGEST_A, 4)})"
    )
    assert result.resolved == 2
    assert result.unverified == 1
    assert result.reasons == ("unknown_page",)


def test_unknown_prefix_alias_is_unverified() -> None:
    result = resolve(f"[x]({alias(UNKNOWN_ALIAS, 3)})", current={(DIGEST_A, 3)})

    assert result.rendered == "x (page not verified)"
    assert result.resolved == 0
    assert result.unverified == 1
    assert result.reasons == ("unknown_prefix",)


def test_alias_page_missing_from_current_identities_is_unknown_page() -> None:
    result = resolve(f"[nine]({alias(ALIAS_A, 9)})", current={(DIGEST_A, 3)})

    assert result.rendered == "nine (page not verified)"
    assert result.reasons == ("unknown_page",)


def test_full_link_with_unknown_digest_is_unverified() -> None:
    result = resolve(f"[passage]({full(DIGEST_B, 3)})", current={(DIGEST_A, 3)})

    assert result.rendered == "passage (page not verified)"
    assert result.reasons == ("unknown_digest",)


def test_full_link_with_known_digest_and_missing_page_is_unknown_page() -> None:
    result = resolve(
        f"[p]({full(DIGEST_A, 4)})",
        current={(DIGEST_A, 3)},
        prior={(DIGEST_A, 5)},
    )

    assert result.rendered == "p (page not verified)"
    assert result.reasons == ("unknown_page",)


@pytest.mark.parametrize(
    "page",
    ["0", "-1", "-3", "03", "007", "3.0", "three", "+3", "1e2", "", "٣", "0x3", "3_0"],
)
def test_alias_pages_must_be_canonical_positive_integers(page: str) -> None:
    result = resolve(f"[p]({alias(ALIAS_A, page)})", current={(DIGEST_A, 3)})

    assert result.rendered == "p (page not verified)"
    assert result.resolved == 0
    assert result.unverified == 1
    assert result.reasons == ("invalid_page",)


def test_out_of_bound_alias_page_digits_are_invalid_not_parsed() -> None:
    result = resolve(f"[p]({alias(ALIAS_A, '9' * 19)})", current={(DIGEST_A, 3)})

    assert result.rendered == "p (page not verified)"
    assert result.reasons == ("invalid_page",)


@pytest.mark.parametrize("page", ["0", "-1", "03", "3x", "", "+3", "3.0", "٣"])
def test_full_link_pages_must_be_canonical_positive_integers(page: str) -> None:
    destination = f"{MATERIAL_PREFIX}?sha256={HEX_A}&page={page}"
    result = resolve(f"[p]({destination})", current={(DIGEST_A, 3)})

    assert result.rendered == "p (page not verified)"
    assert result.resolved == 0
    assert result.unverified == 1
    assert result.reasons == ("invalid_page",)


@pytest.mark.parametrize(
    "destination",
    [
        "los:",
        "los:3",
        f"los:{HEX_A[:11]}:3",
        f"los:{HEX_A[:13]}:3",
        f"los:{ALIAS_A.upper()}:3",
        "los:0123456789ag:3",
        f"los:{ALIAS_A}",
        f"los:{ALIAS_A}:3:4",
        f"los://{ALIAS_A}:3",
        f"los:{ALIAS_A}x:3",
    ],
)
def test_malformed_aliases_are_unverified(destination: str) -> None:
    result = resolve(f"[p]({destination})", current={(DIGEST_A, 3)})

    assert result.rendered == "p (page not verified)"
    assert result.resolved == 0
    assert result.unverified == 1
    assert result.reasons == ("malformed_reference",)


def test_alias_scheme_is_case_insensitive_while_prefix_stays_lowercase() -> None:
    result = resolve(
        f"[a](LOS:{ALIAS_A}:3) [b](los:{ALIAS_A.upper()}:3)",
        current={(DIGEST_A, 3)},
    )

    assert result.rendered == (
        f"[a]({full(DIGEST_A, 3)}) b (page not verified)"
    )
    assert result.resolved == 1
    assert result.unverified == 1
    assert result.reasons == ("malformed_reference",)


@pytest.mark.parametrize(
    "destination",
    [
        MATERIAL_PREFIX,
        MATERIAL_PREFIX + "?",
        f"{MATERIAL_PREFIX}?page=3&sha256={HEX_A}",
        f"{MATERIAL_PREFIX}?sha256={HEX_A}",
        f"{MATERIAL_PREFIX}?sha256=&page=3",
        f"{MATERIAL_PREFIX}?sha256={HEX_A[:63]}&page=3",
        f"{MATERIAL_PREFIX}?sha256={HEX_A}0&page=3",
        f"{MATERIAL_PREFIX}?sha256={HEX_A[:-1]}A&page=3",
        f"{MATERIAL_PREFIX}?sha256=g{HEX_A[1:]}&page=3",
        f"{MATERIAL_PREFIX}?sha256={HEX_A}&page=3&extra=1",
        f"{MATERIAL_PREFIX}?sha256={HEX_A}&page=3&",
        f"{MATERIAL_PREFIX}?sha256={HEX_A}&extra=1&page=3",
        f"{MATERIAL_PREFIX}?sha256={HEX_A}page=3",
        f"{MATERIAL_PREFIX}/sha256={HEX_A}&page=3",
        f"{MATERIAL_PREFIX}#sha256={HEX_A}&page=3",
        f"{MATERIAL_PREFIX}?sha256:={HEX_A}&page=3",
        f"{MATERIAL_PREFIX}?sha256={HEX_A}&PAGE=3",
    ],
)
def test_malformed_full_links_are_unverified(destination: str) -> None:
    result = resolve(f"[p]({destination})", current={(DIGEST_A, 3)})

    assert result.rendered == "p (page not verified)"
    assert result.resolved == 0
    assert result.unverified == 1
    assert result.reasons == ("malformed_reference",)


@pytest.mark.parametrize(
    "destination",
    [
        "obsidian://learningos-materialx?sha256=deadbeef&page=3",
        "obsidian://open?vault=Vault&file=note",
        "obsidian://learningos",
        f"https://example.com/learningos-material?sha256={HEX_A}&page=3",
        f"losX:{ALIAS_A}:3",
        "mailto:reader@example.com",
    ],
)
def test_destinations_outside_the_citation_scheme_are_ordinary_links(
    destination: str,
) -> None:
    markdown = f"[x]({destination})"
    result = resolve(markdown, current={(DIGEST_A, 3)})

    assert result.rendered == markdown
    assert result.resolved == 0
    assert result.unverified == 0
    assert result.reasons == ()


# --- Markdown structure and counts ---------------------------------------


def test_mixed_links_punctuation_and_exact_counts() -> None:
    markdown = (
        f"First (see [p. 3]({alias(ALIAS_A, 3)})); "
        f"then [typo]({full(DIGEST_A_TYPO, 3)})! "
        f"Also [again]({alias(ALIAS_A, 9)}), "
        f"and again [another]({alias(ALIAS_A, 9)})? "
        f"Shown [in text](https://example.com/a_b), "
        f"![figure]({full(DIGEST_A, 3)}), "
        f"`[code]({alias(ALIAS_A, 3)})`, "
        f"and [final]({full(DIGEST_B, 2)})."
    )
    result = resolve(markdown, current={(DIGEST_A, 3), (DIGEST_B, 2)})

    expected = (
        f"First (see [p. 3]({full(DIGEST_A, 3)})); "
        f"then typo (page not verified)! "
        f"Also again (page not verified), "
        f"and again another (page not verified)? "
        f"Shown [in text](https://example.com/a_b), "
        f"![figure]({full(DIGEST_A, 3)}), "
        f"`[code]({alias(ALIAS_A, 3)})`, "
        f"and [final]({full(DIGEST_B, 2)})."
    )
    assert result.rendered == expected
    assert result.resolved == 2
    assert result.unverified == 3
    assert result.reasons == ("unknown_digest", "unknown_page")


def test_repeated_unresolved_references_each_count_once() -> None:
    bad = alias(ALIAS_A, 9)
    result = resolve(
        f"[one]({bad}) [two]({bad}) [three]({bad})",
        current={(DIGEST_A, 3)},
    )

    assert result.rendered == (
        "one (page not verified) two (page not verified) three (page not verified)"
    )
    assert result.resolved == 0
    assert result.unverified == 3
    assert result.reasons == ("unknown_page",)


def test_labels_are_retained_verbatim() -> None:
    markdown = (
        f"[the [box] result]({alias(ALIAS_A, 3)}) "
        f"[see `x]` here]({full(DIGEST_A, 5)}) "
        f"[escaped \\] bracket]({alias(ALIAS_A, 9)})"
    )
    result = resolve(markdown, current={(DIGEST_A, 3), (DIGEST_A, 5)})

    assert result.rendered == (
        f"[the [box] result]({full(DIGEST_A, 3)}) "
        f"[see `x]` here]({full(DIGEST_A, 5)}) "
        "escaped \\] bracket (page not verified)"
    )
    assert result.resolved == 2
    assert result.unverified == 1
    assert result.reasons == ("unknown_page",)


def test_code_spans_are_never_rewritten() -> None:
    markdown = (
        f"Inline `[p]({alias(ALIAS_A, 3)})` and ``[q]({full(DIGEST_A, 3)})`` "
        f"stay, but [real]({alias(ALIAS_A, 3)}) resolves."
    )
    result = resolve(markdown, current={(DIGEST_A, 3)})

    assert result.rendered == (
        f"Inline `[p]({alias(ALIAS_A, 3)})` and ``[q]({full(DIGEST_A, 3)})`` "
        f"stay, but [real]({full(DIGEST_A, 3)}) resolves."
    )
    assert result.resolved == 1
    assert result.unverified == 0


def test_code_span_may_span_lines_within_a_paragraph() -> None:
    markdown = (
        f"Example `[p]({alias(ALIAS_A, 3)})\n"
        f"still code` and [real]({alias(ALIAS_A, 3)}).\n"
    )
    result = resolve(markdown, current={(DIGEST_A, 3)})

    assert result.rendered == (
        f"Example `[p]({alias(ALIAS_A, 3)})\n"
        f"still code` and [real]({full(DIGEST_A, 3)}).\n"
    )
    assert result.resolved == 1
    assert result.unverified == 0


def test_unmatched_backtick_is_literal_text() -> None:
    markdown = f"A lone ` backtick then [p]({alias(ALIAS_A, 3)})"
    result = resolve(markdown, current={(DIGEST_A, 3)})

    assert result.rendered == f"A lone ` backtick then [p]({full(DIGEST_A, 3)})"
    assert result.resolved == 1


def test_fenced_code_blocks_are_unchanged() -> None:
    markdown = (
        "Before\n"
        "```markdown\n"
        f"[fenced]({alias(ALIAS_A, 3)})\n"
        f"[fenced full]({full(DIGEST_A, 3)})\n"
        "```\n"
        f"After [real]({alias(ALIAS_A, 3)}).\n"
        "~~~json\n"
        f'{{"proposal": {{"url": "{alias(ALIAS_A, 3)}"}}}}\n'
        "~~~\n"
        "Tail\n"
    )
    result = resolve(markdown, current={(DIGEST_A, 3)})

    assert result.rendered == (
        "Before\n"
        "```markdown\n"
        f"[fenced]({alias(ALIAS_A, 3)})\n"
        f"[fenced full]({full(DIGEST_A, 3)})\n"
        "```\n"
        f"After [real]({full(DIGEST_A, 3)}).\n"
        "~~~json\n"
        f'{{"proposal": {{"url": "{alias(ALIAS_A, 3)}"}}}}\n'
        "~~~\n"
        "Tail\n"
    )
    assert result.resolved == 1
    assert result.unverified == 0
    assert result.reasons == ()


def test_longer_fence_keeps_inner_backticks_as_content() -> None:
    markdown = (
        "````\n"
        "```\n"
        f"[inside]({alias(ALIAS_A, 3)})\n"
        "````\n"
        f"[outside]({alias(ALIAS_A, 3)})\n"
    )
    result = resolve(markdown, current={(DIGEST_A, 3)})

    assert result.rendered == (
        "````\n"
        "```\n"
        f"[inside]({alias(ALIAS_A, 3)})\n"
        "````\n"
        f"[outside]({full(DIGEST_A, 3)})\n"
    )
    assert result.resolved == 1
    assert result.unverified == 0


def test_backtick_info_string_with_backtick_is_inline_code_not_a_fence() -> None:
    markdown = (
        f"```[shown]({alias(ALIAS_A, 3)})```\n"
        f"Next [real]({alias(ALIAS_A, 3)}) resolves.\n"
    )
    result = resolve(markdown, current={(DIGEST_A, 3)})

    assert result.rendered == (
        f"```[shown]({alias(ALIAS_A, 3)})```\n"
        f"Next [real]({full(DIGEST_A, 3)}) resolves.\n"
    )
    assert result.resolved == 1
    assert result.unverified == 0


def test_indented_code_is_unchanged() -> None:
    markdown = (
        f"    [code]({alias(ALIAS_A, 3)})\n"
        f"\t[tab]({alias(ALIAS_A, 3)})\n"
        "\n"
        f"Text [real]({alias(ALIAS_A, 3)}).\n"
    )
    result = resolve(markdown, current={(DIGEST_A, 3)})

    assert result.rendered == (
        f"    [code]({alias(ALIAS_A, 3)})\n"
        f"\t[tab]({alias(ALIAS_A, 3)})\n"
        "\n"
        f"Text [real]({full(DIGEST_A, 3)}).\n"
    )
    assert result.resolved == 1
    assert result.unverified == 0


def test_indented_line_cannot_interrupt_a_paragraph() -> None:
    markdown = (
        "The answer states:\n"
        f"    [continuation]({alias(ALIAS_A, 3)})\n"
    )
    result = resolve(markdown, current={(DIGEST_A, 3)})

    assert result.rendered == (
        "The answer states:\n"
        f"    [continuation]({full(DIGEST_A, 3)})\n"
    )
    assert result.resolved == 1


def test_indented_code_can_follow_a_fenced_block() -> None:
    markdown = (
        "```\ncode\n```\n"
        f"    [indented]({alias(ALIAS_A, 3)})\n"
        "\n"
        f"[plain]({alias(ALIAS_A, 3)})\n"
    )
    result = resolve(markdown, current={(DIGEST_A, 3)})

    assert result.rendered == (
        "```\ncode\n```\n"
        f"    [indented]({alias(ALIAS_A, 3)})\n"
        "\n"
        f"[plain]({full(DIGEST_A, 3)})\n"
    )
    assert result.resolved == 1
    assert result.unverified == 0


def test_blockquote_lines_are_unchanged() -> None:
    markdown = (
        f"> Quoted example: [p]({alias(ALIAS_A, 3)})\n"
        f"> > [nested]({full(DIGEST_A, 3)})\n"
        f"   > [spaced]({alias(ALIAS_A, 9)})\n"
        "\n"
        f"Answered [real]({alias(ALIAS_A, 3)}).\n"
    )
    result = resolve(markdown, current={(DIGEST_A, 3)})

    assert result.rendered == (
        f"> Quoted example: [p]({alias(ALIAS_A, 3)})\n"
        f"> > [nested]({full(DIGEST_A, 3)})\n"
        f"   > [spaced]({alias(ALIAS_A, 9)})\n"
        "\n"
        f"Answered [real]({full(DIGEST_A, 3)}).\n"
    )
    assert result.resolved == 1
    assert result.unverified == 0


def test_escaped_examples_are_unchanged() -> None:
    markdown = (
        f"Write \\[p]({alias(ALIAS_A, 3)}) to keep it literal; "
        f"write [p]({alias(ALIAS_A, 3)}) to link.\n"
    )
    result = resolve(markdown, current={(DIGEST_A, 3)})

    assert result.rendered == (
        f"Write \\[p]({alias(ALIAS_A, 3)}) to keep it literal; "
        f"write [p]({full(DIGEST_A, 3)}) to link.\n"
    )
    assert result.resolved == 1
    assert result.unverified == 0


def test_escaped_backslash_before_link_still_permits_resolution() -> None:
    markdown = f"\\\\[p]({alias(ALIAS_A, 3)})"
    result = resolve(markdown, current={(DIGEST_A, 3)})

    assert result.rendered == f"\\\\[p]({full(DIGEST_A, 3)})"
    assert result.resolved == 1


def test_images_are_unchanged_even_with_citation_destinations() -> None:
    markdown = (
        f"![fig]({alias(ALIAS_A, 3)}) "
        f"![fig2]({full(DIGEST_A, 3)}) "
        f'![fig3]({alias(ALIAS_A, 3)} "title")\n'
    )
    result = resolve(markdown, current={(DIGEST_A, 3)})

    assert result.rendered == markdown
    assert result.resolved == 0
    assert result.unverified == 0
    assert result.reasons == ()


def test_ordinary_urls_and_autolinks_are_unchanged() -> None:
    markdown = (
        "Visit https://example.com/page and <https://example.com/other> "
        'or [docs](https://example.com/docs "Docs") '
        "or [wiki](https://en.wikipedia.org/wiki/Foo_(bar)) "
        "or [open](obsidian://open?vault=V&file=N).\n"
    )
    result = resolve(markdown, current={(DIGEST_A, 3)})

    assert result.rendered == markdown
    assert result.resolved == 0
    assert result.unverified == 0
    assert result.reasons == ()


def test_html_comments_are_unchanged() -> None:
    markdown = (
        f"Visible [real]({alias(ALIAS_A, 3)}) "
        f"<!-- hidden [c]({alias(ALIAS_A, 3)}) --> after.\n"
        "\n"
        "<!-- block comment starts\n"
        f"[inside]({alias(ALIAS_A, 3)})\n"
        "\n"
        f"[still inside]({full(DIGEST_A, 3)})\n"
        "-->\n"
        f"After block [real2]({alias(ALIAS_A, 3)}).\n"
    )
    result = resolve(markdown, current={(DIGEST_A, 3)})

    assert result.rendered == (
        f"Visible [real]({full(DIGEST_A, 3)}) "
        f"<!-- hidden [c]({alias(ALIAS_A, 3)}) --> after.\n"
        "\n"
        "<!-- block comment starts\n"
        f"[inside]({alias(ALIAS_A, 3)})\n"
        "\n"
        f"[still inside]({full(DIGEST_A, 3)})\n"
        "-->\n"
        f"After block [real2]({full(DIGEST_A, 3)}).\n"
    )
    assert result.resolved == 2
    assert result.unverified == 0


def test_inline_comment_may_span_lines_within_a_paragraph() -> None:
    markdown = (
        f"Start <!-- note\n"
        f"[c]({alias(ALIAS_A, 3)})\n"
        f"--> end [real]({alias(ALIAS_A, 3)}).\n"
    )
    result = resolve(markdown, current={(DIGEST_A, 3)})

    assert result.rendered == (
        f"Start <!-- note\n"
        f"[c]({alias(ALIAS_A, 3)})\n"
        f"--> end [real]({full(DIGEST_A, 3)}).\n"
    )
    assert result.resolved == 1
    assert result.unverified == 0


def test_unclosed_inline_comment_is_literal_text() -> None:
    markdown = f"Literal <!-- marker and [real]({alias(ALIAS_A, 3)}).\n"
    result = resolve(markdown, current={(DIGEST_A, 3)})

    assert result.rendered == (
        f"Literal <!-- marker and [real]({full(DIGEST_A, 3)}).\n"
    )
    assert result.resolved == 1
    assert result.unverified == 0


def test_unclosed_comment_block_runs_to_end_unchanged() -> None:
    markdown = (
        "<!-- unclosed\n"
        f"[x]({alias(ALIAS_A, 3)})\n"
    )
    result = resolve(markdown, current={(DIGEST_A, 3)})

    assert result.rendered == markdown
    assert result.resolved == 0
    assert result.unverified == 0


def test_unsupported_reference_syntax_is_unchanged_and_never_verified() -> None:
    markdown = (
        f"See [p][ref] and [ref]: {alias(ALIAS_A, 3)}\n"
        f"<{MATERIAL_PREFIX}?sha256={HEX_A}&page=3>\n"
        f"<{alias(ALIAS_A, 3)}>\n"
    )
    result = resolve(markdown, current={(DIGEST_A, 3)})

    assert result.rendered == markdown
    assert result.resolved == 0
    assert result.unverified == 0
    assert result.reasons == ()


def test_angle_bracket_destination_resolves_to_canonical_link() -> None:
    markdown = f"[p](<{alias(ALIAS_A, 3)}>)"
    result = resolve(markdown, current={(DIGEST_A, 3)})

    assert result.rendered == f"[p]({full(DIGEST_A, 3)})"
    assert result.resolved == 1
    assert result.unverified == 0


def test_title_is_retained_on_resolution_and_dropped_when_unverified() -> None:
    markdown = (
        f'[good]({alias(ALIAS_A, 3)} "p. 3") '
        f"[bad]({alias(ALIAS_A, 9)} 'missing') "
        f"[plain]( {full(DIGEST_A, 3)} )"
    )
    result = resolve(markdown, current={(DIGEST_A, 3)})

    assert result.rendered == (
        f'[good]({full(DIGEST_A, 3)} "p. 3") '
        "bad (page not verified) "
        f"[plain]({full(DIGEST_A, 3)})"
    )
    assert result.resolved == 2
    assert result.unverified == 1
    assert result.reasons == ("unknown_page",)


def test_invalid_title_makes_the_whole_link_non_link_text() -> None:
    markdown = f'[p]({alias(ALIAS_A, 3)} "unterminated)'
    result = resolve(markdown, current={(DIGEST_A, 3)})

    assert result.rendered == markdown
    assert result.resolved == 0
    assert result.unverified == 0


def test_crlf_and_lf_line_endings_are_preserved() -> None:
    markdown = (
        f"One [a]({alias(ALIAS_A, 3)}) line.\r\n"
        "\r\n"
        f"Two [bad]({alias(ALIAS_A, 9)}) line.\r\n"
        "Three plain line.\n"
    )
    result = resolve(markdown, current={(DIGEST_A, 3)})

    assert result.rendered == (
        f"One [a]({full(DIGEST_A, 3)}) line.\r\n"
        "\r\n"
        "Two bad (page not verified) line.\r\n"
        "Three plain line.\n"
    )
    assert result.resolved == 1
    assert result.unverified == 1


def test_citations_in_headings_and_list_items_resolve() -> None:
    markdown = (
        f"## Evidence [p. 3]({alias(ALIAS_A, 3)})\n\n"
        f"- First [p. 5]({alias(ALIAS_A, 5)})\n"
        f"- Second [missing]({alias(ALIAS_A, 9)})\n"
    )
    result = resolve(markdown, current={(DIGEST_A, 3), (DIGEST_A, 5)})

    assert result.rendered == (
        f"## Evidence [p. 3]({full(DIGEST_A, 3)})\n\n"
        f"- First [p. 5]({full(DIGEST_A, 5)})\n"
        "- Second missing (page not verified)\n"
    )
    assert result.resolved == 2
    assert result.unverified == 1
    assert result.reasons == ("unknown_page",)


def test_nested_link_takes_commonmark_precedence_and_stays_idempotent() -> None:
    markdown = f"[[p]({alias(ALIAS_A, 3)})]({alias(ALIAS_A, 9)})"
    result = resolve(markdown, current={(DIGEST_A, 3)})

    assert result.rendered == (
        f"[[p]({full(DIGEST_A, 3)})]({alias(ALIAS_A, 9)})"
    )
    assert result.resolved == 1
    assert result.unverified == 0
    again = resolve(result.rendered, current={(DIGEST_A, 3)})
    assert again.rendered == result.rendered


def test_image_inside_a_citation_label_is_allowed() -> None:
    markdown = f"[![fig](https://example.com/f.png)]({alias(ALIAS_A, 3)})"
    result = resolve(markdown, current={(DIGEST_A, 3)})

    assert result.rendered == (
        f"[![fig](https://example.com/f.png)]({full(DIGEST_A, 3)})"
    )
    assert result.resolved == 1
    assert result.unverified == 0


def test_empty_and_plain_documents_are_returned_unchanged() -> None:
    for markdown in ("", "No citations here.\n", "Just *emphasis* and [brackets]."):
        result = resolve(markdown)

        assert result.rendered == markdown
        assert result.resolved == 0
        assert result.unverified == 0
        assert result.reasons == ()


def test_second_pass_is_identical_and_results_are_deterministic() -> None:
    markdown = (
        "## Answer\n\n"
        f"First [p. 3]({alias(ALIAS_A, 3)}) and [typo]({full(DIGEST_A_TYPO, 3)}).\n\n"
        f"> Quoted [q]({alias(ALIAS_A, 3)})\n\n"
        "```json\n"
        f'{{"citation": "{alias(ALIAS_A, 3)}"}}\n'
        "```\n\n"
        f"- [x]({alias(ALIAS_A, 9)}) and [y]({full(DIGEST_B, 2)})\n"
        f"Plain [z]({alias(ALIAS_C, 3)}) and `[c]({alias(ALIAS_A, 3)})`.\n"
    )
    current = {(DIGEST_A, 3), (DIGEST_B, 2), (DIGEST_C, 3)}
    first = resolve(markdown, current=current)

    assert first.resolved == 3
    assert first.unverified == 2
    assert first.reasons == ("unknown_digest", "unknown_page")
    assert alias(ALIAS_A, 9) not in first.rendered
    assert alias(ALIAS_A, 3) in first.rendered  # quoted and code copies only

    second = resolve(first.rendered, current=current)
    assert second.rendered == first.rendered
    assert second.resolved == first.resolved
    assert second.unverified == 0
    assert second.reasons == ()

    again = resolve_citations(
        markdown,
        frozenset(list(current)[::-1]),
        frozenset(),
        True,
    )
    assert again == first


def test_review_unresolved_inner_does_not_activate_outer_citation() -> None:
    markdown = (
        f"[Outer [Inner]({alias(ALIAS_A, 99)})]({alias(ALIAS_A, 3)})"
    )
    result = resolve(markdown, current={(DIGEST_A, 3)})

    expected = (
        f"\\[Outer Inner ({NOT_VERIFIED_LABEL})]({alias(ALIAS_A, 3)})"
    )
    assert result.rendered == expected
    assert result.resolved == 0
    assert result.unverified == 1
    assert result.reasons == ("unknown_page",)

    again = resolve(result.rendered, current={(DIGEST_A, 3)})
    assert again.rendered == result.rendered
    assert again.resolved == 0
    assert again.unverified == 0
    assert again.reasons == ()


def test_review_unresolved_inner_does_not_activate_unauthorized_outer() -> None:
    markdown = (
        f"[Outer [Inner]({alias(ALIAS_A, 99)})]({alias(ALIAS_A, 98)})"
    )
    result = resolve(markdown, current={(DIGEST_A, 3)})

    expected = (
        f"\\[Outer Inner ({NOT_VERIFIED_LABEL})]({alias(ALIAS_A, 98)})"
    )
    assert result.rendered == expected
    assert result.unverified == 1
    again = resolve(result.rendered, current={(DIGEST_A, 3)})
    assert again.rendered == result.rendered
    assert again.unverified == 0


def test_review_unresolved_inner_does_not_activate_outer_ordinary_link() -> None:
    markdown = (
        f"[Outer [Inner]({alias(ALIAS_A, 99)})](https://example.com/x)"
    )
    result = resolve(markdown, current={(DIGEST_A, 3)})

    expected = (
        f"\\[Outer Inner ({NOT_VERIFIED_LABEL})](https://example.com/x)"
    )
    assert result.rendered == expected
    assert result.resolved == 0
    assert result.unverified == 1
    again = resolve(result.rendered, current={(DIGEST_A, 3)})
    assert again.rendered == result.rendered
    assert again.resolved == 0
    assert again.unverified == 0


def test_review_unresolved_inner_does_not_activate_outer_reference_link() -> None:
    markdown = (
        f"[Outer [Inner]({alias(ALIAS_A, 99)})][ref]\n"
        "\n"
        "[ref]: https://example.com/ref\n"
    )
    result = resolve(markdown, current={(DIGEST_A, 3)})

    expected = (
        f"\\[Outer Inner ({NOT_VERIFIED_LABEL})][ref]\n"
        "\n"
        "[ref]: https://example.com/ref\n"
    )
    assert result.rendered == expected
    assert result.unverified == 1
    again = resolve(result.rendered, current={(DIGEST_A, 3)})
    assert again.rendered == result.rendered
    assert again.unverified == 0


def test_review_multiple_enclosing_inactive_links_are_neutralized() -> None:
    markdown = (
        f"[A [B [Inner]({alias(ALIAS_A, 99)})]({alias(ALIAS_A, 3)})]"
        "(https://example.com/outer)"
    )
    result = resolve(markdown, current={(DIGEST_A, 3)})

    expected = (
        f"\\[A \\[B Inner ({NOT_VERIFIED_LABEL})]({alias(ALIAS_A, 3)})]"
        "(https://example.com/outer)"
    )
    assert result.rendered == expected
    assert result.unverified == 1
    again = resolve(result.rendered, current={(DIGEST_A, 3)})
    assert again.rendered == result.rendered
    assert again.unverified == 0


def test_review_unmatched_enclosing_bracket_is_left_unchanged() -> None:
    markdown = f"[unmatched [p]({alias(ALIAS_A, 99)})"
    result = resolve(markdown, current={(DIGEST_A, 3)})

    assert result.rendered == f"[unmatched p ({NOT_VERIFIED_LABEL})"
    assert result.unverified == 1


def test_review_image_description_with_citation_is_unchanged() -> None:
    for destination in (alias(ALIAS_A, 3), alias(ALIAS_A, 99)):
        markdown = (
            f"![Figure [Inner]({destination})](https://example.com/figure.png)"
        )
        result = resolve(markdown, current={(DIGEST_A, 3)})

        assert result.rendered == markdown
        assert result.resolved == 0
        assert result.unverified == 0
        assert result.reasons == ()


@pytest.mark.parametrize(
    ("opening", "indent", "closing"),
    [
        ("- ```text", "  ", "  ```"),
        ("* ~~~text", "  ", "  ~~~"),
        ("1. ```text", "   ", "   ```"),
        ("1) ~~~text", "   ", "   ~~~"),
        ("- - ```text", "    ", "    ```"),
        ("  1. ~~~text", "     ", "     ~~~"),
    ],
)
def test_review_fenced_code_inside_list_item_is_unchanged(
    opening: str, indent: str, closing: str
) -> None:
    markdown = (
        f"{opening}\n"
        f"{indent}[Example]({alias(ALIAS_A, 3)})\n"
        f"{closing}\n"
    )
    result = resolve(markdown, current={(DIGEST_A, 3)})

    assert result.rendered == markdown
    assert result.resolved == 0
    assert result.unverified == 0
    assert result.reasons == ()


def test_review_unclosed_list_fence_stops_before_unindented_text() -> None:
    markdown = (
        "- ```text\n"
        f"  [inside]({alias(ALIAS_A, 3)})\n"
        f"After [real]({alias(ALIAS_A, 3)})\n"
    )
    result = resolve(markdown, current={(DIGEST_A, 3)})

    assert result.rendered == (
        "- ```text\n"
        f"  [inside]({alias(ALIAS_A, 3)})\n"
        f"After [real]({full(DIGEST_A, 3)})\n"
    )
    assert result.resolved == 1
    assert result.unverified == 0


def test_review_lazy_blockquote_continuation_is_unchanged() -> None:
    markdown = (
        "> This is a quoted example.\n"
        f"[Example]({alias(ALIAS_A, 3)})\n"
        "\n"
        f"Answered [real]({alias(ALIAS_A, 3)}).\n"
    )
    result = resolve(markdown, current={(DIGEST_A, 3)})

    assert result.rendered == (
        "> This is a quoted example.\n"
        f"[Example]({alias(ALIAS_A, 3)})\n"
        "\n"
        f"Answered [real]({full(DIGEST_A, 3)}).\n"
    )
    assert result.resolved == 1
    assert result.unverified == 0
    assert result.reasons == ()


def test_review_nested_lazy_blockquote_continuation_is_unchanged() -> None:
    markdown = (
        f"> > Nested [quoted]({alias(ALIAS_A, 3)})\n"
        f"lazy [continuation]({alias(ALIAS_A, 3)})\n"
        "\n"
        f"[real]({alias(ALIAS_A, 3)})\n"
    )
    result = resolve(markdown, current={(DIGEST_A, 3)})

    assert result.rendered == (
        f"> > Nested [quoted]({alias(ALIAS_A, 3)})\n"
        f"lazy [continuation]({alias(ALIAS_A, 3)})\n"
        "\n"
        f"[real]({full(DIGEST_A, 3)})\n"
    )
    assert result.resolved == 1
    assert result.unverified == 0


def test_review_lazy_blockquote_ends_at_interrupting_block() -> None:
    markdown = (
        "> Quoted line\n"
        f"lazy [continuation]({alias(ALIAS_A, 3)})\n"
        f"# Heading [real]({alias(ALIAS_A, 3)})\n"
        "\n"
        f"After [real2]({alias(ALIAS_A, 3)})\n"
    )
    result = resolve(markdown, current={(DIGEST_A, 3)})

    assert result.rendered == (
        "> Quoted line\n"
        f"lazy [continuation]({alias(ALIAS_A, 3)})\n"
        f"# Heading [real]({full(DIGEST_A, 3)})\n"
        "\n"
        f"After [real2]({full(DIGEST_A, 3)})\n"
    )
    assert result.resolved == 2
    assert result.unverified == 0


def test_review_blockquote_fence_and_indented_code_do_not_take_lazy_lines() -> None:
    markdown = (
        "> ```text\n"
        f"outside [real]({alias(ALIAS_A, 3)})\n"
        "\n"
        ">     code\n"
        f"also [real2]({alias(ALIAS_A, 3)})\n"
    )
    result = resolve(markdown, current={(DIGEST_A, 3)})

    assert result.rendered == (
        "> ```text\n"
        f"outside [real]({full(DIGEST_A, 3)})\n"
        "\n"
        ">     code\n"
        f"also [real2]({full(DIGEST_A, 3)})\n"
    )
    assert result.resolved == 2
    assert result.unverified == 0


@pytest.mark.parametrize(
    ("opening", "indent", "closing"),
    [
        ("- item\n  ```text", "  ", "  ```"),
        ("- item\n    ~~~text", "    ", "    ~~~"),
        ("1. item\n   ```text", "   ", "   ```"),
        ("- item\n  - ```text", "    ", "    ```"),
    ],
)
def test_review_list_fence_on_continuation_line_is_unchanged(
    opening: str, indent: str, closing: str
) -> None:
    markdown = (
        f"{opening}\n"
        f"{indent}[Example]({alias(ALIAS_A, 3)})\n"
        f"{closing}\n"
        f"After [real]({alias(ALIAS_A, 3)})\n"
    )
    result = resolve(markdown, current={(DIGEST_A, 3)})

    assert result.rendered == (
        f"{opening}\n"
        f"{indent}[Example]({alias(ALIAS_A, 3)})\n"
        f"{closing}\n"
        f"After [real]({full(DIGEST_A, 3)})\n"
    )
    assert result.resolved == 1
    assert result.unverified == 0


def test_review_unclosed_continuation_fence_ends_with_list_item() -> None:
    for opening, content_indent in (
        ("  ```text", "  "),
        ("    ~~~text", "  "),
    ):
        markdown = (
            f"- item\n"
            f"{opening}\n"
            f"{content_indent}[inside]({alias(ALIAS_A, 3)})\n"
            f"After [real]({alias(ALIAS_A, 3)})\n"
        )
        result = resolve(markdown, current={(DIGEST_A, 3)})

        assert result.rendered == (
            "- item\n"
            f"{opening}\n"
            f"{content_indent}[inside]({alias(ALIAS_A, 3)})\n"
            f"After [real]({full(DIGEST_A, 3)})\n"
        )
        assert result.resolved == 1
        assert result.unverified == 0


def test_review_blockquote_fence_paragraph_takes_lazy_continuation() -> None:
    markdown = (
        "> ```text\n"
        "> code\n"
        "> ```\n"
        f"> Quoted [still quoted]({alias(ALIAS_A, 3)})\n"
        f"lazy [quoted too]({alias(ALIAS_A, 3)})\n"
        "\n"
        f"[real]({alias(ALIAS_A, 3)})\n"
    )
    result = resolve(markdown, current={(DIGEST_A, 3)})

    assert result.rendered == (
        "> ```text\n"
        "> code\n"
        "> ```\n"
        f"> Quoted [still quoted]({alias(ALIAS_A, 3)})\n"
        f"lazy [quoted too]({alias(ALIAS_A, 3)})\n"
        "\n"
        f"[real]({full(DIGEST_A, 3)})\n"
    )
    assert result.resolved == 1
    assert result.unverified == 0


def test_review_lazy_blockquote_stops_after_empty_list_item() -> None:
    for marker in ("-", "*", "1.", "1)"):
        markdown = (
            f"> {marker}\n"
            f"lazy [outside]({alias(ALIAS_A, 3)})\n"
        )
        result = resolve(markdown, current={(DIGEST_A, 3)})

        assert result.rendered == (
            f"> {marker}\n"
            f"lazy [outside]({full(DIGEST_A, 3)})\n"
        )
        assert result.resolved == 1
        assert result.unverified == 0


def test_review_blockquote_list_item_paragraph_keeps_lazy_line() -> None:
    markdown = (
        f"> - item [quoted]({alias(ALIAS_A, 3)})\n"
        f"lazy [quoted too]({alias(ALIAS_A, 3)})\n"
        "\n"
        f"[real]({alias(ALIAS_A, 3)})\n"
    )
    result = resolve(markdown, current={(DIGEST_A, 3)})

    assert result.rendered == (
        f"> - item [quoted]({alias(ALIAS_A, 3)})\n"
        f"lazy [quoted too]({alias(ALIAS_A, 3)})\n"
        "\n"
        f"[real]({full(DIGEST_A, 3)})\n"
    )
    assert result.resolved == 1
    assert result.unverified == 0


def test_review_unresolved_inner_does_not_expose_shortcut_reference() -> None:
    markdown = (
        f"[Outer [Inner]({alias(ALIAS_A, 99)})]\n"
        "\n"
        f"[Outer Inner ({NOT_VERIFIED_LABEL})]: https://example.com/ref\n"
    )
    result = resolve(markdown, current={(DIGEST_A, 3)})

    assert result.rendered == (
        f"\\[Outer Inner ({NOT_VERIFIED_LABEL})]\n"
        "\n"
        f"[Outer Inner ({NOT_VERIFIED_LABEL})]: https://example.com/ref\n"
    )
    assert result.unverified == 1
    again = resolve(result.rendered, current={(DIGEST_A, 3)})
    assert again.rendered == result.rendered


def test_review_unresolved_inner_does_not_expose_collapsed_reference() -> None:
    markdown = (
        f"[Outer [Inner]({alias(ALIAS_A, 99)})][]\n"
        "\n"
        f"[Outer Inner ({NOT_VERIFIED_LABEL})]: https://example.com/ref\n"
    )
    result = resolve(markdown, current={(DIGEST_A, 3)})

    assert result.rendered == (
        f"\\[Outer Inner ({NOT_VERIFIED_LABEL})][]\n"
        "\n"
        f"[Outer Inner ({NOT_VERIFIED_LABEL})]: https://example.com/ref\n"
    )
    assert result.unverified == 1
    again = resolve(result.rendered, current={(DIGEST_A, 3)})
    assert again.rendered == result.rendered


@pytest.mark.parametrize(
    "quote",
    [
        "> a\n>     code\n",
        "> - item\n>       code\n",
    ],
)
def test_review_blockquote_indented_continuation_keeps_lazy_line_quoted(
    quote: str,
) -> None:
    markdown = (
        f"{quote}"
        f"lazy [quoted too]({alias(ALIAS_A, 3)})\n"
        "\n"
        f"[real]({alias(ALIAS_A, 3)})\n"
    )
    result = resolve(markdown, current={(DIGEST_A, 3)})

    assert result.rendered == (
        f"{quote}"
        f"lazy [quoted too]({alias(ALIAS_A, 3)})\n"
        "\n"
        f"[real]({full(DIGEST_A, 3)})\n"
    )
    assert result.resolved == 1
    assert result.unverified == 0


def test_review_ordered_start_after_paragraph_does_not_create_a_list() -> None:
    markdown = (
        f"Paragraph [first]({alias(ALIAS_A, 3)})\n"
        "2. item\n"
        "   ```text\n"
        f"   [inside]({alias(ALIAS_A, 3)})\n"
        "```\n"
        f"After [last]({alias(ALIAS_A, 3)})\n"
    )
    result = resolve(markdown, current={(DIGEST_A, 3)})

    assert result.rendered == (
        f"Paragraph [first]({full(DIGEST_A, 3)})\n"
        "2. item\n"
        "   ```text\n"
        f"   [inside]({alias(ALIAS_A, 3)})\n"
        "```\n"
        f"After [last]({full(DIGEST_A, 3)})\n"
    )
    assert result.resolved == 2
    assert result.unverified == 0


@pytest.mark.parametrize(
    ("opening", "second", "continuation_indent"),
    [
        ("1. item", "2. next", "   "),
        ("- item", "2. next", "   "),
        ("- item", "- next", "  "),
    ],
)
def test_review_sibling_list_item_fence_stops_before_unindented_text(
    opening: str, second: str, continuation_indent: str
) -> None:
    markdown = (
        f"{opening} [first]({alias(ALIAS_A, 3)})\n"
        f"{second} [second]({alias(ALIAS_A, 3)})\n"
        f"{continuation_indent}```text\n"
        f"{continuation_indent}[inside]({alias(ALIAS_A, 3)})\n"
        f"After [last]({alias(ALIAS_A, 3)})\n"
    )
    result = resolve(markdown, current={(DIGEST_A, 3)})

    assert result.rendered == (
        f"{opening} [first]({full(DIGEST_A, 3)})\n"
        f"{second} [second]({full(DIGEST_A, 3)})\n"
        f"{continuation_indent}```text\n"
        f"{continuation_indent}[inside]({alias(ALIAS_A, 3)})\n"
        f"After [last]({full(DIGEST_A, 3)})\n"
    )
    assert result.resolved == 3
    assert result.unverified == 0


@pytest.mark.parametrize(
    "opening",
    [
        "-     ",
        "1.     ",
        "- -     ",
    ],
)
def test_review_indented_code_inside_list_item_is_unchanged(
    opening: str,
) -> None:
    markdown = (
        f"{opening}[code]({alias(ALIAS_A, 3)})\n"
        f"After [real]({alias(ALIAS_A, 3)})\n"
    )
    result = resolve(markdown, current={(DIGEST_A, 3)})

    assert result.rendered == (
        f"{opening}[code]({alias(ALIAS_A, 3)})\n"
        f"After [real]({full(DIGEST_A, 3)})\n"
    )
    assert result.resolved == 1
    assert result.unverified == 0


def test_inputs_are_not_mutated_and_mutable_sets_are_accepted() -> None:
    current = {(DIGEST_A, 3)}
    prior = {(DIGEST_B, 2)}
    current_copy = set(current)
    prior_copy = set(prior)
    markdown = f"[a]({alias(ALIAS_A, 3)}) [b]({full(DIGEST_B, 2)})"

    result = resolve_citations(markdown, current, prior, True)

    assert current == current_copy
    assert prior == prior_copy
    assert result.rendered == f"[a]({full(DIGEST_A, 3)}) [b]({full(DIGEST_B, 2)})"
    assert result.resolved == 2
    assert result.reasons == ()


def test_reason_vocabulary_is_bounded_and_complete() -> None:
    enabled = (
        f"[amb]({alias(ALIAS_C, 3)}) "
        f"[inv]({alias(ALIAS_A, 0)}) "
        "[mal](los:xyz:3) "
        f"[dig]({full(DIGEST_A_TYPO, 3)}) "
        f"[page]({alias(ALIAS_A, 9)}) "
        f"[pre]({alias(UNKNOWN_ALIAS, 3)})"
    )
    current = {(DIGEST_A, 3), (DIGEST_C, 3), (DIGEST_D, 3)}

    result = resolve(enabled, current=current)
    assert result.reasons == (
        "ambiguous_prefix",
        "invalid_page",
        "malformed_reference",
        "unknown_digest",
        "unknown_page",
        "unknown_prefix",
    )
    assert set(result.reasons) <= REASON_CODES
    assert result.resolved == 0
    assert result.unverified == 6

    disabled = resolve(
        f"[short]({alias(ALIAS_A, 3)})",
        current=current,
        allow_aliases=False,
    )
    assert disabled.reasons == ("aliases_disabled",)
    assert set(result.reasons) | set(disabled.reasons) == set(REASON_CODES)


# --- controller input validation and purity ------------------------------


@pytest.mark.parametrize("markdown", [None, 3, b"bytes", ["x"]])
def test_markdown_must_be_a_string(markdown: object) -> None:
    with pytest.raises(TypeError):
        resolve_citations(markdown, frozenset(), frozenset(), False)  # type: ignore[arg-type]


@pytest.mark.parametrize("allow_aliases", [0, 1, "true", None, []])
def test_allow_aliases_must_be_a_bool(allow_aliases: object) -> None:
    with pytest.raises(TypeError):
        resolve_citations("", frozenset(), frozenset(), allow_aliases)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "pages",
    [None, [], (), {}, "abc", iter(()), {"sha256:" + HEX_A: 3}],
)
def test_page_collections_must_be_sets(pages: object) -> None:
    with pytest.raises(TypeError):
        resolve_citations("", pages, frozenset(), False)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("pages", "error"),
    [
        (frozenset({"sha256:" + HEX_A}), ValueError),
        (frozenset({(DIGEST_A,)}), ValueError),
        (frozenset({(DIGEST_A, 3, 4)}), ValueError),
        (frozenset({(DIGEST_A.upper(), 3)}), ValueError),
        (frozenset({(HEX_A, 3)}), ValueError),
        (frozenset({("sha256:" + HEX_A[:-1], 3)}), ValueError),
        (frozenset({("sha256:" + HEX_A + "0", 3)}), ValueError),
        (frozenset({(DIGEST_A, 0)}), ValueError),
        (frozenset({(DIGEST_A, -1)}), ValueError),
        (frozenset({(DIGEST_A, 3.0)}), TypeError),
        (frozenset({(DIGEST_A, "3")}), TypeError),
        (frozenset({(DIGEST_A, True)}), TypeError),
        (frozenset({(123, 3)}), TypeError),
    ],
)
def test_malformed_page_identities_are_rejected(
    pages: frozenset[object], error: type[Exception]
) -> None:
    with pytest.raises(error):
        resolve_citations("", pages, frozenset(), False)  # type: ignore[arg-type]


def test_prior_pages_are_validated_too() -> None:
    with pytest.raises(ValueError):
        resolve_citations("", frozenset(), frozenset({(DIGEST_A, 0)}), False)
    with pytest.raises(TypeError):
        resolve_citations("", frozenset(), [(DIGEST_A, 3)], False)  # type: ignore[arg-type]


def test_module_is_pure_and_imports_only_the_allowed_helper() -> None:
    source_path = Path(citations.__file__).resolve()
    tree = ast.parse(source_path.read_text(encoding="utf-8"))

    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(item.name for item in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0
            imported.add(node.module or "")
            if node.module == "learning_os.store.materials.presentation":
                assert [item.name for item in node.names] == ["material_open_url"]

    assert imported == {
        "__future__",
        "bisect",
        "collections.abc",
        "dataclasses",
        "re",
        "typing",
        "learning_os.store.materials.presentation",
    }

    forbidden_calls = {"open", "eval", "exec", "compile", "__import__", "input"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id not in forbidden_calls
        if isinstance(node, ast.Global) or isinstance(node, ast.Nonlocal):
            raise AssertionError("module keeps no mutable global state")

    result = resolve(
        f"[p]({alias(ALIAS_A, 3)}) [q]({alias(ALIAS_A, 9)})",
        current={(DIGEST_A, 3)},
    )
    assert NOT_VERIFIED_LABEL == "page not verified"
    assert result.rendered == (
        f"[p]({full(DIGEST_A, 3)}) q ({NOT_VERIFIED_LABEL})"
    )


# --- bounded work on hostile answers --------------------------------------

TIME_LIMIT_S = 5.0


def resolve_within(
    markdown: str,
    current: object = (),
    seconds: float = TIME_LIMIT_S,
) -> citations.CitationResolution:
    """Resolve on a daemon thread so that a regression fails instead of hanging."""
    outcome: list[object] = []

    def run() -> None:
        try:
            outcome.append(resolve(markdown, current=current))
        except Exception as exc:
            outcome.append(exc)

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(seconds)
    assert not worker.is_alive(), f"citation resolution took longer than {seconds} s"
    (result,) = outcome
    if isinstance(result, Exception):
        raise result
    assert isinstance(result, citations.CitationResolution)
    return result


def test_nested_ordinary_links_resolve_in_bounded_time() -> None:
    markdown = "[" * 26 + "a" + "](https://example.org)" * 26

    assert resolve_within(markdown).rendered == markdown


def test_nested_citations_resolve_in_bounded_time() -> None:
    link = f"]({full(DIGEST_A, 3)})"
    markdown = "[" * 26 + "a" + link * 26

    verified = resolve_within(markdown, current={(DIGEST_A, 3)})
    assert verified.rendered == markdown
    assert (verified.resolved, verified.unverified) == (1, 0)

    unverified = resolve_within(markdown)
    assert unverified.rendered == "\\[" * 25 + f"a ({NOT_VERIFIED_LABEL})" + link * 25
    assert (unverified.resolved, unverified.unverified) == (0, 1)


def test_unmatched_openers_resolve_in_bounded_time() -> None:
    markdown = "[" * 100_000

    assert resolve_within(markdown).rendered == markdown


def test_unclosed_link_destinations_resolve_in_bounded_time() -> None:
    markdown = "[a](" * 25_000

    assert resolve_within(markdown).rendered == markdown


def test_nested_alias_openers_resolve_in_bounded_time() -> None:
    markdown = "[a" * 40_000 + f"]({alias(ALIAS_A, 3)})"

    result = resolve_within(markdown)
    assert result.rendered == "[a" * 39_999 + f"a ({NOT_VERIFIED_LABEL})"
    assert result.reasons == ("unknown_prefix",)


def test_deep_list_with_lazy_lines_resolves_in_bounded_time() -> None:
    markdown = "- " * 60_000 + "x\n" + "y\n" * 60_000

    assert resolve_within(markdown).rendered == markdown


@pytest.mark.parametrize(
    "markdown",
    [
        " ".join("`" * size for size in range(1, 700)),
        "a " + "<!--" * 50_000,
        ">" * 200_000 + " a\n",
        "[a](" + "(" * 100_000 + ")" * 99_999,
        '[a](b "' + "[a](b '" * 28_000,
        "[" + "![i](x`y) " * 10_000 + "](z)",
        "a " + "<!-- ` --> [" * 15_000,
    ],
    ids=["backtick-runs", "comment-opens", "quote-markers", "parentheses", "titles",
         "images-in-label", "comment-code-desync"],
)
def test_other_hostile_shapes_resolve_in_bounded_time(markdown: str) -> None:
    assert resolve_within(markdown).rendered == markdown


def test_links_nested_past_the_label_bound_are_refused() -> None:
    markdown = "[" * 40 + "a" + "](https://example.org)" * 40

    with pytest.raises(citations.CitationLimitExceeded):
        resolve_within(markdown)


def test_answers_over_the_size_bound_are_refused() -> None:
    at_bound = "a" * citations.MAX_MARKDOWN_CHARACTERS

    assert resolve_within(at_bound).rendered == at_bound
    with pytest.raises(citations.CitationLimitExceeded):
        resolve(at_bound + "a")


def test_work_budget_refuses_instead_of_running_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(citations, "_WORK_PER_CHARACTER", 0)
    monkeypatch.setattr(citations, "_WORK_FLOOR", 8)

    with pytest.raises(citations.CitationLimitExceeded):
        resolve(f"[a]({alias(ALIAS_A, 3)}) and more text", current={(DIGEST_A, 3)})
