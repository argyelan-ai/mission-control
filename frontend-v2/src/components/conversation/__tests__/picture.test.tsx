import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { SentAttachment } from "@/lib/chatCore/types";
import de from "../../../../messages/de.json";
import en from "../../../../messages/en.json";

vi.unmock("next-intl");

const { NextIntlClientProvider } = await import("next-intl");
const { ChatId, PictureGroup, SentFile, remember } = await import("../Picture");

const fetchMock = vi.fn();
const createObjectURL = vi.fn();
const revokeObjectURL = vi.fn();
const originalCreate = Object.getOwnPropertyDescriptor(URL, "createObjectURL");
const originalRevoke = Object.getOwnPropertyDescriptor(URL, "revokeObjectURL");

const okBlob = () =>
  ({
    ok: true,
    status: 200,
    blob: async () => new Blob(["x"], { type: "image/png" }),
  }) as unknown as Response;

let seq = 0;
const pic = (name: string, id = `pic-${++seq}`): SentAttachment => ({ id, name, mime: "image/png" });

function renderPictures(attachments: SentAttachment[], locale: "en" | "de" = "en") {
  return render(
    <NextIntlClientProvider locale={locale} messages={locale === "de" ? de : en}>
      <ChatId.Provider value="c">
        <PictureGroup attachments={attachments}>
          <ul>
            {attachments.map((a) => (
              <li key={a.id}>
                <SentFile file={a} />
              </li>
            ))}
          </ul>
        </PictureGroup>
      </ChatId.Provider>
    </NextIntlClientProvider>,
  );
}

function pointer(el: Element, type: string, id: number, x: number, y: number) {
  const ev = new Event(type, { bubbles: true }) as Event & Record<string, number>;
  Object.assign(ev, { pointerId: id, clientX: x, clientY: y, button: 0 });
  act(() => {
    el.dispatchEvent(ev);
  });
}

/** Escape as a person presses it: at the element that has the focus. */
const escape = () => userEvent.keyboard("{Escape}");
const entry = () => waitFor(() => expect(window.history.state?.__mcPicture).toEqual(expect.any(String)));

const opened = (name: string) => screen.findByRole("button", { name });

async function settleHistory() {
  await waitFor(() => expect(window.history.state?.__mcPicture).toBeUndefined());
}

beforeEach(() => {
  fetchMock.mockReset();
  fetchMock.mockResolvedValue(okBlob());
  vi.stubGlobal("fetch", fetchMock);
  vi.stubGlobal("scrollTo", vi.fn());
  let n = 0;
  createObjectURL.mockReset();
  createObjectURL.mockImplementation(() => `blob:picture-${++n}`);
  revokeObjectURL.mockReset();
  Object.defineProperty(URL, "createObjectURL", { value: createObjectURL, configurable: true, writable: true });
  Object.defineProperty(URL, "revokeObjectURL", { value: revokeObjectURL, configurable: true, writable: true });
  window.history.replaceState({ page: "chat" }, "", "/conversation");
  document.body.style.position = "";
  document.body.style.top = "";
  document.body.style.left = "";
  document.body.style.right = "";
  document.body.style.width = "";
  document.body.style.overflow = "";
});

afterEach(async () => {
  cleanup();
  await new Promise((resolve) => setTimeout(resolve, 10));
  vi.unstubAllGlobals();
  if (originalCreate) Object.defineProperty(URL, "createObjectURL", originalCreate);
  else delete (URL as unknown as { createObjectURL?: unknown }).createObjectURL;
  if (originalRevoke) Object.defineProperty(URL, "revokeObjectURL", originalRevoke);
  else delete (URL as unknown as { revokeObjectURL?: unknown }).revokeObjectURL;
  document.body.style.position = "";
  document.body.style.top = "";
  document.body.style.left = "";
  document.body.style.right = "";
  document.body.style.width = "";
  document.body.style.overflow = "";
});

