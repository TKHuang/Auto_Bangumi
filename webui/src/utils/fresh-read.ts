let writes = 0;

/** Called for every API request that may change data (any non-GET). */
export function noteWrite() {
  writes += 1;
}

export interface FreshRead {
  /**
   * Load unless the last load is still fresh; callers that ask while a load
   * runs share it. `force` loads again even then.
   */
  read(options?: { force?: boolean }): Promise<void>;
}

/**
 * A load that stays fresh for `ttl` ms after it started, until any write
 * request goes out. A load that throws or returns
 * `false` (it read nothing usable) is not fresh, so the next read retries.
 */
export function freshRead(
  load: () => Promise<boolean | void>,
  ttl: number
): FreshRead {
  let inflight: Promise<void> | null = null;
  let latest = 0;
  let freshUntil = Number.NEGATIVE_INFINITY;
  let writesAtLoad = -1;

  function isFresh() {
    return writesAtLoad === writes && Date.now() < freshUntil;
  }

  async function read({ force = false }: { force?: boolean } = {}) {
    if (!force) {
      if (inflight) return inflight;
      if (isFresh()) return;
    }
    const startedAt = Date.now();
    const startWrites = writes;
    const id = ++latest;
    const current = (async () => {
      let ok: boolean | void = false;
      try {
        ok = await load();
      } finally {
        // A read that a newer one overtook says nothing about freshness.
        if (id === latest) {
          freshUntil =
            ok === false ? Number.NEGATIVE_INFINITY : startedAt + ttl;
          writesAtLoad = startWrites;
        }
      }
    })();
    inflight = current;
    try {
      await current;
    } finally {
      if (id === latest) inflight = null;
    }
  }

  return { read };
}
