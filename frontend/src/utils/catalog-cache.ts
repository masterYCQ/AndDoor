import type { Page, CatalogState } from "../api/catalog";
import { isCoverImage } from './cover-image.ts';

const DATABASE = "anydoor.catalog";
const STORE = "snapshots";
const KEY = "current";
const FORMAT = 1;
const TIMEOUT = 1800;
export type Snapshot = { state: CatalogState; page: Page; bytes: number };

/** 每次事务结束关闭连接。浏览器限制、版本阻塞或配额异常不应阻塞目录使用。 */
function transact(
  mode: IDBTransactionMode,
  action: (store: IDBObjectStore) => IDBRequest,
): Promise<unknown> {
  return new Promise((resolve, reject) => {
    const request = indexedDB.open(DATABASE, 1);
    let stopped = false,
      tx: IDBTransaction | undefined;
    const timer = window.setTimeout(() => {
      fail();
      if (tx) {
        try {
          tx.abort();
        } catch {
          /* 事务已完成时无需取消。 */
        }
      }
    }, TIMEOUT);
    function fail() {
      stopped = true;
      window.clearTimeout(timer);
      reject(new Error("浏览器目录缓存不可用"));
    }
    request.onupgradeneeded = () => request.result.createObjectStore(STORE);
    request.onerror = request.onblocked = fail;
    request.onsuccess = () => {
      const db = request.result;
      if (stopped) {
        db.close();
        return;
      }
      try {
        tx = db.transaction(STORE, mode);
        tx.onabort = fail;
        const operation = action(tx.objectStore(STORE));
        tx.oncomplete = () => {
          window.clearTimeout(timer);
          resolve(operation.result);
        };
      } catch {
        fail();
      } finally {
        db.close();
      }
    };
  });
}

function record(value: unknown): value is Record<string, unknown> {
  return !!value && typeof value === "object" && !Array.isArray(value);
}
function count(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0;
}
/** 校验版本及汇总数据，避免意外复用不兼容的目录。 */
export function validState(s: unknown): s is CatalogState {
  return (
    record(s) &&
    typeof s.generation === "string" &&
    s.generation.length > 0 &&
    count(s.version) &&
    count(s.total) &&
    count(s.visits) &&
    count(s.deleted) &&
    s.deleted <= s.total
  );
}
export function sameState(a: CatalogState, b: CatalogState) {
  return (
    a.generation === b.generation &&
    a.version === b.version &&
    a.total === b.total &&
    a.deleted === b.deleted &&
    a.visits === b.visits
  );
}
function validPage(page: unknown, state: CatalogState): page is Page {
  if (
    !record(page) ||
    page.version !== state.version ||
    page.total !== state.total - state.deleted ||
    !Array.isArray(page.categories) ||
    !Array.isArray(page.items) ||
    page.items.length !== page.total
  )
    return false;
  const ids = new Set<string>(),
    groups = new Set<string>();
  for (const g of page.categories) {
    if (
      !record(g) ||
      typeof g.id !== "string" ||
      groups.has(g.id) ||
      typeof g.name !== "string" ||
      !(g.builtin === 0 || g.builtin === 1)
    )
      return false;
    groups.add(g.id);
  }
  for (const s of page.items) {
    if (
      !record(s) ||
      typeof s.id !== "string" ||
      ids.has(s.id) ||
      typeof s.category_id !== "string" ||
      !groups.has(s.category_id) ||
      s.deleted_at !== null ||
      !count(s.position) ||
      !count(s.version) ||
      !count(s.visit_count) ||
      (s.cover != null && (typeof s.cover !== "string" || s.cover.length > 512)) ||
      (s.cover_image == null ? s.cover_source != null :
        !isCoverImage(s.cover_image) || s.cover != null ||
        (s.cover_source !== 'upload' && s.cover_source !== 'screenshot')) ||
      !(s.pinned === 0 || s.pinned === 1)
    )
      return false;
    if (
      ![
        "name",
        "icon",
        "owner",
        "contact",
        "description",
        "pinyin",
        "initials",
        "updated_at",
      ].every((k) => typeof s[k] === "string") ||
      typeof s.url !== "string" ||
      !URL.canParse(s.url) ||
      !/^https?:\/\//i.test(s.url)
    )
      return false;
    ids.add(s.id);
  }
  return true;
}

// 用于发现存储损坏，不作为身份验证。普通 HTTP 内网也能执行。
function checksum(bytes: Uint8Array) {
  let hash = 2166136261;
  for (const byte of bytes) hash = Math.imul(hash ^ byte, 16777619);
  return hash;
}
/** 仅保存正常目录。回收站条目、访问偏好与收藏均不进入快照。 */
export async function storeSnapshot(
  state: CatalogState,
  source: Page,
): Promise<Snapshot> {
  const items = source.items.filter((s) => !s.deleted_at);
  const page = {
    version: source.version,
    items,
    total: items.length,
    categories: source.categories,
  };
  const payload = JSON.stringify({ state, page });
  const bytes = new TextEncoder().encode(payload);
  await transact("readwrite", (store) =>
    store.put({ format: FORMAT, payload, checksum: checksum(bytes) }, KEY),
  );
  return { state, page, bytes: bytes.length };
}
/** 损坏或跨版本的数据不参与渲染，联网后由新快照覆盖。 */
export async function readSnapshot(): Promise<Snapshot | undefined> {
  const row = await transact("readonly", (store) => store.get(KEY));
  if (!record(row) || row.format !== FORMAT || typeof row.payload !== "string")
    return;
  const bytes = new TextEncoder().encode(row.payload);
  if (row.checksum !== checksum(bytes)) return;
  let value: unknown;
  try {
    value = JSON.parse(row.payload);
  } catch {
    return;
  }
  if (
    record(value) &&
    validState(value.state) &&
    validPage(value.page, value.state)
  )
    return { state: value.state, page: value.page, bytes: bytes.length };
}
/** 仅删除当前浏览器的可重建目录。 */
export async function clearSnapshot() {
  await transact("readwrite", (store) => store.delete(KEY));
}
