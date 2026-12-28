import { describe, expect, it } from "vitest";
import { declutter } from "./declutter";

// At zoom 5 an icon keeps 9.6 px, about 0.42 degrees of longitude.
const PILE = [
  { hex: "b", lat: 34, lon: -84 },
  { hex: "a", lat: 34, lon: -84.05 },
  { hex: "c", lat: 34.02, lon: -83.95 },
];
const APART = { hex: "d", lat: 34, lon: -80 };
const hexes = (list: { hex: string }[]) => list.map((ac) => ac.hex);

describe("declutter", () => {
  it("draws one of a pile, and every aircraft standing clear", () => {
    expect(hexes(declutter([...PILE, APART], 5, () => 1))).toEqual(["a", "d"]);
  });

  it("keeps the aircraft of the lowest rank", () => {
    expect(hexes(declutter(PILE, 5, (ac) => (ac.hex === "c" ? 0 : 1)))).toEqual(["c"]);
  });

  it("leaves an aircraft with no icon in, and gives it no place", () => {
    expect(hexes(declutter(PILE, 5, (ac) => (ac.hex === "a" ? null : 1)))).toEqual(["b", "a"]);
  });

  it.each([9, 12, null, undefined])("draws everything at zoom %s", (zoom) => {
    expect(declutter(PILE, zoom, () => 1)).toBe(PILE);
  });
});