it("opens by click, Enter and Space with the right name", async () => {
  renderPictures([pic("shot.png")]);
  const tile = await opened("Open picture shot.png");
  fireEvent.click(tile);
  expect(screen.getByRole("dialog", { name: "shot.png" })).toBeInTheDocument();
  expect(screen.getByText("shot.png")).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Close" }));
  expect(screen.queryByRole("dialog")).toBeNull();
  await settleHistory();

  tile.focus();
  await userEvent.keyboard("{Enter}");
  expect(screen.getByRole("dialog", { name: "shot.png" })).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Close" }));
  await settleHistory();

  tile.focus();
  await userEvent.keyboard(" ");
  expect(screen.getByRole("dialog", { name: "shot.png" })).toBeInTheDocument();
});

it("a picture from this page is a button too and uses its local blob", async () => {
  const id = `own-${++seq}`;
  remember(id, new File(["x"], "own.png", { type: "image/png" }));
  renderPictures([{ id, name: "own.png", mime: "image/png" }]);
  const tile = await opened("Open picture own.png");
  expect(fetchMock).not.toHaveBeenCalled();
  const tileSrc = tile.querySelector("img")!.getAttribute("src");
  fireEvent.click(tile);
  const dialog = screen.getByRole("dialog", { name: "own.png" });
  expect(within(dialog).getByRole("img", { name: "own.png" })).toHaveAttribute("src", tileSrc);
  expect(createObjectURL).toHaveBeenCalledTimes(1);
});

it("stays the name tile and no button while the picture loads", async () => {
  let release!: (value: Response) => void;
  fetchMock.mockReset();
  fetchMock.mockImplementationOnce(() => new Promise<Response>((resolve) => (release = resolve)));
  renderPictures([pic("slow.png")]);
  const placeholder = screen.getByRole("img", { name: "slow.png" });
  expect(placeholder).toHaveClass("size-16");
  expect(screen.queryByRole("button", { name: "Open picture slow.png" })).toBeNull();
  release(okBlob());
  await opened("Open picture slow.png");
});

it("Escape, the button and a tap beside the picture close it, a tap on the picture does not", async () => {
  renderPictures([pic("one.png")]);
  const tile = await opened("Open picture one.png");

  fireEvent.click(tile);
  let dialog = screen.getByRole("dialog", { name: "one.png" });
  fireEvent.click(within(dialog).getByRole("img", { name: "one.png" }));
  expect(screen.getByRole("dialog", { name: "one.png" })).toBeInTheDocument();
  fireEvent.click(screen.getByTestId("picture-stage"));
  expect(screen.queryByRole("dialog")).toBeNull();
  await settleHistory();

  fireEvent.click(tile);
  fireEvent.click(screen.getByRole("button", { name: "Close" }));
  expect(screen.queryByRole("dialog")).toBeNull();
  await settleHistory();

  fireEvent.click(tile);
  dialog = screen.getByRole("dialog", { name: "one.png" });
  await escape();
  expect(screen.queryByRole("dialog")).toBeNull();
});

it("focus goes into the overlay and returns to the tile afterwards", async () => {
  renderPictures([pic("one.png")]);
  const tile = await opened("Open picture one.png");
  tile.focus();
  fireEvent.click(tile);
  await waitFor(() => expect(screen.getByRole("button", { name: "Close" })).toHaveFocus());
  for (let i = 0; i < 5; i++) {
    await userEvent.tab();
    await waitFor(() => expect(screen.getByRole("dialog")).toContainElement(document.activeElement as HTMLElement));
  }
  await escape();
  expect(screen.queryByRole("dialog")).toBeNull();
  await waitFor(() => expect(tile).toHaveFocus());
});

it("the phone's back closes the overlay and does not leave the chat", async () => {
  renderPictures([pic("one.png")]);
  fireEvent.click(await opened("Open picture one.png"));
  await entry();
  window.history.back();
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  await new Promise((resolve) => setTimeout(resolve, 20));
  expect(window.history.state).toEqual({ page: "chat" });
});

it("never takes back a page that was opened in the meantime", async () => {
  const back = vi.spyOn(window.history, "back");
  try {
    const { unmount } = renderPictures([pic("one.png")]);
    fireEvent.click(await opened("Open picture one.png"));
    await entry();
    window.history.pushState({ page: "elsewhere" }, "", "/conversation?elsewhere");
    unmount();
    expect(back).not.toHaveBeenCalled();
  } finally {
    back.mockRestore();
  }
});

