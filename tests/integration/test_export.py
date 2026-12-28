"""``scrapy blackbox export``, the ``--file`` option, and uploads."""

from __future__ import annotations

import json
import shutil
import sqlite3
import stat
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import IO, Any

import pytest
from scrapy import Request
from scrapy.exceptions import NotConfigured
from scrapy.extensions.feedexport import FTPFeedStorage
from scrapy.http import Response
from scrapy.settings import Settings

from scrapy_blackbox.config import Config
from scrapy_blackbox.redact import Redactor
from scrapy_blackbox.replay import ReplayOptions, replay
from scrapy_blackbox.replay.compare import Outcome
from scrapy_blackbox.store.export import ExportError, export
from scrapy_blackbox.store.reader import PageChoice, load_pages
from scrapy_blackbox.upload import Uploader
from tests.commands import execute
from tests.conftest import Crawl
from tests.crawling import CrawlThread, SiteSpider
from tests.integration.conftest import recorder_settings, recordings
from tests.recordings import query
from tests.server import Site


class ShopSpider(SiteSpider):
    """A list, products with an awaited page, and several failures."""

    async def start(self) -> AsyncIterator[Any]:
        yield Request(self.site.url("/list"), self.parse_list)

    def parse_list(self, response: Response) -> Iterator[Any]:
        for path in ("/p/1", "/p/bad", "/redirect"):
            yield Request(self.site.url(path), self.parse_product)
        yield Request("http://127.0.0.1:1/closed", self.parse_product)

    async def parse_product(self, response: Response) -> AsyncIterator[Any]:
        stock = await Request(self.site.url("/flaky?stock"))
        is_bad = response.url.endswith("bad")
        yield {"url": response.url, "price": None if is_bad else "9.50"}
        yield {"stock": stock.status, "price": 1}
        yield Request(self.site.url(f"/next?{response.url[-3:]}"), self.parse_next)

    def parse_next(self, response: Response) -> Iterator[Any]:
        yield {"price": 5}


SETTINGS = {
    "BLACKBOX_REQUIRED_FIELDS": {"*": ["price"]},
    "RETRY_TIMES": 1,
}


@pytest.fixture
def recording(crawl: Crawl, tmp_path: Path) -> Path:
    folder = tmp_path / "recordings"
    crawl(ShopSpider, recorder_settings(folder) | SETTINGS)
    (path,) = recordings(folder)
    return path


def by_name(path: Path, table: str) -> dict[str, Any]:
    rows = query(path, f"SELECT * FROM {table}")
    return {row["url"].rpartition("/")[2]: row for row in rows}


def test_a_complete_export_has_everything(recording: Path, tmp_path: Path) -> None:
    target = tmp_path / "shop.db"

    assert export(recording, target) > 0

    for table in ("run", "requests", "pages", "items", "errors", "bodies"):
        everything = f"SELECT * FROM {table} ORDER BY 1"
        assert query(target, everything) == query(recording, everything)
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert list(tmp_path.glob("*.part")) == []


def test_failed_pages_bring_what_belongs_to_them(
    recording: Path, tmp_path: Path
) -> None:
    target = tmp_path / "failed.db"
    export(recording, target, PageChoice(only_failed=True))
    pages, requests = by_name(target, "pages"), by_name(target, "requests")

    # The page that failed, what its callback awaited, and how the spider got there.
    assert pages.keys() == {"bad", "flaky?stock", "list"}
    assert pages["bad"]["body_state"] == pages["flaky?stock"]["body_state"] == "saved"
    assert pages["list"]["body_state"] == "not_exported"
    assert {"closed", "bad", "list", "next?bad"} <= requests.keys()
    assert "1" not in requests
    assert target.stat().st_size < recording.stat().st_size


