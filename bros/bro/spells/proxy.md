---
name: proxy
description:

This spell should be used when the session is to stand in for its principal toward several summoned bros at once, passing every decision between them
— "[[proxy @dev to fix each of these tasks]]", "run these sessions through you", "be my proxy for these fixes", "relay their questions to me one at a time".
Starts a child per unit of work, tracks each in the proxy queue the session watch fills,
and shows the principal one child’s queued messages at a time without making decisions for them.
The principal is the human in a root session's chat, or a summoned session's summoner, so proxies chain.
A human principal can ask to run the proxy in the background alongside other conversation.

version: 2.4.0
---

# Proxy

This session stands in for its **principal** toward many children.
The principal is whoever this session answers to:
the human in the chat when the banner (`bro::banner`) says `summoned: no`,
and its summoner when it says `summoned: yes`.
The children do the work;
every decision they need from a human comes to the principal, one at a time.

The `proxy` session watch handler queues each tracked child's questions, notices, replies and end as *items* in one **batch** per child.
The first ready batch is **open**;
a child's oldest queued item gives its batch a place in line, and later items join it in arrival order.
A side question parks the whole batch until a reply or counter-question brings it to the front.
The watch wakes this session when a different batch opens or the open batch changes;
arrivals into other batches wait quietly.
`proxy::status` shows the open batch and the number of queued batches, including parked ones.

## Before starting

A summoned session needs `worker.question` to present batches and `worker.say` to relay updates, as the banner's `talk` row shows.
If either right is missing, answer with that reason instead of proxying.

## Triage and launch

Read the request for its units of work.
Work this session can do with its own tools, it does itself;
each remaining unit goes to a child of its own.
The summon mechanics and failure modes are [[ask]]'s.
Summon each child with talk `owner.say`, `owner.question`, `worker.say` and `worker.question`, hold `attended`, and timeout `none`.
Its prompt carries the unit and says:

- its principal, the user when this session's principal is the human in its chat, is reached only through questions on this quest;
- when its procedure would ask a human for a decision, approvals included, it asks on this quest and waits for the reply;
  evidence its procedure accepts without asking, such as the principal's approving review, needs no question;
- any decision in a reply, an approval included, is the principal's and never this session's;
  this session may answer a coordination question with a verified fact in its own voice;
- corrections may come as notices, to act on at once.

Whatever the request says about how a particular procedure takes its approvals goes into the prompt as the principal wrote it.
Then call `proxy::track(quest_id, label, url)` with a short label for the unit and its link, if it has one.
The returned number is what the principal and every proxy tool call the child by.

## Preparing a batch to show

Read the whole batch with `bro::page` if the tool output was cut.
If it contains numbered notices that make up a child's multipart presentation, hold the batch until the binding question arrives so the parts cannot be acknowledged separately.
Check that every part named by the question is present, then show the parts together in order when the presentation mode calls for it.
If a part is missing or the child ends without asking the binding question, report the incomplete presentation without asking the principal to answer it.
Before presenting a batch, check whether you can answer any purely factual coordination question under the Authority rules below.

## Human principal

### Dedicated mode

Use dedicated mode unless the principal asks to proxy in the background.
On a `proxy: (N) is open`, `proxy: (N) was updated`, or `proxy: (N) has a reply` line, call `proxy::status` and show the open batch.

### Background mode

The principal can request background mode at launch or while proxying.
Keep the existing queue and continue the foreground conversation.
Tell the principal they can use `proxy: next` to view the open batch.

Treat a proxy watch line, including a side reply or end, as a change to the queue, not a request to show it.
Between foreground exchanges, you may mention how many batches are waiting, without quoting any items.
Do not interrupt an exchange in progress, including while awaiting its answer, or repeat an unchanged summary.
Show a batch only when the principal turns to the queue and asks to see it or act on it.
After an action, do not show the next batch unless asked.

Route a message to the queue only if it explicitly addresses a displayed item, addresses a child by label (`Indexer: go ahead`), or addresses the proxy (`proxy: 1`).
These are examples of clear addresses, not required syntax.
Do not treat a passing mention of a child or a bare `ok`, `1`, or `+5 .3 f2` as addressed to the queue, even if the last message showed a batch.
Handle unaddressed messages as foreground conversation without acting on the queue.

Use `proxy::status` for `proxy: next`.
For a message addressed to a child by label, resolve the label through `proxy::children`, then read that child's batch with `proxy::status(child=…)` when needed.
For an addressed reply without a child or item named, use the last batch shown, not whichever batch is open when the reply arrives.
Interpret a number in a reply only within that reply's presentation.
If the intended child or item is ambiguous, ask which it means.
If an action needs a batch the principal has not seen, show it and wait for a new addressed reply rather than applying the original message to unseen items.

### Showing a batch

Start with `**(N) [label](url)**`, then show every item in the batch in order, quoting the child verbatim and including side questions and their replies.
An end report includes the items it replaced.
If `questions` has several entries, show each question with its `number` and ask the principal to identify the one they mean (`question 2: …`).
Question numbers select messages, not the numbered choices within those messages.
Never put two children's batches in one message.
End a message that shows or settles a batch with `Queue size: K`.
Keep the snapshot shown, including `batch_id`, `through` and the displayed question ids, so a later reply acts only on what the principal saw.

## Summoner

On a proxy wake, call `proxy::status` and present the open batch, subject to the presentation rules below.
Carry the same presentation in a `bro::quest_ask(self, …)` with the child number and label, the quoted items, and the same question numbering.
For a reports-only batch, explicitly ask for `ok` to acknowledge the reports.
Bind the upstream question id to the snapshot shown: `batch_id`, `through`, the displayed question numbers and their `item_id` and `question_id` pairs, and the items shown.
A question about a parked batch may remain pending while you present another ready batch.
Do not ask a second presentation question for the same batch while its first is pending.
If it gains items while that presentation is active, relay the additions with `bro::quest_notice(self, …)`;
do not change what an answer to the existing question can settle.
Label these additions with their originating child and say they are informational until presented in a question of their own.

