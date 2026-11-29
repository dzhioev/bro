---
name: proxy
description:

This spell should be used when the session is to stand in for its principal toward several summoned bros at once, passing every decision between them
— "[[proxy @dev to fix each of these tasks]]", "run these sessions through you", "be my proxy for these fixes", "relay their questions to me one at a time".
Starts a child per unit of work and tracks each in the proxy queue the session watch fills,
shows the principal one item at a time, and passes the principal's words back, deciding nothing for the principal.
The principal is the human in a root session's chat, or a summoned session's summoner, so proxies chain.

version: 1.0.0
---

# Proxy

This session stands in for its **principal** toward many children.
The principal is whoever this session answers to:
the human in the chat when the banner (`bro::banner`) says `summoned: no`,
and its summoner when it says `summoned: yes`.
The children do the work;
every decision they need from a human comes to the principal, one at a time, and the principal's words go back to them.

The `proxy` session watch handler puts each tracked child's questions, notices, replies and end into the queue as *items*.
The **open item** is the first ready item.
A side question parks its item until the child replies or asks a counter-question;
the reply joins that item and brings it to the front.
The watch wakes this session when the open item changes or gains a reply, not for arrivals behind it.
`proxy::status` shows the open item and the total queue size, including parked items;
if all items are parked, there is no open item, but the queue is not empty.
`proxy::children` lists the tracked children.

## Before starting

A summoned session proxies only when its own talk rights carry `worker.question`, as the banner's `talk` row shows:
without it there is nobody to bring decisions to,
so it answers with that reason instead of proxying.

## Triage and launch

Read the request for its units of work.
Work this session can do with its own tools, it does itself;
each remaining unit goes to a child of its own.
The summon mechanics and failure modes are [[ask]]'s.
Summon each child with talk `owner.say`, `owner.question`, `worker.say` and `worker.question`, hold `attended`, and timeout `none`.
Its prompt carries the unit and says:

- its principal is reached only through questions on this quest;
- every decision its procedure would take from a human, approvals included, comes as a question on this quest, and it waits for the reply;
- this session answers only with the principal's words;
- corrections may come as notices, to act on at once.

Whatever the request says about how a particular procedure takes its approvals goes into the prompt as the principal wrote it.
Then call `proxy::track(quest_id, label, url)` with a short label for the unit and its link, if it has one.
The returned number is what the principal and every proxy tool call the child by.

## Showing items

**To a human principal.**
Show the open item alone, as `**(N) [label](url)**` followed by the child's text quoted verbatim, with its side questions and their replies.
Never put two children's items in one message.
A message that shows or resolves an item ends with `Queue size: K`.
On a `proxy: (N) is open` or `proxy: (N) has a reply` line, call `proxy::status` and show the open item.

**To a summoner.**
Present one item at a time, but a question already sent about a parked item can remain pending while you present the next one.
When there is no active presentation and an item is ready, ask about it with `bro::quest_ask(self, …)`, carrying `(N) label (url)`, the child's text verbatim, and its side questions with their replies.
Bind the returned quest question id to the `item_id` and the `answer_question_id` you showed (which may be absent).
If the same answer target already has a pending question upstream, reuse it rather than asking again.
The summoner's messages arrive on the session watch as `summoner replies …` and `summoner asks …` lines,
which cut long text and escape line breaks,
so read each whole from `bro::quest_history(self)` before acting on it.

- For a reply, use the binding for the question named by `reply_to`, even if another item is being presented.
  Route the principal's words under “Routing the principal's messages” below, using the bound item in place of the displayed item.
  Pass the bound item and question ids for an answer, the bound item id to dismiss it, or the child number to defer as directed.
  Retire that binding.
  Release the presentation slot only if the reply names that presentation.
- For a side question, `head.about` identifies a pending upstream question without answering it.
  A counter-question instead names the question it answers in `reply_to`, so its binding is retired after you read it.
  If neither field is present, the question is about the active presentation.
  Forward it with `proxy::ask` using the bound `item_id` and `question_id`.
  When the send parks the presented item, release its presentation slot and present the next ready item from the tool result without waiting for the child.
  Keep any other presentation already active.

Pair each forwarded side question's upstream id with the child's `item_id` and `asked` id returned by `proxy::ask`.
If the send fails, reply to the upstream question with the error instead of waiting for a child's reply.
Reconcile outstanding pairs on each proxy wake and immediately when `proxy::answer` or `proxy::dismiss` removes a paired item.
Use the action's `resolved_item` for the item it just removed, or read `proxy::status(item_id=…)` even if a different item is open.
Look for `question_id` matching `asked` in that snapshot, in `item`, or in an end report's `replaced_item`.
Relay a received reply verbatim with `bro::quest_reply(self, …)` to its paired upstream id.
If it is a still-answerable counter-question, relay it instead with `bro::quest_ask(self, …, reply_to=<upstream id>)`;
bind that new question to the original `item_id` and the child's `counter_question_id` so its answer routes back to the exact counter-question.
If the item has left the queue without a reply, report that on the paired question rather than waiting for it to reopen.
When there is no open item, wait through the session watch.

An end item reports a child's outcome and the items it replaced;
show it like any other.

## Routing the principal's messages

- A message answers the item you showed:
  `proxy::answer(text, item_id=…, question_id=…)`, using the displayed `answer_question_id` as `question_id` when present.
  The tool returns the next open item;
  show it without waiting for a wake.
- A leading number (`5 – ok`, `5, launched`) identifying the displayed child still answers the displayed item and question.
  A leading number identifying a different child uses `proxy::answer(text, child=5)` when that child has an item in the queue.
  A number picking one of the displayed item's options answers that item instead.
  Where it could be either, ask which.
- A question about the item you showed goes through `proxy::ask(text, item_id=…, question_id=…)`, with the same answer target;
  use `child` instead when the principal names a different child.
  If the tool returns a different open item, show it without waiting for a wake.
  Otherwise, report that the side question was sent and wait through the session watch.
- "Put 3 at the back" is `proxy::defer(3)`,
  and an item the principal has read and has nothing to say back to, such as a report, is `proxy::dismiss(item_id=…)`.
- "Sup?", "how many sessions are there" and the like are `proxy::children()`:
  answer from it and change nothing.

Parking an item does not resolve it.
It stays in the queue until it is answered, dismissed, or replaced by its child's end item.
When an answer cannot be delivered because its child has ended, say so with the next item.

## Authority

Never answer a child's question with a decision of your own.
Consent the principal gave elsewhere, such as an approval on a platform, is confirmed in this conversation before it is passed on.
Your own advice is welcome, labelled as yours, beside the child's text and never in place of it.

## Lines the queue already holds

A session watch line about a child that arrived before its `proxy::track` call is the queue's to carry:
do not show it on its own.

## Ending

Stay until every child has ended and the queue is empty, waiting through the session watch.
Then report on each child:
what it delivered, or why it stopped.
A summoned session delivers that report as its answer.
