import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";

import { DemoClient } from "../../api/demo";
import { MediaProvider, useMusicStore } from "../../media/MediaContext";
import type { YandexShow } from "../../media/types";
import { YandexOverlay } from "./YandexOverlay";

vi.mock("./MusicView", () => ({ MusicView: () => <div>Поиск</div> }));
afterEach(cleanup);

const lyrics: YandexShow = {
  view: "lyrics", title: "Трек", synced: true, lines: [{ time: 0, text: "Припев" }],
};

function Controls() {
  const music = useMusicStore();
  return <>
    <button onClick={() => music.setState({ status: "playing", yandexShow: { ...lyrics } })}>Текст</button>
    <button onClick={() => music.getState().setYandexShow({ view: "search" })}>Искать</button>
  </>;
}

test.each(["Escape", "Закрыть", "Искать"])("подпевание сбрасывается при выходе через %s", (exit) => {
  const client = new DemoClient();
  const call = vi.spyOn(client, "call");
  render(<MediaProvider client={client}><Controls /><YandexOverlay /></MediaProvider>);
  const click = (name: string) => fireEvent.click(screen.getByRole("button", { name }));
  click("Текст");
  click("Подпевать");
  expect(call).toHaveBeenCalledWith("sing_line", { text: "Припев" });
  click("Текст");
  expect(screen.getByText("Сакура подпевает")).toBeTruthy();
  if (exit === "Escape") fireEvent.keyDown(window, { key: exit });
  else click(exit);
  expect(screen.queryByRole("dialog", { name: "Текст песни" })).toBeNull();
  click("Текст");
  expect(screen.getByText("Подпевать")).toBeTruthy();
  expect(call.mock.calls.filter(([method]) => method === "sing_line")).toHaveLength(1);
});
