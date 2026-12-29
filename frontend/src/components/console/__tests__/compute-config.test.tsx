/**
 * U-19 — per-agent compute selection UI.
 *
 * Covers the ROADMAP acceptance: `compute_config` is editable from the module
 * config editor — provider (local Ollama / hosted Claude), endpoint, per-tier
 * models, per-verb tier overrides — and the PATCH carries exactly the composed
 * config (the host reloads the registry, so this payload IS the provider
 * switch). Keys the control doesn't own must survive a save untouched.
 */
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Mock } from "vitest";
import MaestroConsole from "../MaestroConsole";
import * as api from "@/lib/api";
import type { ModuleDetail, ModuleSummary } from "@/lib/types";

vi.mock("@/lib/useMaestroEvents", () => ({ useMaestroEvents: vi.fn() }));

vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return {
    ...actual,
    listModules: vi.fn(),
    getModule: vi.fn(),
    getModuleMemory: vi.fn(),
    listEvents: vi.fn(),
    patchModule: vi.fn(),
  };
});

const listModules = api.listModules as Mock;
const getModule = api.getModule as Mock;
const getModuleMemory = api.getModuleMemory as Mock;
const listEvents = api.listEvents as Mock;
const patchModule = api.patchModule as Mock;

function summaryWith(compute: Record<string, unknown> | null): ModuleSummary {
  return {
    id: 7,
    name: "news-digest",
    composer_name: "Chopin",
    engine_adapter: "windmill",
    engine_workspace: null,
    runnable_ref: "f/ironman/news",
    apply_zone: "yellow",
    agent_loaded: true,
    pending_proposals: 0, pending_proposal_id: null,
    status: "yellow",
    compute,
    created_at: null,
    updated_at: null,
    archived_at: null,
  };
}

function detailWith(compute: Record<string, unknown> | null): ModuleDetail {
  return { ...summaryWith(compute), recent_events: [], recent_proposals: [] };
}

beforeEach(() => {
  for (const m of [listModules, getModule, getModuleMemory, listEvents, patchModule]) m.mockReset();
  getModuleMemory.mockResolvedValue([]);
  listEvents.mockResolvedValue([]);
});

afterEach(() => {
  cleanup();
});

async function openConfig(compute: Record<string, unknown> | null) {
  listModules.mockResolvedValue([summaryWith(compute)]);
  getModule.mockResolvedValue(detailWith(compute));
  patchModule.mockResolvedValue(summaryWith(compute));
  render(<MaestroConsole />);
  fireEvent.click(await screen.findByText("news-digest"));
  await screen.findByText("Converse with Chopin");
  fireEvent.click(screen.getByText("Configure"));
  await screen.findByText("Module configuration");
}

function save() {
  fireEvent.click(screen.getByText("Save changes"));
}

async function patchedComputeConfig(): Promise<Record<string, unknown>> {
  await waitFor(() => expect(patchModule).toHaveBeenCalledTimes(1));
  const body = patchModule.mock.calls[0][1] as { compute_config?: Record<string, unknown> };
  expect(body.compute_config).toBeDefined();
  return body.compute_config!;
}

describe("provider selection", () => {
  it("switching to hosted Claude PATCHes provider anthropic", async () => {
    await openConfig({});
    fireEvent.click(screen.getByLabelText("Use hosted claude"));
    save();
    expect(await patchedComputeConfig()).toEqual({ provider: "anthropic" });
    expect(patchModule).toHaveBeenCalledWith(7, { compute_config: { provider: "anthropic" } });
  });

  it("switching a hosted module back to Ollama writes provider ollama explicitly", async () => {
    await openConfig({ provider: "anthropic" });
    fireEvent.click(screen.getByLabelText("Use local ollama"));
    save();
    expect(await patchedComputeConfig()).toEqual({ provider: "ollama" });
  });

  it("the stored 'claude' alias prefills as hosted and survives an unrelated edit verbatim", async () => {
    await openConfig({ provider: "claude" });
    // Hosted is selected, so the Ollama endpoint field is hidden.
    expect(screen.queryByLabelText("Ollama endpoint")).not.toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Strong tier model"), { target: { value: "claude-x" } });
    save();
    // The alias spelling is preserved — an untouched provider is not a change.
    expect(await patchedComputeConfig()).toEqual({ provider: "claude", strong_model: "claude-x" });
  });
});

