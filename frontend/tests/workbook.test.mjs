import test from "node:test";
import assert from "node:assert/strict";
import { workbook } from "../src/utils/workbook.ts";

const decoder = new TextDecoder();
const encoder = new TextEncoder();

function crc32(bytes) {
  const table = Uint32Array.from({ length: 256 }, (_, index) => {
    let value = index;
    for (let bit = 0; bit < 8; bit++) {
      value = (value >>> 1) ^ (value & 1 ? 0xedb88320 : 0);
    }
    return value >>> 0;
  });
  let crc = 0xffffffff;
  for (const byte of bytes) crc = (crc >>> 8) ^ table[(crc ^ byte) & 255];
  return (crc ^ 0xffffffff) >>> 0;
}

function readArchive(bytes) {
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  let end = -1;
  for (let index = bytes.length - 22; index >= 0; index--) {
    if (view.getUint32(index, true) === 0x06054b50) {
      end = index;
      break;
    }
  }
  assert.notEqual(end, -1, "缺少 ZIP 结束目录");
  const count = view.getUint16(end + 10, true);
  const directorySize = view.getUint32(end + 12, true);
  const directoryOffset = view.getUint32(end + 16, true);
  assert.equal(view.getUint16(end + 8, true), count);
  assert.equal(directoryOffset + directorySize, end);
  const files = new Map();
  let cursor = directoryOffset;
  for (let index = 0; index < count; index++) {
    assert.equal(view.getUint32(cursor, true), 0x02014b50);
    const method = view.getUint16(cursor + 10, true);
    const crc = view.getUint32(cursor + 16, true);
    const compressedSize = view.getUint32(cursor + 20, true);
    const uncompressedSize = view.getUint32(cursor + 24, true);
    const nameLength = view.getUint16(cursor + 28, true);
    const extraLength = view.getUint16(cursor + 30, true);
    const commentLength = view.getUint16(cursor + 32, true);
    const localOffset = view.getUint32(cursor + 42, true);
    const name = decoder.decode(bytes.subarray(cursor + 46, cursor + 46 + nameLength));
    assert.equal(view.getUint32(localOffset, true), 0x04034b50);
    const localNameLength = view.getUint16(localOffset + 26, true);
    const localExtraLength = view.getUint16(localOffset + 28, true);
    const start = localOffset + 30 + localNameLength + localExtraLength;
    const content = bytes.subarray(start, start + compressedSize);
    assert.equal(method, 0, "工作簿使用无压缩条目");
    assert.equal(crc, crc32(content), `CRC 不一致: ${name}`);
    assert.equal(compressedSize, uncompressedSize);
    files.set(name, decoder.decode(content));
    cursor += 46 + nameLength + extraLength + commentLength;
  }
  assert.equal(cursor, end);
  return files;
}

test("CRC-32 使用标准 IEEE 校验值", () => {
  assert.equal(crc32(encoder.encode("")), 0);
  assert.equal(crc32(encoder.encode("123456789")), 0xcbf43926);
});

test("工作簿固定五个 XML 条目，第一行表头、允许空行且无宏或外链关系", async () => {
  const archive = await workbook(["日期", "访问次数"], [["2026-12-19", 3], [], ["合计", 3]]).arrayBuffer();
  const files = readArchive(new Uint8Array(archive));
  assert.deepEqual([...files.keys()], [
    "[Content_Types].xml",
    "_rels/.rels",
    "xl/workbook.xml",
    "xl/_rels/workbook.xml.rels",
    "xl/worksheets/sheet1.xml",
  ]);
  assert.ok(files.get("[Content_Types].xml").includes("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"));
  assert.ok(files.get("xl/workbook.xml").includes('<sheet name="数据" sheetId="1" r:id="rId1"/>'));
  const sheet = files.get("xl/worksheets/sheet1.xml");
  assert.ok(sheet.includes('<pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/>'));
  assert.ok(sheet.includes('<cols><col min="1" max="2" width="24" customWidth="1"/></cols>'));
  assert.ok(sheet.includes('<row r="1"><c t="inlineStr"><is><t xml:space="preserve">日期</t></is></c><c t="inlineStr"><is><t xml:space="preserve">访问次数</t></is></c></row>'));
  assert.ok(sheet.includes('<row r="2"><c t="inlineStr"><is><t xml:space="preserve">2026-12-19</t></is></c><c t="n"><v>3</v></c></row>'));
  assert.ok(sheet.includes('<row r="3"></row>'));
  assert.ok(sheet.includes('<row r="4"><c t="inlineStr"><is><t xml:space="preserve">合计</t></is></c><c t="n"><v>3</v></c></row>'));
  assert.ok(!sheet.includes("<f>") && !sheet.includes("<f "));
  assert.ok(![...files.values()].some((xml) => xml.includes('TargetMode="External"')));
});

test("文本单元格转义 XML 特殊字符、保留空白、去除控制字符且公式字符只作为文本", async () => {
  const values = ["=SUM(A1:A2)", "'=1+1", "+1", "-2", "@cmd", "a&b<c>d\"e\r\n\t"];
  const archive = await workbook(["值"], values.map((value) => [value])).arrayBuffer();
  const sheet = readArchive(new Uint8Array(archive)).get("xl/worksheets/sheet1.xml");
  assert.ok(sheet.includes("a&amp;b&lt;c&gt;d\"e&#13;\n\t"));
  for (const value of values) {
    assert.ok(sheet.includes(`<c t="inlineStr"><is><t xml:space="preserve">${value
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll("\r", "&#13;")}</t></is></c>`));
  }
  assert.ok(!sheet.includes("<f>") && !sheet.includes("<f "));
});

test("控制字符替换为替换符，OOXML 保留转义符避免破坏单元格内容", async () => {
  const archive = await workbook(["值"], [["x\u0000\u0007\u000b\u000c\u001fy\ufffe\uffff"], ["_x0041_"]]).arrayBuffer();
  const sheet = readArchive(new Uint8Array(archive)).get("xl/worksheets/sheet1.xml");
  assert.ok(sheet.includes("x\ufffd\ufffd\ufffd\ufffd\ufffdy\ufffd\ufffd"));
  assert.ok(sheet.includes("_x005F_x0041_"));
});

test("数值单元格只写入有限数字，非有限值转文本", async () => {
  const archive = await workbook(["值"], [[42], [0], [Number.NaN], [Number.POSITIVE_INFINITY]]).arrayBuffer();
  const sheet = readArchive(new Uint8Array(archive)).get("xl/worksheets/sheet1.xml");
  assert.ok(sheet.includes('<row r="2"><c t="n"><v>42</v></c></row>'));
  assert.ok(sheet.includes('<row r="3"><c t="n"><v>0</v></c></row>'));
  assert.ok(sheet.includes('<c t="inlineStr"><is><t xml:space="preserve">NaN</t></is></c>'));
  assert.ok(sheet.includes('<c t="inlineStr"><is><t xml:space="preserve">Infinity</t></is></c>'));
});
