/**
 * A one-sheet Excel workbook, written in the browser with nothing but what
 * the platform has. An .xlsx is a zip of a few XML files, and a zip that
 * stores its files uncompressed is a header, the bytes and a checksum for
 * each, which is all this builds. A fleet snapshot is tens of kilobytes, so
 * compressing it would buy nothing.
 */

/** A Date is written as a date Excel can sort and filter, shown in UTC to the
 *  minute. */
export type Cell = string | number | Date | null;

export interface Sheet {
  /** The tab's name, at most 31 characters and none of \ / ? * [ ] :. */
  name: string;
  /** The line across the top of the sheet. */
  title: string;
  /** The group names over the columns, each across `span` of them. */
  groups: { name: string; span: number }[];
  headers: string[];
  rows: Cell[][];
  /** How many leading columns stay put when the sheet scrolls sideways. */
  frozenColumns: number;
}

const encoder = new TextEncoder();

const CRC_TABLE = (() => {
  const table = new Uint32Array(256);
  for (let n = 0; n < 256; n++) {
    let c = n;
    for (let k = 0; k < 8; k++) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
    table[n] = c >>> 0;
  }
  return table;
})();

function crc32(bytes: Uint8Array): number {
  let crc = 0xffffffff;
  for (const byte of bytes) crc = CRC_TABLE[(crc ^ byte) & 0xff]! ^ (crc >>> 8);
  return (crc ^ 0xffffffff) >>> 0;
}

/** A zip holding `files` as they are, uncompressed. */
export function zip(
  files: { name: string; data: Uint8Array }[],
): Uint8Array<ArrayBuffer> {
  const parts: Uint8Array[] = [];
  const directory: Uint8Array[] = [];
  let offset = 0;
  for (const file of files) {
    const name = encoder.encode(file.name);
    const crc = crc32(file.data);
    const size = file.data.length;

    const local = new DataView(new ArrayBuffer(30));
    local.setUint32(0, 0x04034b50, true);
    local.setUint16(4, 20, true); // the version needed to read it
    local.setUint16(6, 0x0800, true); // names are UTF-8
    local.setUint16(8, 0, true); // stored
    local.setUint16(10, 0, true); // time
    local.setUint16(12, 0x21, true); // date: 1 January 1980
    local.setUint32(14, crc, true);
    local.setUint32(18, size, true);
    local.setUint32(22, size, true);
    local.setUint16(26, name.length, true);
    local.setUint16(28, 0, true);
    parts.push(new Uint8Array(local.buffer), name, file.data);

    const entry = new DataView(new ArrayBuffer(46));
    entry.setUint32(0, 0x02014b50, true);
    entry.setUint16(4, 20, true);
    entry.setUint16(6, 20, true);
    entry.setUint16(8, 0x0800, true);
    entry.setUint16(10, 0, true);
    entry.setUint16(12, 0, true);
    entry.setUint16(14, 0x21, true);
    entry.setUint32(16, crc, true);
    entry.setUint32(20, size, true);
    entry.setUint32(24, size, true);
    entry.setUint16(28, name.length, true);
    entry.setUint32(42, offset, true);
    directory.push(new Uint8Array(entry.buffer), name);

    offset += 30 + name.length + size;
  }
  const directorySize = directory.reduce((sum, part) => sum + part.length, 0);
  const end = new DataView(new ArrayBuffer(22));
  end.setUint32(0, 0x06054b50, true);
  end.setUint16(8, files.length, true);
  end.setUint16(10, files.length, true);
  end.setUint32(12, directorySize, true);
  end.setUint32(16, offset, true);

  const all = [...parts, ...directory, new Uint8Array(end.buffer)];
  const out = new Uint8Array(
    new ArrayBuffer(all.reduce((sum, part) => sum + part.length, 0)),
  );
  let at = 0;
  for (const part of all) {
    out.set(part, at);
    at += part.length;
  }
  return out;
}

/** Text as XML takes it: the five characters escaped, and the control
 *  characters XML 1.0 has no way to write left out. */
