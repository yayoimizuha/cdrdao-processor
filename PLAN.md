# hp_release_registry.xlsx ベースの BIN/TOC ALAC 変換

## Summary

- 新規 `hp_release_bin_processor.py` を追加し、`hp_release_registry.xlsx` を入力に `.bin/.toc` を ALAC `.m4a` へ変換する。
- 実行は `uv run python hp_release_bin_processor.py`。CLI 引数は作らず、入力/出力はファイル先頭の定数で固定する。
- `itunes_lookup_agent.py`, `utanet_lookup_agent.py`, `new_hp_release_parser.py` の実装方針に合わせ、単体スクリプトとしてシンプルに実装する。

## Constants And Output

- `REGISTRY_XLSX = Path("hp_release_registry.xlsx")`
- `SOURCE_DIR = Path(r"\\192.168.250.1\hdd\ripped\CD\bin&toc")`
- `OUTPUT_DIR = Path("out")`
- `CACHE_PATH = Path(".cache/hp_release_bin_processor")`
- 出力構造は `OUTPUT_DIR/<Disc Number>/<NN> - <Track Name>.m4a`。

```text
out/
  EPCE-7408/
    01 - DISTANCE.m4a
    02 - 未完成ガール.m4a
  HKCN-50718/
    01 - 微炭酸.m4a
```

- ファイル名禁止文字 `\ / : * ? " < > |` は `_` に置換する。

## Key Changes

- `pyproject.toml` に `mutagen` と `requests-cache` を追加する。
- 起動時に Excel COM で `CalculateFullRebuild()` して保存し、`openpyxl(data_only=True)` で読む。
- `disks` シートは A 列を品番、B/C/D 列をリリース情報、E 列を iTunes/Apple Music URL として扱う。
- B/C に値がある行を処理対象とし、D は edition/disc_type としてタグに使う。
- `.toc` stem と品番が一致する `<品番>.toc` / `<品番>.bin` だけ処理する。

## Metadata, Artwork, Lyrics

- `Releases` の H/I/J/K/L/M/N/O/P/Q 列から、品番、disc order、track number、曲名、歌手、作詞、作曲、編曲、CD存在フラグ、uta-net URL を読む。
- iTunes/Apple Music ページ HTML の `meta[property="og:image"]` を取得し、末尾を `5000x5000-999.jpg` に置換してアートワークに使う。
- uta-net URL は `div#kashi_area` を取得し、`br` を改行に置換して `©lyr` に書く。
- Q 列が `#NULL!` の曲は手動歌詞登録が必要として警告し、歌詞は空のままにする。
- Q 列が `#N/A` の曲は歌詞なし曲として警告なしでスキップする。
- HTML/画像取得は `requests-cache` で永続キャッシュする。
- タグ情報は、Foobar2000 等で `ALBUM`, `ARTIST`, `TITLE`, `TRACK`, `DISCNUMBER`, `TOTALTRACKS`, `TOTALDISCS`, `GENRE`, `YEAR`, `COMPOSER`, `UNSYNCEDLYRICS` などの標準的なプロパティとして見えることを優先する。
- 独自タグや freeform atom は、標準タグに自然に押し込めない情報だけの退避先にする。

## Encoding And Tags

- `outdated` 配下の TOC/BIN 処理は参考に留め、現行スクリプトとして必要部分だけ実装する。
- CD-DA raw big-endian PCM を WAV 化して `ffmpeg` で ALAC に変換する。
- 標準 MP4 タグは可能な限り埋める。最低限 `©nam`(TITLE), `©ART`(ARTIST), `©alb`(ALBUM), `aART`(ALBUMARTIST), `©day`(YEAR), `©wrt`(COMPOSER), `©gen`(GENRE), `trkn`(TRACK/TOTALTRACKS), `disk`(DISCNUMBER/TOTALDISCS), `covr`(cover), `©lyr`(UNSYNCEDLYRICS) を書く。
- 追加で標準的に解釈されやすい情報は、空にせず既存データから埋める。`soar`(ARTISTSORT) は歌手名、`©grp`(CONTENTGROUP) は `Hello!Project`、`cpil`(COMPILATION) は 0、`tmpo`(BPM) は不明なら 0 とする。
- 作詞者は、MP4 に広く通用する専用標準 atom がないため `©wrt` には作曲者を優先し、作詞者は `LYRICIST` として freeform に残す。
- 編曲者、uta-net URL、iTunes/Apple Music URL、品番、disc type、release type など、標準 MP4 タグへ無理なく入らない情報だけを `----:com.apple.iTunes:EXTENDED_TAGS` に JSON で保持する。
- `EXTENDED_TAGS` には `LABEL`, `DISC_TYPE`, `RELEASE_TYPE`, `CATALOGNUMBER`, `ISRC`, `LYRICIST`, `ARRANGER`, `UTANET_URL`, `ITUNES_URL` を保持する。`DISC_NUMBER` のように `disk` で表現できる値は重複保存しない。

## Test Plan

- `uv run python -m compileall hp_release_bin_processor.py`
- `uv run python -c "import hp_release_bin_processor as p; print(p.REGISTRY_XLSX)"`
- 実ディスク 1 枚で、トラック数、ファイル名、タグ、アートワーク、歌詞、`#NULL!` 警告を確認する。

## Assumptions

- 実入力は `SOURCE_DIR` に `<品番>.toc` と `<品番>.bin` で存在する。
- 必須ファイル、`ffmpeg`、依存、HTML構造が欠けた場合は基本的にその場でクラッシュさせる。
