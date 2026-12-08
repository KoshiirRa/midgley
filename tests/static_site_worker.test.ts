import { describe, expect, it } from "vitest";
import worker, { isRestrictedLocation, RESTRICTED_COUNTRIES } from "../workers/static_site_worker";

function makeRequest(url: string, country?: string, regionCode?: string, accept?: string): Request {
  const headers = new Headers();
  if (accept) headers.set("Accept", accept);
  const req = new Request(url, { headers });
  if (country !== undefined || regionCode !== undefined) {
    Object.defineProperty(req, "cf", {
      value: { country, regionCode },
      configurable: true,
    });
  }
  return req;
}

const mockEnv = {
  ASSETS: {
    async fetch(req: Request): Promise<Response> {
      const url = new URL(req.url);
      return new Response(`asset:${url.pathname}`, {
        status: 200,
        headers: { "Content-Type": "text/html; charset=utf-8" },
      });
    },
  },
};

describe("static_site_worker WeatherNext ToU geo-blocking", () => {
  it("blocks every Restricted Country with HTTP 451", async () => {
    for (const cc of RESTRICTED_COUNTRIES) {
      const res = await worker.fetch(makeRequest("https://midgley.example/", cc), mockEnv);
      expect(res.status).toBe(451);
      expect(res.headers.get("Cache-Control")).toBe("no-store");
      const body = await res.text();
      expect(body).toContain("451");
    }
  });

  it("returns JSON HTTP 451 on /api/ paths for Restricted Countries", async () => {
    const res = await worker.fetch(
      makeRequest("https://midgley.example/api/v1/forecast.json", "JP"),
      mockEnv
    );
    expect(res.status).toBe(451);
    expect(res.headers.get("Content-Type")).toContain("application/json");
    const payload = (await res.json()) as { status: number; error: string };
    expect(payload.status).toBe(451);
    expect(payload.error).toBe("Unavailable For Legal Reasons");
  });

  it("blocks sanctioned UA region codes but allows non-sanctioned UA regions", () => {
    expect(isRestrictedLocation("UA", "43")).toBe(true);
    expect(isRestrictedLocation("UA", "14")).toBe(true);
    expect(isRestrictedLocation("UA", "09")).toBe(true);
    expect(isRestrictedLocation("UA", "30")).toBe(false);
  });

  it("serves static assets with security headers for allowed jurisdictions", async () => {
    for (const cc of ["US", "CA", "GB", "DE"]) {
      const res = await worker.fetch(makeRequest("https://midgley.example/index.html", cc), mockEnv);
      expect(res.status).toBe(200);
      expect(res.headers.get("X-Content-Type-Options")).toBe("nosniff");
      expect(res.headers.get("Referrer-Policy")).toBe("strict-origin-when-cross-origin");
      expect(await res.text()).toBe("asset:/index.html");
    }
  });
});
