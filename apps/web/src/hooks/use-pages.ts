"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import type { Page } from "@/lib/api/admin";

/** Loads a list page by page. `load` must be the same function on every render. */
export function usePages<T extends { id: string | number }>(
  load: (offset: number) => Promise<Page<T>>,
) {
  const [items, setItems] = useState<T[] | null>(null);
  const [total, setTotal] = useState(0);
  const [error, setError] = useState<string | null>(null);
  // Only the newest request may change what is shown.
  const latest = useRef(0);

  const get = useCallback(
    async (offset: number) => {
      const number = ++latest.current;
      try {
        const page = await load(offset);
        if (number !== latest.current) return;
        setItems((current) => {
          const known = offset ? (current ?? []) : [];
          const ids = new Set(known.map((item) => item.id));
          // Newer records shift the pages, so one can arrive twice.
          return [...known, ...page.items.filter((item) => !ids.has(item.id))];
        });
        setTotal(page.total);
        setError(null);
      } catch (problem) {
        if (number !== latest.current) return;
        setError(problem instanceof Error ? problem.message : "The list could not be loaded.");
      }
    },
    [load],
  );

  useEffect(() => {
    void get(0);
    return () => {
      latest.current += 1;
    };
  }, [get]);

  return {
    items,
    total,
    error,
    refresh: useCallback(() => get(0), [get]),
    more: () => get(items?.length ?? 0),
  };
}
