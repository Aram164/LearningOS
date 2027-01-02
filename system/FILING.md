# Filing rules and forms

One set of rules for every agent, whatever company it comes from. The 1,594 places in his books are recorded already and nobody files them again.

**The first line that fits wins.** If no topic fits, an explanation or exercise goes under the lecture point or the lecture. What is still open then is said in the chat and not saved.

## 1 · Who may do what

| | Where | May | May not |
|---|---|---|---|
| **Filing** | any study chat, until 22 Dec 2027 without asking | add an explanation, an exercise, a loose connection; on his word also his own guess | change or remove anything, write "must know first", make topics |
| **Curating** | only in a work session Aram has ordered | link lecture points, write meanings and names, set main areas, make new topics, connections of every kind, add places (section 7a); the eight ordinary changes are one page in [procedures/change-one-fact.md](procedures/change-one-fact.md) | merge, split or retire topics, touch what Aram wrote, pinned or rejected |
| **Aram** | anywhere | everything | |

Merging, splitting and retiring happen only when he asks for it. An agent that finds two topics for one thing says so once, in one sentence. No lists for him to work through.

## 2 · The forms

Everything of one kind looks the same. The agent gives the words; **the program writes headings, dates, links, names and file names.** An agent that gives one of those is refused with the sentence that names the field.

### 2.1 A note

Four lines at the top say what the note is. The last section says where it comes from. Between them stands the text.

```
# Why two paths add

- **Shows:** why the gradient at a node is the sum over all paths that lead from it to the loss.
- **Needs:** the chain rule for one variable.
- **Leaves out:** the proof for several variables.
- **Made by:** the agent, 24 Dec 2026, from the pages named at the end.

A small change of the node changes the loss along every path at once. …

## Sources

- **Pages:** Murphy, Probabilistic Machine Learning, [pdf p. 475](obsidian://learningos-material?sha256=…&page=475)
- **Also used:** SaD lecture 15, [pdf pp. 110–111](obsidian://…); Labs/Schreyer, [pdf pp. 459–460](obsidian://…)
- **Checked:** the pages exist and have text, 24 Dec 2026, file version 89749245bc80, words "we can compute this using the dag in"
```

| Line | Rule | Who writes it |
|---|---|---|
| Title | What the note shows, not only its topic. At most 60 characters. No date, no "note", no file name | agent |
| **Shows** | What one understands afterwards, one sentence, at most 200 characters. Never "This note is about …". If it shows a theorem, it names the conditions. This line is what lists and replies show | agent |
| **Needs** | What one must know first, at most 120 characters. Nothing special: "nothing beyond the lecture so far." | agent |
| **Leaves out** | What a reader might expect and will not find, at most 160 characters. Nothing: "nothing important." | agent |
| **Disagrees** | Only if it does, one line for each: the other note or page, which kind (`other condition`, `other convention`, `mistake in a source`, `outdated`) and why, at most 160 characters. Both notes stay. The topic reply shows the line from both sides, under the topics the reason names; if it names none, under the main topic | the agent says it, the program writes it |
| **Made by** | the agent, or Aram, or Aram and the agent; the date; where from | program |
| Text | Own words, at most 1,500 characters out of a chat. Subheadings from `##` down | agent |
| **Pages** | The one file the note rests on, with exact pages and link | program |
| **Also used** | Further places, or "nothing else" | program |
| **Checked** | What the program checked, the date, the first 12 characters of the file's fingerprint, and six to eight words that stand on the first page under "Pages" and nowhere else in the file. When the file is replaced, every page the note names is found again by comparing it with the pages of the new file (`moved_pages`); if the old text is gone, by these words. No such words: the part is left out. This line is never rewritten | program |

- The names of the lines are always English, so that programs find them. The text is in the language he was using.
- Topic, state and "unreviewed" stand in the note's properties, not in the text, because they change while the text stays.
- A long note may have any subheadings. `## Sources` is always the last one.
- A build remark ("Build note", "Canonical synthesis", version history) never stands at the top. If it still says something true, it becomes a fourth line in Sources: `- **History:** …`, at most 200 characters.
- Exercise collections use the same four lines and the same last section. **Shows** then says what one can do afterwards.

### 2.2 An exercise

```
**A1.** Name the three kinds of nodes in a computation graph, and draw the graph for a = wx + b.

> [!success]- Solution
> Inputs, operations and the loss. …
```

