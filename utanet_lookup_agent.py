from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import urllib.parse

import win32com.client
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from openpyxl import load_workbook
from pydantic import BaseModel
from pydantic import HttpUrl
from pydantic import field_validator
from pydantic_ai import Agent
from pydantic_ai.capabilities.instrumentation import Instrumentation
from pydantic_ai.models.instrumented import InstrumentationSettings
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.models.openai import OpenAIChatModelSettings
from pydantic_ai.providers.openai import OpenAIProvider
from playwright.async_api import BrowserContext
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import async_playwright

from new_hp_release_parser import OUTPUT_XLSX

YAHOO_SEARCH_URL = "https://search.yahoo.co.jp/search?p=%s"
UTANET_ARTIST_SEARCH_URL = "https://www.uta-net.com/search/?target=art&Keyword=%s"
UTANET_SONG_SEARCH_URL = "https://www.uta-net.com/search/?Keyword=%s"
MAX_SEARCH_CALLS = 7
MAX_FETCH_CALLS = 7
FETCH_PAGE_CHARS = 8000
DEFAULT_LLAMACPP_BASE_URL = "http://tgv100:8080/v1"
DEFAULT_LLAMACPP_MODEL = "gemma-4-31B-it-qat-UD-Q4_K_XL.gguf"
PLAYWRIGHT_USER_DATA_DIR = "playwright-user-data"

TRACK_NAME_COLUMN = 11
SINGER_COLUMN = 12
EXISTS_COLUMN = 16
UTANET_URL_COLUMN = 17

langfuse_client = None


class UtanetLookupResult(BaseModel):
    url: HttpUrl | None = None
    reason: str = ""
    sources: list[str] = []

    @field_validator("url")
    @classmethod
    def validate_utanet_url(cls, url: HttpUrl | None) -> HttpUrl | None:
        if url is None:
            return None
        if not str(url).startswith("https://www.uta-net.com/song/"):
            raise ValueError("url must start with https://www.uta-net.com/song/")
        return url


SYSTEM_PROMPT = """\
あなたは日本の音楽歌詞ページに詳しい調査エージェントです。
検索結果と必要に応じたWebページ取得を使い、該当する歌ネット(uta-net.com)の曲ページURLを1つ返してください。

ルール:
- 返すURLは https://www.uta-net.com/song/ で始まる曲ページだけです。
- movie URL は同じIDの song URL に置き換えて扱ってください。
- Track Name と Singer を重視しつつ、表記ゆれやバージョン違いは殆どの場合同一曲と判断できます。
- 見つからない場合は、曲名だけで検索し、同じ事務所の他の歌手が歌っている同名曲がある場合は、それも採用してください。必ずしもアーティストが一致している必要はありません。
- 候補がある場合は fetch_web_page でページ内容を確認してから判断してください。
- ページ内容が目的曲に該当するなら、そのURLを必ず url に入れてください。
- 未確認、見つからない、または明らかに別曲なら url は null にしてください。
- reason は url の値と矛盾させないでください。該当すると説明するなら url は null にしないでください。
- sources には判断に使ったURLを入れてください。
"""


def _str(value) -> str:
    return "" if value is None else str(value).strip()


def is_instrumental(track_name: str) -> bool:
    return "instrumental" in track_name.lower()


async def search_web(context: BrowserContext, query: str) -> str:
    """Yahoo! JAPANで検索し、uta-net候補URLの一覧を返す。"""
    print(f"🛠️ search_web({query})")
    page = await context.new_page()
    try:
        await page.goto(YAHOO_SEARCH_URL % urllib.parse.quote_plus(query), wait_until="domcontentloaded")
        html = await page.content()
    finally:
        await page.close()

    soup = BeautifulSoup(html, "lxml")
    results: list[str] = []
    for anchor in soup.find_all("a", href=True):
        title = anchor.get_text(" ", strip=True)
        href = str(anchor["href"]).split("#", 1)[0]
        host = urllib.parse.urlparse(href).netloc
        if title and href.startswith("http") and (host == "uta-net.com" or host.endswith(".uta-net.com")):
            results.append(f"# [{title}]({href})")
        if len(results) >= 12:
            break

    result_text = "\n\n".join(results) or "検索結果なし"
    print(f"🛠️ search_web result: {len(results)} results, {len(result_text)} chars")
    return result_text


async def uta_net_artist_search(context: BrowserContext, keyword: str) -> str:
    """歌ネットでアーティスト検索し、検索結果ページをMarkdownで返す。完全一致検索です。表記ゆれは考慮されません。"""
    print(f"🛠️ uta_net_artist_search({keyword})")
    url = UTANET_ARTIST_SEARCH_URL % urllib.parse.quote_plus(keyword)
    return await fetch_web_page(context, url)


