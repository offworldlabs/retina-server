import { describe, expect, it } from "vitest";

import {
  CURL_EXCERPT_LINES,
  curlExcerpt,
  curlLine,
  curlScript,
  downloadUrl,
  keyCheck,
  manifest,
  type RoutedFile,
  SESSION_READ,
  SESSION_UNSET,
} from "../../pages/user/dataExplorer/download";
import type { ArchiveFile } from "../../pages/user/dataExplorer/keys";

const ORIGIN = "https://app.retina.fm";

const file = (node: string, name: string, endHour: number): ArchiveFile => ({
  key: `year=2026/month=09/day=17/node_ref=${node}/${name}`,
  name,
  node,
  day: "2026-09-17",
  size: 1024,
  endMs: Date.parse(`2026-09-17T${String(endHour).padStart(2, "0")}:00:00Z`),
  startMs: Date.parse(`2026-09-17T${String(endHour - 1).padStart(2, "0")}:00:00Z`),
  firstFrameMs: null, publishedLat: null, publishedLon: null,
});

describe("downloadUrl", () => {
  it("is absolute, on the download route, with the key unencoded", () => {
    expect(downloadUrl(file("ret-a", "part-000001.parquet", 6), ORIGIN)).toBe(
      "https://app.retina.fm/api/data/archive/year=2026/month=09/day=17/node_ref=ret-a/part-000001.parquet",
    );
  });

  it("defaults to the page's own origin", () => {
    expect(downloadUrl(file("ret-a", "a.parquet", 6))).toBe(
      `${window.location.origin}/api/data/archive/year=2026/month=09/day=17/node_ref=ret-a/a.parquet`,
    );
  });
});

describe("curlLine", () => {
  it("names the output after the node and the file's stem, as .json", () => {
    // Byte-significant: the route sets no Content-Disposition, so the explicit
    // -o is what stops a JSON body being written as part-000001.parquet.
    expect(curlLine(file("ret-a", "part-000001.parquet", 6), ORIGIN)).toBe(
      'curl -sS -H "x-apikey: $RETINA_API_KEY" -o ret-a-part-000001.json "https://app.retina.fm/api/data/archive/year=2026/month=09/day=17/node_ref=ret-a/part-000001.parquet"',
    );
  });

  it("strips only the last extension", () => {
    expect(curlLine(file("ret-a", "part.v2.parquet", 6), ORIGIN)).toContain("-o ret-a-part.v2.json ");
  });
});

describe("manifest and curlScript", () => {
  const files = [file("ret-a", "a.parquet", 6), file("ret-b", "b.parquet", 7)];

  it("is one URL per line, in the order given", () => {
    expect(manifest(files, ORIGIN)).toBe(
      `${downloadUrl(files[0], ORIGIN)}\n${downloadUrl(files[1], ORIGIN)}`,
    );
  });

  it("is one curl per line, in the order given, after the check for the key", () => {
    expect(curlScript(files, ORIGIN).split("\n")).toEqual([
      "{",
      keyCheck(ORIGIN),
      curlLine(files[0], ORIGIN),
      curlLine(files[1], ORIGIN),
      "}",
    ]);
  });

  it("is empty for an empty basket", () => {
    expect(manifest([], ORIGIN)).toBe("");
    expect(curlScript([], ORIGIN)).toBe("");
  });
});

describe("curlExcerpt", () => {
  it("shows every line when there are few", () => {
    const files = [file("ret-a", "a.parquet", 6), file("ret-b", "b.parquet", 7)];
    expect(curlExcerpt(files, ORIGIN)).toBe(curlScript(files, ORIGIN));
  });

  it("shows the first few and says how many the copy takes", () => {
    const files = ["a", "b", "c", "d", "e"].map((n, i) => file(`ret-${n}`, `${n}.parquet`, 6 + i));
    const lines = curlExcerpt(files, ORIGIN).split("\n");
    expect(lines).toEqual([
      "{",
      keyCheck(ORIGIN),
      ...files.slice(0, CURL_EXCERPT_LINES).map((f) => curlLine(f, ORIGIN)),
      "# … 2 more; Copy curl takes all 5",
      "}",
    ]);
  });

  it("is empty for an empty basket", () => {
    expect(curlExcerpt([], ORIGIN)).toBe("");
  });
});