- The label is capital letters and a number, in bold, with a dot. One label once per note. Subtasks that build on each other stay in one task.
- The solution stands in Obsidian's own fold, exactly as above, every line behind `> `, one blank line before and after. `Answer`, `Lösung` and `Antwort` are allowed instead of `Solution`.
- Without a solution the fold says `None recorded.` A solution the agent wrote begins with `Unchecked, by the agent.`
- `<details>` is not used any more. In Obsidian it shows the solution openly as soon as a blank line stands in it (measured: 233 of 275 folds stand open today).

### 2.3 Small forms

| What | Form | Not |
|---|---|---|
| Page of a PDF | `pdf p. 228`, `pdf pp. 22–23`, `pdf pp. 3–5, 9` = the page the reader counts. The printed number only in addition: `pdf p. 228 (printed 224)` | "S. 228", "slide 22", a bare "p. 224" that means the printed number |
| Place in a video | `12:30–15:10` | "in the middle" |
| Place on a web page | the heading, in quotes | "see website" |
| Link to a page | `[pdf p. 22](obsidian://learningos-material?sha256=…&page=22)` | a path |
| Link to a note | `[Why two paths add](../machine-learning/note-….md)`, an ordinary relative link. The validator checks it | a file name or an ID in backticks |
| Formula | `$…$` or `$$…$$` (plain formulas such as P(X ≤ x) and `\( \)` are refused when saving). Single signs such as σ² may stay as they are. None in the four lines at the top | a picture of a formula |
| Date in a record | `2026-12-24` | |
| Date for him | `24 Dec 2026`, in the chat "yesterday", "on Monday". The program computes it from his Mac's clock | an agent's own date |
| What a place adds (`angle`) | One sentence, at most 120 characters: what he gets here and not in the places beside it | praise, admin, "A good introduction to …" |
| Reason of a connection | One sentence, at most 120 characters, clear without opening anything: "Gaussian noise + MLE gives MSE" | "related", "see lecture" |
| File name and ID | the program: `note-<topic>-<title>` in small letters, at most 60 characters, a number behind it if it is taken | |

Old records keep their wording. A form binds what is written or rewritten from step 2 on. The note form is rendered by `domain/note_form.py`; a note head that is begun and incomplete earns a warning, never a refusal of an old note.

## 3 · Filing out of a chat

**Save when** he asks, or when an explanation cost real work and he will want it again. Not every answer, and never the same thing twice.

**Look first**: `search "WHAT IT SHOWS, in German and in English" --type note --content` answers a whole sentence with the five closest passages he has, whatever topic they are filed under. If one of them gives him the same, save nothing and name that one in your answer. Save beside it only what it lacks: another derivation or picture, a worked case, a program, a condition, a counterexample. The title and "Shows" then say what is new. Say under `compared` how it stands to each passage that speaks of the same thing, and always to at least one: without a note from among the closest the program keeps nothing. If two places disagree, both stay and the reason is written down: another condition, another convention, a mistake in a source, or outdated.

**Explanation**
1. **Own words.** The form of 2.1.
2. **Opened pages of one file.** Other places go under "Also used". No page, no save: then it is your knowledge, not his material.
3. **One topic it is about.** Finish the sentence "After this he can …". The topic that sentence is about wins. If two remain: the one the page's heading names, then the one with more of the text, then the narrower one. At most two further topics that it really explains, not only uses.
4. **Kind**, by what most of it does: `derivation` proves or derives step by step · `implementation` shows how to program it · `intuition` says why it makes sense, with a picture, a comparison or one worked case · `course-aligned` says it the way the lecture does, with definitions and formulas · `orientation` surveys several things · `advanced-reference` goes beyond the course. In doubt `course-aligned`.
5. **Only the subject.** No sentence about him, his plans, results or messages. No copied sentences. No guess. Kept explanations become public.

**Exercise**
1. One task each, in the form of 2.2, with its number and place.
2. **Who wrote it:** Aram, the agent, official (a sheet or exam of his course), or someone else. Only the first two may become public. If you do not know, it is "someone else".
3. A solution only if there is one, with who wrote it. If the task needs a figure you cannot keep, save only the place.

**Connection**
1. Two topics, a reason (2.3), one opened page, and the words on it that support the link, at least 3 and copied exactly. The same connection with another page is not a double: the page is added to it.
2. From a chat only the loose kinds of section 6. "Must know first" changes the order in which he studies, so it needs a curating session.
3. If you only suspect it, say it in the chat and do not save it. If the suspicion is his own ("I think this has to do with …") and he wants it noted, save it as his guess, without a page. It is marked as his; his message itself stays private. Help him check it. If you find a page, offer to add it.

