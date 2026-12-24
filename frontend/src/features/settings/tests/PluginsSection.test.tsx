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

const mermaid: api.WebPlugin = {
  id: "dtxwiki.mermaid", name: "Mermaid", version: "1.0.0", author: "dtxWiki", license: "",
  languages: ["mermaid"], built_in: true, always_on: true,
};
const nomnoml: api.WebPlugin = {
  ...mermaid, id: "acme.nomnoml", name: "Nomnoml", languages: ["nomnoml"], built_in: false, always_on: false,
};

describe("plugin settings", () => {
  const reload = vi.fn();
  const show = (section: React.ReactNode) => render(
    <DiagramRenderersContext.Provider value={{ list: [], reload }}>{section}</DiagramRenderersContext.Provider>,
  );
  beforeEach(() => vi.resetAllMocks());

  it("lets a workspace switch only what the server does not keep on", async () => {
    vi.mocked(api.listWorkspacePlugins).mockResolvedValue([
      { ...mermaid, enabled: true }, { ...nomnoml, enabled: false },
    ]);
    vi.mocked(api.setWorkspacePlugin).mockResolvedValue([
      { ...mermaid, enabled: true }, { ...nomnoml, enabled: true },
    ]);
    show(<WorkspacePluginsSection labelledBy="title" workspaceId="ws" />);

    const [toggle, ...others] = await screen.findAllByRole("switch");
    expect(others).toEqual([]);
    await userEvent.click(toggle);
    expect(api.setWorkspacePlugin).toHaveBeenCalledWith("ws", "acme.nomnoml", true);
    expect(toggle).toBeChecked();
    // The diagrams of this tab's other pages follow.
    expect(reload).toHaveBeenCalled();
  });

  it("installs the chosen zip once the administrator is verified", async () => {
    vi.mocked(api.listAdminPlugins).mockResolvedValue({ plugins: [mermaid], server_plugins: [] });
    vi.mocked(api.installPlugin)
      .mockRejectedValueOnce(new ApiError(401, {
        error_code: "recent_reauthentication_required", message: "", request_id: "", warnings: [],
      }))
      .mockResolvedValueOnce({ plugins: [mermaid, nomnoml], server_plugins: [] });
    const { container } = show(<ServerPluginsSection labelledBy="title" />);
    await screen.findByText("Mermaid");
    const file = new File(["zip"], "nomnoml.zip");
    await userEvent.upload(container.querySelector<HTMLInputElement>("input[type=file]")!, file);
    await userEvent.click(await screen.findByRole("button", { name: "Verify" }));

    const card = (await screen.findByText("Nomnoml")).closest("li")!;
    expect(api.installPlugin).toHaveBeenLastCalledWith(file);
    expect(within(card).getByRole("button", { name: "Remove Nomnoml" })).toBeVisible();
    // A built-in plugin has nothing to remove.
    expect(screen.queryByRole("button", { name: "Remove Mermaid" })).toBeNull();
    await waitFor(() => expect(screen.queryByRole("button", { name: "Verify" })).toBeNull());
  });
});
