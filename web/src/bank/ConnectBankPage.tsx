import { useEffect, useState } from "react";
import { useNavigate } from "@tanstack/react-router";
import { ApiError, useApi } from "../api";
import { ActionBar, Button, Card, Notice, Select, TextLink } from "../components";
import { useCompanyName } from "../questions/QuestionsPage";
import { PersonFrame } from "../settings/PersonFrame";
import { useStarted } from "../start/state";
import { openPlaidLink } from "./plaidLink";

/** One account in the company's chart, as `GET /entities/{entity_id}/accounts` lists it. */
export interface LedgerAccount {
  account_id: string;
  code: string;
  name: string;
  account_type: string;
  parent_code?: string | null;
}

/** One account the linking screen reported, as Plaid Link's `onSuccess` metadata gives it. */
export interface LinkedAccount {
  id: string;
  name: string;
  mask: string | null;
  subtype: string | null;
}

/** What the linking screen reports when the person finishes it. */
export interface Linked {
  public_token: string;
  institution_name: string;
  accounts: LinkedAccount[];
}

/** `POST …/feed-connections/link-token`'s answer. `stand_in` comes only with the replay. */
export interface LinkToken {
  link_token: string;
  expires_at: string;
  provider: string;
  stand_in?: Linked;
}

const BANK_SCREEN_FAILED =
  "Your bank's sign-in screen didn't open, so nothing was connected. Try again in a moment.";
const UNKNOWN_PROVIDER =
  "This CFOKit connects to banks in a way this page doesn't know, so nothing was connected.";

/** The choice that leaves a bank account out: never booked, and connectable later. */
export const LEAVE_OUT = "";

type Screen =
  | { at: "intro" }
  | { at: "starting" }
  | { at: "unavailable"; message: string }
  | { at: "choose"; linked: Linked }
  | { at: "connected"; linked: Linked; count: number }
  | { at: "duplicate"; linked: Linked };

/** A bank account's activity can land only where money is held or owed. */
export function landingAccounts(chart: LedgerAccount[]): LedgerAccount[] {
  return chart.filter((a) => a.account_type === "asset" || a.account_type === "liability");
}

/** "checking" reads as "Checking", "credit card" as "Credit card". */
export function kind(subtype: string | null): string {
  if (subtype === null || subtype === "") return "Account";
  return subtype.charAt(0).toUpperCase() + subtype.slice(1);
}

function accounts(count: number): string {
  return count === 1 ? "1 account" : `${count} accounts`;
}

/**
 * Connecting a company's bank (`BKP-01`, ADR-0062 § 3). The page names the company before the
 * person goes to their bank, then has them choose where each account the bank shared lands. Only
 * a person may connect; the server refuses anyone else before a link exists.
 *
 * With the replay provider, the stand-in the server hands over replaces the bank's own screen and
 * completes at once (ADR-0062 § 2). With Plaid, its screen loads from Plaid's own address, which
 * the content policy allows only on a deployment that runs Plaid (ADR-0086). Closing it returns
 * the person to the start, with nothing connected.
 */