describe("endpoint and tier models", () => {
  it("endpoint + per-tier models compose into the config", async () => {
    await openConfig({});
    fireEvent.change(screen.getByLabelText("Ollama endpoint"), { target: { value: "http://gpu-box:11434" } });
    fireEvent.change(screen.getByLabelText("Cheap tier model"), { target: { value: "tiny" } });
    fireEvent.change(screen.getByLabelText("Strong tier model"), { target: { value: "coder-32b" } });
    save();
    expect(await patchedComputeConfig()).toEqual({
      endpoint: "http://gpu-box:11434",
      cheap_model: "tiny",
      strong_model: "coder-32b",
    });
  });

  it("blanking a model reverts it to the provider default (key dropped)", async () => {
    await openConfig({ cheap_model: "tiny", strong_model: "coder-32b" });
    expect(screen.getByLabelText("Cheap tier model")).toHaveValue("tiny");
    fireEvent.change(screen.getByLabelText("Cheap tier model"), { target: { value: "" } });
    save();
    expect(await patchedComputeConfig()).toEqual({ strong_model: "coder-32b" });
  });

  it("keys the control does not own survive a save", async () => {
    await openConfig({ model: "qwen2.5-coder", custom_note: "keep me" });
    fireEvent.change(screen.getByLabelText("Strong tier model"), { target: { value: "big" } });
    save();
    expect(await patchedComputeConfig()).toEqual({
      model: "qwen2.5-coder",
      custom_note: "keep me",
      strong_model: "big",
    });
  });
});

describe("per-verb tier overrides", () => {
  it("selecting an override writes compute_config.tiers for that verb only", async () => {
    await openConfig({});
    fireEvent.change(screen.getByLabelText("Tier for converse"), { target: { value: "strong" } });
    save();
    expect(await patchedComputeConfig()).toEqual({ tiers: { converse: "strong" } });
  });

  it("prefills existing overrides and clears the key when set back to default", async () => {
    await openConfig({ tiers: { diagnose: "cheap" } });
    expect(screen.getByLabelText("Tier for diagnose")).toHaveValue("cheap");
    fireEvent.change(screen.getByLabelText("Tier for diagnose"), { target: { value: "" } });
    save();
    expect(await patchedComputeConfig()).toEqual({});
    // tiers key is gone entirely, not left as an empty object
    expect((await patchedComputeConfig()).tiers).toBeUndefined();
  });

  it("each verb picker shows its §4.2 default", async () => {
    await openConfig({});
    expect(screen.getByLabelText("Tier for diagnose")).toHaveTextContent("default (strong)");
    expect(screen.getByLabelText("Tier for converse")).toHaveTextContent("default (cheap)");
    expect(screen.getByLabelText("Tier for propose")).toHaveTextContent("default (strong)");
  });
});

describe("change detection", () => {
  it("an untouched compute section sends no compute_config", async () => {
    await openConfig({ provider: "ollama", endpoint: "http://gpu-box:11434", tiers: { converse: "strong" } });
    fireEvent.change(screen.getByLabelText("Composer name"), { target: { value: "Verdi" } });
    save();
    await waitFor(() => expect(patchModule).toHaveBeenCalledTimes(1));
    expect(patchModule).toHaveBeenCalledWith(7, { composer_name: "Verdi" });
  });

  it("no changes at all just closes without a PATCH", async () => {
    await openConfig({ provider: "anthropic", strong_model: "claude-x" });
    save();
    await waitFor(() => expect(screen.queryByText("Module configuration")).not.toBeInTheDocument());
    expect(patchModule).not.toHaveBeenCalled();
  });
});
