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

The proxy queue holds what waits for the principal, so this session never keeps it in its own context.
The `proxy` session watch handler takes each tracked child's questions, notices, replies and end into the queue as *items*, in the order they arrive;
the first item is the **open item**.
The session watch wakes this session only when the open item changes or gains a reply,
and arrivals behind it wait in the queue without a wake.
`proxy::status` shows the open item and `proxy::children` lists the tracked children;
`proxy::answer`, `proxy::ask`, `proxy::dismiss` and `proxy::defer` act on the open item or, given `child`, on that child's first item.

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
Keep at most one question to the summoner pending, and make it about the open item.
Whenever none is pending and the queue is not empty, ask it with `bro::quest_ask(self, …)`, carrying `(N) label (url)`, the child's text verbatim, and any side questions with their replies.
The summoner's messages arrive on the session watch as `summoner replies …` and `summoner asks …` lines,
which cut long text and escape line breaks,
so read each whole from `bro::quest_history(self)` before acting on it.

- A reply to the pending question is the principal's message.
- A question whose line names the pending question (`…, to <question id>)`) is a counter-question:
  it answers the pending question, which leaves none pending.
  It is a side question about the open item,
  so send it down with `proxy::ask(text)`,
  and once the child's reply joins the item, reply to the counter-question with it through `bro::quest_reply(self, …)`.
  Then, with no question pending, ask about the open item again.
- A question naming no question it answers is a side question about the open item that leaves the pending question pending, as a proxy above this one sends it:
  send it down with `proxy::ask(text)` and reply to it with the child's reply the same way,
  then keep waiting on the pending question rather than asking it again.

An end item reports a child's outcome and the items it replaced;
show it like any other.

## Routing the principal's messages

- A message answers the open item:
  `proxy::answer(text)`, the principal's words attributed to the principal.
  The tool returns the next open item;
  show it without waiting for a wake.
- A leading number (`5 – ok`, `5, launched`) sends the message to child 5 instead,
  `proxy::answer(text, child=5)`, when that child has an item in the queue;
  otherwise a number that picks one of the open item's numbered options answers the open item.
  Where it could be either, ask which.
- A question about a child's item goes to the child through `proxy::ask(text, child)`;
  the reply joins the item.
- "Put 3 at the back" is `proxy::defer(3)`,
  and an item the principal has read and has nothing to say back to, such as a report, is `proxy::dismiss(child)`.
- "Sup?", "how many sessions are there" and the like are `proxy::children()`:
  answer from it and change nothing.

An item leaves the queue only through `answer` or `dismiss`:
one shown and not acted on stays until the principal acts on it.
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