function xml(text: string): string {
  return (
    text
      // eslint-disable-next-line no-control-regex
      .replace(/[\u0000-\u0008\u000b\u000c\u000e-\u001f]/g, "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
  );
}

/** A column's letters: 0 is A, 25 is Z, 26 is AA. */
export function columnName(index: number): string {
  let name = "";
  for (let n = index + 1; n > 0; n = Math.floor((n - 1) / 26))
    name = String.fromCharCode(65 + ((n - 1) % 26)) + name;
  return name;
}

// The styles a cell can take, by their place in styles.xml's cellXfs.
const PLAIN = 0;
const BOLD = 1;
const HEADING = 2;
const MOMENT = 3;

/** A moment as Excel counts them: days since the end of 1899, in UTC. */
const serial = (at: Date): number => at.getTime() / 86_400_000 + 25_569;

function cell(column: number, row: number, value: Cell, style: number): string {
  const ref = `${columnName(column)}${row}`;
  const s = style === PLAIN ? "" : ` s="${style}"`;
  if (value === null || value === "")
    return style === PLAIN ? "" : `<c r="${ref}"${s}/>`;
  if (value instanceof Date)
    return Number.isNaN(value.getTime()) ? "" : `<c r="${ref}" s="${MOMENT}"><v>${serial(value)}</v></c>`;
  if (typeof value === "number")
    return Number.isFinite(value)
      ? `<c r="${ref}"${s}><v>${value}</v></c>`
      : "";
  return `<c r="${ref}"${s} t="inlineStr"><is><t xml:space="preserve">${xml(value)}</t></is></c>`;
}

function worksheet(sheet: Sheet): string {
  const line = (row: number, cells: string[]) =>
    `<row r="${row}">${cells.join("")}</row>`;
  const groupCells: string[] = [];
  const merges: string[] = [];
  let column = 0;
  for (const group of sheet.groups) {
    groupCells.push(cell(column, 2, group.name, HEADING));
    if (group.span > 1)
      merges.push(
        `<mergeCell ref="${columnName(column)}2:${columnName(column + group.span - 1)}2"/>`,
      );
    column += group.span;
  }
  // Wide enough for the longest value, within reason.
  const widths = sheet.headers.map((header, i) => {
    const longest = sheet.rows.reduce(
      // A date is shown as "2026-12-14 16:26".
      (max, row) => Math.max(max, row[i] instanceof Date ? 16 : String(row[i] ?? "").length),
      header.length,
    );
    return Math.min(48, Math.max(8, longest + 2));
  });
  const frozen = columnName(sheet.frozenColumns);
  const cols = widths.map((w, i) => `<col min="${i + 1}" max="${i + 1}" width="${w}" customWidth="1"/>`);
  return [
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
    '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">',
    `<sheetViews><sheetView workbookViewId="0"><pane xSplit="${sheet.frozenColumns}" ySplit="3" topLeftCell="${frozen}4" activePane="bottomRight" state="frozen"/></sheetView></sheetViews>`,
    `<cols>${cols.join("")}</cols>`,
    "<sheetData>",
    line(1, [cell(0, 1, sheet.title, BOLD)]),
    line(2, groupCells),
    line(
      3,
      sheet.headers.map((header, i) => cell(i, 3, header, HEADING)),
    ),
    ...sheet.rows.map((row, r) =>
      line(
        r + 4,
        row.map((value, i) => cell(i, r + 4, value, PLAIN)),
      ),
    ),
    "</sheetData>",
    merges.length
      ? `<mergeCells count="${merges.length}">${merges.join("")}</mergeCells>`
      : "",
    "</worksheet>",
  ].join("");
}

const CONTENT_TYPES =
  '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>' +
  '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">' +
  '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>' +
  '<Default Extension="xml" ContentType="application/xml"/>' +
  '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>' +
  '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>' +
  '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>' +
  "</Types>";

const ROOT_RELS =
  '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>' +
  '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">' +
  '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>' +
  "</Relationships>";

const WORKBOOK_RELS =
  '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>' +
  '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">' +
  '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>' +
  '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>' +
  "</Relationships>";

// Plain, bold, and bold centred, in the order of PLAIN, BOLD and HEADING.
const STYLES =
  '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>' +
  '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">' +
  '<numFmts count="1"><numFmt numFmtId="164" formatCode="yyyy\\-mm\\-dd\\ hh:mm"/></numFmts>' +
  '<fonts count="2"><font><sz val="10"/><name val="Arial"/></font><font><b/><sz val="10"/><name val="Arial"/></font></fonts>' +
  '<fills count="2"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill></fills>' +
  '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>' +
  '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>' +
  '<cellXfs count="4">' +
  '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>' +
  '<xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1"/>' +
  '<xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1" applyAlignment="1"><alignment horizontal="center" vertical="center" wrapText="1"/></xf>' +
  '<xf numFmtId="164" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>' +
  "</cellXfs>" +
  '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>' +
  "</styleSheet>";

/** The workbook's bytes. */
export function workbook(sheet: Sheet): Uint8Array<ArrayBuffer> {
  const book =
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>' +
    '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">' +
    `<sheets><sheet name="${xml(sheet.name)}" sheetId="1" r:id="rId1"/></sheets>` +
    "</workbook>";
  const file = (name: string, text: string) => ({
    name,
    data: encoder.encode(text),
  });
  return zip([
    file("[Content_Types].xml", CONTENT_TYPES),
    file("_rels/.rels", ROOT_RELS),
    file("xl/workbook.xml", book),
    file("xl/_rels/workbook.xml.rels", WORKBOOK_RELS),
    file("xl/styles.xml", STYLES),
    file("xl/worksheets/sheet1.xml", worksheet(sheet)),
  ]);
}

export const XLSX_TYPE =
  "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet";
