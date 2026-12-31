import { StrictMode } from "react";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { HttpError } from "@retina/shared";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { api } from "../api/client";
import RequireAuth from "../components/RequireAuth";
import LoginPage from "../pages/LoginPage";
import LinkPage from "../pages/user/LinkPage";
import type { LinkableDesktop, LinkRequest } from "../types";
import { resetAuth, setAuth } from "./fakeAuth";

vi.mock("../context/AuthContext", async () => {
  const { useFakeAuth } = await import("./fakeAuth");
  return { useAuth: () => ({ ...useFakeAuth(), desktopLinking: true }) };
});
vi.mock("../api/client", () => ({
  api: { linkRequest: vi.fn(), approveLink: vi.fn(), denyLink: vi.fn(), requestMagicLink: vi.fn() },
}));

const CODE = "WDJB-MJHT";
const ADA = { id: "u1", email: "ada@example.com" };

const attic = (over: Partial<LinkableDesktop> = {}): LinkableDesktop => ({
  node_id: "dsk1a2b3c4d",
  name: "Attic",
  online: false,
  linked: true,
  last_seen_at: new Date(Date.now() - 3 * 86_400_000).toISOString(),
  ...over,
});

/** Opens the page, as main.tsx does, on a request that says `over`. */
function open(over: Partial<LinkRequest> = {}, path = `/link/${CODE}`) {
  vi.mocked(api.linkRequest).mockResolvedValue({
    code: CODE,
    system: "macOS",
    device_type: "desktop-macos-arm64",
    app_version: "0.2.0",
    requested_at: new Date(Date.now() - 120_000).toISOString(),
    expires_at: new Date(Date.now() + 780_000).toISOString(),
    same_network: true,
    recognised: [],
    replaceable: [],
    blocked: false,
    limit: 10,
    limit_reached: false,
    ...over,
  });
  const page = (
    <RequireAuth isAdmin={false}>
      <LinkPage />
    </RequireAuth>
  );
  render(
    <StrictMode>
      <MemoryRouter initialEntries={[path]}>
        <Routes>
          <Route path="/login" element={<LoginPage />} />
          <Route path="/link" element={page} />
          <Route path="/link/:code" element={page} />
        </Routes>
      </MemoryRouter>
    </StrictMode>,
  );
}

const question = () => screen.findByRole("heading", { name: `${CODE} Is this the code on your computer’s screen?` });
const link = () => fireEvent.click(screen.getByRole("button", { name: "Link this computer" }));

describe("LinkPage", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    resetAuth();
    setAuth({ user: ADA });
    vi.mocked(api.approveLink).mockResolvedValue({ status: "approved" });
    vi.mocked(api.denyLink).mockResolvedValue({ status: "denied" });
  });

  it("links a new computer once, and only when told to", async () => {
    open();
    expect(await question()).toHaveFocus();
    expect(api.linkRequest).toHaveBeenCalledTimes(1);
    expect(api.approveLink).not.toHaveBeenCalled();
    expect(api.denyLink).not.toHaveBeenCalled();

    const button = screen.getByRole("button", { name: "Link this computer" });
    act(() => {
      button.click();
      button.click();
    });

    expect(await screen.findByRole("heading", { name: /Go back to your computer/ })).toHaveFocus();
    expect(vi.mocked(api.approveLink).mock.calls).toEqual([[CODE, "new", null]]);
  });

  it("takes a computer it knows and doesn't hear from for the same one", async () => {
    open({ recognised: [attic()] });
    await question();
    expect(screen.getByRole("radio", { name: /the same computer/ })).toBeChecked();
    link();

    await screen.findByRole("heading", { name: /Go back to your computer/ });
    expect(vi.mocked(api.approveLink).mock.calls).toEqual([[CODE, "same", "dsk1a2b3c4d"]]);
  });

  it("asks which computer it is while the one it knows is running", async () => {
    open({ recognised: [attic({ online: true })] });
    await question();
    for (const choice of screen.getAllByRole("radio")) expect(choice).not.toBeChecked();
    link();

    expect(await screen.findByRole("alert")).toHaveTextContent("Choose one of these first.");
    expect(screen.getByRole("radio", { name: /the same computer/ })).toHaveFocus();
    expect(api.approveLink).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("radio", { name: /another computer/ }));
    link();
    await waitFor(() => expect(vi.mocked(api.approveLink).mock.calls).toEqual([[CODE, "new", null]]));
  });

  it("puts the computer in the place of another desktop", async () => {
    open({ replaceable: [attic(), attic({ node_id: "dsk2b3c4d5e", name: null, online: true })] });
    await question();
    fireEvent.click(screen.getByRole("button", { name: "This replaces one of my desktops" }));
    fireEvent.click(screen.getByRole("radio", { name: /dsk2b3c4d5e.*Running now/ }));
    link();

    expect(await screen.findByText(/the old one can keep running as dsk2b3c4d5e/)).toBeInTheDocument();
    expect(vi.mocked(api.approveLink).mock.calls).toEqual([[CODE, "replace", "dsk2b3c4d5e"]]);
  });

  it("refuses a computer", async () => {
    open();
    await question();
    fireEvent.click(screen.getByRole("button", { name: "Refuse" }));

    expect(await screen.findByRole("heading", { name: /Nothing was linked/ })).toHaveFocus();
    expect(vi.mocked(api.denyLink).mock.calls).toEqual([[CODE]]);
    expect(api.approveLink).not.toHaveBeenCalled();
  });

  it("gives a wrong code back to be put right, or tried again as it is", async () => {
    open({}, "/link");
    vi.mocked(api.linkRequest).mockRejectedValueOnce(new HttpError(404, "", { detail: "", code: "link_not_found" }));
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "wdjb mjht" } });
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));

    expect(await screen.findByRole("alert")).toHaveTextContent(/wrong or has run out/);
    expect(screen.getByRole("textbox")).toHaveFocus();
    expect(screen.getByRole("textbox")).toHaveValue(CODE);
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));

    expect(await question()).toBeInTheDocument();
    expect(vi.mocked(api.linkRequest).mock.calls).toEqual([[CODE], [CODE]]);
  });

  it("keeps the code through a sign-in", async () => {
    resetAuth();
    vi.mocked(api.requestMagicLink).mockResolvedValue({ status: "queued" });
    open();
    expect(screen.getByText("Sign in to link your computer")).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Email address"), { target: { value: ADA.email } });
    fireEvent.click(screen.getByRole("button", { name: /sign-in link/ }));
    await waitFor(() => expect(api.requestMagicLink).toHaveBeenCalledWith(ADA.email, `/link/${CODE}`, null));
    expect(api.linkRequest).not.toHaveBeenCalled();

    act(() => setAuth({ user: ADA }));
    expect(await question()).toBeInTheDocument();
  });
});