## 4 · Meaning and names of a topic

- **Label** of a new topic: English, singular, as in a book's index, clear without its surroundings ("Bias of an estimator"). Never "X and Y". Old labels stay.
- **Meaning:** one or two sentences, at most 300 characters, plain words. First what kind of thing it is, then what separates it from its neighbours. No formula, no course, no list of contents, not its own name. Look for one case in which the sentence is wrong. If you find one, change it.
- **The first name in the list is the one German books use.** It must be able to replace the label in every exam question. If German books use the English word, the label itself stands first ("Overfitting"). A literal translation that no book prints ("Zufallswald") may stay further back as a search word, never first.
- **Other names** are words that lead to the topic. They may be narrower ("LSTM" for recurrent networks). A bare word with two meanings ("bias") is never one. Old ones stay.
- **Main area,** first in the list of areas (an area is a group of related topics, never a programme): find the most specialised thing the meaning talks about; the area whose line in the appendix owns that thing is the main one. Where it is taught does not matter. At most two more areas, each only if a topic there is connected with this one.

## 5 · Linking lecture points

Read the slides of the point, not only its title. The program proposes a link from the study step of the same title; in the first draft about three in ten needed a correction, so nothing is taken over unread.

1. A topic is linked if a student could answer a question about it after these slides alone. A topic the slides only use is not linked.
2. At most three topics per point.
3. **Nothing fits:** store the empty list. That says "looked at". Then ask section 7.
4. Finish one lecture before the next. Afterwards run `inspect "AML 9" --text` and read the reply as Aram would.

## 6 · Which kind of connection?

Look at what each topic *states*: the formula with its conditions, or the steps.

**Must know first** (`requires`, curating only). Does A's statement contain a word, symbol or step that means B? Then A requires B. Ask the other way round as well. Not enough: it helps, it comes earlier in the course, only one proof uses it. Never close a circle. If one would arise, read every link in it again.

**Loose**, at most one per pair, first match wins:

| Kind | A → B when | Printed at A / at B |
|---|---|---|
| `generalizes` | Every B is an A with a setting fixed; no limit, no approximation | general case of / special case of |
| `derives` | B follows on paper from A and assumptions you can name. The reason begins with "If …" | gives / follows from |
| `contrasts-with` | They answer the same question, or he could mix them up | not the same as / not the same as |
| `motivates` | A leaves a problem open, and B is an answer to it | leads to / answers a problem from |
| `applies-in` | A does work inside B, and neither requires the other | used in / uses |
| `builds-on` | A extends B, and none of the above fits | builds on / extended by |

No match, no connection. `requires` is printed as "needs" at A and "needed for" at B.

A pair may carry `requires` and one loose kind if both are true.

## 7 · A new topic?

Only while curating. Both must hold:
- **Size:** three things an exam could ask about it separately, none of them belonging to an existing topic.
- **Pointed at:** two independent signs, such as a lecture that names it in its title or agenda (once per course), or a connection from another topic that would be wrong if it ended anywhere else. A heading in a book does not count.

Otherwise the point stays without a topic. The page search and its lecture still find it.

**Is it there already?** `concept-create --check` names up to eight topics that are spelled alike or stand on the same pages of his files, each with its meaning. Read them first. The same thing under another word: it becomes a further name there (section 4). A neighbour, an opposite or a special case is not the same thing.

## 7a · A new place (video, chapter, page)

One sentence from Aram is enough: "Nimm das Video … zu AML 9 dazu."

1. Open it. Find which lecture points it really explains, by the rule of section 5. None: say so and store nothing.
2. Write the title, the exact place (2.3), what it adds (one sentence, 2.3) and how deep it goes. If the channel or book is unknown to LearningOS, register it first.
3. One to three places in one go. It says "this explains it too" and nothing about whether the lecture's material is complete. Removing places, or going through a whole lecture, is work he orders, with the audit.
4. In the study chat he sees the change and says yes to it. In a session he has opened for this, his sentence is the yes.

## 8 · Second reading

After each batch the program checks: every point has links or the empty list, every topic exists, no meaning is over 300 characters, no circle among the must-know links, every reason is there.

