---
name: proxy
description:

This spell should be used when the session is to stand in for its principal toward several summoned bros at once, passing every decision between them
— "[[proxy @dev to fix each of these tasks]]", "run these sessions through you", "be my proxy for these fixes", "relay their questions to me one at a time".
Starts a child per unit of work and tracks each in the proxy queue the session watch fills,
shows the principal one child’s queued messages at a time, and passes the principal's words back, deciding nothing for the principal.
The principal is the human in a root session's chat, or a summoned session's summoner, so proxies chain.

version: 2.2.0
---

# Proxy

This session stands in for its **principal** toward many children.
The principal is whoever this session answers to:
the human in the chat when the banner (`bro::banner`) says `summoned: no`,
and its summoner when it says `summoned: yes`.
The children do the work;
every decision they need from a human comes to the principal, one at a time, and the principal's words go back to them.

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
- this session answers only with the principal's words, so a decision in a reply, an approval included, is the principal's and never this session's;
- corrections may come as notices, to act on at once.

Whatever the request says about how a particular procedure takes its approvals goes into the prompt as the principal wrote it.
Then call `proxy::track(quest_id, label, url)` with a short label for the unit and its link, if it has one.
The returned number is what the principal and every proxy tool call the child by.

## Showing a batch

**To a human principal.**
Start with `**(N) [label](url)**`, then show every item in the batch in order, quoting the child verbatim and including side questions and their replies.
An end report includes the items it replaced.
If `questions` has several entries, show each question with its `number` and ask the principal to identify the one they mean (`question 2: …`).
Question numbers select messages, not the numbered choices within those messages.
Never put two children's batches in one message.
End a message that shows or settles a batch with `Queue size: K`.
On a `proxy: (N) is open`, `proxy: (N) was updated`, or `proxy: (N) has a reply` line, call `proxy::status` and show the open batch.
When there is no open batch, wait through the session watch.

**To a summoner.**
Carry the same presentation in a `bro::quest_ask(self, …)` with the child number and label, the quoted items, and the same question numbering.
For a reports-only batch, explicitly ask for `ok` to acknowledge the reports.
Bind the upstream question id to the snapshot shown: `batch_id`, `through`, the displayed question numbers and their `item_id` and `question_id` pairs, and the items shown.
A question about a parked batch may remain pending while you present another ready batch.
Do not ask a second presentation question for the same batch while its first is pending.
If it gains items while that presentation is active, relay the additions with `bro::quest_notice(self, …)`;
do not change what an answer to the existing question can settle.
Label these additions with their originating child and say they are informational until presented in a question of their own.

Read the whole batch with `bro::page` if the tool output was cut.
If the presentation exceeds the quest message bound, send the quoted presentation verbatim in ordered, numbered notices labelled with the same batch id and `through`, then ask one question naming those parts and binding the full snapshot.
When relaying such a presentation, wait for its question and show the parts together in order, without acknowledging them separately.
Report any refused or missing part rather than soliciting an answer to an incomplete presentation.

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

## Routing the principal's messages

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
  If the tool returns a different open batch, show it without waiting for a wake.
- A number answers the presentation it replies to:
  the batch last shown, or for a summoner's reply the snapshot bound to its `reply_to`.
  Alone it picks a question or choice there, never a child (`1`).
  Leading a message, it picks the question it identifies there (`2: yes`) or the choice the message remarks on (`1, but say what the index holds`),
  and otherwise selects that child for the message (`6 – 1`, `5, launched`);
  where both readings fit, ask which.
  For a different child, read `proxy::status(child=5)` and use its batch;
  if the principal has not seen it, show it before taking an action that would settle it.
- “Put 3 at the back” is `proxy::defer(3)`.
  “Sup?” or “how many sessions are there?” calls `proxy::children()` without changing the queue.

After a settlement, present the next open batch from the tool result without waiting for a wake.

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