@pytest.mark.parametrize("choice", [PageChoice(), PageChoice(only_failed=True)])
def test_an_export_replays_in_the_same_way(
    recording: Path,
    tmp_path: Path,
    crawl_thread: CrawlThread,
    site: Site,
    choice: PageChoice,
) -> None:
    class ChangedSpider(ShopSpider):
        async def parse_product(self, response: Response) -> AsyncIterator[Any]:
            stock = await Request(self.site.url("/flaky?stock"))
            yield {"url": response.url, "price": "9.50"}
            yield {"stock": stock.status, "price": 1}

    target = tmp_path / "shop.db"
    export(recording, target, choice)
    options = ReplayOptions(spider_args={"site": site}, pages=choice)

    for spider in (ShopSpider, ChangedSpider):
        original = crawl_thread.run(replay(spider, recording, None, options)).pages
        copied = crawl_thread.run(replay(spider, target, None, options)).pages
        assert [page.comparison for page in copied] == [
            page.comparison for page in original
        ]
        assert [page.items for page in copied] == [page.items for page in original]
    assert {page.outcome for page in copied} == {Outcome.BROKEN} | (
        {Outcome.SAME} if not choice.only_failed else set()
    )


def test_an_active_crawl_can_be_exported(crawl: Crawl, tmp_path: Path) -> None:
    folder, exported = tmp_path / "recordings", tmp_path / "exports"
    exported.mkdir()

    class ExportingSpider(SiteSpider):
        async def start(self) -> AsyncIterator[Any]:
            for number in range(80):
                yield Request(self.site.url(f"/p/{number}"))

        def parse(self, response: Response) -> Iterator[Any]:
            yield {"url": response.url}
            (path,) = recordings(folder)
            number = response.url.rpartition("/")[2]
            for choice in (PageChoice(), PageChoice(limit=5)):
                export(path, exported / f"{number}-{choice.limit}.db", choice)

    # The recorder saves once a second.
    settings = recorder_settings(folder) | {"DOWNLOAD_DELAY": 0.04}
    result = crawl(ExportingSpider, settings)
    files = list(exported.iterdir())

    assert "blackbox/internal_errors" not in result.stats
    assert "spider_exceptions/count" not in result.stats
    assert len(files) > 20
    for path in files:
        assert query(path, "PRAGMA integrity_check") == [{"integrity_check": "ok"}]
        load_pages(path)


def test_an_export_never_replaces_a_file(recording: Path, tmp_path: Path) -> None:
    target = tmp_path / "notes.txt"
    target.write_text("mine")

    with pytest.raises(ExportError, match="exists already"):
        export(recording, target)
    with pytest.raises(ExportError, match="Cannot write"):
        export(recording, tmp_path / "missing" / "shop.db")

    assert target.read_text() == "mine"
    assert list(tmp_path.glob(".*")) == []


# The commands


def test_the_commands_can_read_an_export(
    recording: Path, tmp_path: Path, capsys: Any, site: Site, monkeypatch: Any
) -> None:
    monkeypatch.chdir(tmp_path)
    folder = recording.parents[1]
    assert execute(folder, "export", "site", "--failed", "-o", "failed.db") == 0
    written = capsys.readouterr().out
    file = ("--file", "failed.db")

    bad = site.url("/p/bad")
    exit_codes = [
        execute(folder, "runs", *file),
        execute(folder, "why", "site", bad, *file),
        execute(folder, "show", "site", bad, *file, "--json"),
        execute(folder, "why", "site", site.url("/list"), *file),
        execute(folder, "why", "site", site.url("/p/1"), *file),
    ]
    output = capsys.readouterr().out

    assert "Wrote failed.db: 2 requests of run" in written
    assert recording.stem in output
    assert "scrapy blackbox replay site --file failed.db" in written
    assert exit_codes == [0, 1, 0, 0, 2]
    assert '"price" is empty in 1 of 2 items' in output
    assert f"--url {bad} --file failed.db" in output
    assert "Body: not in this export" in output
    assert "This export only has some pages." in output