Then **two second readings in all**, one after M2 and one after the other courses, each in one chat with a model of another company:
1. **Every new or changed `requires`** is read again, all of them, because they steer his order. So is every connection that began as a program's suggestion, whatever its kind: the words on a page prove the place, not the connection.
2. **60 lecture-point links and 20 meanings,** drawn by the program, are read against the slides. At most 1 wrong of the 60 and 1 of the 20 passes. (With 40 links a file with 10 % errors would still pass 8 times in 100, with 60 only 1.4 times.)
3. If it does not pass, that sort is read again for these courses, and a new sample is drawn.

**When Aram orders a curating session,** three replies show where to look. None of them is a list for him, and none runs by itself:
- `tools/link_coverage.py --partners`: the 100 best pairs of topics without a connection, judged by three signs: shared book pages (counts three times), shared words in names and meaning, neighbouring lectures; about four of five are worth a connection (`tools/link_coverage.py --root CORE COURSE --partners` limits suggestions to a course); connected, vetoed and retracted pairs are left out and counted; suggestions are never stored.
- `tools/link_coverage.py --questions`: topics he asked about without a page in the answer, and answers about a topic that nobody recognised in his question, so a name may be missing. Topics and numbers only, never his words, and it goes into no file.
- `study-kept` (from step 3): what agents kept. Two explanations of one topic that show the same: propose to take back the weaker one.

A new course is linked with [link-a-course.md](../procedures/link-a-course.md); its coverage, second-reading sheet and partner suggestions all come from `tools/link_coverage.py`.

Aram checks no samples. In the chat, the program's own checks are the second reading: page exists, quote is on it, topic exists, nothing copied, not rejected before. They show that the page is there, not that the explanation is right. That is why it stays marked "agent, unreviewed" wherever it is shown.

## 9 · What stays untouched

His notes, his plan, his progress, his selections, his places on the maps, everything marked `origin: aram` or pinned, every rejection, every "understood". If a filing does not fit, these stay and the agent says so.

## Appendix · What each area owns

One line per area. Used only to choose the main area (section 4).

| Area | Owns |
|---|---|
| topic-probability | random quantities, events, distributions and their laws, with the distribution known |
| topic-statistics-inference | samples, estimators, tests, conclusions about an unknown population or parameter |
| topic-analysis-calculus | real numbers, sequences, functions, limits, derivatives, integrals |
| topic-linear-algebra | vectors, matrices, linear maps, their decompositions |
| topic-discrete-math-proofs | statements and proofs as such, counting, sets, finite structures |
| topic-convex-optimization | convex sets and functions, guarantees that rest on convexity |
| topic-numerical-optimization | step-by-step methods that search for a minimum, their speed and stability |
| topic-learning-theory | why and how well learning generalises: error bounds, capacity, bias against variance |
| topic-kernel-methods | kernels and models written through them |
| topic-statistical-learning | prediction models other than neural networks, and their losses |
| topic-deep-learning | neural networks: layers, their weights, how they are trained |
| topic-probabilistic-ml | models that are distributions over data or parameters; priors, posteriors, latent variables |
| topic-reinforcement-learning | agents, rewards, policies |
| topic-generative-modeling | models that produce new samples |
| topic-computer-vision | images as input and models made for them |
| topic-language-models | words, tokens, texts and models made for them |
| topic-model-evaluation | measuring and comparing trained models, data splits, scores |
| topic-feature-engineering | input columns: scaling, encoding, constructing, embedding them |
| topic-ml-compilation | programs of ML operations being rewritten or compiled |
| topic-distributed-training | training spread over many machines or devices |
| topic-model-serving | finished models answering requests |
| topic-hardware-accelerators | chips and their memory for ML |
| topic-data-management-for-ml | storing, preparing and accessing data for ML |
| topic-ml-lifecycle | running ML projects over time: versions, monitoring, debugging |
| topic-performance-scaling | cost and speed of programs, parallel speed-up |
| topic-databases | tables, queries, indexes, storage engines |
| topic-distributed-systems | many computers acting as one: messages, failures, agreement |
| topic-provenance-lineage | where data came from and how it was changed |
| topic-benchmarking | measuring systems reliably and repeatably |
| topic-algorithms-data-structures | algorithms on general data and the structures that hold it |
| topic-complexity-computability | how hard problems are, whatever the algorithm |
| topic-graph-algorithms | graphs, paths, flows, matchings |
| topic-python-craft | the Python language and its internals |
| topic-software-engineering | building and maintaining software in teams |
| topic-languages-compilers | programming languages, their meaning and translation |
| topic-tooling-environments | developer tools such as version control and package managers |
| topic-research-method | how studies are designed, read and reported |
| topic-dataset-catalogues | collections of data sets |
