// @vitest-environment node
import { afterEach, expect, it, vi } from "vitest";
import { publicOrigin } from "@/lib/server/origin";

afterEach(() => vi.unstubAllEnvs());

it("is the origin that AuthKit returns to", () => {
  vi.stubEnv("NEXT_PUBLIC_WORKOS_REDIRECT_URI", "https://forg.example/callback");
  expect(publicOrigin()).toBe("https://forg.example");
});

it("is unknown without that setting", () => {
  vi.stubEnv("NEXT_PUBLIC_WORKOS_REDIRECT_URI", "");
  expect(publicOrigin()).toBeUndefined();
});