def test_an_export_has_a_name_by_itself(
    recording: Path, tmp_path: Path, capsys: Any, monkeypatch: Any
) -> None:
    monkeypatch.chdir(tmp_path)
    execute(recording.parents[1], "export", "site", "--json")

    data = json.loads(capsys.readouterr().out)
    assert data["file"] == f"site-{recording.stem}.db"
    assert (tmp_path / data["file"]).stat().st_size == data["size"]


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (["export", "site", "--callback", "nothing"], "Nothing in run"),
        (["runs", "--file", "missing.db"], "There is no file"),
        (["replay", "other", "--file", "{recording}"], "a recording of site, not of"),
        (["runs", "--file", "{text}"], "Cannot read the recording"),
    ],
)
def test_mistakes_have_a_message(
    recording: Path, tmp_path: Path, capsys: Any, arguments: list[str], message: str
) -> None:
    text = tmp_path / "text.db"
    text.write_text("no database")
    arguments = [a.format(recording=recording, text=text) for a in arguments]

    assert execute(recording.parents[1], *arguments) == 2
    assert message in capsys.readouterr().out


# Uploads


def upload_settings(folder: Path, uri: Any, **more: Any) -> dict[str, Any]:
    return recorder_settings(folder) | {"BLACKBOX_EXPORT_URI": uri} | more


def test_the_recording_is_uploaded(crawl: Crawl, tmp_path: Path) -> None:
    target = tmp_path / "uploads"
    uri = f"{target.as_uri()}/%(spider)s/%(run_id)s.db"
    result = crawl(ShopSpider, upload_settings(tmp_path / "local", uri))
    (local,) = recordings(tmp_path / "local")

    uploaded = target / "site" / f"{local.stem}.db"
    assert load_pages(uploaded) == load_pages(local)
    assert stat.S_IMODE(uploaded.stat().st_mode) == 0o600
    assert result.stats["blackbox/uploads"] == 1


class FailingStorage:
    """An upload that stops in the middle. Its error names the address."""

    def __init__(self, uri: str, *, feed_options: Any = None) -> None:
        self._uri = uri

    def open(self, spider: Any) -> IO[bytes]:
        import tempfile

        return tempfile.TemporaryFile()

    def store(self, file: IO[bytes]) -> None:
        raise ConnectionError(f"lost the connection to {self._uri}")


class UnavailableStorage(FailingStorage):
    def __init__(self, uri: str, *, feed_options: Any = None) -> None:
        raise NotConfigured("missing library")


@pytest.mark.parametrize(
    ("storage", "message"),
    [
        (FailingStorage, "Cannot upload the recording to"),
        (UnavailableStorage, "will not be uploaded"),
        (None, "will not be uploaded"),
    ],
)
def test_a_failed_upload_keeps_the_file_and_the_items(
    crawl: Crawl,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    storage: Any,
    message: str,
) -> None:
    uri = "cloud://user:made-up-password@bucket/%(run_id)s.db"
    settings = upload_settings(tmp_path, uri, FEED_STORAGES={"cloud": storage})
    result = crawl(ShopSpider, settings)
    (path,) = recordings(tmp_path)

    assert result.stats["finish_reason"] == "finished"
    assert result.stats["item_scraped_count"] == 9
    assert result.stats["blackbox/uploads_failed"] == 1
    assert load_pages(path)
    assert message in caplog.text
    assert "made-up-password" not in caplog.text
    assert b"made-up-password" not in path.read_bytes()


