---
name: review-diff
description:

This spell should be used when the user asks for a code review of a revision, branch, or range
— "[[review diff]] on this branch", "review HEAD", "review abc123..def456", "what do you think of this change"
— judging the change against the task it serves and the repository's own standards, and producing a list of questions and suggestions for its author.
The review is read-only and changes nothing.
For driving a change through rounds to a verdict, [[review]] wraps this judging in the chosen review channel.

parameters: {"target?": "revision, branch, or revision range to review; default: the current branch against its merge base with the default branch", "task?": "ref of the task the change serves, in any form the task tracker accepts; default: the task the change's commit messages name"}
version: 1.4.0
---

# review-diff

Judge a change against the task it serves and the standards that bind it, and hand its author a findings list:
questions where intent is unclear, suggestions where the code falls short of the bar.
Read-only — the change stays the author's to edit.

## 1. Resolve the diff

The `target` argument names what to review:

- a revision range (`abc123..def456`) — exactly that;
- a single revision — that commit (`<rev>^..<rev>`);
- a branch — what it adds over the default branch, `<fork>..<branch>`,
  where `<fork>` is what `base=$(default-branch) && git fetch origin "$base" && git merge-base "origin/$base" <branch>` prints;
  run that as a command of its own, since nested inside the range a failed lookup leaves `..<branch>`, which is empty;
- absent — the current branch the same way.

Read `git log` over the range before the diff:
the commits are part of the change
— their split and messages are reviewable against the repo's conventions too.

The object of review is the change, not the repository around it;
a whole-codebase sweep is a different job ([[audit]], where that spell is available).
Pre-existing problems the change merely sits next to are out of scope
— except where the change extends or copies them.

## 2. Read the task

The task the change serves is the one the `task` argument names;
without it, the one the commit messages' task metadata names, such as a `Task:` line.

{{iff #features contains brog}}
Read the task's metadata, description and comment stream (`brog::get_task`, `brog::read_task`, `brog::read_comments`).
They state what the change answers to: the problem, the design agreed for it, the plan, and the revisions to either recorded along the way.
Where no task is named, judge the change on its own claims and say in the report that it named none.
{{else}}
This session has no task tracker: no `brog` credential is in scope.
Judge the change without its task, and say so in the report.
{{end}}

## 3. Ground yourself in the standards

Before judging anything, read what binds the change:

- the repository's own guides
  — the root development/contribution doc and the subsystem docs covering what the diff touches, style and policy documents, commit conventions;
- the development style policy — `dev-style-source::read`, and the `man-source::read` guide of every area the diff reaches;
- the conventions the surrounding code already follows.

Authority runs in that order:
where the repo has spoken, its rule wins;
where it is silent, the development policy holds;
where both are silent, widely-accepted practice.
A finding that rests on a standard says which of the three.

## 4. Review

Read the full diff, then read past it until the change makes sense in context
— the callers and siblings of what changed, the docs that describe it, the tests that cover it:
a diff hides its blast radius, and most wrong findings come from judging lines without their surroundings.

Work through, per commit and for the change as a whole:

- **intent** — where the change has a task, it does what the task asks:
  it solves the problem the task states, follows the design and plan recorded there or explains where it departs, and stays within the task's scope.
- **correctness** — the change does what its commits claim;
  edge cases, failure modes, and lifetimes hold up;
  nothing the diff touches is left half-migrated.
- **design** — the right mechanism at the right altitude and place;
  no consumer-specific leakage into generic layers;
  breadth matches the problem rather than the smallest possible diff.
- **standards conformance** — the specific rules gathered in step 3, checked against the diff.
- **tests** — new behavior is covered;
  assertions assert behavior rather than mirroring the source;
  nothing meaningful became silently untested.
- **docs** — documentation the change obsoletes is updated;
  no stale references to renamed or removed things remain.
- **quality** — naming, duplication, dead code, comment discipline, message and log wording.

Where a suspicion is mechanically checkable
— would this test fail, does the type checker flag it, does the repo's linter object
— run the narrowest check that settles it, read-only in the workspace's checkout, instead of asking the author or guessing.
Say what you ran.
Narrowest is the bound:
the one test rather than the suite, the type checker or linter over what the diff touches rather than the repository's gate.
Whether the change passes as a whole is the author's to establish and the CI's to confirm
— running the gate yourself pays for it a second time and reports nothing the change's own checks do not.

## 5. Report

A numbered findings list, then a verdict.

Each finding:

- phrased as a **question** where the author must answer before it can be judged (unclear intent, a suspicious choice that may be deliberate),
  or as a **suggestion** where the improvement is concrete and actionable as written;
- marked **[blocking]** when you would withhold approval over it, **[minor]** otherwise;
- carrying every location it touches (`file:line`), what is wrong, and what it rests on
  — the task, a cited repo rule, the development policy, or judgement.

Close with:

- the verdict — approvable as-is, approvable once the blocking findings are addressed, or needs discussion;
- what you checked mechanically and what came out clean, so silence is distinguishable from not looking.

The review is read-only:
make no changes, stage nothing, push nothing.
What to do with the findings is the author's and the user's call.
