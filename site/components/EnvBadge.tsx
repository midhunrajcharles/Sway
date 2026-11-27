/** Status pills: show whether the web is live and whether PayPal is in sandbox mode. */
export const PAYPAL_ENV = process.env.NEXT_PUBLIC_PAYPAL_ENV ?? "sandbox";

export function EnvBadge({ className, webId }: { className?: string; webId?: string }) {
  const live = webId === "live";
  return (
    <span className={`sw-env-row${className ? ` ${className}` : ""}`}>
      <span className="sw-env" data-tone={live ? "live" : "warn"} title={live ? "Searching the real web via SerpAPI." : "The agent is reading the sandbox's planted pages, not the real web."}>
        <span className="sw-env-dot" aria-hidden="true" />
        {live ? "Live web" : "Sandbox web"}
      </span>
      {PAYPAL_ENV !== "live" && (
        <span className="sw-env sw-env-muted" title="PayPal is in sandbox mode. No real money moves.">
          PayPal test
        </span>
      )}
    </span>
  );
}
