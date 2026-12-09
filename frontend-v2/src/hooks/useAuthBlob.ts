"use client";

/**
 * Fetch file bytes with a Bearer header and return them as an object URL.
 *
 * Why this detour is needed: `<img src>` cannot send an Authorization header,
 * and the content endpoint requires one. So the hook fetches the
 * bytes via fetch and passes on a blob: URL that the image element
 * can display.
 *
 * It used to live locally in FilePreview.tsx; when building the chat attachment tiles
 * (19.08.2026) it became a shared hook, instead of writing the 35 lines a
 * second time. The object URL is released on cleanup —
 * without that every preview leaks memory for as long as the tab is open.
 */
import { useEffect, useState } from "react";
import { getToken } from "@/lib/api";

/**
 * @param type Optional: the type the bytes get, whatever the server sent.
 *   FilePreview passes the type the file NAME stands for (`image/png` for a
 *   `.png`), because the server may type a file by a symlink's target — an
 *   SVG named `chart.png` must not be drawn as an SVG.
 */
export function useAuthBlob(
  url: string | null,
  type?: string,
): { blobUrl: string | null; loading: boolean; error: boolean } {
  const [blobUrl, setBlobUrl] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(false);

  useEffect(() => {
    if (!url) return;
    let active = true;
    let objectUrl: string | null = null;
    setLoading(true);
    setError(false);

    fetch(url, { headers: { Authorization: `Bearer ${getToken()}` } })
      .then((r) => {
        if (!r.ok) throw new Error(`${r.status}`);
        return r.blob();
      })
      .then((blob) => {
        if (!active) return;
        // slice() re-types without copying the bytes.
        objectUrl = URL.createObjectURL(type ? blob.slice(0, blob.size, type) : blob);
        setBlobUrl(objectUrl);
        setLoading(false);
      })
      .catch(() => {
        if (!active) return;
        setError(true);
        setLoading(false);
      });

    return () => {
      active = false;
      if (objectUrl) URL.revokeObjectURL(objectUrl);
      setBlobUrl(null);
    };
  }, [url, type]);

  return { blobUrl, loading, error };
}
