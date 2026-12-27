import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { ApiError } from "../../../shared/api/client";
import * as api from "../../../shared/api/plugins";
import { DiagramRenderersContext } from "../../pages/diagrams/registry";
import { ServerPluginsSection, WorkspacePluginsSection } from "../PluginsSection";

vi.mock("../../../shared/api/plugins");
vi.mock("../../auth/IdentityVerificationPanel", () => ({
  IdentityVerificationPanel: ({ onVerified }: { onVerified: () => void }) => (
    <button onClick={onVerified} type="button">Verify</button>
  ),
}));

const mermaid: api.AdminPlugin = {
  id: "dtxwiki.mermaid", name: "Mermaid", version: "1.0.0", author: "dtxWiki", license: "",
  languages: ["mermaid"], themes: [], theme_for: null, theme_id: null, takes_themes: true, built_in: true, always_on: true,
};
const nomnoml: api.AdminPlugin = {
  ...mermaid, id: "acme.nomnoml", name: "Nomnoml", languages: ["nomnoml"], takes_themes: false, built_in: false, always_on: false,
};

describe("plugin settings", () => {
  const reload = vi.fn();
  const colours = { surface: "#101820", node: "#203040", series: ["#f2aa4c"] } as api.DiagramTheme["colours"];
  const night: api.DiagramTheme = { id: "acme.colours/night", name: "Night", colours };
  const colourPack: api.AdminPlugin = {
    ...nomnoml, id: "acme.colours", name: "Acme colours", languages: [], themes: [night], theme_for: mermaid.id,
  };
  const here = (plugin: api.AdminPlugin, enabled: boolean, theme_id: string | null = null): api.WorkspacePlugin =>
    ({ ...plugin, enabled, theme_id, themes: [night], server_theme_id: night.id });
  const show = (section: React.ReactNode) => render(
    <DiagramRenderersContext.Provider value={{ list: [], reload }}>{section}</DiagramRenderersContext.Provider>,
  );
  beforeEach(() => vi.resetAllMocks());

  it("lets a workspace switch what the server does not keep on, and choose themes", async () => {
    vi.mocked(api.listWorkspacePlugins).mockResolvedValue([
      here(mermaid, true), here(nomnoml, false),
    ]);
    vi.mocked(api.updateWorkspacePlugin)
      .mockResolvedValueOnce([here(mermaid, true), here(nomnoml, true)])
      .mockResolvedValueOnce([here(mermaid, true, "default"), here(nomnoml, true)]);
    show(<WorkspacePluginsSection labelledBy="title" workspaceId="ws" />);

    const [toggle, ...others] = await screen.findAllByRole("switch");
    expect(others).toEqual([]);
    await userEvent.click(toggle);
    expect(api.updateWorkspacePlugin).toHaveBeenCalledWith("ws", "acme.nomnoml", { enabled: true });
    expect(toggle).toBeChecked();
    expect(screen.queryByRole("button", { name: /^Nomnoml theme/ })).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Mermaid theme: Server default · Night" }));
    await userEvent.click(screen.getByRole("menuitemradio", { name: "Original colors" }));
    expect(api.updateWorkspacePlugin).toHaveBeenLastCalledWith("ws", "dtxwiki.mermaid", { theme_id: "default" });
    expect(screen.getByRole("button", { name: "Mermaid theme: Original colors" })).toBeVisible();
    // The diagrams of this tab's other pages follow.
    expect(reload).toHaveBeenCalledTimes(2);
  });

  it("adds themes to the plugin they were chosen for, once the administrator is verified", async () => {
    vi.mocked(api.listAdminPlugins).mockResolvedValue({ plugins: [mermaid], server_plugins: [] });
    vi.mocked(api.installPlugin)
      .mockRejectedValueOnce(new ApiError(401, {
        error_code: "recent_reauthentication_required", message: "", request_id: "", warnings: [],
      }))
      .mockResolvedValueOnce({ plugins: [mermaid, nomnoml, colourPack], server_plugins: [] });
    vi.mocked(api.updatePlugin)
      .mockResolvedValue({ plugins: [{ ...mermaid, theme_id: night.id }, colourPack], server_plugins: [] });
    const { container } = show(<ServerPluginsSection labelledBy="title" />);
    await screen.findByText("Mermaid");
    const file = new File(["zip"], "colours.zip");
    await userEvent.click(screen.getByRole("button", { name: "Add themes to Mermaid" }));
    await userEvent.upload(container.querySelector<HTMLInputElement>("input[type=file]")!, file);
    await userEvent.click(await screen.findByRole("button", { name: "Verify" }));

    const themes = within(await screen.findByRole("group", { name: "Mermaid themes" }));
    expect(await themes.findByRole("button", { name: "Remove Night" })).toBeVisible();
    expect(api.installPlugin).toHaveBeenLastCalledWith(file, mermaid.id);
    await userEvent.click(themes.getByRole("button", { name: "Mermaid server default theme: Original colors" }));
    await userEvent.click(themes.getByRole("menuitemradio", { name: "Night" }));
    expect(api.updatePlugin).toHaveBeenCalledWith(mermaid.id, { theme_id: night.id });
    expect(themes.getByRole("button", { name: "Mermaid server default theme: Night" })).toBeVisible();
    // A built-in plugin cannot be removed.
    await userEvent.click(screen.getByRole("button", { name: "Actions for Mermaid" }));
    expect(screen.queryByRole("menuitem", { name: "Remove" })).toBeNull();
    await waitFor(() => expect(screen.queryByRole("button", { name: "Verify" })).toBeNull());
  });
});
