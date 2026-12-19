// Экран «Своя Яндекс.Музыка»: «Моя волна» с настройкой (настроение/разнообразие/язык),
// «Плейлист дня», «Мне нравится», плейлисты, «Чарт», «Новинки», «Станции», «История»,
// похожие треки по кнопке, синхронный текст (LRC-караоке) и поиск по всему каталогу.
import {
  ArrowLeft, CalendarDays, Compass, Disc3, Flame, Heart, History, ListEnd, ListMusic, ListPlus,
  Mic2, Radio, SlidersHorizontal, Sparkles, Subtitles,
} from "lucide-react";
import { type ReactNode, useEffect, useState } from "react";

import { errorText } from "../../store";
import { useMediaClient, useMusic } from "../../media/MediaContext";
import { fmtTime, type Track } from "../../media/types";
import { EmptyState, ErrorState, Skeleton } from "../ui";

interface Album { id: string; title: string; artist: string; year?: number | null }
interface Artist { id: string; name: string }
interface Playlist { id: string; name: string; tracks: number }
interface Station { id: string; name: string }
interface Found { tracks: Track[]; albums: Album[]; artists: Artist[]; playlists: Playlist[] }

/** Что открыто: главная, разделы или треки выбранного альбома/исполнителя/плейлиста. */
type Open =
  | { kind: "liked" | "playlists" | "chart" | "new_releases" | "stations" | "history" }
  | { kind: "album" | "artist" | "playlist"; id: string; title: string };

type Data = {
  tracks?: Track[];
  playlists?: Playlist[];
  stations?: Station[];
  found?: Found;
  pod?: Playlist | null;
};

const MOODS = [
  { id: "all", label: "Любое" },
  { id: "fun", label: "Весёлое" },
  { id: "active", label: "Бодрое" },
  { id: "calm", label: "Спокойное" },
  { id: "sad", label: "Грустное" },
] as const;

const DIVERSITY = [
  { id: "default", label: "Обычное" },
  { id: "favorite", label: "Любимое" },
  { id: "discover", label: "Открытия" },
  { id: "popular", label: "Популярное" },
] as const;

const LANGUAGES = [
  { id: "any", label: "Любой" },
  { id: "japanese", label: "Японский (100%)" },
  { id: "russian", label: "Русский" },
  { id: "not-russian", label: "Иностранный" },
] as const;

const JP_STATIONS: Station[] = [
  { id: "local-language:japanese", name: "Японский (100%)" },
  { id: "genre:japanesepop", name: "J-Pop" },
  { id: "micro-genre:japanese-rock", name: "J-Rock" },
  { id: "genre:animemusic", name: "Аниме" },
];

const chip = "liquid-pill flex items-center gap-1.5 rounded-xl px-3 py-1.5 text-xs font-medium text-ink transition-all hover:border-accent/50 hover:text-accent-light hover:shadow-[0_0_14px_rgba(255,100,164,0.22)]";
const chipActive = "border border-accent/45 bg-accent/[0.16] text-accent-light shadow-[0_0_14px_rgba(255,100,164,0.22)]";
const rowBtn = "grid h-7 w-7 shrink-0 place-items-center rounded-full text-ink-dim opacity-0 transition-opacity hover:bg-white/[0.07] hover:text-accent-light focus:opacity-100 group-hover:opacity-100";