async def uta_net_song_search(context: BrowserContext, keyword: str) -> str:
    """歌ネットで曲名検索し、検索結果ページをMarkdownで返す。完全一致検索です。表記ゆれは考慮されません。"""
    print(f"🛠️ uta_net_song_search({keyword})")
    url = UTANET_SONG_SEARCH_URL % urllib.parse.quote_plus(keyword)
    return await fetch_web_page(context, url)


async def fetch_web_page(context: BrowserContext, url: str) -> str:
    """指定されたURLを開き、ページ本文をMarkdownで返す。"""
    print(f"🛠️ fetch_web_page({url})")
    page = await context.new_page()
    try:
        try:
            await page.goto(url, wait_until="load")
        except PlaywrightError as exc:
            return f"ページ取得不可: {url} ({exc})"
        await page.wait_for_timeout(1000)
        html = await page.content()
        fallback = f"URL: {url}\nTitle: {await page.title()}\n\n{(await page.locator('body').inner_text())[:FETCH_PAGE_CHARS]}"
    finally:
        await page.close()

    with tempfile.TemporaryDirectory() as temp_dir:
        temp_path = f"{temp_dir}/page.html"
        with open(temp_path, "w", encoding="utf-8") as temp:
            temp.write(html)

        result = subprocess.run(
            ["npx.cmd", "--yes", "defuddle", "parse", temp_path, "--markdown", "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
        )

    if result.returncode != 0:
        print(f"🛠️ fetch_web_page result: {url}, {len(fallback)} chars")
        return fallback

    payload = json.loads(result.stdout)
    result_text = f"URL: {url}\nTitle: {payload.get('title') or ''}\n\n{payload.get('content') or ''}"[:FETCH_PAGE_CHARS]
    print(f"🛠️ fetch_web_page result: {url}, {len(result_text)} chars")
    return result_text


def build_agent(search_tool, artist_search_tool, song_search_tool, fetch_tool) -> Agent[None, UtanetLookupResult]:
    load_dotenv(dotenv_path=".env")
    model = OpenAIChatModel(
        os.getenv("LLAMACPP_MODEL", DEFAULT_LLAMACPP_MODEL),
        provider=OpenAIProvider(
            base_url=os.getenv("LLAMACPP_BASE_URL", DEFAULT_LLAMACPP_BASE_URL),
            api_key=os.getenv("LLAMACPP_API_KEY"),
        ),
        settings=OpenAIChatModelSettings(
            extra_body={"chat_template_kwargs": {"enable_thinking": True}},
        ),
    )
    agent: Agent[None, UtanetLookupResult] = Agent(
        model,
        output_type=UtanetLookupResult,
        system_prompt=SYSTEM_PROMPT,
        retries=2,
        capabilities=[Instrumentation(InstrumentationSettings(include_content=True))],
    )
    agent.tool_plain(search_tool)
    agent.tool_plain(artist_search_tool)
    agent.tool_plain(song_search_tool)
    agent.tool_plain(fetch_tool)
    return agent


async def main() -> None:
    global langfuse_client
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    load_dotenv(dotenv_path=".env")
    if all(os.getenv(key) for key in ("LANGFUSE_SECRET_KEY", "LANGFUSE_PUBLIC_KEY", "LANGFUSE_BASE_URL")):
        from langfuse import get_client

        langfuse_client = get_client()

    xlsx_path = OUTPUT_XLSX.absolute()

    excel = win32com.client.Dispatch("Excel.Application")
    workbook = excel.Workbooks.Open(xlsx_path)
    excel.CalculateFullRebuild()
    workbook.Save()
    workbook.Close()
    excel.Quit()

    read_wb = load_workbook(xlsx_path, data_only=True, read_only=True)
    read_sheet = read_wb["Releases"]
    known_urls: dict[tuple[str, str], str] = {}
    for row in read_sheet.iter_rows(min_row=2, values_only=True):
        track_name = _str(row[TRACK_NAME_COLUMN - 1])
        singer = _str(row[SINGER_COLUMN - 1])
        url = _str(row[UTANET_URL_COLUMN - 1]) if len(row) >= UTANET_URL_COLUMN else ""
        if track_name and singer and url:
            known_urls[(track_name, singer)] = url

    targets: list[tuple[int, str, str, str, str]] = []
    copied_urls: list[tuple[int, str]] = []
    queued_keys: set[tuple[str, str]] = set()
    target_rows_by_key: dict[tuple[str, str], list[int]] = {}
    for row_number, row in enumerate(read_sheet.iter_rows(min_row=2, values_only=True), start=2):
        if _str(row[EXISTS_COLUMN - 1]) != "1":
            continue
        track_name = _str(row[TRACK_NAME_COLUMN - 1])
        singer = _str(row[SINGER_COLUMN - 1])
        url = _str(row[UTANET_URL_COLUMN - 1]) if len(row) >= UTANET_URL_COLUMN else ""
        if is_instrumental(track_name) or url or not track_name or not singer:
            continue
        key = (track_name, singer)
        if key in known_urls:
            copied_urls.append((row_number, known_urls[key]))
            continue
        target_rows_by_key.setdefault(key, []).append(row_number)
        if key in queued_keys:
            continue
        queued_keys.add(key)
        release_name = _str(row[1])
        group = _str(row[2])
        targets.append((row_number, track_name, singer, release_name, group))
    read_wb.close()

    wb = load_workbook(xlsx_path, data_only=False)
    sheet = wb["Releases"]
    if not _str(sheet.cell(row=1, column=UTANET_URL_COLUMN).value):
        sheet.cell(row=1, column=UTANET_URL_COLUMN).value = "Uta-net URL"
    for row_number, url in copied_urls:
        sheet.cell(row=row_number, column=UTANET_URL_COLUMN).value = url
    if copied_urls:
        print(f"既存リンクからコピー: {len(copied_urls)}件")
        wb.save(xlsx_path)

    print(f"検索対象ユニーク曲: {len(targets)}件")
    if not targets:
        wb.close()
        return

    async with async_playwright() as playwright:
        context = await playwright.chromium.launch_persistent_context(
            PLAYWRIGHT_USER_DATA_DIR,
            headless=False,
            locale="ja-JP",
        )
        keeper_page = context.pages[0] if context.pages else await context.new_page()
        await keeper_page.goto("about:blank")
        for page in context.pages:
            if page != keeper_page:
                await page.close()

        search_count = 0
        fetch_count = 0

        async def agent_search_web(query: str) -> str:
            """Yahoo! JAPANで検索し、uta-net候補URLの一覧を返す。"""
            nonlocal search_count
            if search_count >= MAX_SEARCH_CALLS:
                return "検索上限に到達。url=nullで返してください。"
            search_count += 1
            return await search_web(context, query)

        agent_search_web.__name__ = "search_web"

        async def agent_uta_net_artist_search(keyword: str) -> str:
            """歌ネットでアーティスト検索し、検索結果ページをMarkdownで返す。"""
            nonlocal search_count
            if search_count >= MAX_SEARCH_CALLS:
                return "検索上限に到達。url=nullで返してください。"
            search_count += 1
            return await uta_net_artist_search(context, keyword)

        agent_uta_net_artist_search.__name__ = "uta_net_artist_search"

        async def agent_uta_net_song_search(keyword: str) -> str:
            """歌ネットで曲名検索し、検索結果ページをMarkdownで返す。"""
            nonlocal search_count
            if search_count >= MAX_SEARCH_CALLS:
                return "検索上限に到達。url=nullで返してください。"
            search_count += 1
            return await uta_net_song_search(context, keyword)

        agent_uta_net_song_search.__name__ = "uta_net_song_search"

        async def agent_fetch_web_page(url: str) -> str:
            """指定されたURLを開き、ページ本文をMarkdownで返す。"""
            nonlocal fetch_count
            if fetch_count >= MAX_FETCH_CALLS:
                return "ページ取得上限に到達。url=nullで返してください。"
            fetch_count += 1
            return await fetch_web_page(context, url)

        agent_fetch_web_page.__name__ = "fetch_web_page"

        agent = build_agent(
            agent_search_web,
            agent_uta_net_artist_search,
            agent_uta_net_song_search,
            agent_fetch_web_page,
        )

        for index, (row_number, track_name, singer, release_name, group) in enumerate(targets, start=1):
            search_count = 0
            fetch_count = 0
            query = f"site:uta-net.com 歌ネット {track_name} {singer}"
            initial_results = await agent_search_web(query)
            prompt = f"""\
以下の曲に該当する歌ネット(uta-net.com)の曲ページを探してください。
目的コンテンツは、この Track Name と Singer に対応する歌詞ページです。

Track Name: {track_name}
Singer: {singer}
Release Name: {release_name or "不明"}
Group: {group or "不明"}

初回検索クエリ: {query}
初回検索結果:
{initial_results}
"""
            print(f"[{index}/{len(targets)}] row={row_number} {singer} - {track_name}")
            print(f"💬 agent prompt: {prompt.splitlines()[0]}...")
            result = (await agent.run(prompt)).output
            print(f"💬 agent output: {result.model_dump_json(indent=2)}")

            if result.url:
                url = str(result.url)
                key = (track_name, singer)
                updated_rows = len(target_rows_by_key.get(key, []))
                for update_row in target_rows_by_key.get(key, []):
                    sheet.cell(row=update_row, column=UTANET_URL_COLUMN).value = url
                wb.save(xlsx_path)
                print(f"  -> {url} ({updated_rows}行に反映)")
            else:
                print("  -> 未検出")

        await context.close()

    wb.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    finally:
        if langfuse_client is not None:
            langfuse_client.flush()
