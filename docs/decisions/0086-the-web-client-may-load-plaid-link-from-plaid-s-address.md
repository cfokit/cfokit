---
status: "accepted"
kind: "requirement-driven"
date: 2026-12-10
decision-makers: [Geoff Scott]
---

# ADR-0086: Where a deployment connects banks through Plaid, the web client may load Plaid Link from Plaid's address, and from nowhere else

**Requirements served:** `BKP-01`, `BKP-03`, `PLT-24`, `NFR-11`.

## Context and Problem Statement

`BKP-01` requires transactions to arrive from bank and card accounts without manual entry, and
[ADR-0062](0062-a-bank-feed-is-synchronized-by-cfokit-itself.md) chose Plaid as the hosted
offering's provider. A person connects a bank by signing in to it on Plaid Link, a screen Plaid
serves, which hands back a public token that CFOKit exchanges for the connection. `PLT-24` makes the web client where a person does that.

Plaid requires Link's script to be loaded from its own address,
`https://cdn.plaid.com/link/v2/stable/link-initialize.js`, and never bundled or copied, so that a
bank's sign-in is never served by the site that asks for it. The script opens Link in a frame from
`cdn.plaid.com`, and Link calls the API of the deployment's Plaid environment.

[ADR-0049](0049-cfokit-has-a-web-client.md) § 6 allows none of that. Its policy is
`default-src 'self'`, with only the issuer's origin, and the agent's
([ADR-0075](0075-cfokit-s-agent-is-an-async-component-built-on-pydantic-ai.md)), added to
`connect-src`. The connect-bank page can therefore list a bank's accounts only from the replay, and
says plainly that a real bank can't be connected yet.

Plaid's own example policy is broader than Link needs: `default-src https://cdn.plaid.com/` and
`'unsafe-inline'` for scripts and styles.

## Decision Drivers

* A bank's credentials reach the bank's sign-in on Plaid's screen and nothing else, as the issuer's
  sign-in does for CFOKit's own (ADR-0049 § 1).
* The page's protection against injected script stays as it is. Nothing inline, no new origin for
  script but Plaid's one file.
* A deployment that does not use Plaid names Plaid nowhere. Self-hosting without a feed provider is
  a promise (`BKP-03`, `NFR-11`, ADR-0004), and a policy that allows a provider nobody configured is surface
  for nothing.
* The REST service and the CDN in front of `/app/` send the same headers
  ([ADR-0055](0055-on-gcp-the-web-client-is-served-from-a-cdn.md) § 2).

## Considered Options

* Allow Plaid Link's one script, its frame and the configured environment's API, only where the
  deployment's provider is Plaid
* Adopt Plaid's example policy
* Open Link in a new window, at a page CFOKit serves under a looser policy
* Keep the policy as it is, and connect banks only from an agent or by hand

## Decision Outcome

Chosen option: **allow Plaid Link's one script, its frame and the configured environment's API,
only where the deployment's provider is Plaid.** It is the least the screen needs, and it changes
nothing for any other deployment.

### 1. What is added, and when

When `FEED_PROVIDER` is `plaid`, every response under `/app/` adds to the policy of ADR-0049 § 6:

* `script-src 'self' https://cdn.plaid.com/link/v2/stable/link-initialize.js`, the one file, by its
  full path.
* `frame-src https://cdn.plaid.com`, the screen itself.
* The API of the deployment's `PLAID_ENV` in `connect-src`: `https://sandbox.plaid.com` or
  `https://production.plaid.com`, from the same table the server's own client reads.

Nothing else changes: no `'unsafe-inline'`, no nonce, no `style-src`, and `default-src` stays
`'self'`. With any other provider, or none, the policy is exactly ADR-0049's.

### 2. The page loads Link only when it is about to open it

The connect-bank page asks the server for a link token, which also says which provider the
deployment runs. Only for Plaid does it add Link's script tag, and only then, so no other page and
no other deployment ever fetches anything from Plaid. What Link hands back on success, the public
token, the institution's name and each account's id, name, mask and type, is what the replay's
stand-in hands back today, so the rest of the page is unchanged.

### 3. One source for both serving paths

`security_headers()` builds the policy for both, as before. On GCP one variable, `plaid_environment`,
both gives the REST service `FEED_PROVIDER=plaid` and adds the same three entries to the CDN's
headers; empty, the default, it does neither, so the CDN names no Plaid address. A test resolves the
CDN's header for each value and requires it to equal what the REST service sends.

### Consequences

* Good, because a person can connect a real bank from the web client, which is what `BKP-01` needs
  a person to do once.
* Good, because the policy names one script by its full path, so a second file on Plaid's host is
  not allowed by this.
* Good, because a deployment without Plaid is exactly as it was.
* Bad, because the page now trusts what Plaid serves at that path. That is what Plaid's model is,
  and the alternative is a CFOKit that asks for bank credentials itself.
* Bad, because Plaid's documentation shows inline script and style. If Link needs either, it will
  fail here rather than load, and this record must be revisited with a nonce, not with
  `'unsafe-inline'`.

### Confirmation

`tests/test_web_client_serving.py` asserts the three entries appear when the provider is Plaid, and
that no Plaid address, `script-src` or `frame-src` appears otherwise. `tests/test_gcp_infrastructure.py`
asserts the CDN's policy equals the REST service's with no feed, with Plaid's sandbox and with its
production environment. The web client's tests assert the page
adds Link's script only for Plaid, and hands what Link returns to the same connect request the replay
uses. Whether Link opens under this policy in a browser is checked by hand, in Plaid's sandbox,
before a deployment first sets `FEED_PROVIDER=plaid`.

## Pros and Cons of the Options

### Allow Plaid Link's one script, its frame and the configured environment's API, only for Plaid

* Good, because it is the smallest policy that lets Link run.
* Good, because it is configuration-driven, like the agent's origin.
* Bad, because it relies on Link working without inline script or style, which only a browser can
  confirm.

### Adopt Plaid's example policy

* Good, because Plaid documents it.
* Bad, because `'unsafe-inline'` for scripts removes most of what the policy protects against, on
  every page of the client, not only the connect page.
* Bad, because `default-src https://cdn.plaid.com/` lets any kind of resource come from Plaid's host.

### Open Link in a new window, at a page CFOKit serves under a looser policy

* Good, because the client's own pages keep ADR-0049's policy unchanged.
* Bad, because it is a second page with its own policy, its own route and a hand-off between
  windows, which ADR-0049 § 4 keeps out of the client.
* Bad, because pop-ups are blocked on phones more often than not.

### Keep the policy as it is

* Good, because nothing changes.
* Bad, because the web client can never connect a real bank, and `BKP-01` then depends on an agent
  or an operator for the one step only the account's owner can take.

## More Information

**Reversal cost.** Low. Removing the entries removes the screen, and nothing stored depends on how a
connection was made.

Related: ADR-0049 § 6 (the policy this extends), ADR-0055 § 2 (one set of headers in two serving
paths), ADR-0062 (the feed and its providers), ADR-0075 (the agent's origin, the precedent for an
origin added by configuration).

## Revisit when

* Link fails to load in Plaid's sandbox under this policy.
* Plaid moves Link's script, or requires a second one.
* A second feed provider with its own screen is added.
