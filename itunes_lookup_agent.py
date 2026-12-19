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
from pydantic_ai.models.openrouter import OpenRouterModel
from pydantic_ai.models.openrouter import OpenRouterModelSettings
from playwright.async_api import BrowserContext
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import async_playwright

from new_hp_release_parser import OUTPUT_XLSX

YAHOO_SEARCH_URL = "https://search.yahoo.co.jp/search?p=%s"
MAX_SEARCH_CALLS = 5
MAX_FETCH_CALLS = 5
OPENROUTER_MODEL = "deepseek/deepseek-v4-flash"
PLAYWRIGHT_USER_DATA_DIR = "playwright-user-data"


class ItunesLookupResult(BaseModel):
    url: HttpUrl | None = None
    reason: str = ""
    sources: list[str] = []

    @field_validator("url")
    @classmethod
    def validate_itunes_url(cls, url: HttpUrl | None) -> HttpUrl | None:
        if url is None:
            return None
        if url.host not in {"itunes.apple.com", "music.apple.com"}:
            raise ValueError("url must be an iTunes or Apple Music URL")
        return url


SYSTEM_PROMPT = """\
あなたは日本の音楽リリースに詳しい調査エージェントです。
検索結果と必要に応じたWebページ取得を使い、該当するiTunesのアルバムページURLを1つ返してください。

ルール:
- 対象はアルバム/EP/シングル単位のページです。曲単位ページは避けてください。
- グループ名とアルバム名の一致を重視してください。
- iTunesページが英語版で、グループ名やアルバム名が英語表記・ローマ字表記になっていても、同一作品と思われる場合は採用します。
- EP,Special Editionなどの表記があるアルバムがある場合は、それを優先して採用します。
- URLは itunes.apple.com または music.apple.com のページだけを返してください。
- url フィールドにはURL文字列だけを入れてください。説明文やコメントは reason に入れてください。
- 確認できない場合や別作品の可能性が高い場合は url を null にしてください。
- sources には判断に使ったURLを入れてください。
"""


async def search_web(context: BrowserContext, query: str) -> str:
    """Yahoo! JAPANで検索し、iTunes/Apple Music候補URLの一覧を返す。"""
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
        if title and href.startswith("http") and (
                "itunes.apple.com" in href or "music.apple.com" in href
        ):
            results.append(f"# [{title}]({href})")
        if len(results) >= 10:
            break

    result_text = "\n\n".join(results) or "検索結果なし"
    print(f"🛠️ search_web result: {len(results)} results, {len(result_text)} chars")
    return result_text


async def fetch_web_page(context: BrowserContext, url: str) -> str:
    """search_webの結果に含まれる完全なURLを開き、ページ本文を返す。"""
    print(f"🛠️ fetch_web_page({url})")
    parsed_url = urllib.parse.urlparse(url)
    if parsed_url.scheme not in {"http", "https"} or not parsed_url.netloc:
        result_text = "URLが不正です。search_web の検索結果に含まれる完全なURLを指定してください。"
        print(f"🛠️ fetch_web_page result: invalid URL, {len(result_text)} chars")
        return result_text

    page = await context.new_page()
    try:
        try:
            await page.goto(url, wait_until="load")
        except PlaywrightError as exc:
            return f"ページ取得不可: {url} ({exc})"
        await page.wait_for_timeout(1000)
        html = await page.content()
        fallback = f"URL: {url}\nTitle: {await page.title()}\n\n{(await page.locator('body').inner_text())[:8000]}"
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
    result_text = f"URL: {url}\nTitle: {payload.get('title') or ''}\n\n{payload.get('content') or ''}"[:8000]
    print(f"🛠️ fetch_web_page result: {url}, {len(result_text)} chars")
    return result_text


def build_agent(
        search_tool,
        fetch_tool,
) -> Agent[None, ItunesLookupResult]:
    load_dotenv()
    os.environ["OPENROUTER_API_KEY"] = os.environ["OPENROUTER_API_KEY"].strip()
    model = OpenRouterModel(
        OPENROUTER_MODEL,
        settings=OpenRouterModelSettings(
            openrouter_models=["xiaomi/mimo-v2.5", "qwen/qwen3.6-27b"],
        ),
    )
    agent: Agent[None, ItunesLookupResult] = Agent(
        model,
        output_type=ItunesLookupResult,
        system_prompt=SYSTEM_PROMPT,
        retries=2,
    )
    agent.tool_plain(search_tool)
    agent.tool_plain(fetch_tool)
    return agent


async def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    xlsx_path = OUTPUT_XLSX.absolute()

    excel = win32com.client.Dispatch("Excel.Application")
    workbook = excel.Workbooks.Open(xlsx_path)
    excel.CalculateFullRebuild()
    workbook.Save()
    workbook.Close()
    excel.Quit()

    wb = load_workbook(xlsx_path, data_only=True, read_only=True)
    sheet = wb["disks"]
    targets = []
    for row_number, row in enumerate(sheet.iter_rows(values_only=True), start=1):
        if row[0] is None:
            break
        if len(row) > 4 and row[4]:
            continue
        if not row[1] or not row[2]:
            continue
        targets.append((row_number, row[0], row[1], row[2]))
    wb.close()

    wb = load_workbook(xlsx_path, data_only=False)
    sheet = wb["disks"]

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
            """Yahoo! JAPANで検索し、iTunes/Apple Music候補URLの一覧を返す。"""
            nonlocal search_count
            if search_count >= MAX_SEARCH_CALLS:
                return "検索上限に到達。url=nullで返してください。"
            search_count += 1
            return await search_web(context, query)

        agent_search_web.__name__ = "search_web"

        async def agent_fetch_web_page(url: str) -> str:
            """search_webの結果に含まれる完全なURLを開き、ページ本文を返す。"""
            nonlocal fetch_count
            if fetch_count >= MAX_FETCH_CALLS:
                return "ページ取得上限に到達。url=nullで返してください。"
            fetch_count += 1
            return await fetch_web_page(context, url)

        agent_fetch_web_page.__name__ = "fetch_web_page"

        agent = build_agent(agent_search_web, agent_fetch_web_page)

        for row_number, catalog_number, album, artist in targets:
            search_count = 0
            fetch_count = 0
            query = " ".join(str(x) for x in [artist, album, "iTunes"] if x)
            initial_results = await agent_search_web(query)
            prompt = f"""\
以下のリリースに該当するiTunesページを探してください。

グループ名: {artist or "不明"}
アルバム名: {album or "不明"}

初回検索クエリ: {query}
初回検索結果:
{initial_results}
"""
            print(f"[{row_number}] {catalog_number} {artist or ''} {album or ''}")
            print(f"💬 agent prompt: {prompt.splitlines()[0]}...")
            result = (await agent.run(prompt)).output
            print(f"💬 agent output: {result.model_dump_json(indent=2)}")
            if result.url:
                sheet.cell(row=row_number, column=5).value = str(result.url)
                wb.save(xlsx_path)
                print(f"  -> {result.url}")
            else:
                print("  -> 未検出")

        await context.close()

    wb.close()


if __name__ == "__main__":
    asyncio.run(main())