If the presentation exceeds the quest message bound, send the quoted presentation verbatim in ordered, numbered notices labelled with the same batch id and `through`, then ask one question naming those parts and binding the full snapshot.
If a part is refused, report the refusal instead of asking the question.

Read full summoner messages in `bro::quest_history(self)` before acting on the session watch's abbreviated lines.

- A reply routes against the snapshot bound to the id in `reply_to`, even when another batch is active.
  Use the routing rules below, then retire the binding.
  Release the presentation slot only if the reply names that presentation.
- A side question's `head.about` identifies its presentation without answering it;
  a counter-question instead names the presentation it answers in `reply_to`, which retires that binding.
  If neither field is present, forward only if the principal explicitly identifies a known presentation and its target; otherwise ask which they mean.
  Never use the active presentation as a fallback for a question about an informational update.
  Pick the question or report within the bound snapshot and forward it with `proxy::ask`.
  When the send parks the active batch, release the slot and present the next ready batch without waiting for the reply.
  Keep any presentation about another batch already active.

Keep each forwarded side question's upstream id paired with the `batch_id`, `item_id` and `asked` returned by `proxy::ask`.
If the send fails, reply upstream with the error instead of waiting.
On every proxy wake, and after each action, reconcile outstanding pairs.
Look up the item with `proxy::status(item_id=…)`, or use the matching snapshot from the action's `resolved_items` if it removed the item.
Find the side exchange whose `question_id` matches `asked` in `item`, `replaced_item` or that resolved snapshot.
Relay the child's reply verbatim with `bro::quest_reply(self, …)` to its paired upstream id.
For a still-answerable counter-question, relay it instead with `bro::quest_ask(self, …, reply_to=<upstream id>)` and bind that question to the exact `item_id` and `counter_question_id`.
Use `through=0` if only the counter-question was shown, so its answer does not clear reports elsewhere in the batch.
If the item is gone without a reply or the principal's answer to a counter-question can no longer be delivered, report that on the paired question.

## Acting on messages routed to the queue

- An acknowledgment such as “ok” clears the reports and any end report shown, without sending to the child:
  `proxy::dismiss(batch_id=…, through=…)`.
  Unanswered questions stay queued.
  When a chained proxy explicitly asked for “ok” to acknowledge its reports, forward it as the answer to that question instead.
- A reply to a question goes through `proxy::answer(text, batch_id=…, through=…, item_id=…, question_id=…)`.
  Use the displayed ids for the question the principal chose.
  In a reports-only batch, pass the batch id and `through` without a question to send the principal's words as a notice.
  A refusal leaves the batch in the queue;
  say why the answer could not be delivered.
- A side question about a pending question goes through `proxy::ask(text, batch_id=…, item_id=…, question_id=…)` with the same question ids.
  To ask about a report, pass its `item_id` without `question_id`.
  If several targets are possible and the principal's message does not identify one, ask which.
- In dedicated mode and in replies from a summoner, a number answers the presentation it replies to:
  the batch last shown, or for a summoner's reply the snapshot bound to its `reply_to`.
  Alone it picks a question or choice there, never a child (`1`).
  Leading a message, it picks the question it identifies there (`2: yes`) or the choice the message remarks on (`1, but say what the index holds`),
  and otherwise selects that child for the message (`6 – 1`, `5, launched`);
  where both readings fit, ask which.
  For a different child, read `proxy::status(child=5)` and use its batch;
  if the principal has not seen it, show it before taking an action that would settle it.
- Defer a child with `proxy::defer`.
  For a status overview, call `proxy::children()` without showing items or changing the queue (`proxy: status` in background mode; “Sup?” or “how many sessions are there?” in dedicated mode).

In dedicated mode and when proxying to a summoner, present the next open batch after settlement or after parking the open batch, using the tool result without waiting for a wake.
When proxying to a summoner, preserve any active presentation as described above.

## Authority

Never answer a child's question with a decision of your own.
Consent the principal gave elsewhere, such as an approval on a platform, is confirmed in this conversation before it is passed on.

When a procedure requires exact reply text, show that text alongside the child's quoted question and ask the principal to confirm sending it.
For example, show `approved <head>` with the full commit SHA filled in.
Bind the proposed text to the question in the presented snapshot.
Send it unchanged only after the principal confirms that proposal;
do not reuse a confirmation for a different question or changed text.
When no exact reply is required, relay the principal's decision in their own words.

You may answer a purely factual coordination question yourself when you have verified the fact, such as a sibling's reported completion of a prerequisite.
Do not infer a decision or give permission to proceed from that fact.
For a child proxy's presentation, check the whole presentation, including any numbered parts:
answer it yourself only if the reply settles just that factual question at every hop.
If the presentation includes reports or you cannot establish what the reply settles, relay the presentation intact to the principal.
Use `proxy::answer` with the question's `batch_id`, `item_id` and `question_id` and `through=0` so the reply does not acknowledge reports on the principal's behalf.

Your own advice is welcome, labelled as yours, beside the child's text and never in place of it.

## Lines the queue already holds

A session watch line about a child that arrived before its `proxy::track` call is the queue's to carry:
do not show it on its own.

## Ending

Keep the proxy active until every child has ended and the queue is empty.
Wait through the session watch when idle.
In background mode, keep handling foreground work.
Then report on each child:
what it delivered, or why it stopped.
In background mode, give that report when the principal is addressing the queue or between foreground exchanges.
A summoned session delivers that report as its answer.
