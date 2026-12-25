import { beforeEach, describe, expect, it } from "vitest";
import { DEFAULT_VIEW, openingView, rememberView } from "./openingView";

const LEFT = { lat: 41.2, lon: -87.5, z: 11 };

beforeEach(() => window.localStorage.clear());

describe("where the map opens", () => {
  it("is over Atlanta on a first visit", () => {
    expect(openingView("real", {})).toEqual({ lat: 33.75, lon: -84.39, z: 9 });
  });

  it("is where the public map was left, on the next visit", () => {
    rememberView("real", LEFT);
    expect(openingView("real", {})).toEqual(LEFT);
  });

  it("is a link's view ahead of the one remembered", () => {
    rememberView("real", LEFT);
    expect(openingView("real", { lat: 51.5, lon: 0, z: 8 })).toEqual({ lat: 51.5, lon: 0, z: 8 });
    expect(openingView("real", { lat: 51.5, lon: 0 })).toEqual({ lat: 51.5, lon: 0, z: 9 });
  });

  it("neither keeps nor reads a view on the other maps", () => {
    rememberView("synthetic", LEFT);
    expect(openingView("real", {})).toEqual(DEFAULT_VIEW);
    rememberView("real", LEFT);
    expect(openingView("synthetic", {})).toEqual(DEFAULT_VIEW);
  });

  it.each(["not json", "{}", '{"lat":95,"lon":0,"z":9}', '{"lat":"1","lon":0,"z":9}'])(
    "falls back to Atlanta when what is stored is %s",
    (stored) => {
      window.localStorage.setItem("retina.map.view", stored);
      expect(openingView("real", {})).toEqual(DEFAULT_VIEW);
    },
  );
});
