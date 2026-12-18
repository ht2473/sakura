import httpx
from bs4 import BeautifulSoup
import asyncio
import logging
import re

async def read_url(url: str) -> str:
    """Читает содержимое любой страницы"""
    try:
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
        }
        async with httpx.AsyncClient(timeout=15, headers=headers, follow_redirects=True) as client:
            response = await client.get(url)
            if response.status_code != 200:
                return f"Не смогла открыть страницу (код {response.status_code})"

            def _parse_html(html_text: str) -> tuple[str, str]:
                soup = BeautifulSoup(html_text, "lxml")
                for tag in soup(["script", "style", "nav", "footer", "header", "aside", "form", "ads"]):
                    tag.decompose()
                title_s = soup.title.string if soup.title else ""
                text_s = soup.get_text(separator="\n", strip=True)
                lines_s = [l.strip() for l in text_s.splitlines() if len(l.strip()) > 40]
                return str(title_s or ""), "\n".join(lines_s[:80])

            title, content = await asyncio.to_thread(_parse_html, response.text)

            from sakura_core.web_safety import wrap_untrusted_web_data
            result = f"Заголовок: {title}\n\n{content}"
            return wrap_untrusted_web_data(result[:4000])

    except Exception as e:
        logging.error(f"URL read error: {e}")
        return f"Не смогла прочитать страницу: {e}"


async def read_youtube(url: str) -> str:
    """Читает YouTube видео — субтитры и информацию"""
    try:
        # Извлекаем video_id
        patterns = [
            r'(?:v=|youtu\.be/|embed/)([a-zA-Z0-9_-]{11})',
        ]
        video_id = None
        for pattern in patterns:
            match = re.search(pattern, url)
            if match:
                video_id = match.group(1)
                break

        if not video_id:
            return "Не смогла определить ID видео"

        from youtube_transcript_api import YouTubeTranscriptApi
        from youtube_transcript_api._errors import NoTranscriptFound, TranscriptsDisabled

        result_parts = []

        # Пробуем получить субтитры (в потоке, чтобы синхронный HTTP не фризил loop)
        def _fetch_transcript(vid: str) -> str | None:
            transcript_list = YouTubeTranscriptApi.list_transcripts(vid)
            transcript = None
            try:
                transcript = transcript_list.find_transcript(['ru'])
            except Exception:
                pass
            if not transcript:
                try:
                    transcript = transcript_list.find_transcript(['en'])
                except Exception:
                    try:
                        transcript = transcript_list.find_generated_transcript(['ru', 'en'])
                    except Exception:
                        pass
            if not transcript:
                return None
            data = transcript.fetch()
            return " ".join([entry['text'] for entry in data])[:3000]

        try:
            text = await asyncio.to_thread(_fetch_transcript, video_id)
            if text:
                result_parts.append(f"Субтитры/транскрипция:\n{text}")

        except (NoTranscriptFound, TranscriptsDisabled):
            result_parts.append("Субтитры недоступны для этого видео")
        except Exception as e:
            result_parts.append(f"Субтитры: не удалось получить ({e})")

        # Получаем базовую инфу через yt-dlp
        try:
            import subprocess
            cmd = [
                "python3", "-c",
                f"""
import yt_dlp
ydl_opts = {{'quiet': True, 'no_warnings': True}}
with yt_dlp.YoutubeDL(ydl_opts) as ydl:
    info = ydl.extract_info('https://www.youtube.com/watch?v={video_id}', download=False)
    print('TITLE:', info.get('title', ''))
    print('CHANNEL:', info.get('uploader', ''))
    print('VIEWS:', info.get('view_count', ''))
    print('DURATION:', info.get('duration', ''))
    print('DESCRIPTION:', (info.get('description', '') or '')[:500])
"""
            ]
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=20)
            if stdout:
                info_text = stdout.decode('utf-8', errors='ignore')
                result_parts.insert(0, f"Информация о видео:\n{info_text}")
        except Exception as e:
            logging.error(f"yt-dlp error: {e}")

        if not result_parts:
            return "Не смогла получить информацию о видео"

        from sakura_core.web_safety import wrap_untrusted_web_data
        return wrap_untrusted_web_data("\n\n".join(result_parts)[:4000])

    except Exception as e:
        logging.error(f"YouTube read error: {e}")
        return f"Ошибка при чтении YouTube: {e}"


async def process_url(url: str) -> str:
    """Определяет тип URL и вызывает нужный обработчик"""
    url = url.strip()
    if not url.startswith("http"):
        url = "https://" + url

    if "youtube.com" in url or "youtu.be" in url:
        return await read_youtube(url)
    else:
        return await read_url(url)