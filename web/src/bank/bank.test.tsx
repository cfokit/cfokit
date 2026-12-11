import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import axe from "axe-core";
import { StartedProvider } from "../start/state";
import { ConnectBankPage, kind, landingAccounts, type LedgerAccount } from "./ConnectBankPage";
import { LINK_SCRIPT } from "./plaidLink";

// The connect bank page (ADR-0062 § 3), with the API and the router stood in for. What the API
// returns is a stand-in: the stand-in link carries the replay's script of Plaid's documented
// accounts. What is asserted is what the page sends, and that it shows the screen the approved
// design gives each outcome.

const navigate = vi.fn();
vi.mock("@tanstack/react-router", () => ({ useNavigate: () => navigate }));
vi.mock("react-oidc-context", () => ({
  useAuth: () => ({
    user: { access_token: "a-token", profile: { name: "Dana Whitfield" } },
    settings: { authority: "https://issuer.test/realms/cfokit" },
    signoutRedirect: vi.fn(),
  }),
}));

const ENTITY = "e-1";

const COMPANY = {
  id: ENTITY,
  slug: "brightwater",
  name: "Brightwater Design Studio Demo",
  accounting_basis: "accrual",
  fiscal_year_end_month: 6,
  fiscal_year_end_day: 30,
  functional_currency: "USD",
  time_zone: "America/New_York",
};

const CHART: LedgerAccount[] = [
  { account_id: "a-bank", code: "1000", name: "Operating checking", account_type: "asset" },
  { account_id: "a-card", code: "2100", name: "Company card", account_type: "liability" },
  { account_id: "a-sales", code: "4000", name: "Sales", account_type: "income" },
];

const STAND_IN = {
  public_token: "public-replay-0001",
  institution_name: "Replay Bank (not a real bank)",
  accounts: [
    { id: "acct-replay-checking", name: "Replay Checking", mask: "0000", subtype: "checking" },
    { id: "acct-replay-card", name: "Replay Card", mask: "0001", subtype: "credit card" },
  ],
};

interface Sent {
  path: string;
  method: string;
  body: unknown;
}

let requests: Sent[];
let answers: Record<string, { status: number; body: unknown }>;

