"use client";

import { useEffect, useState } from "react";
import { useLocale, useTranslations } from "next-intl";
import { IconFile } from "@tabler/icons-react";
import { Dialog } from "@/components/foundation/Overlay";
import { computerRefusal, downloadPlaceFile, pictureMime, placeFileUrl, type PlaceFile } from "@/lib/chatCore/computer";
import { callBlob } from "@/lib/chatCore/transport";
import { chatRowTime } from "@/lib/chatList";
import { formatBytes } from "@/lib/utils";
import { reasonText } from "./format";
import type { PlaceFilesState } from "./usePlaceFiles";

const DOWNLOAD_TIMEOUT_MS = 120_000;

const baseName = (path: string) => path.slice(path.lastIndexOf("/") + 1);
const folderOf = (path: string): string | null => {
  const at = path.lastIndexOf("/");
  return at < 0 ? null : path.slice(0, at);
};

/** One picture of the folder, shown inline in a plain foundation window. */
function PlacePicture({ chatId, file, mime, onClose }: { chatId: string; file: PlaceFile; mime: string; onClose: () => void }) {
  const t = useTranslations("conversation");
  const common = useTranslations("common");
  const [url, setUrl] = useState<string | null>(null);
  const [reason, setReason] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    let live = true;
    let made: string | null = null;
    const abort = new AbortController();
    setLoading(true);
    setReason(null);
    setUrl(null);
    callBlob(placeFileUrl(chatId, file.path), { signal: abort.signal }, DOWNLOAD_TIMEOUT_MS).then(
      (blob) => {
        if (!live) return;
        made = URL.createObjectURL(mime ? blob.slice(0, blob.size, mime) : blob);
        setUrl(made);
        setLoading(false);
      },
      (error) => {
        if (!live) return;
        setReason(computerRefusal(error));
        setLoading(false);
      },
    );
    return () => {
      live = false;
      abort.abort();
      if (made) URL.revokeObjectURL(made);
    };
  }, [chatId, file.path, mime]);

  const name = baseName(file.path);
  return (
    <Dialog title={name} open onOpenChange={(next) => !next && onClose()}>
      <div className="flex min-h-32 items-center justify-center">
        {loading ? (
          <p className="text-sm text-ui-muted-foreground">{common("loading")}</p>
        ) : reason ? (
          <p role="alert" className="text-sm text-ui-destructive">
            {reasonText(t, reason)}
          </p>
        ) : url ? (
          // eslint-disable-next-line @next/next/no-img-element
          <img src={url} alt={name} className="max-h-[70vh] w-auto max-w-full rounded-md object-contain" />
        ) : null}
      </div>
    </Dialog>
  );
}

/**
 * The Files page of a chat's own computer (ADR-121): every file of its files
 * folder, newest first. A picture opens in the viewer; every other file is
 * saved under its own name — HTML and SVG are never drawn here. The list is
 * read again when a turn ends while the page is open.
 */
export function ChatFilesPage({
  chatId,
  files,
  reload,
}: {
  chatId: string;
  files: PlaceFilesState;
  reload: () => void;
}) {
  const t = useTranslations("conversation");
  const locale = useLocale();
  const { status, list, reason } = files;
  const [viewing, setViewing] = useState<PlaceFile | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [problem, setProblem] = useState<string | null>(null);

  useEffect(() => setProblem(null), [chatId]);

  const save = async (file: PlaceFile) => {
    if (busy) return;
    setProblem(null);
    setBusy(file.path);
    try {
      await downloadPlaceFile(chatId, file.path);
    } catch (error) {
      const code = computerRefusal(error);
      setProblem(reasonText(t, code));
      if (code === "file_unknown") reload();
    } finally {
      setBusy(null);
    }
  };

  if (status === "idle" || status === "loading") {
    return (
      <p data-region="files-loading" className="px-3 py-2 text-sm text-ui-muted-foreground">
        {t("computerFiles.loading")}
      </p>
    );
  }
  if (status === "failed" || !list) {
    return (
      <p role="alert" data-region="files-problem" className="px-3 py-2 text-sm text-ui-destructive">
        {reasonText(t, reason)}
      </p>
    );
  }
  const now = new Date();
  return (
    <div className="flex flex-col gap-2">
      {problem ? (
        <p role="alert" data-region="files-problem" className="px-3 text-sm text-ui-destructive">
          {problem}
        </p>
      ) : null}
      {list.files.length === 0 ? (
        <div data-region="files-empty" className="flex flex-col gap-1 px-3 py-2">
          <p className="text-sm text-ui-foreground">{t("computerFiles.empty")}</p>
          <p className="text-sm text-ui-muted-foreground">{t("computerFiles.emptyHint")}</p>
        </div>
      ) : (
        <ul className="flex flex-col" aria-label={t("computerFiles.title")}>
          {list.files.map((file) => {
            const mime = pictureMime(file.path);
            const folder = folderOf(file.path);
            const time = chatRowTime(file.modified, locale, now);
            return (
              <li key={file.path}>
                <button
                  type="button"
                  data-file={file.path}
                  disabled={busy === file.path}
                  onClick={() => (mime ? setViewing(file) : void save(file))}
                  className="flex min-h-12 w-full items-center gap-3 rounded-lg px-3 py-1 text-left outline-none transition-colors hover:bg-ui-muted focus-visible:bg-ui-muted disabled:opacity-50"
                >
                  <IconFile aria-hidden stroke={1.75} className="size-4 shrink-0 text-ui-muted-foreground" />
                  <span className="flex min-w-0 flex-1 flex-col">
                    <span className="truncate text-sm text-ui-foreground">{baseName(file.path)}</span>
                    {folder ? <span className="truncate text-xs text-ui-muted-foreground">{folder}</span> : null}
                  </span>
                  <span className="flex shrink-0 flex-col items-end text-xs tabular-nums text-ui-muted-foreground">
                    <span>{formatBytes(file.size)}</span>
                    {time ? <span>{time}</span> : null}
                  </span>
                </button>
              </li>
            );
          })}
        </ul>
      )}
      {list.truncated ? <p className="px-3 text-xs text-ui-muted-foreground">{t("computerFiles.truncated")}</p> : null}
      {viewing ? (
        <PlacePicture
          chatId={chatId}
          file={viewing}
          mime={pictureMime(viewing.path) ?? "image/*"}
          onClose={() => setViewing(null)}
        />
      ) : null}
    </div>
  );
}
