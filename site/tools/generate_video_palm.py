"""Ролик «Дух в Ладони» — sakura-legend-spirit-in-palm.mp4 / .webm.

Четвёртое Видение, посвящённое новейшим свиткам VI–VIII:
  * Пролог на ночных «Лисьих огнях в Одзи» Хиросигэ: кистью пишется 掌の魂;
  * Voice 2.0 и музыкальный поток: сфера духа распускает звуковые круги;
  * Дух в Ладони (Sakura Noir Luxe): светящийся мост шифра Noise соединяет
    Дом Мастера (GPU · VRAM · HUD) с ладонью телефона (Vosk · Media3);
  * Финал на «Ливне у подножия Фудзи» Хокусая: алая молния QUIZ_FAST / 0 LLM
    и киноварная печать Восьмого Свитка d8de852.

Запуск из корня репозитория: python -I site/tools/generate_video_palm.py
"""

from __future__ import annotations

import math
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from PIL import Image, ImageDraw  # noqa: E402

import legend_cinema as C  # noqa: E402
import legend_common as L  # noqa: E402

NAME = "sakura-legend-spirit-in-palm"
W, H = C.W, C.H
SECONDS = 21.0
ACT_VOICE = (3.2, 8.6)
ACT_PALM = (8.6, 15.0)
WIPE_AT = 15.0
WIPE_DUR = 0.75
HOME_PT = (500, 560)
PALM_PT = (1420, 530)


def arc(a, b, u, lift):
    return a[0] + (b[0] - a[0]) * u, a[1] + (b[1] - a[1]) * u - 4 * lift * u * (1 - u)


