---
status: "accepted"
kind: "requirement-driven"
date: 2026-12-03
decision-makers: [Geoff]
---

# ADR-0085: CFOKit's agent signs in to the Claude API with its Google identity, kept in a file by a sidecar

**Requirements served:** `SOC2-21`, `NFR-05`.

## Context and Problem Statement

CFOKit's agent calls the Claude API for every turn ([ADR-0075](0075-cfokit-s-agent-is-an-async-component-built-on-pydantic-ai.md)).
Its credential has been an API key, held in the `anthropic-api-key` secret and given to the agent
as `ANTHROPIC_API_KEY`. `SOC2-21` asks that a programmatic credential have a defined lifecycle:
issuance, scope, expiry, rotation and revocation.

A Claude API key does not meet that by itself:

* **A key is made only in the Claude Console,** by a person, and its expiry is fixed when it is
  made. The Admin API lists, renames and disables keys; it cannot make one. So rotation is a person
  making a key, populating the secret and disabling the old one, on a date set months earlier.
* **A key that never expires is the alternative,** and it is a secret that works for whoever holds
  it until someone notices.

The Claude API also accepts **workload identity federation**: a workload presents an identity token
from an issuer it already trusts, a federation rule in the Console matches the token's claims, and
the API returns a short-lived access token for a Console service account. For Google Cloud the
issuer is `https://accounts.google.com`, the token's audience is `https://api.anthropic.com`, and
the rule matches the service account's numeric id (`sub`) and its email. The Anthropic Python SDK
does the exchange itself when it is given the rule, the organization and a file holding the
identity token, and reads that file again at every exchange.

On Cloud Run, a service account's identity token comes from the metadata server and lasts about an
hour. Two constraints bear on who fetches it:

* **ADR-0004 forbids cloud metadata lookups in application code.** Configuration is environment
  variables only, so the agent runs unchanged on any host.
* **Cloud Run runs sidecars.** A service may have several containers sharing an in-memory volume;
  only one takes requests, and a container can be started only after another's startup probe
  passes. Under request-based billing a sidecar has CPU only while a request is in flight or the
  instance is starting, and an idle instance is kept for up to fifteen minutes.

## Decision Drivers

* No long-lived inference credential exists to expire, leak or be rotated by hand (`SOC2-21`).
* The agent's own configuration stays environment variables only, the same on every host (ADR-0004).
* A self-hoster can still give the agent an API key, which is all most hosts can do.
* No token value reaches a log (`NFR-05`).
* No new runtime dependency.

## Considered Options

* Federation with the service account's Google identity, its token kept in a file by a sidecar
* Federation, with the agent asking the metadata server for the token itself
* An API key, rotated by hand before it expires
* Claude through Google Cloud's Vertex AI, authenticated as the service account

## Decision Outcome

Chosen option: "Federation with the service account's Google identity, its token kept in a file by
a sidecar", because it removes the key without the agent ever reading cloud metadata.

> On Cloud Run, the agent signs in to the Claude API by federation. A sidecar from the same image
> writes its service account's identity token to an in-memory file and replaces it every ten
> minutes; the agent is given the file's path, the rule and the organization as environment
> variables, and the SDK exchanges the token. An API key remains the other way in, and the agent
> refuses to start with both.

1. **The agent accepts either credential and never both.** `ANTHROPIC_API_KEY`, or all of
   `ANTHROPIC_FEDERATION_RULE_ID`, `ANTHROPIC_ORGANIZATION_ID` and `ANTHROPIC_IDENTITY_TOKEN_FILE`,
   with `ANTHROPIC_WORKSPACE_ID` when the rule targets a workspace. Some of the federation variables
   without the rest, or a key with them, fails at start with `config_error`, because the SDK would
   otherwise prefer the key silently.
2. **The sidecar, not the agent, reads the metadata server** (`infra/gcp/identity_token.py`, the
   standard library only). It writes the first token before opening its probe port, so the agent,
   which starts only after that probe passes, never finds the file missing. It replaces the file
   whole, every ten minutes, and on a failed fetch keeps the last token and tries again in thirty
   seconds. It logs the kind of a failure, never the token.
3. **The deployment chooses.** `var.anthropic_federation` in `infra/gcp/` holds the rule's,
   organization's and optional workspace's ids, which are names, not secrets. Null keeps the agent
   on the `anthropic-api-key` secret and adds no sidecar.

### Consequences

* Good, because nothing in production is a Claude API credential that outlives an hour, and
  revoking the agent's access is disabling a rule or a service account.
* Good, because the agent's code and configuration are the same on every host; only the Cloud Run
  service knows where the token comes from.
* Bad, because the agent's service has a second container, billed while each instance runs, and the
  deploy has to name the container it rolls a new image into (`setup/deploy.sh`).
* Bad, because the token's freshness rests on timing: a ten-minute refresh, a fifteen-minute idle
  limit and an hour's lifetime leave a token at least half an hour from expiry when a request
  starts. A change to any of the three needs this re-checked.
* Neutral, because CI's evals keep their own key; moving them is a separate decision.

### Confirmation

`tests/test_agent_config.py` checks that the two credentials are exclusive and that the federation
variables come together; `tests/test_agent_inference.py` checks that federation gives the model a
client that signs in by workload identity and holds no key. That the agent reads no metadata is
enforced by review of `src/cfokit/agent/`, as ADR-0004 is. The sidecar and its wiring in
`infra/gcp/run.tf` are enforced by review only.

## Pros and Cons of the Options

### Federation with the service account's Google identity, its token kept in a file by a sidecar

* Good, because the SDK's own federation path is used as documented: a rule, an organization and
  a token file, all from the environment.
* Good, because the metadata lookup lives in deployment code, which is provider-specific by nature.
* Bad, because a sidecar is more moving parts than a key: a second container, a volume and a probe.

### Federation, with the agent asking the metadata server for the token itself

The SDK accepts a callable that supplies the identity token, so the agent could fetch it in-process
and skip the sidecar.

* Good, because it is one container and a few lines of code.
* Bad, because it is a cloud metadata lookup in application code, which ADR-0004 rejects: invisible
  coupling to one provider, failing on every other host.

### An API key, rotated by hand before it expires

* Good, because it is what runs today and needs nothing new.
* Bad, because rotation is a person's job on a date fixed at creation, and the key is a standing
  secret until then. It does not give `SOC2-21` a lifecycle; it gives it a calendar reminder.

### Claude through Google Cloud's Vertex AI, authenticated as the service account

* Good, because the service account authenticates natively, with no token exchange at all.
* Bad, because it is a second provider path in the agent, with its own endpoint, model names and
  billing through Google, and features may reach it on another schedule than the Claude API's.
* Bad, because a self-hoster on any other host could not use it, so the key path stays anyway.

## More Information

**Follow-on obligations.** The Console holds the federation rule, its issuer and the service
account it targets; they are configured by a person, not by OpenTofu. Once the agent runs on
federation, the old key is disabled in the Console and the `anthropic-api-key` secret is no longer
read by the agent.

**Reversal cost.** Low. Setting `anthropic_federation` back to null and populating the secret
returns the agent to a key.

Platform documentation: Claude API workload identity federation with Google Cloud; Cloud Run
multi-container services, container startup order and in-memory volumes.

## Revisit when

* Cloud Run's idle-instance limit, or Google's identity token lifetime, changes so that a token can
  be within ten minutes of expiry when a request starts.
* The agent runs somewhere other than Cloud Run that issues identity tokens, which would need its
  own way to keep the file.
* CI's evals move off their key, which may want the same shape with GitHub's identity.
