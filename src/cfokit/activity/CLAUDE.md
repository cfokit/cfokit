# Activity — package rules

Loads when you work in `src/cfokit/activity/`. Root `CLAUDE.md` still applies.

## Bank feeds

**Nothing outside the synchronization creates a line whose source is a feed, and no interface
accepts one.** A caller that could send `source_kind: feed` could book a line that reads as
delivered by the bank. The published candidate shape admits `upload` and `manual` only, and
`tests/test_feed.py` fails if a REST route or an MCP tool ever admits `feed`. (ADR-0062 § 1)

- **A provider's access token is an `AccessToken`, and `reveal()` is called only where it is
  sent to the provider or sealed.** Never log it, put it in an error, return it from an
  interface, or store it unsealed. (ADR-0062 § 6)
- **Sealed to its entity and connection.** The seal's authenticated data names both, so moved
  bytes do not open. (ADR-0062 § 6)
- **A sync reads to the end or stores nothing.** On any refusal mid-way, the cursor stays where
  it was; on Plaid's mutation-during-pagination, restart from the first cursor. (ADR-0062 § 4)
- **Only a posted, added transaction becomes a line.** A pending one is stored and never
  booked; a modification or removal of a coded line is a question, never an edit.
  (ADR-0062 § 5)
- **Plaid amounts are negated.** Plaid's positive is money out; a posting's positive is a
  debit. Parse with `parse_float=Decimal`. (ADR-0005, ADR-0062)
- **The replay provider runs only on loopback** (`feed.replay_allowed`), and every replay step
  cites the Plaid reference page it follows. (ADR-0062 § 2)