def pill(label: str, accent=L.GOLD) -> Image.Image:
    fnt = L.font("serif_bold", 24)
    L.check_glyphs(label, fnt)
    w = int(fnt.getlength(label)) + 40
    img = Image.new("RGBA", (w, 48), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([1, 1, w - 2, 46], radius=23, fill=(18, 12, 34, 225), outline=accent + (235,), width=2)
    d.text((w / 2, 24), label, font=fnt, fill=L.PAPER + (255,), anchor="mm")
    return img


def build():
    rnd = random.Random(77)
    bg_fox = C.Parallax("foxfires", depth="dark", z0=1.02, z1=1.12, pan=(0.02, -0.02), near_extra=0.04)
    bg_fuji = C.Parallax("sanka", depth="vertical", z0=1.02, z1=1.09, pan=(-0.03, 0.01), near_extra=0.03)
    bokeh = C.Bokeh(seed=52)
    mist = C.Mist(seed=14, alpha=72, color=(155, 145, 205), y=(0.58, 1.0))
    vign = C.vignette_overlay(0.62)
    shade_b = C.side_shade("bottom", 0.34, 0.92)
    night = Image.new("RGB", (W, H), (8, 6, 20))

    # мягкие «лисьи огоньки» — плавающие золотисто-розовые искры
    sparks = [(rnd.uniform(180, W - 180), rnd.uniform(220, H - 160), rnd.uniform(18, 42),
               rnd.uniform(0, 6.28), rnd.choice([L.GOLD_PALE, L.SAKURA, (182, 140, 255), (125, 232, 199)]))
              for _ in range(38)]

    title = C.Calligraphy("掌の魂", 154, color=L.PAPER, vertical=False, spacing=1.05)
    t_ru = C.text_shadowed("Дух в Ладони", L.font("serif_bold", 66), L.SAKURA_PALE + (255,))
    t_seal = C.text_shadowed("Свитки VI–VIII · Печать d8de852 · ноябрь — декабрь 2026", L.font("serif", 30), L.GOLD_PALE + (255,))
    credit1 = C.text_shadowed("Утагава Хиросигэ · «Лисьи огни в Одзи», 1857 (MET CC0)",
                              L.font("serif", 22), (200, 190, 200, 255), blur=4)
    credit2 = C.text_shadowed("Кацусика Хокусай · «Ливень у подножия Фудзи», ок. 1830 (MET CC0)",
                              L.font("serif", 22), (200, 190, 200, 255), blur=4)

    f_cap = L.font("serif", 38)
    cap_voice = C.text_shadowed("Voice 2.0 и живая Яндекс Музыка — 176 искусств в свитке умений", f_cap, L.PAPER + (255,))
    cap_palm = C.text_shadowed("Sakura Noir Luxe в ладони Мастера — под незримым доспехом Noise", f_cap, L.PAPER + (255,))
    cap_final = C.text_shadowed("Турбо-разум в сети и 731 Печать Времени · Сказание продолжается", f_cap, L.PAPER + (255,))
    tech_palm = C.text_shadowed("Noise IK · reply_chunk · GPU/VRAM · Vosk offline · Media3",
                                L.font("serif", 24), L.GOLD + (255,), blur=4)
    tech_final = C.text_shadowed("Аудит P0 · Moodle Turbo (0 LLM) · QUIZ_FAST · d8de852",
                                 L.font("serif", 24), L.GOLD + (255,), blur=4)

    lbl_home = C.text_shadowed("主 · Дом Мастера", L.font("serif_bold", 30), L.PAPER + (255,), blur=5)
    lbl_palm = C.text_shadowed("掌 · Sakura Noir", L.font("serif_bold", 30), L.PAPER + (255,), blur=5)
    p_gpu = pill("GPU · VRAM · game_hud", (125, 232, 199))
    p_vosk = pill("Vosk · sakura-wake · Media3", (182, 140, 255))
    p_music = pill("Яндекс Музыка · +24 искусства", (125, 232, 199))
    p_voice = pill("Silero VAD · Voice DSP · Ducking", L.SAKURA)

    seal_eight = L.seal(("d8de", "852"), 172, seed=88)
    seal_kan = L.seal(("八",), 110, round_seal=True, seed=89)
    splash = C.ink_splash(380, L.VERMILION, seed=18)
    end_brush = C.Calligraphy("第八巻", 112, color=L.PAPER, vertical=False, spacing=1.0)

    def frame(t: float) -> Image.Image:
        if t < WIPE_AT:
            f = Image.blend(night, bg_fox.frame(t / (WIPE_AT + WIPE_DUR)), 0.74)
        elif t < WIPE_AT + WIPE_DUR:
            prev = Image.blend(night, bg_fox.frame(1.0), 0.74)
            nxt = Image.blend(night, bg_fuji.frame((t - WIPE_AT) / (SECONDS - WIPE_AT)), 0.76)
            f = C.ink_wipe(prev, nxt, L.smooth((t - WIPE_AT) / WIPE_DUR), seed=19)
        else:
            f = Image.blend(night, bg_fuji.frame((t - WIPE_AT) / (SECONDS - WIPE_AT)), 0.76)

        f = f.convert("RGB")
        light = C.glow_layer()
        d = ImageDraw.Draw(light)
        mist.draw(f, t, speed=22, k=0.95)
        L.paste(f, shade_b, (W / 2, H / 2), 1.0)

        # тихие огоньки на сцене Хиросигэ
        if t < WIPE_AT + WIPE_DUR:
            sk_all = L.smooth((WIPE_AT + 0.2 - t) / 0.6)
            for sx, sy, spd, ph, col in sparks:
                y = (sy - t * spd) % (H - 120) + 60
                x = sx + 22 * math.sin(t * 0.9 + ph)
                pulse = 0.45 + 0.55 * math.sin(t * 3.1 + ph)
                L.glow(light, (x, y), 26, col, 0.42 * pulse * sk_all)

        # Пролог (0.2 – 3.4 с)
        tk = L.window(t, 0.2, 3.2, 0.55)
        if tk:
            sp = title.sprite(L.clamp01((t - 0.3) / 1.5))
            L.paste(f, sp, (W / 2, 330), tk)
            L.paste(f, t_ru, (W / 2, 480 - C.rise(L.smooth((t - 1.1) / 0.6))), tk * L.smooth((t - 1.1) / 0.6))
            L.paste(f, t_seal, (W / 2, 550), tk * L.smooth((t - 1.5) / 0.6))
            L.paste(f, credit1, (W - 30 - credit1.width / 2, H - 34), tk * 0.85)

        # Акт I: Voice 2.0 + Музыкальный поток (3.2 – 8.6 с)
        vk = L.window(t, ACT_VOICE[0], ACT_VOICE[1], 0.55)
        if vk:
            cx, cy = W / 2, 470
            lv = 0.35 + 0.4 * abs(math.sin(t * 5.2) * math.cos(t * 2.1))
            for ri in range(5):
                ph = ((t - ACT_VOICE[0]) * 0.48 + ri * 0.2) % 1.0
                rad = 70 + ph * 340
                a = int(165 * (1 - ph) * vk)
                if a > 4:
                    col = (125, 232, 199) if ri % 2 == 0 else L.SAKURA
                    d.ellipse([cx - rad, cy - rad, cx + rad, cy + rad], outline=col + (a,), width=3)
            # тонкая музыкальная синусоида по бокам от сферы
            for side in (-1, 1):
                pts = []
                for step in range(44):
                    u = step / 43
                    x = cx + side * (135 + u * 430)
                    amp = (22 + 38 * lv) * math.sin(u * math.pi)
                    y = cy + amp * math.sin(u * 14 - t * 7.5)
                    pts.append((x, y))
                d.line(pts, fill=(125, 232, 199, int(190 * vk)), width=4, joint="curve")
            L.spirit_sphere(f, (cx, cy), 84, (125, 232, 199), t, level=lv, rings=3, satellites=4, k=vk)
            L.glow(light, (cx, cy), 280, (125, 232, 199), 0.48 * vk)
            L.paste(f, p_music, (W / 2 - 280, 775 - C.rise(L.smooth((t - 4.0) / 0.5))),
                    vk * L.smooth((t - 4.0) / 0.5))
            L.paste(f, p_voice, (W / 2 + 280, 775 - C.rise(L.smooth((t - 4.5) / 0.5))),
                    vk * L.smooth((t - 4.5) / 0.5))
            L.paste(f, cap_voice, (W / 2, 955), vk)

        # Акт II: Дух в Ладони (Sakura Noir Luxe + Noise bridge, 8.6 – 15.0 с)
        pk = L.window(t, ACT_PALM[0], ACT_PALM[1], 0.55)
        if pk:
            u_arc = L.smooth((t - ACT_PALM[0] - 0.3) / 1.4)
            # Слева: Дом Мастера (большая сфера ядра)
            L.spirit_sphere(f, HOME_PT, 66, L.STATE["listening"], t, level=0.35, rings=2, satellites=3, k=pk)
            L.glow(light, HOME_PT, 210, L.STATE["listening"], 0.38 * pk)
            L.paste(f, lbl_home, (HOME_PT[0], HOME_PT[1] + 140), pk)
            L.paste(f, p_gpu, (HOME_PT[0], HOME_PT[1] + 196), pk * L.smooth((t - 9.4) / 0.5))

            # Справа: Ладонь Мастера — обсидиановый контур телефона Sakura Noir с живой сферой
            px, py = PALM_PT
            pw, ph_box = 188, 336
            card = Image.new("RGBA", (pw + 20, ph_box + 20), (0, 0, 0, 0))
            cd = ImageDraw.Draw(card)
            cd.rounded_rectangle([10, 10, pw + 10, ph_box + 10], radius=34,
                                 fill=(14, 10, 26, int(230 * pk)), outline=(182, 140, 255, int(235 * pk)), width=3)
            cd.rounded_rectangle([pw / 2 - 22 + 10, 24, pw / 2 + 22 + 10, 30], radius=3,
                                 fill=(214, 178, 108, int(180 * pk)))
            L.paste(f, card, (px, py), 1.0)
            L.spirit_sphere(f, (px, py - 18), 46, (182, 140, 255), t, level=0.45, rings=2, satellites=3, k=pk)
            L.glow(light, (px, py - 18), 190, (182, 140, 255), 0.45 * pk)
            L.paste(f, lbl_palm, (px, py + 204), pk)
            L.paste(f, p_vosk, (px, py + 258), pk * L.smooth((t - 9.8) / 0.5))

            # Светящийся поток данных (Noise + reply_chunk) между домом и телефоном
            if u_arc > 0.01:
                pts = [arc(HOME_PT, PALM_PT, uu / 70 * u_arc, 210) for uu in range(71)]
                d.line(pts, fill=(182, 140, 255, int(120 * pk)), width=10, joint="curve")
                d.line(pts, fill=(255, 224, 240, int(235 * pk)), width=3, joint="curve")
                for bi in range(5):
                    phase = ((t - ACT_PALM[0]) * 0.55 + bi * 0.2) % 1.0
                    a, b = (HOME_PT, PALM_PT) if bi % 2 == 0 else (PALM_PT, HOME_PT)
                    bx, by = arc(a, b, phase, 210)
                    col = L.SAKURA_PALE if bi % 2 == 0 else L.GOLD_PALE
                    L.glow(light, (bx, by), 46, col, 0.9 * pk)
                    L.blossom(d, bx, by, 12, col, int(245 * pk), t * 2.5 + bi)

            L.paste(f, cap_palm, (W / 2, 955), pk)
            L.paste(f, tech_palm, (W / 2, 1022), pk * L.smooth((t - 9.3) / 0.5))

        # Акт III: Финал на Фудзи — молния QUIZ_FAST и Восьмая Печать (15.0 – 21.0 с)
        if t >= WIPE_AT + 0.15:
            ft = t - WIPE_AT
            fk = L.smooth((ft - 0.15) / 0.6) * L.smooth((SECONDS - t) / 0.65)
            # Молния вдоль склона Фудзи
            strike = L.clamp01((ft - 0.6) / 0.28)
            fade = L.clamp01(1 - (ft - 1.4) / 2.2)
            if strike > 0 and fade > 0:
                lpts = [(940, 810), (1180, 700), (1340, 745), (1560, 620), (1710, 680)]
                prog = strike * (len(lpts) - 1)
                drawn = [lpts[0]]
                for si in range(len(lpts) - 1):
                    if prog >= si + 1:
                        drawn.append(lpts[si + 1])
                    elif prog > si:
                        u = prog - si
                        drawn.append((lpts[si][0] + (lpts[si + 1][0] - lpts[si][0]) * u,
                                      lpts[si][1] + (lpts[si + 1][1] - lpts[si][1]) * u))
                if len(drawn) >= 2:
                    d.line(drawn, fill=(255, 106, 78, int(150 * fade)), width=16, joint="curve")
                    d.line(drawn, fill=(255, 240, 210, int(250 * fade)), width=4, joint="curve")

            eb = end_brush.sprite(L.clamp01((ft - 0.4) / 1.1))
            L.paste(f, eb, (W / 2, 260), fk)
            stamp = L.clamp01((ft - 1.15) / 0.22)
            if stamp > 0:
                sx, sy = W / 2 - 90, 500
                L.paste(f, splash, (sx + 6, sy + 6), 0.55 * L.smooth((ft - 1.2) / 0.25) * fk)
                sc_k = 1 + 0.45 * (1 - L.ease_out(stamp))
                s1 = seal_eight.resize((int(172 * sc_k), int(172 * sc_k)), Image.LANCZOS)
                L.paste(f, s1, (sx, sy), stamp * fk)
                L.paste(f, seal_kan, (sx + 185, sy), L.smooth((ft - 1.45) / 0.35) * fk)
                L.glow(light, (sx, sy), 180, L.VERMILION, 0.36 * stamp * L.clamp01(1 - (ft - 1.4) / 1.2))
            L.paste(f, cap_final, (W / 2, 925), fk * L.smooth((ft - 0.9) / 0.6))
            L.paste(f, tech_final, (W / 2, 985), fk * L.smooth((ft - 1.3) / 0.6))
            L.paste(f, credit2, (W - 30 - credit2.width / 2, H - 26), fk * 0.85)

        f = C.bloom(f, light, radius=24, strength=1.0)
        bokeh.draw(f, t, k=0.9, gust=10 * math.sin(t * 0.35))
        L.paste(f, vign, (W / 2, H / 2), 1.0)
        return C.fade_to(f, L.smooth(t / 0.6) * L.smooth((SECONDS - t) / 0.6))

    return frame


def main():
    L.render_video(NAME, build(), SECONDS, poster_at=12.2)


if __name__ == "__main__":
    main()
