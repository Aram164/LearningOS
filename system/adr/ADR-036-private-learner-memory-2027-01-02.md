# ADR-036 · One private diary for what he did, and one reader for it

**Date** 2027-01-02. **Status** accepted in the candidate branch, not live. **Amends** ADR-021.

## Context

"Let's continue" was answered from a public plan file, a pointer that any save
could move, and a log of raw questions. Nobody could say whether he solved an
exercise alone or with help, a plan he had dropped came back from an older
record, and every small personal save took the whole academic route.

## Decision

1. **One diary.** `store/diary.py` keeps `reading-memory/diary/log.jsonl`, one
   framed batch per line (length, checksum, JSON), outside Git. A batch counts
   when its line is complete and synced. An unfinished last line never counts.
   Damage anywhere else closes the diary until it is repaired.
2. **Events, not state.** `went`, `step`, `stuck`, `next`, `wants`, `record`,
   `undo`, `pause`. `domain/learner_state.py` folds them. A replaced or
   withdrawn item never returns. A correction is no second try. A difficulty
   ends when he solves that task alone. Exam dates and preferences never move
   the place where he stopped.
3. **Each fact says how it is known:** `said`, `seen`, `checked`, `inferred`.
   An inferred fact never becomes something he did alone.
4. **One reader.** `app/learner_memory.py` answers `resume`, the chat start and
   `remember --show` with the same facts, inside one course or lecture.
5. **One command.** `los remember` notes, shows, withdraws, pauses and repairs.
   The chat notes up to three things per answer without another model call, and
   says in one line what it kept.
6. **His orders come first.** The controller reads "don't save that" from his
   message before any model starts. While noting is paused, or the diary cannot
   be read, neither notes nor questions are kept. Nothing is added afterwards.
7. **A study session belongs to its course.** `study_launch.py --course` fixes it
   on the host side. Administrative records stay closed there.
8. **An older copy is noticed.** Every save marks in the checkout's own Git state
   how far the diary got, and which items he withdrew. A diary that ends earlier,
   or has no trustworthy mark, stays closed. An explicit quarantine preserves
   the damaged file. Permission to proceed cannot recover missing operation
   identities or supersession evidence. Restore the verified current pair.

## Rejected

- SQLite for this store: under equal guarantees it was slower for one save and
  no faster for a read at ten years of use, and its file cannot be read by eye.
- A stored current state beside the log: two truths that can disagree.
- Understanding orders with a model: an empty or broken answer would lose them.

## Consequences

Reading folds the whole log, so its cost grows with use. It is measured at one,
five and ten years. "Forget" closes an item for LearningOS. It cannot reach an
earlier conversation at a provider or an old backup. A backup that brings back the
whole library brings back an equally old mark. Before opening the restored
library compare with an independent, current copy of the mark. If the
latest mark cannot be established, keep personalization closed.

Amended by [ADR-038](ADR-038-progress-apart-from-the-plan-2027-01-02.md): steps, terms, exam records and results are entries of the same diary.
