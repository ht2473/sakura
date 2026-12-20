import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, test } from "vitest";

import type { CoreClient, Listener } from "../../api/client";
import { DemoClient } from "../../api/demo";
import type { CoreEvent } from "../../api/types";
import { MusicView } from "../../components/media/MusicView";
import { MediaProvider, useMediaMeta, useMusicStore } from "../../media/MediaContext";
import type { Track } from "../../media/types";
import { MusicWidget } from "./MusicWidget";

import { prefsStore } from "../../layout/prefs";

// Эти тесты — про медиатеку Сакуры; панель Яндекс.Музыки — в music/YandexBar.test.tsx.
beforeEach(() => prefsStore.getState().set("musicSource", "sakura"));
afterEach(cleanup);

const tracks: Track[] = [1, 2].map((id) => ({ id, source: "local", title: `Песня ${id}`, artist: "Артист", album: "", duration: 120 }));

function Harness() {
  const m = useMusicStore();
  return <button type="button" onClick={() => void m.getState().playTracks(tracks)}>старт</button>;
}

test("без очереди — «Ничего не играет», кнопки неактивны; с очередью управляет воспроизведением", async () => {
  render(<MediaProvider client={new DemoClient("normal")}><Harness /><MusicWidget /></MediaProvider>);
  expect(screen.getByText("Ничего не играет")).toBeTruthy();
  expect((screen.getByLabelText("Играть") as HTMLButtonElement).disabled).toBe(true);
  await act(async () => { fireEvent.click(screen.getByText("старт")); });
  expect(screen.getByText("Песня 1")).toBeTruthy();
  expect(screen.getByLabelText("Пауза")).toBeTruthy();
  await act(async () => { fireEvent.click(screen.getByLabelText("Пауза")); });
  expect(screen.getByLabelText("Играть")).toBeTruthy();
  await act(async () => { fireEvent.click(screen.getByLabelText("Следующий")); });
  expect(screen.getByText("Песня 2")).toBeTruthy();
  fireEvent.click(screen.getByLabelText("Перемешать"));
  expect(screen.getByLabelText("Перемешать").getAttribute("aria-pressed")).toBe("true");
});

class EventClient extends DemoClient {
  hooks: Listener[] = [];
  override onEvent(cb: Listener) {
    this.hooks.push(cb);
    return super.onEvent(cb);
  }
  push(ev: CoreEvent) {
    this.hooks.forEach((l) => l(ev));
  }
}

function Duck() {
  const d = useMediaMeta((s) => s.duck.music);
  return <span>duck {d}</span>;
}

test("команды ядра media_command и приглушение audio_duck", async () => {
  const c = new EventClient("normal");
  render(<MediaProvider client={c as CoreClient}><Harness /><MusicWidget /><Duck /></MediaProvider>);
  await act(async () => { fireEvent.click(screen.getByText("старт")); });
  await act(async () => { c.push({ type: "media_command", player: "music", cmd: "next" }); });
  expect(screen.getByText("Песня 2")).toBeTruthy();
  await act(async () => { c.push({ type: "media_command", player: "all", cmd: "pause" }); });
  expect(screen.getByLabelText("Играть")).toBeTruthy();
  act(() => { c.push({ type: "audio_duck", gains: { music: 0.3, video: 0.3 }, ramp_ms: 150 }); });
  expect(screen.getByText("duck 0.3")).toBeTruthy();
});

test("включённые «перемешать» и «повтор» подсвечиваются, повтор проходит три режима", async () => {
  render(<MediaProvider client={new DemoClient("normal")}><Harness /><MusicWidget /></MediaProvider>);
  await act(async () => { fireEvent.click(screen.getByText("старт")); });
  const shuffle = screen.getByLabelText("Перемешать");
  expect(shuffle.className).toContain("text-ink-dim");
  fireEvent.click(shuffle);
  expect(shuffle.className).toContain("text-accent");
  expect(shuffle.className).not.toContain("text-ink-dim");   // иначе серый цвет перебивает подсветку
  fireEvent.click(screen.getByLabelText("Повтор выключен"));
  expect(screen.getByLabelText("Повтор: вся очередь").className).toContain("text-accent");
  fireEvent.click(screen.getByLabelText("Повтор: вся очередь"));
  fireEvent.click(screen.getByLabelText("Повтор: один трек"));
  expect(screen.getByLabelText("Повтор выключен").className).toContain("text-ink-dim");
});

test("со встроенной Яндекс.Музыкой в медиатеке остаётся только она", async () => {
  const c = new EventClient("normal");
  render(<MediaProvider client={c}><MusicView /></MediaProvider>);
  expect(screen.getByText("Альбомы")).toBeTruthy();
  await act(async () => {
    c.push({ type: "media_settings", settings: { music_yandex: true, crossfade_s: 0, youtube_proxy: "" } } as unknown as CoreEvent);
  });
  expect(screen.queryByText("Альбомы")).toBeNull();
  expect(screen.queryByLabelText("Пересканировать папки")).toBeNull();
  expect(screen.getByRole("button", { name: "Моя волна" })).toBeTruthy();
});
