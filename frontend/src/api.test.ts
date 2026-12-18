import { afterEach, describe, expect, it, vi } from "vitest";
import { ApiError, api } from "./api";

function jsonResponse(body: unknown, init: { ok?: boolean; status?: number; statusText?: string } = {}) {
  return {
    ok: init.ok ?? true,
    status: init.status ?? 200,
    statusText: init.statusText ?? "OK",
    json: async () => body,
  };
}

describe("api client", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("builds query strings and skips empty filters", async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse({ items: [], total: 0, limit: 25, offset: 0 }));
    vi.stubGlobal("fetch", fetchMock);

    await api.traces({ limit: 25, offset: 0, model: "", status: "error", q: "cache" });

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe("/api/traces?limit=25&offset=0&status=error&q=cache");
    expect(init.headers["Content-Type"]).toBe("application/json");
  });

  it("serializes JSON bodies for POST requests", async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse({ id: "evx_1" }));
    vi.stubGlobal("fetch", fetchMock);

    await api.createEvalRun({ dataset_id: "evd_1", provider_id: "prov_1", model: "m", judge_mode: "heuristic" });

    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe("/api/eval-runs");
    expect(init.method).toBe("POST");
    expect(JSON.parse(init.body)).toEqual({
      dataset_id: "evd_1",
      provider_id: "prov_1",
      model: "m",
      judge_mode: "heuristic",
    });
  });

  it("surfaces API error details with status codes", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(jsonResponse({ detail: "Provider 'mock-lab' already exists" }, { ok: false, status: 409, statusText: "Conflict" })),
    );

    const error = await api.createKey("dup").catch((caught: unknown) => caught);
    expect(error).toBeInstanceOf(ApiError);
    expect((error as ApiError).message).toBe("Provider 'mock-lab' already exists");
    expect((error as ApiError).status).toBe(409);
  });

  it("falls back to status text when the error body is not JSON", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({
        ok: false,
        status: 500,
        statusText: "Internal Server Error",
        json: async () => {
          throw new SyntaxError("not json");
        },
      }),
    );

    await expect(api.system()).rejects.toMatchObject({ message: "500 Internal Server Error", status: 500 });
  });

  it("reports unreachable backends clearly", async () => {
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new TypeError("fetch failed")));

    await expect(api.providers()).rejects.toThrow("Cannot reach the ModelGuard API at /api/providers");
  });
});