it("closing in another way leaves no extra history entry", async () => {
  const back = vi.spyOn(window.history, "back");
  try {
    renderPictures([pic("one.png")]);
    const tile = await opened("Open picture one.png");
    fireEvent.click(tile);
    await entry();
    await escape();
    expect(screen.queryByRole("dialog")).toBeNull();
    await waitFor(() => expect(back).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(window.history.state).toEqual({ page: "chat" }));
    expect(back).toHaveBeenCalledTimes(1);
  } finally {
    back.mockRestore();
  }
});

it("next and previous page through the message's pictures and stop at the ends", async () => {
  renderPictures([pic("one.png"), pic("two.png"), pic("three.png")]);
  await opened("Open picture three.png");
  fireEvent.click(screen.getByRole("button", { name: "Open picture two.png" }));
  let dialog = screen.getByRole("dialog", { name: "two.png" });
  expect(screen.getByText("2 of 3")).toBeInTheDocument();
  expect(within(dialog).getByRole("img", { name: "two.png" })).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Previous picture" })).toBeEnabled();
  expect(screen.getByRole("button", { name: "Next picture" })).toBeEnabled();

  fireEvent.click(screen.getByRole("button", { name: "Next picture" }));
  expect(screen.getByText("3 of 3")).toBeInTheDocument();
  expect(within(screen.getByRole("dialog")).getByRole("img", { name: "three.png" })).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Next picture" })).toBeDisabled();

  fireEvent.click(screen.getByRole("button", { name: "Previous picture" }));
  fireEvent.click(screen.getByRole("button", { name: "Previous picture" }));
  expect(screen.getByText("1 of 3")).toBeInTheDocument();
  expect(within(screen.getByRole("dialog")).getByRole("img", { name: "one.png" })).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Previous picture" })).toBeDisabled();

  fireEvent.keyDown(window, { key: "ArrowRight" });
  expect(screen.getByText("2 of 3")).toBeInTheDocument();
  fireEvent.keyDown(window, { key: "ArrowLeft" });
  expect(screen.getByText("1 of 3")).toBeInTheDocument();
  fireEvent.keyDown(window, { key: "ArrowLeft" });
  expect(screen.getByText("1 of 3")).toBeInTheDocument();
});

it("one picture shows no arrows and no counter", async () => {
  renderPictures([pic("solo.png")]);
  const tile = await opened("Open picture solo.png");
  fireEvent.click(tile);
  expect(screen.queryByRole("button", { name: "Next picture" })).toBeNull();
  expect(screen.queryByRole("button", { name: "Previous picture" })).toBeNull();
  expect(screen.queryByText(/of 1$/)).toBeNull();
});

it("a sideways swipe on touch pages, and not past the ends", async () => {
  renderPictures([pic("one.png"), pic("two.png")]);
  await opened("Open picture two.png");
  fireEvent.click(screen.getByRole("button", { name: "Open picture one.png" }));
  const stage = screen.getByTestId("picture-stage");

  const capture = vi.fn();
  (stage as unknown as { setPointerCapture: unknown }).setPointerCapture = capture;
  pointer(stage, "pointerdown", 1, 200, 200);
  pointer(stage, "pointerup", 1, 120, 205);
  // A captured pointer sends the tap on an arrow to the stage, which closes the picture.
  expect(capture).not.toHaveBeenCalled();
  expect(screen.getByText("2 of 2")).toBeInTheDocument();

  pointer(stage, "pointerdown", 2, 200, 200);
  pointer(stage, "pointerup", 2, 280, 205);
  expect(screen.getByText("1 of 2")).toBeInTheDocument();

  pointer(stage, "pointerdown", 3, 120, 200);
  pointer(stage, "pointerup", 3, 200, 205);
  expect(screen.getByText("1 of 2")).toBeInTheDocument();

  pointer(stage, "pointerdown", 4, 200, 200);
  pointer(stage, "pointerup", 4, 120, 205);
  pointer(stage, "pointerdown", 5, 200, 200);
  pointer(stage, "pointerup", 5, 120, 205);
  expect(screen.getByText("2 of 2")).toBeInTheDocument();
});

