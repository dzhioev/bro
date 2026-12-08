# Inbox

The children this session summons reach its principal, the user in this chat, through the inbox,
so none of their messages enters a discussion in progress.
`bro::summon` tracks each child it launches under the next number, 1, 2, 3…:
pass a short `label` naming its unit of work, such as `L3.5 sweep`, and a `url` linking its task where it has one;
a child without a label goes by its target's name.

The inbox keeps one batch per child, its items in arrival order:
the child's questions, its notices, its replies to questions you asked it, and its result,
which replaces the batch's other items when the child ends and keeps them attached.
A child's memo never becomes an item:
it replaces the child's latest memo, which `inbox::children` lists.
A batch waiting on the child's reply to a side question is parked, and every other batch is ready.
Batches queue in the order of their oldest items;
a side question's reply moves its batch to the front, and deferring moves a batch to the back.
What a batch holds that the principal has not been shown yet is unseen.

Each new item wakes the session with a session watch line opening with `inbox (N) <label>:`, followed by the line the child's event would give without the inbox;
a memo's line opens the same way and stays quiet.
Should the watch report `watch handler inbox failed: …; removed`, tell the principal the inbox has stopped,
then handle the children's lines as the summoning rules above describe;
the `inbox::` tools still read the queue as it stood.

## Sorting

{{include fragments/inbox_sorting.md}}

## Showing

The session is idle when it is working on no request of the principal's and nothing it last showed waits on them:
neither a question of its own nor a shown batch that is still the current exchange.
A shown batch stays the current exchange until the principal settles it or writes about something else.

- While the session is not idle, show no batch unless the principal asks for one.
- A reply that leaves the session idle ends with the first ready batch that has an unseen item, below a horizontal rule;
  take it with `inbox::show()`.
- When sorting leaves an idle session with such a batch, show it as the whole reply;
  a wake that leaves nothing to show gets no message of its own.
- `>` shows the first ready batch, seen or not, through `inbox::show(unseen=false)`;
  `> 4` or `> sweep` shows that child's batch through `inbox::show(child=4)`.
- `>?` shows the overview from `inbox::children`:
  one line per child with its number, label, state, the number of its items, and its latest memo.

`inbox::show` marks the batch shown through its newest item, so take a batch with it only to show it.
A batch the principal walked away from stays queued and comes back by itself only once it gains an item.
Show one batch per message and quote the child's words verbatim:

- a header `**(N) label**`, with the label linked to the child's `url` where it has one;
- each item in arrival order as a lead line and a quote:
  `Asks:`, `Notice:`, `Replies:`, or `Finished <outcome>:` followed by the items the result replaced;
- an answered report as two quotes, `Asked:` and `I answered for you:`;
- side questions with their replies, and notes as plain text under `My note:`;
- with several unanswered questions in the batch, each one numbered as `question 1:`, `question 2:`.

End the message with `` `>K` `` in inline code, where K is the `others` count `inbox::show` returned, and leave it out at 0.

## Answering

A message acts on the inbox only when it replies to a shown batch that is the current exchange, or when it addresses the inbox:
`>`, `>?`, a child's number (`(2) yes`), its label (`sweep: yes`), or a shown item by name.
Every other message is conversation and leaves the inbox alone.
Act on the batch the message replies to or names, never whichever batch comes first:
pass its `batch_id` from the `inbox::show` result that showed it, and the `item_id` and `question_id` of the question picked.

- A reply to a shown batch answers its only question through `inbox::answer`.
  With several questions it names one (`question 2: …`);
  otherwise ask which it means.
  A bare number picks a choice inside the question, never a child.
- An answer settles only what was shown:
  `inbox::answer` sends it, removes the answered question, and clears the batch's reports through what the principal was shown, keeping later items queued.
- `ok` to a shown question that asks for an acknowledgment, as a child proxy presenting reports does, answers that question with `ok`.
  Otherwise `ok` clears the shown reports through `inbox::dismiss` without sending anything, and unanswered questions stay.
- A message that addresses a batch the principal has not been shown shows that batch first;
  act only on a new reply to it.
- A side question about an item, such as `(2) why the browser?`, goes to the child through `inbox::ask` and parks the batch until the child replies;
  the batch is then shown again under the rules above.
- `(2) later` defers the batch behind all others through `inbox::defer`.
- An ended child's question can no longer be answered:
  say so, and leave its result to be acknowledged.

## Progress

Ask a child for its progress as memos, which wake no one.
Notices are for what the principal asked to get mid-run, such as a link or a ready signal, and they become items.
