# ADR-038 · What he did lives apart from the plan

**Date** 2027-01-02. **Status** accepted in the candidate branch, not live. **Amends** ADR-021 and ADR-036.

## Context

The plans are public: lectures, steps, sources, concepts. The same files also held what he did
with them: which step is done, what he thought of a source, his exam attempts, grades, terms and
next steps, and his practice results. Recording "step done" therefore wrote a personal fact into
a file that Git tracks, and every such save validated and published the whole library.

## Decision

1. **Two parts, one record.** `domain/personal.py` names the fields of a plan record that are
   about him. They live in his private diary as one event per field of a record, and the last
   one counts. Results and observations are rows, kept as rows.
2. **One reader lays them together.** `store/personal.py` lays his part over the loaded plan.
   Every command that answers a question or changes him works on the joined library. Every
   command that rewrites the plan works on the files alone, so his part cannot get back into them.
3. **The same commands, the same approval.** The fourteen commands that change him keep their
   envelope, their check and their guards. Their commit is one diary batch: no plan file, no
   public receipt, no new overview. The batch is the proof of the save, for the chat and for the
   operations view too. An exact repeat answers from it.
4. **An older view cannot undo a newer fact.** A command works out its change from the state
   under the lock, and an event holds one field. Approving an outdated preview can only state its
   own value again.
5. **Nothing generated holds his part.** `generated/` stays the plan alone, because chat models may
   read it. The app asks `private-overview` what changes in the overview and lays that over it. A
   term board of the Atlas that is not published arrives there with its drawing.
6. **A session sees its own course.** The diary stays closed to a chat model. Each turn gets a small
   private extract: the open course, and exam and term records only when he asks about them. A study
   session bound to one course reads that course. Every limited answer says what it leaves out.
7. **A plan that is replaced does not inherit his old work.** Where a lecture gets a new plan, the
   new plan's own words are laid over what he did with the old one.
8. **Taking back.** A step is set back with its own command. `remember --withdraw` does not touch
   plan fields, and the chat's own notes never write them.

9. **What the files already say is moved once.** `tools/migrations/private_progress_v76.py` counts by
   default. Applied, it keeps every value in the diary first and then puts the plan's own words in
   the files, in one transaction, which is refused unless both together read exactly as before. Stopped
   anywhere, it can be run again; a newer private value wins. From then on a plan record with a word
   about him is a fault. There is no way back into public files, only repair forward.

## Rejected

- A second store per kind of record: more formats, locks and backups for the same facts.
- A private revision number in every approval: rule 4 already makes it impossible to lose a change.
- Publishing pages with his part below `generated/`: every chat model could read them.
- Opening the diary to the chat: it would show every course and every exam record at once.

## Consequences

Installing this and moving the existing records are two steps. A plan file that still holds such a
field is read as before until the diary says something newer. A course nobody keeps a plan for says
`archived` in public, never why he left it. Files he attached to a step, his
lecture notes, the objectives of a workspace and old receipts stay in the public tree.