it("save downloads the file under its real name with the tile's blob", async () => {
  const clicked: HTMLAnchorElement[] = [];
  const orig = HTMLAnchorElement.prototype.click;
  HTMLAnchorElement.prototype.click = function () {
    clicked.push(this);
  };
  try {
    renderPictures([pic("diagram final.png")]);
    const tile = await opened("Open picture diagram final.png");
    const tileSrc = tile.querySelector("img")!.getAttribute("src");
    expect(fetchMock).toHaveBeenCalledTimes(1);
    fireEvent.click(tile);
    const dialog = screen.getByRole("dialog", { name: "diagram final.png" });
    expect(within(dialog).getByRole("img", { name: "diagram final.png" })).toHaveAttribute("src", tileSrc);
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(clicked).toHaveLength(1);
    expect(clicked[0].download).toBe("diagram final.png");
    expect(clicked[0].href).toContain(tileSrc!);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  } finally {
    HTMLAnchorElement.prototype.click = orig;
  }
});

it("asks the server once per picture and reuses the tile's blob in the overlay", async () => {
  renderPictures([pic("one.png"), pic("two.png"), pic("three.png")]);
  await opened("Open picture three.png");
  await opened("Open picture two.png");
  await opened("Open picture one.png");
  expect(fetchMock).toHaveBeenCalledTimes(3);
  expect(new Set(fetchMock.mock.calls.map((call) => String(call[0]))).size).toBe(3);
  fireEvent.click(screen.getByRole("button", { name: "Open picture one.png" }));
  fireEvent.click(screen.getByRole("button", { name: "Next picture" }));
  fireEvent.click(screen.getByRole("button", { name: "Next picture" }));
  expect(fetchMock).toHaveBeenCalledTimes(3);
});

it("a picture that cannot be loaded stays the name tile and is no button", async () => {
  fetchMock.mockReset();
  fetchMock.mockRejectedValueOnce(new Error("no"));
  renderPictures([pic("broken.png")]);
  await waitFor(() => expect(screen.queryByRole("img", { name: "broken.png" })).toBeNull());
  expect(screen.getByText("broken.png")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Open picture broken.png" })).toBeNull();
});

it("a picture the browser cannot draw becomes the name tile", async () => {
  renderPictures([pic("bad.png")]);
  const tile = await opened("Open picture bad.png");
  fireEvent.error(tile.querySelector("img")!);
  await waitFor(() => expect(screen.queryByRole("button", { name: "Open picture bad.png" })).toBeNull());
  expect(screen.getByText("bad.png")).toBeInTheDocument();
});

it("a picture that breaks the moment it is on the page stays the name tile", async () => {
  // The browser may say so before React has run the effects of that render.
  const watch = new MutationObserver((changes) => {
    for (const c of changes) for (const n of c.addedNodes) if (n instanceof HTMLElement) n.querySelector("img")?.dispatchEvent(new Event("error"));
  });
  watch.observe(document.body, { childList: true, subtree: true });
  try {
    renderPictures([pic("bad.png")]);
    await waitFor(() => expect(screen.getByText("bad.png")).toBeInTheDocument());
    await new Promise((done) => setTimeout(done, 50));
    expect(screen.getByText("bad.png")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Open picture bad.png" })).toBeNull();
  } finally {
    watch.disconnect();
  }
});

it("speaks German", async () => {
  renderPictures([pic("bild.png"), pic("zwei.png")], "de");
  const tile = await screen.findByRole("button", { name: "Bild bild.png öffnen" }); // lang-de-ok
  await screen.findByRole("button", { name: "Bild zwei.png öffnen" }); // lang-de-ok
  fireEvent.click(tile);
  expect(screen.getByRole("dialog", { name: "bild.png" })).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Schliessen" })).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Speichern" })).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Nächstes Bild" })).toBeInTheDocument(); // lang-de-ok
  expect(screen.getByRole("button", { name: "Vorheriges Bild" })).toBeInTheDocument();
  expect(screen.getByText("1 von 2")).toBeInTheDocument();
  expect(JSON.stringify(de.conversation.picture)).not.toContain("ß"); // lang-de-ok
});