describe("a file from the network's archive", () => {
  const files = [file("ret-a", "a.parquet", 6), file("ret-b", "b.parquet", 7)];

  // The route answers no request that says nothing of who asks, and a script
  // has no session to send.
  it("sends an API key from a shell variable, so no key is ever written into the line", () => {
    for (const f of files) {
      expect(curlLine(f, ORIGIN)).toContain(' -H "x-apikey: $RETINA_API_KEY" ');
      expect(curlLine({ ...f, source: "public" }, ORIGIN)).toBe(curlLine(f, ORIGIN));
    }
    expect(curlScript(files, ORIGIN)).not.toMatch(/RETINA_API_KEY=/);
  });

  it("stops before the first download when the variable is empty, and says where a key comes from", () => {
    expect(keyCheck(ORIGIN)).toBe(
      ': "${RETINA_API_KEY:?Set RETINA_API_KEY to an API key from https://app.retina.fm/api-access}"',
    );
    const lines = curlScript(files, ORIGIN).split("\n");
    expect(lines[0]).toBe("{");
    expect(lines[1]).toBe(keyCheck(ORIGIN));
    expect(lines.filter((line) => line === keyCheck(ORIGIN))).toHaveLength(1);
  });

  it("holds no comment line, which zsh as installed would run as a command", () => {
    const lines = curlScript(files, ORIGIN).split("\n");
    expect(lines.filter((line) => line.trimStart().startsWith("#"))).toEqual([]);
  });

  it("lists its URL in the manifest as it is, with nothing of the key", () => {
    expect(manifest(files, ORIGIN)).not.toMatch(/apikey|RETINA_API_KEY/i);
  });
});

describe("a file from the owner's own archive", () => {
  const own: RoutedFile = { ...file("nde-roof", "part-000001.parquet", 6), source: "owner" };
  const pub: RoutedFile = { ...file("ret-a", "a.parquet", 6), source: "public" };

  it("is fetched from the owner's route", () => {
    expect(downloadUrl(own, ORIGIN)).toBe(
      "https://app.retina.fm/api/auth/me/archive/year=2026/month=09/day=17/node_ref=nde-roof/part-000001.parquet",
    );
  });

  it("sends the session from a shell variable, so no value is ever written into the line", () => {
    expect(curlLine(own, ORIGIN)).toBe(
      'curl -sS -b "auth_token=$RETINA_SESSION" -o nde-roof-part-000001.json "https://app.retina.fm/api/auth/me/archive/year=2026/month=09/day=17/node_ref=nde-roof/part-000001.parquet"',
    );
    expect(curlLine(pub, ORIGIN)).not.toContain("-b ");
    // Its own session answers it: no key is asked for on its account.
    expect(curlLine(own, ORIGIN)).not.toContain("x-apikey");
    expect(curlScript([own], ORIGIN)).not.toContain("RETINA_API_KEY");
  });

  it("asks for the session first and forgets it last, once, and only when a line needs it", () => {
    expect(curlScript([pub, own], ORIGIN).split("\n")).toEqual([
      "{",
      keyCheck(ORIGIN),
      SESSION_READ,
      curlLine(pub, ORIGIN),
      curlLine(own, ORIGIN),
      SESSION_UNSET,
      "}",
    ]);
    expect(curlScript([pub], ORIGIN)).not.toContain("RETINA_SESSION");
    expect(curlExcerpt([own], ORIGIN).split("\n")).toEqual([
      "{",
      SESSION_READ,
      curlLine(own, ORIGIN),
      SESSION_UNSET,
      "}",
    ]);
  });

  it("reads the session unechoed into the variable, never onto a command line the history keeps", () => {
    expect(SESSION_READ).toBe(
      "printf 'Paste your auth_token cookie (it is not shown): ' >&2; read -rs RETINA_SESSION; echo >&2",
    );
    expect(SESSION_UNSET).toBe("unset RETINA_SESSION");
    const script = curlScript([own, pub], ORIGIN);
    expect(script).not.toMatch(/\bexport\b/);
    expect(script).not.toMatch(/RETINA_SESSION=/);
  });

  it("holds no comment line, which zsh as installed would run as a command", () => {
    const lines = curlScript([own, pub], ORIGIN).split("\n");
    expect(lines.filter((line) => line.trimStart().startsWith("#"))).toEqual([]);
  });

  it("closes the excerpt after the count of lines it leaves out", () => {
    const many = ["a", "b", "c", "d"].map((n): RoutedFile => ({ ...file(`nde-${n}`, `${n}.parquet`, 6), source: "owner" }));
    const lines = curlExcerpt(many, ORIGIN).split("\n");
    expect(lines.slice(-3)).toEqual(["# … 1 more; Copy curl takes all 4", SESSION_UNSET, "}"]);
  });

  it("lists its URL in the manifest as it is, with nothing of the session", () => {
    expect(manifest([own], ORIGIN)).toBe(downloadUrl(own, ORIGIN));
  });
});