export function ConnectBankPage({ entityId }: { entityId: string }) {
  const api = useApi();
  const navigate = useNavigate();
  const started = useStarted();
  const company = useCompanyName(api, entityId, started.company);
  const [screen, setScreen] = useState<Screen>({ at: "intro" });
  const at = `/entities/${encodeURIComponent(entityId)}`;
  const books = () => void navigate({ to: "/companies/$entityId/chat", params: { entityId } });

  async function begin() {
    setScreen({ at: "starting" });
    try {
      const token = await api.post<LinkToken>(`${at}/feed-connections/link-token`, {});
      if (token.stand_in !== undefined) {
        setScreen({ at: "choose", linked: token.stand_in });
      } else if (token.provider === "plaid") {
        await openBank(token.link_token);
      } else {
        setScreen({ at: "unavailable", message: UNKNOWN_PROVIDER });
      }
    } catch (error) {
      setScreen({ at: "unavailable", message: refusal(error) });
    }
  }

  async function openBank(linkToken: string) {
    let linked: Linked | null;
    try {
      linked = await openPlaidLink(linkToken);
    } catch {
      setScreen({ at: "unavailable", message: BANK_SCREEN_FAILED });
      return;
    }
    setScreen(linked === null ? { at: "intro" } : { at: "choose", linked });
  }

  return (
    <PersonFrame company={company}>
      <div className="flex flex-col gap-6">
        {(screen.at === "intro" || screen.at === "starting" || screen.at === "unavailable") && (
          <Intro
            company={company}
            starting={screen.at === "starting"}
            unavailable={screen.at === "unavailable" ? screen.message : undefined}
            onBegin={() => void begin()}
          />
        )}
        {screen.at === "choose" && (
          <Choose
            entityId={entityId}
            linked={screen.linked}
            onCancel={() => setScreen({ at: "intro" })}
            onConnected={(count) => setScreen({ at: "connected", linked: screen.linked, count })}
            onDuplicate={() => setScreen({ at: "duplicate", linked: screen.linked })}
          />
        )}
        {screen.at === "connected" && (
          <>
            <h1 className="font-display text-display-compact text-ink tablet:text-display">
              Your bank is connected
            </h1>
            <Notice tone="success" label="Connected" announce>
              {accounts(screen.count)} from {screen.linked.institution_name} now bring transactions
              into {company === "" ? "this company" : company}.
            </Notice>
            <p className="max-w-reading-max text-body text-ink">
              The first sync has started. It brings in up to 2 years of history, then CFOKit checks
              once a day.
            </p>
            <p className="max-w-reading-max text-body text-ink">
              Your rules code what they can. Anything they can&apos;t waits for you in{" "}
              <TextLink href={`/app/companies/${encodeURIComponent(entityId)}/questions`}>
                Questions
              </TextLink>
              .
            </p>
            <ActionBar>
              <Button variant="primary" fullWidth className="tablet:w-auto" onClick={books}>
                Back to your books
              </Button>
              <Button
                fullWidth
                className="tablet:w-auto"
                onClick={() => setScreen({ at: "intro" })}
              >
                Connect another bank
              </Button>
            </ActionBar>
          </>
        )}
        {screen.at === "duplicate" && (
          <>
            <h1 className="font-display text-display-compact text-ink tablet:text-display">
              This account is already connected
            </h1>
            <Notice tone="warning" label="Already connected" announce>
              An account you chose at {screen.linked.institution_name} already brings transactions
              into this company. Connecting it again would bring every transaction in twice, so
              nothing was connected.
            </Notice>
            <p className="max-w-reading-max text-caption text-ink-muted">
              If the bank stopped sending transactions, the fix is to reconnect the existing link.
              That page comes later.
            </p>
            <ActionBar>
              <Button variant="primary" fullWidth className="tablet:w-auto" onClick={books}>
                Back to your books
              </Button>
            </ActionBar>
          </>
        )}
      </div>
    </PersonFrame>
  );
}

function refusal(error: unknown): string {
  if (error instanceof ApiError && error.code === "feed_unavailable") {
    return "This CFOKit doesn't connect to banks. Nothing was connected.";
  }
  if (error instanceof ApiError && error.code === "not_a_person") {
    return "Only a person can connect a bank, acting for themselves.";
  }
  const message = error instanceof Error ? error.message : String(error);
  return `${message}. Try again.`;
}

interface IntroProps {
  company: string;
  starting: boolean;
  unavailable: string | undefined;
  onBegin: () => void;
}

function Intro({ company, starting, unavailable, onBegin }: IntroProps) {
  const whose = company === "" ? "this company's" : `${company}'s`;
  return (
    <>
      <h1 className="font-display text-display-compact text-ink tablet:text-display">
        Connect a bank account
      </h1>
      <p className="max-w-reading-max text-body text-ink">
        Transactions from the accounts you choose go into {whose} books.
      </p>
      <Card title="How it works">
        <ol className="flex max-w-reading-max list-decimal flex-col gap-3 pl-6 text-body text-ink">
          <li>
            You sign in to your bank through Plaid. Your bank password goes to Plaid, never to
            CFOKit or Claude.
          </li>
          <li>You choose which accounts to bring in, and where each one lands in your books.</li>
          <li>
            CFOKit checks for new transactions once a day. Your rules code what they can; the rest
            wait for you.
          </li>
        </ol>
      </Card>
      <p className="max-w-reading-max text-caption text-ink-muted">
        Plaid is the service that connects CFOKit to your bank. You can disconnect at any time.
      </p>
      {unavailable !== undefined && (
        <Notice tone="danger" label="Can't connect a bank here yet" announce>
          {unavailable}
        </Notice>
      )}
      <ActionBar>
        <Button
          variant="primary"
          fullWidth
          className="tablet:w-auto"
          disabled={starting}
          onClick={onBegin}
        >
          Choose your bank
        </Button>
      </ActionBar>
    </>
  );
}

