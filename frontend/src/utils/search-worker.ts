import {
  indexSite,
  rankIndex,
  type Preferences,
  type SearchDoc,
} from "./search";

type Message =
  | { version: number; docs: SearchDoc[] }
  | { version: number; seq: number; query: string; prefs: Preferences };
let index: ReturnType<typeof indexSite>[] = [];
let version = -1;
self.onmessage = ({ data }: MessageEvent<Message>) => {
  if ("docs" in data) {
    index = data.docs.filter((s) => !s.deleted_at).map(indexSite);
    version = data.version;
  } else if (data.version === version) {
    self.postMessage({
      version,
      seq: data.seq,
      ...rankIndex(index, data.query, data.prefs),
    });
  }
};
