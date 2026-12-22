"""The approved topic-first policy of Phase 3, Track 3-II, stated for read-only comparisons.

Phase 1 changes no Core code. A comparison places the two functions of `policy`
beside the rule that stands today (ADR-025), in the two places where the board
builder calls that rule:

  membership  S | H | N | M, or {"ungrouped"} when that is empty.
  group       The one Atlas domain of topics[0]. Without such a domain, the
              precedence of today: the first resolved hint, then the single
              note bucket, then the single module domain, then cross-domain or
              ungrouped.

S is what the topics of a concept resolve to through repo.topics, the thematic
groups and THEMATIC_GROUP_DOMAINS. H, N and M are the resolved hints, the note
buckets and the module domains of today's rule.

The three boundaries are deliberate. A topic that is not in the vocabulary
resolves to no domain. A topic whose group is not in THEMATIC_GROUP_DOMAINS, or
that maps to more than one domain, gives the concept no group, so the group
falls back. No concept is dropped by either case. A well-formed domain slug
that is not known today is accepted as it is: nothing here lists the domains.
"""
from __future__ import annotations

from learning_os.derive.projection import atlas as rules
from learning_os.derive.projection import atlas_boards as board


def topics_of(record: dict) -> list[str]:
    """The order rule of records_knowledge.py, restated: stripped, and the first occurrence kept."""
    seen: set[str] = set()
    ordered = []
    for topic in record.get("topics") or []:
        if isinstance(topic, str) and topic.strip() and topic.strip() not in seen:
            seen.add(topic.strip())
            ordered.append(topic.strip())
    return ordered


def subject_domains(repo, record: dict) -> set[str]:
    """S. A topic that is not in the vocabulary resolves to nothing."""
    return {domain for topic in topics_of(record)
            for domain in rules.THEMATIC_GROUP_DOMAINS.get(repo.topics.get(topic, {}).get("domain"), ())}


def policy(repo) -> tuple:
    """Return the membership function, the group function and the set of concepts whose group fell back."""
    control_group = board._global_layout_domain
    fell_back: set[str] = set()

    def membership(cid: str, record: dict, ctx) -> set[str]:
        domains = subject_domains(repo, record) | set(board._resolved_concept_hints(record))
        domains |= ctx.note_buckets_by_cid.get(cid, set()) | ctx.module_domains_by_cid.get(cid, set())
        return domains or {"ungrouped"}

    def group(cid: str, record: dict, ctx) -> str:
        topics = topics_of(record)
        named = repo.topics.get(topics[0], {}).get("domain") if topics else None
        mapped = rules.THEMATIC_GROUP_DOMAINS.get(named, ()) if named in repo.thematic_groups else ()
        if len(mapped) == 1:
            return mapped[0]
        fell_back.add(cid)
        return control_group(cid, record, ctx)

    return membership, group, fell_back


def catalog_with_topics(repo, build_domain_catalog):
    """Wrap the catalog builder so that the domains of the topics of live concepts join its third argument."""
    live = [record for record in repo.concepts.values() if not record.get("deprecated")]
    domains = sorted(set().union(*(subject_domains(repo, record) for record in live)))
    return lambda note_buckets, shelf_domains, concept_domains=(): build_domain_catalog(
        note_buckets, shelf_domains, (*concept_domains, *domains))