function TrackList({ tracks }: { tracks: Track[] }) {
  const client = useMediaClient();
  const playTracks = useMusic((s) => s.playTracks);
  const enqueue = useMusic((s) => s.enqueue);
  const currentId = useMusic((s) => s.current()?.id);
  const status = useMusic((s) => s.status);
  const likedIds = useMusic((s) => s.likedIds);
  const [busyLike, setBusyLike] = useState<string | null>(null);
  const [busySim, setBusySim] = useState<string | null>(null);
  const [localLikes, setLocalLikes] = useState<Record<string, boolean>>({});

  const isLiked = (id: Track["id"]) => {
    const k = String(id);
    return k in localLikes ? localLikes[k]! : likedIds.has(id);
  };

  const toggleRowLike = async (t: Track) => {
    const k = String(t.id);
    if (busyLike === k) return;
    const next = !isLiked(t.id);
    setBusyLike(k);
    setLocalLikes((prev) => ({ ...prev, [k]: next }));
    try {
      await client.call("media_yandex", next ? { op: "like", id: t.id, on: true } : { op: "unlike", id: t.id });
    } catch {
      setLocalLikes((prev) => ({ ...prev, [k]: !next }));
    } finally {
      setBusyLike(null);
    }
  };

  const playSimilar = async (t: Track) => {
    const k = String(t.id);
    if (busySim === k) return;
    setBusySim(k);
    try {
      const r = await client.call<{ items: Track[] }>("media_yandex", { op: "similar", id: t.id });
      if (r?.items?.length) await playTracks(r.items, 0);
    } finally {
      setBusySim(null);
    }
  };

  return (
    <ul className="space-y-1">
      {tracks.map((t, i) => {
        const active = t.id === currentId;
        const liked = isLiked(t.id);
        return (
          <li key={`${t.id}-${i}`} className={"group flex items-center gap-1.5 rounded-xl px-2.5 text-sm transition-all " +
            (active ? "border border-accent/30 bg-accent/[0.12] text-accent-light shadow-[0_0_16px_rgba(255,100,164,0.16)]" : "border border-transparent text-ink hover:bg-white/[0.05]")}>
            <button type="button" onClick={() => void playTracks(tracks, i)} aria-label={`Играть ${t.title}`}
                    className="flex min-w-0 flex-1 items-center gap-3 py-1.5 text-left">
              <span className="relative h-9 w-9 shrink-0 overflow-hidden rounded-lg border border-white/[0.08]">
                {t.cover ? <img src={t.cover} alt="" loading="lazy" className="h-full w-full object-cover" />
                  : <span className="block h-full w-full bg-white/[0.05]" />}
                {active && status === "playing" && (
                  <span className="absolute inset-0 flex items-center justify-center bg-black/50" aria-hidden>
                    <span className="inline-flex h-3 items-end gap-[2px]">
                      <span className="eq-bar h-full w-[2px] rounded-full bg-accent-light" style={{ animationDelay: "0ms" }} />
                      <span className="eq-bar h-full w-[2px] rounded-full bg-cyan-neural" style={{ animationDelay: "180ms" }} />
                      <span className="eq-bar h-full w-[2px] rounded-full bg-purple-neural" style={{ animationDelay: "360ms" }} />
                    </span>
                  </span>
                )}
              </span>
              <span className="min-w-0 flex-1">
                <span className="block truncate font-medium">{t.title}</span>
                <span className="block truncate text-xs text-ink-dim">{t.artist}</span>
              </span>
              <span className="font-mono text-xs tabular-nums text-ink-dim">{fmtTime(t.duration)}</span>
            </button>
            <button type="button"
                    className={rowBtn + (liked ? " !opacity-100 !text-accent-light" : "")}
                    title={liked ? "Убрать из «Мне нравится»" : "Нравится"}
                    aria-label={liked ? `Убрать лайк: ${t.title}` : `Нравится: ${t.title}`}
                    onClick={() => void toggleRowLike(t)}>
              <Heart size={14} fill={liked ? "currentColor" : "none"} />
            </button>
            <button type="button" className={rowBtn} title="Похожие треки" aria-label={`Похожие на ${t.title}`}
                    disabled={busySim === String(t.id)}
                    onClick={() => void playSimilar(t)}><Sparkles size={14} /></button>
            <button type="button" className={rowBtn} title="Играть следующим" aria-label={`Играть следующим: ${t.title}`}
                    onClick={() => void enqueue([t], true)}><ListPlus size={15} /></button>
            <button type="button" className={rowBtn} title="В конец очереди" aria-label={`В конец очереди: ${t.title}`}
                    onClick={() => void enqueue([t])}><ListEnd size={15} /></button>
          </li>
        );
      })}
    </ul>
  );
}

function Section({ title, children }: { title: string; children: ReactNode }) {
  return (
    <section className="mb-4">
      <h3 className="mb-1 px-2 text-xs font-semibold uppercase tracking-wide text-ink-dim">{title}</h3>
      {children}
    </section>
  );
}

