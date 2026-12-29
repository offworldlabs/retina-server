import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";

import { api } from "../api/client";
import { HttpError } from "@retina/shared";
import { Desktops } from "../pages/admin/Desktops";

vi.mock("../api/client", () => ({
  api: { adminDesktops: vi.fn(), setAdminDesktopTrust: vi.fn() },
}));
vi.mock("../context/AuthContext", () => ({ useAuth: () => ({ desktopLinking: true }) }));

const ATTIC = {
  node_id: "dsk1a2b3c4d",
  name: "Attic",
  system: "macOS",
  app_version: "0.2.0",
  status: "active",
  linked_at: "2026-12-20T10:00:00+00:00",
  last_seen_at: "2026-12-29T10:00:00+00:00",
  epoch: 2,
  epoch_started_at: "2026-12-21T10:00:00+00:00",
  trust_state: "probation",
  has_position: true,
  owner: { email: "ada@example.com", signed_in: true },
  events: [],
  evidence: {
    frames: 3600,
    minutes_online: 60,
    aircraft: { expected: 14, matched: 11, chance: 1 },
    delay_us: { n: 610, mean: 0.2, rms: 0.9 },
    doppler_hz: { n: 610, mean: -0.4, rms: 3.1 },
    position: { verdict: "fits", offset_us: 0.2 },
  },
};

async function approve() {
  render(<Desktops />);
  fireEvent.click(await screen.findByRole("button", { name: "Approve dsk1a2b3c4d" }));
}

describe("Desktops", () => {
  beforeEach(() => {
    (api.adminDesktops as any).mockResolvedValue([ATTIC]);
    vi.spyOn(window, "confirm").mockReturnValue(true);
  });

  afterEach(() => {
    vi.restoreAllMocks();
    vi.clearAllMocks();
  });

  it("approves the epoch the page is showing", async () => {
    (api.setAdminDesktopTrust as any).mockResolvedValue({});
    await approve();
    await waitFor(() => expect(api.setAdminDesktopTrust).toHaveBeenCalledWith("dsk1a2b3c4d", "graduated", 2));
    await waitFor(() => expect(api.adminDesktops).toHaveBeenCalledTimes(2));
    const row = screen.getByText("dsk1a2b3c4d").closest("tr") as HTMLElement;
    expect(within(row).getByText("11 of 14 aircraft matched")).toBeInTheDocument();
  });

  it("says when the desktop has changed meanwhile", async () => {
    const body = { code: "epoch_moved", epoch: 4, trust_state: "probation" };
    (api.setAdminDesktopTrust as any).mockRejectedValue(new HttpError(409, "Conflict", body));
    await approve();
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "dsk1a2b3c4d has changed since this page was read. Look at its evidence again, then decide.",
    );
    await waitFor(() => expect(api.adminDesktops).toHaveBeenCalledTimes(2));
    expect(screen.getByText("On probation")).toBeInTheDocument();
    expect(screen.queryByText("Approved")).toBeNull();
  });

  it("copes with empty values and words it does not know", async () => {
    const bare = {
      ...ATTIC,
      trust_state: "graduated",
      evidence: null,
      owner: { email: null, signed_in: true },
      epoch_started_at: null,
      events: [{ kind: "linked_again", epoch: 0, actor: "poller", at: "2026-12-29T10:00:00+00:00" }],
    };
    const position = { verdict: "drifting", offset_us: null };
    const odd = { ...ATTIC, node_id: "dsk2b3c4d5e", evidence: { ...ATTIC.evidence, position } };
    (api.adminDesktops as any).mockResolvedValue([bare, odd]);
    render(<Desktops />);
    await screen.findByText("dsk2b3c4d5e");
    const table = screen.getByRole("table");
    expect(table).toHaveTextContent("Linked again");
    expect(table).toHaveTextContent("Position unclear");
    expect(table).not.toHaveTextContent("1970");
    expect(table).not.toHaveTextContent("Nothing measured yet");
  });
});
