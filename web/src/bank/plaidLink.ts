import type { Linked } from "./ConnectBankPage";

/**
 * Plaid Link, loaded from Plaid's own address and never bundled (ADR-0086). The script tag is
 * added only when a person is about to connect a bank on a deployment that runs Plaid, so no
 * other page and no other deployment ever fetches anything from Plaid.
 */
export const LINK_SCRIPT = "https://cdn.plaid.com/link/v2/stable/link-initialize.js";

/** The part of Plaid Link's `onSuccess` metadata this client reads. */
interface LinkMetadata {
  institution: { name: string; institution_id: string } | null;
  accounts: { id: string; name: string; mask: string | null; subtype: string | null }[];
}

interface LinkHandler {
  open(): void;
  destroy(): void;
}

interface PlaidGlobal {
  create(config: {
    token: string;
    onSuccess: (publicToken: string, metadata: LinkMetadata) => void;
    onExit: (error: unknown, metadata: unknown) => void;
  }): LinkHandler;
}

declare global {
  interface Window {
    Plaid?: PlaidGlobal;
  }
}

let loading: Promise<PlaidGlobal> | undefined;

function load(): Promise<PlaidGlobal> {
  if (window.Plaid !== undefined) return Promise.resolve(window.Plaid);
  loading ??= new Promise<PlaidGlobal>((resolve, reject) => {
    const script = document.createElement("script");
    script.src = LINK_SCRIPT;
    script.async = true;
    script.onload = () => {
      if (window.Plaid !== undefined) resolve(window.Plaid);
      else reject(new Error("Plaid Link did not load"));
    };
    script.onerror = () => {
      loading = undefined;
      script.remove();
      reject(new Error("Plaid Link did not load"));
    };
    document.head.appendChild(script);
  });
  return loading;
}

/** What Link's success hands back, in the shape the replay's stand-in already has. */
export function linkedFrom(publicToken: string, metadata: LinkMetadata): Linked {
  return {
    public_token: publicToken,
    institution_name: metadata.institution?.name ?? "Your bank",
    accounts: metadata.accounts.map((a) => ({
      id: a.id,
      name: a.name,
      mask: a.mask,
      subtype: a.subtype,
    })),
  };
}

/**
 * Open Plaid's screen with a link token. Resolves with what the person shared, or with null if
 * they closed the screen; rejects if Link could not load or reported an error.
 */
export async function openPlaidLink(linkToken: string): Promise<Linked | null> {
  const plaid = await load();
  return new Promise<Linked | null>((resolve, reject) => {
    const handler = plaid.create({
      token: linkToken,
      onSuccess: (publicToken, metadata) => {
        handler.destroy();
        resolve(linkedFrom(publicToken, metadata));
      },
      onExit: (error) => {
        handler.destroy();
        if (error === null || error === undefined) resolve(null);
        else reject(new Error("Plaid Link reported an error"));
      },
    });
    handler.open();
  });
}