interface ChooseProps {
  entityId: string;
  linked: Linked;
  onCancel: () => void;
  onConnected: (count: number) => void;
  onDuplicate: () => void;
}

function Choose({ entityId, linked, onCancel, onConnected, onDuplicate }: ChooseProps) {
  const api = useApi();
  const at = `/entities/${encodeURIComponent(entityId)}`;
  const [chart, setChart] = useState<LedgerAccount[] | null>(null);
  const [unread, setUnread] = useState<string | null>(null);
  const [lands, setLands] = useState<Record<string, string>>({});
  const [connecting, setConnecting] = useState(false);
  const [refused, setRefused] = useState<string | null>(null);

  useEffect(() => {
    let current = true;
    api
      .get<{ accounts: LedgerAccount[] }>(`${at}/accounts`)
      .then((read) => {
        if (current) setChart(landingAccounts(read.accounts));
      })
      .catch((error: unknown) => {
        if (current) setUnread(error instanceof Error ? error.message : String(error));
      });
    return () => {
      current = false;
    };
  }, [api, at]);

  const chosen = linked.accounts.filter((a) => (lands[a.id] ?? LEAVE_OUT) !== LEAVE_OUT);
  const options = [
    ...(chart ?? []).map((a) => ({ value: a.account_id, label: `${a.code} ${a.name}` })),
    { value: LEAVE_OUT, label: "Don't bring in" },
  ];

  async function connect() {
    setConnecting(true);
    setRefused(null);
    try {
      await api.post(`${at}/feed-connections`, {
        public_token: linked.public_token,
        institution_name: linked.institution_name,
        accounts: chosen.map((a) => ({
          provider_account_id: a.id,
          mask: a.mask,
          account_id: lands[a.id],
        })),
      });
      onConnected(chosen.length);
    } catch (error) {
      if (error instanceof ApiError && error.code === "feed_already_connected") {
        onDuplicate();
        return;
      }
      setRefused(refusal(error));
      setConnecting(false);
    }
  }

  return (
    <>
      <h1 className="font-display text-display-compact text-ink tablet:text-display">
        Choose where each account lands
      </h1>
      <p className="max-w-reading-max text-body text-ink">
        {linked.institution_name} shared {accounts(linked.accounts.length)}. Only the ones you
        connect are brought in.
      </p>
      {unread !== null && (
        <Notice tone="danger" label="Couldn't read your accounts" announce>
          {unread}. Reload the page to try again.
        </Notice>
      )}
      {chart !== null && (
        <ul aria-label="Accounts at the bank" className="flex flex-col gap-4">
          {linked.accounts.map((account) => (
            <li key={account.id}>
              <div
                role="group"
                aria-labelledby={`bank-account-${account.id}`}
                className="flex flex-col gap-3 rounded-md border border-rule bg-surface p-4"
              >
                <p className="text-body text-ink">
                  <span id={`bank-account-${account.id}`} className="text-label">
                    {account.name}
                  </span>{" "}
                  <span className="text-ink-muted">
                    {kind(account.subtype)}
                    {account.mask === null ? "" : ` ••${account.mask}`}
                  </span>
                </p>
                <Select
                  label="Lands in"
                  options={options}
                  value={lands[account.id] ?? LEAVE_OUT}
                  onChange={(event) =>
                    setLands((was) => ({ ...was, [account.id]: event.target.value }))
                  }
                />
              </div>
            </li>
          ))}
        </ul>
      )}
      <p className="max-w-reading-max text-caption text-ink-muted">
        An account you don&apos;t bring in is never booked. You can connect it later.
      </p>
      {refused !== null && (
        <Notice tone="danger" label="Not connected" announce>
          {refused}
        </Notice>
      )}
      <ActionBar>
        <Button
          variant="primary"
          fullWidth
          className="tablet:w-auto"
          disabled={chosen.length === 0 || connecting}
          onClick={() => void connect()}
        >
          {chosen.length === 0 ? "Connect accounts" : `Connect ${accounts(chosen.length)}`}
        </Button>
        <Button fullWidth className="tablet:w-auto" disabled={connecting} onClick={onCancel}>
          Cancel
        </Button>
      </ActionBar>
    </>
  );
}
