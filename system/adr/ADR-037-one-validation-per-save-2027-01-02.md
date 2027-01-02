# ADR-037 · One full validation per save, and the overview built beside it

**Date** 2027-01-02. **Status** accepted in the candidate branch, not live. **Amends** ADR-018 and ADR-031.

## Context

Keeping one explanation in a library of today's size took 4.7 seconds after its
check. The whole library was validated twice: once as it was before the save, to
find out whether it was already broken, and once with the new content. The
generated overview was built only after that, although it needs nothing from the
validation except its verdict. The check before the save validated twice more,
and wrote a report of consequences that no screen and no agent reads for a study
save. Keeping one thing in the chat cost four full validations.

## Decision

1. **One full validation, at the commit.** A save validates the complete staged
   content exactly once, against the files as they are at that moment. An earlier
   check never stands in for it.
2. **Old faults are looked for only after a failure.** When the staged content
   does not validate, the library without the save is validated as well. If it
   was already broken, he gets the same sentence as before.
3. **Build after validation.** During certification the fork was retired.
   Counting Python threads cannot exclude native threads in an embedded
   interpreter. A pipe timeout before the first byte cannot bound a stalled
   transfer after it. Use the existing serial full build on the validated
   snapshot and retain all publication guards.
4. **The check of a study save or take-back does not validate the library.** It
   proves the form, the pages, the nearest notes and the guards, and its record
   says `validated: false`. He confirms a text, not a staged library, and the
   save that follows is refused whole if the validation fails. Every other
   operation is still validated in its check, because there the staged result
   is what gets reviewed.

## Rejected

- Trusting the check's validation at the commit: a file may change in between.
- Splitting the validation itself over two processes: about 0.4 seconds more on
  one save, for a second way in which every check could run.
- Equal size and date as proof that a file is unchanged.
- Validating only the changed files: most faults are between files.
- Publishing the overview after the answer: a question right after the save could
  read the old one, and a crash would leave it old without telling him.
- Threads in place of a child: both halves are computation, which threads in this
  Python take in turns.

## Consequences

Serial generation takes longer than successful overlap. It avoids a second
working set and keeps projection lookups in the process that uses them.