function Tile({ label, sub, icon, onClick }: { label: string; sub?: string; icon: ReactNode; onClick(): void }) {
  return (
    <li>
      <button type="button" onClick={onClick} className="flex w-full items-center gap-3 rounded-xl px-2 py-1.5 text-left transition-colors hover:bg-white/[0.06]">
        <span className="grid h-8 w-8 shrink-0 place-items-center rounded-lg bg-accent-soft text-accent">{icon}</span>
        <span className="min-w-0 flex-1">
          <span className="block truncate text-sm text-ink">{label}</span>
          {sub && <span className="block truncate text-xs text-ink-dim">{sub}</span>}
        </span>
      </button>
    </li>
  );
}

function WaveSettingsPanel({ onApplied }: { onApplied(stationId: string): void }) {
  const client = useMediaClient();
  const [mood, setMood] = useState<string>("all");
  const [diversity, setDiversity] = useState<string>("default");
  const [language, setLanguage] = useState<string>("any");
  const [saving, setSaving] = useState(false);
  const [msg, setMsg] = useState<string | null>(null);

  const apply = async () => {
    setSaving(true);
    setMsg(null);
    try {
      if (language === "japanese") {
        // У «Моей волны» в API Яндекса нет language=japanese, поэтому запускаем
        // родную станцию local-language:japanese (100% японская музыка).
        setMsg("Запускаю 100% японскую волну");
        onApplied("local-language:japanese");
        return;
      }
      await client.call("media_yandex", {
        op: "wave_settings",
        station: "user:onyourwave",
        mood_energy: mood,
        diversity,
        language,
      });
      setMsg("Волна настроена");
      onApplied("user:onyourwave");
    } catch (e) {
      setMsg(errorText(e) || "Не удалось применить");
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="mb-2 space-y-2 rounded-2xl border border-white/[0.08] bg-white/[0.03] p-3">
      <div className="flex flex-wrap items-center gap-1.5">
        <span className="w-24 text-[11px] uppercase tracking-wide text-ink-dim">Настроение</span>
        {MOODS.map((m) => (
          <button key={m.id} type="button" onClick={() => setMood(m.id)}
                  className={chip + " !py-1 !text-[11px] " + (mood === m.id ? chipActive : "")}>{m.label}</button>
        ))}
      </div>
      <div className="flex flex-wrap items-center gap-1.5">
        <span className="w-24 text-[11px] uppercase tracking-wide text-ink-dim">Характер</span>
        {DIVERSITY.map((d) => (
          <button key={d.id} type="button" onClick={() => setDiversity(d.id)}
                  className={chip + " !py-1 !text-[11px] " + (diversity === d.id ? chipActive : "")}>{d.label}</button>
        ))}
      </div>
      <div className="flex flex-wrap items-center gap-1.5">
        <span className="w-24 text-[11px] uppercase tracking-wide text-ink-dim">Язык</span>
        {LANGUAGES.map((l) => (
          <button key={l.id} type="button" onClick={() => setLanguage(l.id)}
                  className={chip + " !py-1 !text-[11px] " + (language === l.id ? chipActive : "")}>{l.label}</button>
        ))}
        <button type="button" disabled={saving} onClick={() => void apply()}
                className="ml-auto rounded-xl border border-accent/45 bg-accent/[0.18] px-3 py-1 text-xs font-medium text-accent-light transition-all hover:bg-accent/[0.28] disabled:opacity-50">
          {saving ? "Применяю…" : "Запустить волну"}
        </button>
      </div>
      {msg && <div className="text-[11px] text-ink-dim">{msg}</div>}
    </div>
  );
}

const SECTION_TITLE: Record<Open["kind"], string> = {
  liked: "Мне нравится",
  playlists: "Плейлисты",
  chart: "Чарт",
  new_releases: "Новинки",
  stations: "Станции",
  history: "История прослушивания",
  album: "Альбом",
  artist: "Исполнитель",
  playlist: "Плейлист",
};

export function YandexView({ query, startOn }: { query: string; startOn?: "playlists" }) {
  const client = useMediaClient();
  const playStation = useMusic((s) => s.playStation);
  const playTracks = useMusic((s) => s.playTracks);
  const showLyrics = useMusic((s) => s.showLyrics);
  const current = useMusic((s) => s.current());
  const [open, setOpen] = useState<Open | null>(startOn === "playlists" ? { kind: "playlists" } : null);
  const [showWaveTune, setShowWaveTune] = useState(false);
  const [reload, setReload] = useState(0);
  // Поиск идёт в сеть: ждём, пока закончат печатать.
  const [q, setQ] = useState(query.trim());
  useEffect(() => {
    const t = setTimeout(() => setQ(query.trim()), 400);
    return () => clearTimeout(t);
  }, [query]);
  // Результат привязан к ключу запроса: пока ключ не совпал — показываем загрузку.
  const key = JSON.stringify({ q, open, reload });
  const [res, setRes] = useState<{ key: string; data?: Data; error?: string } | null>(null);
  const data = res?.key === key ? res.data ?? null : null;
  const error = res?.key === key ? res.error ?? null : null;

  useEffect(() => {
    let alive = true;
    const items = (payload: Record<string, unknown>) =>
      client.call<{ items: Track[] }>("media_yandex", payload).then((r) => ({ tracks: r.items }));
    const load = async (): Promise<Data> => {
      if (open?.kind === "liked") return items({ op: "liked" });
      if (open?.kind === "chart") return items({ op: "chart", limit: 50 });
      if (open?.kind === "new_releases") return items({ op: "new_releases", albums: 6 });
      if (open?.kind === "history") return items({ op: "history", limit: 40 });
      if (open?.kind === "album" || open?.kind === "artist" || open?.kind === "playlist") {
        return items({ op: open.kind, id: open.id });
      }
      if (open?.kind === "playlists") {
        return { playlists: (await client.call<{ items: Playlist[] }>("media_yandex", { op: "playlists" })).items };
      }
      if (open?.kind === "stations") {
        return { stations: (await client.call<{ items: Station[] }>("media_yandex", { op: "stations" })).items };
      }
      if (q) return { found: await client.call<Found>("media_yandex", { op: "search_all", q }) };
      // Главная Яндекс.Музыки: подгружаем «Плейлист дня» (мягко, без ошибки на экране при сбое).
      const pod = await client.call<{ playlist?: Playlist | null }>("media_yandex", { op: "playlist_of_day" })
        .then((r) => r.playlist ?? null)
        .catch(() => null);
      return { pod };
    };
    load().then((d) => alive && setRes({ key, data: d }))
      .catch((e) => alive && setRes({ key, error: errorText(e) || String(e) }));
    return () => { alive = false; };
  }, [client, q, open, key]);

  const showPlaylist = (p: Playlist) => setOpen({ kind: "playlist", id: p.id, title: p.name });
  const title = open ? ("title" in open ? open.title : SECTION_TITLE[open.kind]) : null;
  const isHome = !open && !q;

  return (
    <div className="flex h-full min-h-0 flex-col gap-2 overflow-y-auto px-2">
      <div className="flex flex-wrap items-center gap-1.5 pt-1">
        {open ? (
          <button type="button" className={chip} onClick={() => setOpen(null)}><ArrowLeft size={14} /> Назад</button>
        ) : (
          <>
            <button type="button" className={chip} onClick={() => void playStation("user:onyourwave")}><Radio size={14} /> Моя волна</button>
            <button type="button" className={chip + (showWaveTune ? ` ${chipActive}` : "")}
                    title="Настроить Мою волну" aria-label="Настроить Мою волну"
                    onClick={() => setShowWaveTune((v) => !v)}><SlidersHorizontal size={14} /></button>
            <button type="button" className={chip} onClick={() => setOpen({ kind: "liked" })}><Heart size={14} /> Мне нравится</button>
            <button type="button" className={chip} onClick={() => setOpen({ kind: "playlists" })}><ListMusic size={14} /> Плейлисты</button>
            <button type="button" className={chip} onClick={() => setOpen({ kind: "chart" })}><Flame size={14} /> Чарт</button>
            <button type="button" className={chip} onClick={() => setOpen({ kind: "new_releases" })}><Compass size={14} /> Новинки</button>
            <button type="button" className={chip} onClick={() => setOpen({ kind: "stations" })}><Radio size={14} /> Станции</button>
            <button type="button" className={chip} onClick={() => setOpen({ kind: "history" })}><History size={14} /> История</button>
          </>
        )}
        {title && <span className="truncate text-sm font-semibold text-ink">{title}</span>}
        <div className="ml-auto flex items-center gap-1.5">
          {current?.source === "yandex" && (
            <button type="button" className={chip} title="Синхронный текст (караоке)" onClick={() => void showLyrics()}>
              <Subtitles size={14} /> Текст
            </button>
          )}
          {data?.tracks?.length ? (
            <button type="button" className={chip} onClick={() => void playTracks(data.tracks!)}>Играть всё</button>
          ) : null}
        </div>
      </div>

      {showWaveTune && !open && (
        <WaveSettingsPanel onApplied={(st) => void playStation(st)} />
      )}

      {error ? <ErrorState text={error} onRetry={() => setReload((x) => x + 1)} />
        : !data ? <Skeleton lines={6} />
        : data.tracks ? (data.tracks.length ? <TrackList tracks={data.tracks} /> : <EmptyState text="Здесь пока пусто" />)
        : data.playlists ? (
          data.playlists.length ? (
            <ul>{data.playlists.map((p) => <Tile key={p.id} label={p.name} sub={`${p.tracks} треков`} icon={<ListMusic size={15} />} onClick={() => showPlaylist(p)} />)}</ul>
          ) : <EmptyState text="Плейлистов пока нет" />
        ) : data.stations ? (
          data.stations.length ? (
            <div className="grid grid-cols-[repeat(auto-fill,minmax(170px,1fr))] gap-2 pt-1">
              {data.stations.map((s) => (
                <button key={s.id} type="button" onClick={() => void playStation(s.id)}
                        className="flex items-center gap-2.5 rounded-xl border border-white/[0.07] bg-white/[0.03] px-3 py-2.5 text-left text-sm text-ink transition-all hover:border-accent/40 hover:bg-accent/[0.10] hover:text-accent-light">
                  <Radio size={15} className="shrink-0 text-accent" />
                  <span className="truncate">{s.name || s.id}</span>
                </button>
              ))}
            </div>
          ) : <EmptyState text="Станции пока недоступны" />
        ) : data.found ? (
          data.found.tracks.length + data.found.albums.length + data.found.artists.length + data.found.playlists.length === 0
            ? <EmptyState text="Ничего не найдено" />
            : (
              <div>
                {data.found.tracks.length > 0 && <Section title="Треки"><TrackList tracks={data.found.tracks} /></Section>}
                {data.found.artists.length > 0 && <Section title="Исполнители"><ul>{data.found.artists.map((a) => (
                  <Tile key={a.id} label={a.name} icon={<Mic2 size={15} />} onClick={() => setOpen({ kind: "artist", id: a.id, title: a.name })} />))}</ul></Section>}
                {data.found.albums.length > 0 && <Section title="Альбомы"><ul>{data.found.albums.map((a) => (
                  <Tile key={a.id} label={a.title} sub={[a.artist, a.year].filter(Boolean).join(" · ")} icon={<Disc3 size={15} />}
                        onClick={() => setOpen({ kind: "album", id: a.id, title: a.title })} />))}</ul></Section>}
                {data.found.playlists.length > 0 && <Section title="Плейлисты"><ul>{data.found.playlists.map((p) => (
                  <Tile key={p.id} label={p.name} sub={`${p.tracks} треков`} icon={<ListMusic size={15} />} onClick={() => showPlaylist(p)} />))}</ul></Section>}
              </div>
            )
        ) : isHome ? (
          <div className="space-y-3 pt-1">
            <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
              <button type="button" onClick={() => void playStation("user:onyourwave")}
                      className="flex items-center gap-3 rounded-2xl border border-accent/35 bg-gradient-to-br from-accent/[0.18] via-purple-neural/[0.12] to-cyan-neural/[0.08] p-4 text-left transition-all hover:border-accent/60 hover:shadow-[0_0_24px_rgba(255,100,164,0.25)]">
                <span className="grid h-11 w-11 shrink-0 place-items-center rounded-xl bg-accent/25 text-accent-light"><Radio size={22} /></span>
                <span className="min-w-0">
                  <span className="block text-sm font-semibold text-ink">Моя волна</span>
                  <span className="block text-xs text-ink-dim">Бесконечный поток под твой вкус</span>
                </span>
              </button>
              {data.pod ? (
                <button type="button" onClick={() => showPlaylist(data.pod!)}
                        className="flex items-center gap-3 rounded-2xl border border-white/[0.09] bg-white/[0.04] p-4 text-left transition-all hover:border-cyan-neural/45 hover:bg-cyan-neural/[0.08]">
                  <span className="grid h-11 w-11 shrink-0 place-items-center rounded-xl bg-cyan-neural/20 text-cyan-neural"><CalendarDays size={22} /></span>
                  <span className="min-w-0">
                    <span className="block truncate text-sm font-semibold text-ink">{data.pod.name || "Плейлист дня"}</span>
                    <span className="block text-xs text-ink-dim">{data.pod.tracks} треков на сегодня</span>
                  </span>
                </button>
              ) : (
                <button type="button" onClick={() => setOpen({ kind: "chart" })}
                        className="flex items-center gap-3 rounded-2xl border border-white/[0.09] bg-white/[0.04] p-4 text-left transition-all hover:border-accent/40 hover:bg-white/[0.07]">
                  <span className="grid h-11 w-11 shrink-0 place-items-center rounded-xl bg-accent/20 text-accent-light"><Flame size={22} /></span>
                  <span className="min-w-0">
                    <span className="block text-sm font-semibold text-ink">Чарт</span>
                    <span className="block text-xs text-ink-dim">Популярные треки прямо сейчас</span>
                  </span>
                </button>
              )}
            </div>
            <div className="rounded-2xl border border-white/[0.08] bg-white/[0.03] p-3">
              <div className="mb-2 text-[11px] font-semibold uppercase tracking-wide text-ink-dim">Японские волны (100%)</div>
              <div className="flex flex-wrap gap-1.5">
                {JP_STATIONS.map((s) => (
                  <button key={s.id} type="button" onClick={() => void playStation(s.id)} className={chip}>
                    <Radio size={13} className="text-accent" /> {s.name}
                  </button>
                ))}
              </div>
            </div>
            <div className="grid grid-cols-2 gap-2 sm:grid-cols-3">
              <button type="button" onClick={() => setOpen({ kind: "liked" })}
                      className="flex items-center gap-2 rounded-xl border border-white/[0.07] bg-white/[0.03] px-3 py-2.5 text-sm text-ink hover:bg-white/[0.07]">
                <Heart size={15} className="text-accent" /> Мне нравится
              </button>
              <button type="button" onClick={() => setOpen({ kind: "playlists" })}
                      className="flex items-center gap-2 rounded-xl border border-white/[0.07] bg-white/[0.03] px-3 py-2.5 text-sm text-ink hover:bg-white/[0.07]">
                <ListMusic size={15} className="text-accent" /> Плейлисты
              </button>
              <button type="button" onClick={() => setOpen({ kind: "chart" })}
                      className="flex items-center gap-2 rounded-xl border border-white/[0.07] bg-white/[0.03] px-3 py-2.5 text-sm text-ink hover:bg-white/[0.07]">
                <Flame size={15} className="text-accent" /> Чарт
              </button>
              <button type="button" onClick={() => setOpen({ kind: "new_releases" })}
                      className="flex items-center gap-2 rounded-xl border border-white/[0.07] bg-white/[0.03] px-3 py-2.5 text-sm text-ink hover:bg-white/[0.07]">
                <Compass size={15} className="text-cyan-neural" /> Новинки
              </button>
              <button type="button" onClick={() => setOpen({ kind: "stations" })}
                      className="flex items-center gap-2 rounded-xl border border-white/[0.07] bg-white/[0.03] px-3 py-2.5 text-sm text-ink hover:bg-white/[0.07]">
                <Radio size={15} className="text-purple-neural" /> Станции
              </button>
              <button type="button" onClick={() => setOpen({ kind: "history" })}
                      className="flex items-center gap-2 rounded-xl border border-white/[0.07] bg-white/[0.03] px-3 py-2.5 text-sm text-ink hover:bg-white/[0.07]">
                <History size={15} className="text-ink-dim" /> История
              </button>
            </div>
          </div>
        ) : <EmptyState text="Найдите трек, альбом или исполнителя в поиске сверху" />}
    </div>
  );
}
