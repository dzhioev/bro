---
name: proxy
description:

This spell should be used when the session is to stand in for its principal toward several summoned bros at once, passing every decision between them
— "[[proxy @dev to fix each of these tasks]]", "run these sessions through you", "be my proxy for these fixes", "relay their questions to me one at a time".
Starts a child per unit of work, each tracked in the session's inbox,
and brings the principal one child’s messages at a time without making decisions for them.
The principal is the human in a root session's chat, or a summoned session's summoner, so proxies chain.

version: 3.0.0
---

# Proxy

This session stands in for its **principal** toward many children.
The principal is whoever this session answers to:
the human in the chat when the banner (`bro::banner`) says `summoned: no`,
and its summoner when it says `summoned: yes`.
The children do the work;
every decision they need from a human comes to the principal through the inbox, one batch at a time.

## Before starting

A summoned session needs `worker.question` to present batches and `worker.say` to relay updates, as the banner's `talk` row shows.
If either right is missing, answer with that reason instead of proxying.
Arm the inbox with `bro::quest_watch(add="inbox")` before the first summon;
where the inbox is already armed, the call leaves it in place.

## Triage and launch

Read the request for its units of work.
Work this session can do with its own tools, it does itself;
each remaining unit goes to a child of its own.
The summon mechanics and failure modes are [[ask]]'s.
Summon each child with talk `owner.say`, `owner.question`, `worker.say` and `worker.question`, hold `attended`, timeout `none`,
a short `label` naming its unit, and a `url` linking its task where it has one.
Its prompt carries the unit and says:

- its principal, the user when this session's principal is the human in its chat, is reached only through questions on this quest;
- when its procedure would ask a human for a decision, approvals included, it asks on this quest and waits for the reply;
  evidence its procedure accepts without asking, such as the principal's approving review, needs no question;
- any decision in a reply, an approval included, is the principal's and never this session's;
  this session may answer a coordination question with a verified fact in its own voice;
- corrections may come as notices, to act on at once;
- progress goes in memos, and notices only carry what the principal asked to get mid-run.

Whatever the request says about how a particular procedure takes its approvals goes into the prompt as the principal wrote it.

The request to run these units through children settles nothing about the children's work:
answer a child on the principal's behalf only with a fact you have verified, such as a sibling's reported completion of a prerequisite,
and never infer a decision or a permission to proceed from that fact.
When a child is itself a proxy, check its whole presentation, numbered parts included,
and answer it on the principal's behalf only if the reply settles just that factual question at every hop;
otherwise its presentation goes to the principal intact.

## Multipart presentations

A child proxy whose presentation exceeds the quest message bound sends it as numbered notices, then one question naming them.
Hold such a batch until the binding question arrives, so the parts cannot be acknowledged separately.
Check that every part the question names is present, and show the parts together in order.
If a part is missing, or the child ends without asking the binding question, report the incomplete presentation without asking the principal to answer it.

## Human principal

The inbox rules in this session's prompt sort the children's items, show their batches and route the principal's answers.

## Summoner principal

These rules govern the inbox when the principal is the summoner, in place of any rules for showing it that this session's prompt carries.
Each new item wakes the session with a session watch line opening with `inbox (N) <label>:`.

### Sorting

{{include fragments/inbox_sorting.md}}

### Presenting

Present each ready batch that has no presentation pending and holds an unseen item or an unanswered question,
such as the questions left when the summoner answered one of several presented together.
Find one with `inbox::children` and `inbox::read(child=…)`, take it with `inbox::show(child=…)`, and present it to the summoner in a `bro::quest_ask(self, …)`:
the child number and label, every item in order quoted verbatim, side questions with their replies, any notes labelled as yours,
and several unanswered questions each numbered as `question 1:`, `question 2:`.
Question numbers select messages, not the numbered choices within them.
For a reports-only batch, explicitly ask for `ok` to acknowledge the reports.
Bind the upstream question id to the snapshot shown:
the `batch_id`, the `through` that `inbox::show` returned, the displayed question numbers with their `item_id` and `question_id` pairs, and the items shown.

Never present two children's batches in one question.
A presentation about a parked batch may stay pending while you present another ready batch,
but never ask a second presentation question for a batch while its first is pending.
When that batch gains items meanwhile, read them with `inbox::read(child=…)` and relay them with `bro::quest_notice(self, …)`,
labelled with their child and marked informational until a question of their own presents them;
they never change what an answer to the pending question settles.

If a presentation exceeds the quest message bound, send it verbatim in ordered, numbered notices labelled with the same batch id and `through`,
then ask one question naming those parts and binding the full snapshot.
If a part is refused, report the refusal instead of asking the question.

### Routing the summoner's replies

Read full summoner messages in `bro::quest_history(self)` before acting on the session watch's abbreviated lines.
A reply routes against the snapshot bound to the id in its `reply_to`, even when another batch is active;
act on it, then retire the binding.

- An acknowledgment such as `ok` clears the shown reports through `inbox::dismiss(batch_id=…, through=…)`, sending nothing;
  unanswered questions stay.
  When a chained proxy explicitly asked for `ok` to acknowledge its reports, forward it as the answer to that question instead.
- An answer goes through `inbox::answer(text, batch_id=…, through=…, item_id=…, question_id=…)` with the displayed ids of the question it picks.
  In a reports-only batch, pass `batch_id` and `through` without a question to send the words as a notice.
  A refusal leaves the batch in the inbox:
  reply upstream with why the answer could not be delivered.
- A number answers the snapshot its reply is bound to.
  Alone it picks a question or a choice there, never a child (`1`).
  Leading a message, it picks the question it identifies there (`2: yes`) or the choice the message remarks on (`1, but say what the index holds`),
  and otherwise selects that child for the message (`6 – 1`, `5, launched`);
  where both readings fit, ask which.
  For a child the summoner has not been shown, present its batch before acting on anything that would settle it.
- A side question's `head.about` names the presentation it concerns without answering it;
  a counter-question instead names the presentation it answers in `reply_to`, which retires that binding.
  If neither is present, forward it only when the summoner explicitly identifies a known presentation and its target, and otherwise ask which they mean;
  never fall back to the active presentation for a question about an informational update.
  Pick the question or report within the bound snapshot and forward it with `inbox::ask`, passing `item_id` alone to ask about a report.
  When the send parks the active batch, release its slot and present the next ready batch without waiting for the reply.
  If the send fails, reply upstream with the error instead of waiting.

Keep each forwarded side question's upstream id paired with the `batch_id`, `item_id` and `asked` that `inbox::ask` returned.
On every inbox line and after each action, reconcile the outstanding pairs.
Look up the item with `inbox::read(item_id=…)`, or use the matching entry of an action's `resolved_items` if the action removed it,
and find the side exchange whose `question_id` matches `asked` in its `item`, `replaced_item` or resolved entry.
Relay the child's reply verbatim with `bro::quest_reply(self, …)` to its paired upstream id.
Relay a still-answerable counter-question instead with `bro::quest_ask(self, …, reply_to=<upstream id>)`, bound to its exact `item_id` and `counter_question_id`,
with `through=0` when only the counter-question was shown, so its answer clears no report elsewhere in the batch.
If the item is gone without a reply, or the summoner's answer to a counter-question can no longer be delivered, report that on the paired question.

After a settlement, or after parking a presented batch, present the next ready batch from the tool results without waiting for an inbox line,
keeping any active presentation as it is.

## Ending

Keep proxying until every child has ended and the inbox is empty, waiting through the session watch when idle.
Then report on each child:
what it delivered, or why it stopped.
A summoned session delivers that report as its answer.