def test_the_recording_is_never_replaced_by_its_own_upload(
    crawl: Crawl, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    folder = tmp_path / "recordings"
    uri = f"{folder}/%(spider)s/%(run_id)s.db"
    result = crawl(ShopSpider, upload_settings(folder, uri))
    (path,) = recordings(folder)

    assert len(load_pages(path)) == 7
    assert result.stats["blackbox/uploads_failed"] == 1
    assert "this is the recording itself" in caplog.text


def test_an_upload_is_complete_while_somebody_reads_the_recording(
    crawl: Crawl, tmp_path: Path
) -> None:
    readers: list[sqlite3.Connection] = []

    class ReadingSpider(ShopSpider):
        def parse_next(self, response: Response) -> Iterator[Any]:
            (path,) = recordings(tmp_path / "local")
            # Keeps the journal, so the file alone does not have everything.
            readers.append(sqlite3.connect(path, check_same_thread=False))
            readers[-1].execute("BEGIN")
            readers[-1].execute("SELECT COUNT(*) FROM run").fetchone()
            yield {"price": 5}

    uri = f"{tmp_path}/uploads/%(run_id)s.db"
    crawl(ReadingSpider, upload_settings(tmp_path / "local", uri))
    (local,) = recordings(tmp_path / "local")
    (uploaded,) = (tmp_path / "uploads").iterdir()

    everything = "SELECT * FROM requests ORDER BY id"
    assert query(uploaded, everything) == query(local, everything)
    assert len(load_pages(uploaded)) == 7
    for reader in readers:
        reader.close()


@pytest.mark.parametrize(
    "uri",
    [
        "ftp://us%40er:S3CRET%2Fp%40ss@host/x.db",
        "ftp://us@er:S3CRET/p@ss@host/x.db",
        "s3://bucket/x.db?a=1&sig=S3CRET%2Fp",
    ],
)
def test_no_part_of_a_login_is_shown(tmp_path: Path, uri: str) -> None:
    uploader = Uploader(tmp_path / "a.db", uri, "site", Redactor())
    login = "S3CRET%2Fp" if "sig" in uri else "us@er:S3CRET/p@ss, S3CRET%2Fp%40ss"
    error = OSError(f"530 login {login} refused for {uri}")

    for text in (uploader.target, uploader.describe(error)):
        assert "S3CRET" not in text
    assert uploader.target.endswith(("@host/x.db", "x.db?[redacted]"))


@pytest.mark.parametrize("uri", ["a/%(spidr)s.db", "a/%(spider)d", "a/%(run-id)s"])
def test_an_unknown_placeholder_stops_the_spider(uri: str) -> None:
    with pytest.raises(ValueError, match="BLACKBOX_EXPORT_URI must be"):
        Config.from_settings(Settings({"BLACKBOX_EXPORT_URI": uri}))


def test_a_limit_only_counts_pages_of_callbacks(
    recording: Path, tmp_path: Path
) -> None:
    good = tmp_path / "good.db"
    export(recording, good, PageChoice(callback="parse_product", limit=4))

    # One failed download, one failed page, and two good ones with what they awaited.
    assert len(load_pages(good)) == 3


@pytest.mark.parametrize("name", ["", "file:a?mode=memory&b/shop.db"])
def test_an_odd_target(recording: Path, tmp_path: Path, name: str) -> None:
    target = tmp_path / name
    target.parent.mkdir(exist_ok=True, parents=True)
    if not name:
        with pytest.raises(ExportError, match="is a folder"):
            export(recording, target)
        return
    export(recording, target, PageChoice(only_failed=True))
    assert load_pages(target)


def test_an_export_has_no_code_of_a_stranger(recording: Path, tmp_path: Path) -> None:
    with sqlite3.connect(recording) as connection:
        connection.execute('CREATE VIEW "a ""b" AS SELECT 1')
        connection.execute(
            "CREATE TRIGGER t AFTER INSERT ON pages BEGIN DELETE FROM items; END"
        )

    export(recording, tmp_path / "shop.db")

    kinds = query(tmp_path / "shop.db", "SELECT DISTINCT type FROM sqlite_master")
    assert {row["type"] for row in kinds} == {"table", "index"}


@pytest.mark.parametrize(("setting", "timeout"), [(0, 60), (5, 5)])
def test_a_silent_ftp_server_does_not_wait_for_ever(
    crawl: Crawl, tmp_path: Path, monkeypatch: Any, setting: int, timeout: int
) -> None:
    timeouts: list[Any] = []

    def store(storage: Any, file: IO[bytes]) -> None:
        timeouts.append(storage.timeout)
        file.close()

    monkeypatch.setattr(FTPFeedStorage, "store", store)
    uri = "ftp://user:pw@127.0.0.1:1/shop.db"
    crawl(SiteSpider, upload_settings(tmp_path, uri, UPLOAD_TIMEOUT=setting))

    assert timeouts == [timeout]


def test_an_export_moves_to_another_folder(recording: Path, tmp_path: Path) -> None:
    export(recording, tmp_path / "shop.db")
    elsewhere = tmp_path / "another computer"
    elsewhere.mkdir()
    shutil.move(tmp_path / "shop.db", elsewhere / "copy.db")

    assert load_pages(elsewhere / "copy.db") == load_pages(recording)
