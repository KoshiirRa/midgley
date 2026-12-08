/**
 * Cloudflare Workers Static Assets Host with WeatherNext ToU Geo-Blocking
 * (workers/static_site_worker.ts)
 *
 * Serves Midgley's static dashboard and static JSON APIs from ./docs while
 * enforcing GDM Real-Time Weather Forecasting Experimental Data Terms of Use
 * Section 1(c) & Section 4(b) Restricted Countries restrictions at the edge.
 */

export interface StaticSiteEnv {
  ASSETS: {
    fetch(request: Request): Promise<Response>;
  };
}

/**
 * ISO 3166-1 alpha-2 country codes listed as Restricted Countries in Section 1(c)
 * of the GDM Real-Time Weather Forecasting Experimental Data Terms of Use:
 * Japan (JP), South Korea (KR), Indonesia (ID), Cuba (CU), Iran (IR), North Korea (KP).
 */
export const RESTRICTED_COUNTRIES: ReadonlySet<string> = new Set([
  "JP",
  "KR",
  "ID",
  "CU",
  "IR",
  "KP",
]);

/**
 * ISO 3166-2 Ukraine region codes corresponding to Crimea (43), Sevastopol (40),
 * Donetsk (14), and Luhansk (09) listed in Section 1(c).
 */
export const RESTRICTED_UA_REGION_CODES: ReadonlySet<string> = new Set([
  "43",
  "40",
  "14",
  "09",
]);

export function isRestrictedLocation(
  country?: string | null,
  regionCode?: string | null
): boolean {
  const cc = (country || "").trim().toUpperCase();
  if (!cc) return false;
  if (RESTRICTED_COUNTRIES.has(cc)) return true;
  if (cc === "UA") {
    const rc = (regionCode || "").trim().toUpperCase();
    if (RESTRICTED_UA_REGION_CODES.has(rc)) return true;
  }
  return false;
}

export default {
  async fetch(request: Request, env: StaticSiteEnv): Promise<Response> {
    const cf = (request as Request & { cf?: { country?: string; regionCode?: string } }).cf;
    const country = cf?.country ?? request.headers.get("CF-IPCountry");
    const regionCode = cf?.regionCode ?? null;

    if (isRestrictedLocation(country, regionCode)) {
      const url = new URL(request.url);
      const wantsJson =
        url.pathname.startsWith("/api/") ||
        (request.headers.get("Accept") || "").includes("application/json");

      if (wantsJson) {
        return new Response(
          JSON.stringify({
            error: "Unavailable For Legal Reasons",
            status: 451,
            detail:
              "Access to Midgley forecasts is not available in this jurisdiction under upstream experimental meteorological data licensing terms.",
          }),
          {
            status: 451,
            headers: {
              "Content-Type": "application/json; charset=utf-8",
              "Cache-Control": "no-store",
            },
          }
        );
      }

      const html = `<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>451 Unavailable For Legal Reasons — Midgley</title>
  <style>
    body { font-family: system-ui, -apple-system, sans-serif; background: #0f172a; color: #e2e8f0; display: flex; align-items: center; justify-content: center; min-height: 100vh; margin: 0; padding: 1.5rem; }
    main { max-width: 36rem; background: #1e293b; border: 1px solid #334155; border-radius: 1rem; padding: 2rem; }
    h1 { margin-top: 0; font-size: 1.35rem; color: #f8fafc; }
    p { line-height: 1.6; color: #cbd5e1; }
  </style>
</head>
<body>
  <main>
    <h1>451 — Unavailable For Legal Reasons</h1>
    <p>Midgley's U.S. gasoline price forecasting dashboard is not available in your jurisdiction due to territorial licensing restrictions on upstream experimental weather forecast data.</p>
  </main>
</body>
</html>`;

      return new Response(html, {
        status: 451,
        headers: {
          "Content-Type": "text/html; charset=utf-8",
          "Cache-Control": "no-store",
        },
      });
    }

    const assetResponse = await env.ASSETS.fetch(request);
    const headers = new Headers(assetResponse.headers);
    headers.set("X-Content-Type-Options", "nosniff");
    headers.set("Referrer-Policy", "strict-origin-when-cross-origin");

    return new Response(assetResponse.body, {
      status: assetResponse.status,
      statusText: assetResponse.statusText,
      headers,
    });
  },
};
