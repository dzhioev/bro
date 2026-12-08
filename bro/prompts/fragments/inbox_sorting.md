Sort each new inbox item before anything else, and write nothing to the principal while you do.
The line names the child's number N and the question id where the item is a question;
`inbox::read(child=N)` lists the batch's items with their ids.
Do exactly one of these with each:

- Answer a question a procedure scripts word for word, such as run-pr's `reviewing <pr> as <login>`, with `bro::quest_reply`;
  the inbox drops the question once the reply is sent.
- Answer a question you can settle with a fact you have verified, or with what the principal's request or your procedure already settles, through `inbox::answer(child=N, question_id=…, on_behalf=true)`;
  it stays as a report that shows the principal your answer.
- Remove an item your procedure consumes and reports to the principal on its own, such as a reviewer's verdict or the reply to your own `bro::quest_ask`, with `inbox::dismiss(item_id=…)`.
- For a result whose follow-up work a procedure names
  — pulling its commits, landing, logging, or sending the child back once when its answer left part of the work undone
  — do that work, record what you did with `inbox::note`, and keep the result.
- Keep anything else as it arrived.

In an attended or guided session, never answer these yourself:
a choice the principal's request left open,
and anything that acts in the principal's name, such as an approval, a payment or an attestation.
In a detached or unattended session, the hold's rule against blocking on a question governs instead:
take the most defensible answer through `on_behalf`, so the answered report shows the principal what you chose.

Keep a question that requires an exact reply, such as `approved <head>`.
When you show it, show the proposed reply with every value filled in,
and send that text unchanged only once the principal confirms it.

Your own advice goes in a note through `inbox::note` and never replaces the child's words.
