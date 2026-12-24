import test from "node:test";
import assert from "node:assert/strict";
import {
  ordered,
  moveIds,
  shouldCount,
  ipAddress,
  addedAt,
} from "../src/utils/order.ts";
const sites = ["周", "李", "安", "白"].map((name, i) => ({
  name,
  id: String(i),
  category_id: "a",
  position: i,
  pinned: Number(i === 1),
  updated_at: "",
  visit_count: i,
}));
const ids = (mode) =>
  ordered(sites, mode, { 2: 10 })
    .map((s) => s.id)
    .join("");
test("置顶独立于排序，视图不改原始顺序", () => {
  assert.equal(ids("名称"), "1230");
  for (const mode of ["添加时间", "更新时间", "访问次数"])
    assert.equal(ids(mode), "1320");
  assert.equal(ids("最近访问"), "1203");
  assert.equal(ids("默认排序"), "1023");
  assert.equal(sites[0].id, "0");
});
test("移动仅占用同组槽位，拒绝跨组及跨类", () => {
  assert.deepEqual(moveIds(sites, "3", "0"), ["3", "1", "0", "2"]);
  assert.equal(moveIds(sites, "0", "1"), undefined);
  assert.equal(
    moveIds([...sites, { ...sites[0], category_id: "b", id: "4" }], "0", "4"),
    undefined,
  );
});
test("访问去重以最近计数为准", () => {
  assert.ok(shouldCount(undefined, 10));
  assert.ok(!shouldCount(10, 30009));
  assert.ok(shouldCount(10, 30010));
  // 共享设置的自定义访问间隔（秒）可覆盖默认 30 秒窗口。
  assert.ok(!shouldCount(1000, 5999, 5000));
  assert.ok(shouldCount(1000, 6000, 5000));
  assert.ok(!shouldCount(1000, 1999, 1000));
  assert.ok(shouldCount(1000, 2000, 1000));
});
test("独立复制地址，不包含端口和路径", () => {
  assert.equal(ipAddress("http://192.0.2.10:8080/docs"), "192.0.2.10");
  assert.equal(ipAddress("https://[2001:db8::1]:80"), "2001:db8::1");
  assert.equal(ipAddress("https://example.org"), "");
});

test("最近添加按 UUIDv7 时间降序并保留置顶优先", () => {
  const make = (id, pinned = 0) => ({
    ...sites[0],
    id,
    pinned,
  });
  const base = "01900000-0000-7000-8000-000000000000";
  const older = make("018f0000-0000-7000-8000-000000000001");
  const newer = make("01910000-0000-7000-8000-000000000002");
  const pinned = make("01800000-0000-7000-8000-000000000003", 1);
  assert.equal(addedAt(older.id)?.getTime(), 0x018f00000000);
  assert.equal(addedAt(newer.id)?.getTime(), 0x019100000000);
  assert.equal(addedAt("not-a-uuid"), undefined);
  assert.deepEqual(
    ordered([older, newer, pinned], "添加时间", {}).map((s) => s.id),
    [pinned.id, newer.id, older.id],
  );
});

test("收藏排序保留隐藏位置且不修改共享卡片", async () => {
  const { moveFavorite } = await import("../src/utils/order.ts");
  const saved = ["1", "hidden", "2", "3"];
  assert.deepEqual(moveFavorite(saved, ["1", "2", "3"], "3", "1"), [
    "3",
    "hidden",
    "1",
    "2",
  ]);
  assert.deepEqual(saved, ["1", "hidden", "2", "3"]);
  assert.equal(moveFavorite(saved, ["1", "2"], "hidden", "1"), undefined);
});
