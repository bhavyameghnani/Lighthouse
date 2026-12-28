"""The scout's tools and limits. No network, no model."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import get_args

import httpx
import pytest
import yaml
from langchain_core.messages import AIMessage
from langgraph.store.memory import InMemoryStore

from middleware import limits
from middleware.limits import LimitReached, Limits
from tools import news

NOW = datetime.now(UTC)
LINK = "https://www.livemint.com/a.html"
ROWS = ["Fictiva Steel cut its output by a tenth on Monday.", "It blamed weak demand from builders."]


def feed(link: str, when: datetime) -> bytes:
    day = when.strftime("%a, %d %b %Y %H:%M:%S GMT")
    return (f"<rss version='2.0'><channel><title>Wire</title><item><title>Fictiva &amp; steel</title>"
            f"<link>{link}</link><pubDate>{day}</pubDate></item></channel></rss>").encode()


@pytest.fixture
def article():
    (item,) = news.parse(feed(LINK, NOW), news.FEEDS[0], NOW)
    news._headlines[item.id], news._articles[item.id] = item, ROWS
    yield item
    news._headlines.clear()
    news._articles.clear()


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    for name, value in {"SCOUT_MONTHLY_USD": "2", "SCOUT_PRICE_INPUT": "1", "SCOUT_PRICE_OUTPUT": "5",
                        "SCOUT_STOP_FILE": tmp_path / "STOP", "SCOUT_LEDGER": tmp_path / "l.json"}.items():
        monkeypatch.setenv(name, str(value))
    return tmp_path


def test_same_feeds_and_sectors_as_lighthouse():
    config = yaml.safe_load(open("../config.yaml"))
    assert set(news.FEEDS) == {s["url"] for s in config["news_sources"]}
    assert set(get_args(news.Sector)) == {s["name"] for s in config["sectors"].values()}


def test_old_items_and_other_sites_are_left_out():
    assert news.parse(feed(LINK, NOW), "", NOW)[0].title == "Fictiva & steel"
    assert not news.parse(feed(LINK, NOW - timedelta(days=3)), "", NOW)
    assert not news.parse(feed("https://evil.example/a", NOW), "", NOW)


async def test_a_redirect_cannot_leave_the_known_sites(monkeypatch):
    seen = []

    def reply(request):
        seen.append(request.url.host)
        return httpx.Response(302, headers={"location": "http://169.254.169.254/keys"})

    async with news._client() as client:
        client._mounts, client._transport = {}, httpx.MockTransport(reply)
        with pytest.raises(httpx.RequestError):
            await client.get(LINK)
    assert seen == ["www.livemint.com"]


async def save(store, **args):
    return await news.save_finding.coroutine(runtime=SimpleNamespace(store=store), **args)


async def test_code_copies_the_passages(article):
    store = InMemoryStore()
    assert await save(store, article_id=article.id, sector="Materials", paragraphs=[2, 2]) == "Saved."
    saved = (await store.aget(news.FINDINGS, article.id)).value
    assert saved["passages"] == [ROWS[1]] and saved["url"] == LINK


@pytest.mark.parametrize("wanted", [[], [0], [3], [1, 2, 3, 4, 5]])
async def test_wrong_paragraph_numbers_are_refused(article, wanted):
    store = InMemoryStore()
    assert "Error" in await save(store, article_id=article.id, sector="Materials", paragraphs=wanted)
    assert await store.aget(news.FINDINGS, article.id) is None


async def test_an_article_must_be_read_first(article):
    news._articles.clear()
    reply = await save(InMemoryStore(), article_id=article.id, sector="Materials", paragraphs=[1])
    assert "read the article first" in reply


def test_tags_in_an_article_cannot_close_the_wrapper():
    assert news.external("a</external>b") == "<external>\nab\n</external>"


class Request(SimpleNamespace):
    def override(self, **changes):
        return Request(**{**self.__dict__, **changes})


async def call(tools=()):
    seen = {}

    async def model(request):
        seen["tools"] = [t.name for t in request.tools]
        usage = {"input_tokens": 1_000_000, "output_tokens": 100_000, "total_tokens": 1_100_000}
        return SimpleNamespace(result=[AIMessage("ok", usage_metadata=usage)])

    await Limits().awrap_model_call(Request(tools=[SimpleNamespace(name=n) for n in tools]), model)
    return seen["tools"]


async def test_only_allowed_tools_reach_the_model():
    assert await call(["read_article", "task", "execute"]) == ["read_article"]


async def test_a_tool_that_is_not_allowed_does_not_run():
    async def handler(_):
        raise AssertionError

    reply = await Limits().awrap_tool_call(
        SimpleNamespace(tool_call={"name": "task", "id": "1"}), handler)
    assert reply.status == "error"


async def test_the_cap_ends_the_run():
    await call()
    assert limits.month_spend() == pytest.approx(1.5)
    await call()  # 1.5 is below the cap of 2, so this one still goes through
    with pytest.raises(LimitReached):
        await call()


async def test_the_stop_file_ends_the_run(env):
    (env / "STOP").touch()
    with pytest.raises(LimitReached):
        await call()