beforeEach(() => {
  navigate.mockReset();
  requests = [];
  answers = {
    [`/entities/${ENTITY}`]: { status: 200, body: COMPANY },
    "/accounts": { status: 200, body: { accounts: CHART } },
    "/link-token": {
      status: 200,
      body: {
        link_token: "link-replay-0001",
        expires_at: "2026-12-10T14:00:00+00:00",
        provider: "replay",
        stand_in: STAND_IN,
      },
    },
    "/feed-connections": { status: 201, body: { connection_id: "c-1" } },
  };
  vi.stubGlobal(
    "fetch",
    vi.fn((path: string, init?: RequestInit) => {
      requests.push({
        path,
        method: init?.method ?? "GET",
        body: typeof init?.body === "string" ? JSON.parse(init.body) : undefined,
      });
      const key = Object.keys(answers).find((suffix) => path.endsWith(suffix));
      const answer = key === undefined ? { status: 200, body: {} } : answers[key];
      return Promise.resolve(
        new Response(JSON.stringify(answer?.body ?? {}), { status: answer?.status ?? 200 }),
      );
    }),
  );
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

function page() {
  return render(
    <StartedProvider>
      <ConnectBankPage entityId={ENTITY} />
    </StartedProvider>,
  );
}

async function noViolations(container: HTMLElement) {
  const result = await axe.run(container, { rules: { "color-contrast": { enabled: false } } });
  expect(result.violations.map((violation) => violation.id)).toEqual([]);
}

async function toChoosing() {
  const view = page();
  fireEvent.click(await screen.findByRole("button", { name: "Choose your bank" }));
  await screen.findByRole("heading", { name: "Choose where each account lands" });
  await screen.findAllByLabelText("Lands in");
  return view;
}

function landIn(account: string, ledger: string) {
  const group = screen.getByRole("group", { name: account });
  fireEvent.change(within(group).getByLabelText("Lands in"), { target: { value: ledger } });
}

test("only money held or owed can receive a bank account's activity", () => {
  expect(landingAccounts(CHART).map((a) => a.code)).toEqual(["1000", "2100"]);
});

test("a bank's account kind reads in sentence case", () => {
  expect(kind("checking")).toBe("Checking");
  expect(kind("credit card")).toBe("Credit card");
  expect(kind(null)).toBe("Account");
});

test("the page names the company before the bank opens, and asks for no link until asked", async () => {
  const { container } = page();

  expect(
    await screen.findByText(
      "Transactions from the accounts you choose go into Brightwater Design Studio Demo's books.",
    ),
  ).toBeTruthy();
  expect(
    screen.getByText(/Your bank password goes to Plaid, never to CFOKit or Claude/),
  ).toBeTruthy();
  expect(requests.some((r) => r.path.endsWith("/link-token"))).toBe(false);
  await noViolations(container);
});

test("with the stand-in, the person chooses where each account lands, and nothing at first", async () => {
  const { container } = await toChoosing();

  expect(screen.getByText(/Replay Bank \(not a real bank\) shared 2 accounts/)).toBeTruthy();
  const choices = within(screen.getByRole("group", { name: "Replay Checking" }))
    .getAllByRole("option")
    .map((o) => o.textContent);
  expect(choices).toEqual(["1000 Operating checking", "2100 Company card", "Don't bring in"]);
  const connect = screen.getByRole("button", { name: "Connect accounts" }) as HTMLButtonElement;
  expect(connect.disabled).toBe(true);
  await noViolations(container);
});

test("connecting sends only the accounts brought in, each with its mask and landing account", async () => {
  await toChoosing();
  landIn("Replay Card", "a-card");

  fireEvent.click(screen.getByRole("button", { name: "Connect 1 account" }));

  await screen.findByRole("heading", { name: "Your bank is connected" });
  const sent = requests.find((r) => r.method === "POST" && r.path.endsWith("/feed-connections"));
  expect(sent?.path).toBe(`/entities/${ENTITY}/feed-connections`);
  expect(sent?.body).toEqual({
    public_token: "public-replay-0001",
    institution_name: "Replay Bank (not a real bank)",
    accounts: [{ provider_account_id: "acct-replay-card", mask: "0001", account_id: "a-card" }],
  });
  expect(
    await screen.findByText(
      /1 account from Replay Bank \(not a real bank\) now bring transactions into Brightwater/,
    ),
  ).toBeTruthy();
});

test("an account already connected is refused, and the page says nothing was connected", async () => {
  answers["/feed-connections"] = {
    status: 409,
    body: { code: "feed_already_connected", message: "this company already reaches this account" },
  };
  await toChoosing();
  landIn("Replay Checking", "a-bank");

  fireEvent.click(screen.getByRole("button", { name: "Connect 1 account" }));

  await screen.findByRole("heading", { name: "This account is already connected" });
  expect(await screen.findByText(/so nothing was connected/)).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Back to your books" }));
  expect(navigate).toHaveBeenCalledWith({
    to: "/companies/$entityId/chat",
    params: { entityId: ENTITY },
  });
});

const PLAID_TOKEN = {
  status: 200,
  body: {
    link_token: "link-sandbox-1",
    expires_at: "2026-12-10T14:00:00+00:00",
    provider: "plaid",
  },
};

interface FakeLink {
  token: string;
  onSuccess: (publicToken: string, metadata: unknown) => void;
  onExit: (error: unknown, metadata: unknown) => void;
}

/** Plaid's global as Plaid documents it, recording what the page asks of it. */
function fakePlaid() {
  const opened: FakeLink[] = [];
  const plaid = {
    create: (config: FakeLink) => ({
      open: () => opened.push(config),
      destroy: vi.fn(),
    }),
  };
  return { plaid, opened };
}

function linkScripts(): HTMLScriptElement[] {
  return Array.from(document.querySelectorAll<HTMLScriptElement>("script")).filter(
    (s) => s.src === LINK_SCRIPT,
  );
}

afterEach(() => {
  delete window.Plaid;
  linkScripts().forEach((s) => s.remove());
});

test("with the replay, nothing is fetched from Plaid", async () => {
  page();

  fireEvent.click(await screen.findByRole("button", { name: "Choose your bank" }));

  expect(await screen.findByText("Replay Checking")).toBeTruthy();
  expect(linkScripts()).toHaveLength(0);
});

test("with Plaid, the page loads Link from Plaid's address and connects what it shares", async () => {
  answers["/link-token"] = PLAID_TOKEN;
  const { plaid, opened } = fakePlaid();
  page();

  fireEvent.click(await screen.findByRole("button", { name: "Choose your bank" }));

  await waitFor(() => expect(linkScripts()).toHaveLength(1));
  expect(LINK_SCRIPT).toBe("https://cdn.plaid.com/link/v2/stable/link-initialize.js");
  window.Plaid = plaid;
  linkScripts()[0]?.dispatchEvent(new Event("load"));

  await waitFor(() => expect(opened).toHaveLength(1));
  expect(opened[0]?.token).toBe("link-sandbox-1");
  opened[0]?.onSuccess("public-sandbox-1", {
    institution: { name: "First Platypus Bank", institution_id: "ins_109508" },
    accounts: [{ id: "plaid-checking", name: "Plaid Checking", mask: "0000", subtype: "checking" }],
  });

  const row = await screen.findByRole("group", { name: /Plaid Checking/ });
  fireEvent.change(within(row).getByLabelText("Lands in"), { target: { value: "a-bank" } });
  fireEvent.click(screen.getByRole("button", { name: "Connect 1 account" }));

  await waitFor(() =>
    expect(requests.find((r) => r.path.endsWith("/feed-connections"))?.body).toEqual({
      public_token: "public-sandbox-1",
      institution_name: "First Platypus Bank",
      accounts: [{ provider_account_id: "plaid-checking", mask: "0000", account_id: "a-bank" }],
    }),
  );
});

test("closing Plaid's screen goes back to the start and connects nothing", async () => {
  answers["/link-token"] = PLAID_TOKEN;
  const { plaid, opened } = fakePlaid();
  window.Plaid = plaid;
  page();

  fireEvent.click(await screen.findByRole("button", { name: "Choose your bank" }));
  await waitFor(() => expect(opened).toHaveLength(1));
  opened[0]?.onExit(null, {});

  expect(await screen.findByRole("button", { name: "Choose your bank" })).toBeTruthy();
  expect(requests.some((r) => r.path.endsWith("/feed-connections"))).toBe(false);
});

test("if Plaid's screen fails, the page says so and connects nothing", async () => {
  answers["/link-token"] = PLAID_TOKEN;
  const { plaid, opened } = fakePlaid();
  window.Plaid = plaid;
  page();

  fireEvent.click(await screen.findByRole("button", { name: "Choose your bank" }));
  await waitFor(() => expect(opened).toHaveLength(1));
  opened[0]?.onExit({ error_code: "INTERNAL_SERVER_ERROR" }, {});

  expect(
    await screen.findByText(/sign-in screen didn't open, so nothing was connected/),
  ).toBeTruthy();
  expect(requests.some((r) => r.path.endsWith("/feed-connections"))).toBe(false);
});

test("a deployment that connects no bank says so", async () => {
  answers["/link-token"] = {
    status: 501,
    body: { code: "feed_unavailable", message: "this deployment connects no bank" },
  };
  page();

  fireEvent.click(await screen.findByRole("button", { name: "Choose your bank" }));

  await waitFor(() =>
    expect(
      screen.getByText("This CFOKit doesn't connect to banks. Nothing was connected."),
    ).toBeTruthy(),
  );
});
