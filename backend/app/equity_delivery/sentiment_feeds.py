"""Live News & Social Media sentiment collector with caching, catalyst detection & pump-trap filtering."""

from __future__ import annotations

import asyncio
import html
import os
import re
from dataclasses import dataclass, field, replace
from typing import Any
from urllib.parse import quote_plus

import httpx

from app.core.cache import shared_cache
from app.core.logging import get_logger
from app.core.time_utils import utc_now

logger = get_logger(__name__)

_CACHE_TTL_SECONDS = 900  # 15 minutes
_HTTP_TIMEOUT_SECONDS = 5.0

_BULLISH_TERMS: dict[str, float] = {
    "order win": 2.2,
    "bagged": 1.8,
    "contract": 1.4,
    "profit jump": 2.2,
    "record profit": 2.4,
    "revenue growth": 1.6,
    "beat estimates": 2.0,
    "buyback": 1.9,
    "dividend": 1.2,
    "bonus": 1.5,
    "upgrade": 1.8,
    "outperform": 1.5,
    "breakout": 1.3,
    "expansion": 1.3,
    "approval": 1.6,
    "bullish": 1.4,
    "accumulate": 1.4,
    "rally": 1.3,
    "surge": 1.4,
    "strong": 1.0,
}

_BEARISH_TERMS: dict[str, float] = {
    "downgrade": 2.0,
    "underperform": 1.6,
    "loss": 1.5,
    "profit fall": 2.0,
    "slump": 1.8,
    "decline": 1.4,
    "weak": 1.2,
    "miss": 1.5,
    "bearish": 1.4,
    "selloff": 1.8,
    "debt concern": 1.8,
    "margin pressure": 1.5,
    "penalty": 1.6,
    "lawsuit": 1.8,
    "resigns": 1.7,
}

_HARD_NEGATIVE_BLOCKERS: tuple[str, ...] = (
    "sebi probe",
    "sebi notice",
    "sebi ban",
    "fraud",
    "default",
    "pledge invocation",
    "ed raid",
    "income tax raid",
    "insolvency",
    "nclt",
    "delisting",
    "auditor resign",
    "forensic audit",
    "scam",
)

_HARD_POSITIVE_CATALYSTS: tuple[str, ...] = (
    "order win",
    "bagged order",
    "mega order",
    "rbi approval",
    "sebi approval",
    "buyback",
    "bonus issue",
    "record profit",
    "strategic acquisition",
)

_HYPE_SPAM_TERMS: tuple[str, ...] = (
    "multibagger",
    "100x",
    "10x",
    "jackpot",
    "guaranteed circuit",
    "upper circuit daily",
    "to the moon",
    "operator game",
    "all in",
    "blind buy",
    "🚀",
)

_ITEM_RE = re.compile(r"<item>(.*?)</item>", re.DOTALL | re.IGNORECASE)
_TAG_PATTERNS = {
    "title": re.compile(r"<title>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</title>", re.DOTALL | re.IGNORECASE),
    "link": re.compile(r"<link>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</link>", re.DOTALL | re.IGNORECASE),
    "pubDate": re.compile(r"<pubDate>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</pubDate>", re.DOTALL | re.IGNORECASE),
    "source": re.compile(r"<source[^>]*>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</source>", re.DOTALL | re.IGNORECASE),
}


def _clean_text(raw: str) -> str:
    no_tags = re.sub(r"<[^>]+>", " ", raw)
    return re.sub(r"\s+", " ", html.unescape(no_tags)).strip()


def _score_text_sentiment(text: str) -> tuple[float, list[str], list[str], float]:
    """Return (sentiment_delta in [-4, 4], pos_hits, neg_hits, hype_points)."""
    lower = text.lower()
    pos_score = 0.0
    neg_score = 0.0
    pos_hits: list[str] = []
    neg_hits: list[str] = []

    for term, wt in _BULLISH_TERMS.items():
        if term in lower:
            pos_score += wt
            pos_hits.append(term)
    for term, wt in _BEARISH_TERMS.items():
        if term in lower:
            neg_score += wt
            neg_hits.append(term)
    for blocker in _HARD_NEGATIVE_BLOCKERS:
        if blocker in lower:
            neg_score += 3.5
            neg_hits.append(blocker)

    hype_pts = sum(1.0 for h in _HYPE_SPAM_TERMS if h in lower)
    return pos_score - neg_score, pos_hits, neg_hits, hype_pts


def parse_rss_items(xml_text: str, *, default_source: str, limit: int = 8) -> list[dict[str, str]]:
    """Safely extract <item> headlines from RSS XML without invoking XML entity expansion."""
    items: list[dict[str, str]] = []
    for block in _ITEM_RE.findall(xml_text)[: limit * 2]:
        title_m = _TAG_PATTERNS["title"].search(block)
        if not title_m:
            continue
        title = _clean_text(title_m.group(1))
        if not title:
            continue
        link_m = _TAG_PATTERNS["link"].search(block)
        pub_m = _TAG_PATTERNS["pubDate"].search(block)
        src_m = _TAG_PATTERNS["source"].search(block)
        items.append(
            {
                "title": title[:220],
                "url": _clean_text(link_m.group(1)) if link_m else "",
                "published_at": _clean_text(pub_m.group(1)) if pub_m else "",
                "source": (_clean_text(src_m.group(1)) if src_m else "") or default_source,
            }
        )
        if len(items) >= limit:
            break
    return items


@dataclass(frozen=True)
class NewsAndSocialBundle:
    symbol: str
    # None = no information (excluded downstream), never a neutral-looking
    # default score. "No data" must not masquerade as "mildly positive".
    news_score: float | None  # 0..100
    social_score: float | None  # 0..100
    combined_sentiment_score: float | None  # 0..100
    buzz_score: float  # 0..100
    news_count: int
    social_mentions: int
    reddit_mentions: int
    stocktwits_mentions: int
    hard_positive_catalyst: bool
    hard_negative_catalyst: bool
    pump_trap_risk: bool
    hype_score: float
    catalyst_alerts: list[str] = field(default_factory=list)
    headlines: list[dict[str, Any]] = field(default_factory=list)
    social_posts: list[dict[str, Any]] = field(default_factory=list)
    source_status: str = "UNAVAILABLE"  # LIVE | PARTIAL | UNAVAILABLE
    fetched_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "news_score": round(self.news_score, 2) if self.news_score is not None else None,
            "social_score": round(self.social_score, 2) if self.social_score is not None else None,
            "combined_sentiment_score": (
                round(self.combined_sentiment_score, 2) if self.combined_sentiment_score is not None else None
            ),
            "buzz_score": round(self.buzz_score, 2),
            "news_count": self.news_count,
            "social_mentions": self.social_mentions,
            "reddit_mentions": self.reddit_mentions,
            "stocktwits_mentions": self.stocktwits_mentions,
            "hard_positive_catalyst": self.hard_positive_catalyst,
            "hard_negative_catalyst": self.hard_negative_catalyst,
            "pump_trap_risk": self.pump_trap_risk,
            "hype_score": round(self.hype_score, 2),
            "catalyst_alerts": self.catalyst_alerts,
            "headlines": self.headlines,
            "social_posts": self.social_posts,
            "source_status": self.source_status,
            "fetched_at": self.fetched_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> NewsAndSocialBundle:
        return cls(
            symbol=str(data.get("symbol", "")),
            news_score=(float(data["news_score"]) if data.get("news_score") is not None else None),
            social_score=(float(data["social_score"]) if data.get("social_score") is not None else None),
            combined_sentiment_score=(
                float(data["combined_sentiment_score"])
                if data.get("combined_sentiment_score") is not None
                else None
            ),
            buzz_score=float(data.get("buzz_score", 20.0)),
            news_count=int(data.get("news_count", 0)),
            social_mentions=int(data.get("social_mentions", 0)),
            reddit_mentions=int(data.get("reddit_mentions", 0)),
            stocktwits_mentions=int(data.get("stocktwits_mentions", 0)),
            hard_positive_catalyst=bool(data.get("hard_positive_catalyst", False)),
            hard_negative_catalyst=bool(data.get("hard_negative_catalyst", False)),
            pump_trap_risk=bool(data.get("pump_trap_risk", False)),
            hype_score=float(data.get("hype_score", 0.0)),
            catalyst_alerts=list(data.get("catalyst_alerts") or []),
            headlines=list(data.get("headlines") or []),
            social_posts=list(data.get("social_posts") or []),
            source_status=str(data.get("source_status", "UNAVAILABLE")),
            fetched_at=str(data.get("fetched_at", "")),
        )


class NewsAndSocialCollector:
    """Fetches, caches (15m TTL), and scores live Indian Equity news & social sentiment."""

    def __init__(self, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._transport = transport

    async def collect(
        self,
        symbol: str,
        *,
        force_refresh: bool = False,
        delivery_accumulation_score: float = 60.0,
    ) -> NewsAndSocialBundle:
        clean_sym = symbol.strip().upper().removesuffix("-EQ")
        cache_key = f"delivery:sentiment:{clean_sym}"
        if not force_refresh and self._transport is None:
            cached = await shared_cache.get_json(cache_key)
            if isinstance(cached, dict) and cached.get("symbol") == clean_sym:
                return NewsAndSocialBundle.from_dict(cached)

        headers = {
            "User-Agent": "AIOptionsIntelligence/1.0 (+NSE-Delivery-Research)",
            "Accept": "application/json, application/xml, text/xml, */*",
        }
        async with httpx.AsyncClient(
            timeout=_HTTP_TIMEOUT_SECONDS,
            headers=headers,
            transport=self._transport,
            follow_redirects=True,
        ) as client:
            google_news, et_news, newsapi_items, reddit_posts, st_posts = await asyncio.gather(
                self._fetch_google_news(client, clean_sym),
                self._fetch_et_rss(client, clean_sym),
                self._fetch_newsapi(client, clean_sym),
                self._fetch_reddit(client, clean_sym),
                self._fetch_stocktwits(client, clean_sym),
            )

        all_news = self._dedup_headlines([*newsapi_items, *et_news, *google_news])[:8]
        all_social = [*reddit_posts, *st_posts][:12]

        bundle = self._score_bundle(
            symbol=clean_sym,
            headlines=all_news,
            social_posts=all_social,
            reddit_count=len(reddit_posts),
            stocktwits_count=len(st_posts),
            delivery_accumulation_score=delivery_accumulation_score,
        )
        if self._transport is None and len(all_news) >= 2:
            bundle = await self._refine_news_with_nim(clean_sym, all_news, bundle)
        if self._transport is None:
            await shared_cache.set_json(cache_key, bundle.to_dict(), ttl_seconds=_CACHE_TTL_SECONDS)
        return bundle

    async def _refine_news_with_nim(
        self,
        symbol: str,
        headlines: list[dict[str, str]],
        bundle: NewsAndSocialBundle,
    ) -> NewsAndSocialBundle:
        """Optionally refine headline catalyst/sentiment using configured fast LLM model (non-blocking 4s cap)."""
        try:
            from app.ai.agents.definitions import ModelProfile
            from app.ai.nim.client import NvidiaNIMClient
            from app.core.config import get_settings

            settings = get_settings()
            if settings.environment == "test":
                return bundle
            client = NvidiaNIMClient(settings)
            if not client.is_configured():
                return bundle
            model_id = (
                settings.nim_model_fast_analytical
                or settings.nim_model_primary_reasoning
                or "qwen/qwen4-35b-a3b"
            ).strip()
            if not model_id:
                return bundle
            titles = [str(h.get("title") or "")[:180] for h in headlines[:6] if h.get("title")]
            if not titles:
                return bundle
            res = await client.chat_completion(
                profile=ModelProfile.FAST_ANALYTICAL,
                model_id=model_id,
                system_prompt=(
                    "Classify Indian equity stock headlines for swing/positional investors. "
                    'Respond ONLY with JSON: {"news_score": 0-100, "hard_negative": bool, '
                    '"hard_positive": bool, "catalyst_note": "..."}.'
                ),
                user_payload={"symbol": symbol, "headlines": titles},
                temperature=0.05,
                max_tokens=160,
                timeout_seconds=4.5,
                enable_thinking=False,
            )
            parsed = res.parsed_json if isinstance(res.parsed_json, dict) else {}
            if "news_score" not in parsed:
                return bundle
            llm_news = max(0.0, min(100.0, float(parsed["news_score"])))
            if bundle.news_score is None:
                return bundle
            blended_news = round((bundle.news_score * 0.55) + (llm_news * 0.45), 2)
            blended_comb = (
                round((blended_news * 0.65) + (bundle.social_score * 0.35), 2)
                if bundle.social_score is not None
                else blended_news
            )
            hard_neg = bundle.hard_negative_catalyst or bool(parsed.get("hard_negative"))
            hard_pos = bundle.hard_positive_catalyst or (bool(parsed.get("hard_positive")) and not hard_neg)
            alerts = list(bundle.catalyst_alerts)
            note = str(parsed.get("catalyst_note") or "").strip()[:120]
            if note and note not in alerts:
                alerts.append(f"AI: {note}")
            return replace(
                bundle,
                news_score=blended_news,
                combined_sentiment_score=blended_comb,
                hard_negative_catalyst=hard_neg,
                hard_positive_catalyst=hard_pos,
                catalyst_alerts=alerts[:6],
            )
        except Exception:
            return bundle

    async def _fetch_google_news(self, client: httpx.AsyncClient, symbol: str) -> list[dict[str, str]]:
        backoff_key = f"rss:gnews_429:{symbol.upper()}"
        if self._transport is None and await shared_cache.get_json(backoff_key) is not None:
            return []
        q = quote_plus(f"{symbol} NSE share price stock")
        url = f"https://news.google.com/rss/search?q={q}&hl=en-IN&gl=IN&ceid=IN:en"
        try:
            res = await client.get(url)
            if res.status_code == 429:
                if self._transport is None:
                    await shared_cache.set_json(backoff_key, {"backed_off": True}, ttl_seconds=900)
                return []
            if res.status_code != 200:
                return []
            return parse_rss_items(res.text, default_source="Google News", limit=6)
        except Exception:
            return []

    async def _fetch_et_rss(self, client: httpx.AsyncClient, symbol: str) -> list[dict[str, str]]:
        cache_key = "rss:et_markets"
        items = await shared_cache.get_json(cache_key) if self._transport is None else None
        if not isinstance(items, list):
            url = "https://economictimes.indiatimes.com/markets/stocks/rssfeeds/2146842.cms"
            try:
                res = await client.get(url)
                if res.status_code != 200:
                    return []
                items = parse_rss_items(res.text, default_source="Economic Times", limit=25)
                if self._transport is None:
                    await shared_cache.set_json(cache_key, items, ttl_seconds=300)
            except Exception:
                return []
        sym_l = symbol.lower()
        return [it for it in items if isinstance(it, dict) and sym_l in str(it.get("title") or "").lower()][:4]

    async def _fetch_newsapi(self, client: httpx.AsyncClient, symbol: str) -> list[dict[str, str]]:
        api_key = os.getenv("NEWS_API_KEY", "").strip()
        if not api_key:
            return []
        url = (
            "https://newsapi.org/v2/everything"
            f"?q={quote_plus(symbol + ' India stock')}&language=en&sortBy=publishedAt&pageSize=5"
        )
        try:
            res = await client.get(url, headers={"X-Api-Key": api_key})
            if res.status_code != 200:
                return []
            data = res.json()
            out: list[dict[str, str]] = []
            for art in data.get("articles") or []:
                title = str(art.get("title") or "").strip()
                if title:
                    out.append(
                        {
                            "title": title[:220],
                            "url": str(art.get("url") or ""),
                            "published_at": str(art.get("publishedAt") or ""),
                            "source": str((art.get("source") or {}).get("name") or "NewsAPI"),
                        }
                    )
            return out
        except Exception:
            return []

    async def _fetch_reddit(self, client: httpx.AsyncClient, symbol: str) -> list[dict[str, Any]]:
        url = (
            "https://www.reddit.com/r/IndianStockMarket+DalalStreetTalks+IndiaInvestments/search.json"
            f"?q={quote_plus(symbol)}&restrict_sr=1&sort=new&t=month&limit=10"
        )
        try:
            res = await client.get(url)
            if res.status_code != 200:
                return []
            children = ((res.json().get("data") or {}).get("children")) or []
            posts: list[dict[str, Any]] = []
            for ch in children:
                d = ch.get("data") or {}
                title = str(d.get("title") or "").strip()
                body = str(d.get("selftext") or "").strip()[:300]
                if not title:
                    continue
                posts.append(
                    {
                        "platform": "Reddit",
                        "community": f"r/{d.get('subreddit', 'IndianStockMarket')}",
                        "text": f"{title}. {body}".strip(". "),
                        "score": int(d.get("score") or 0),
                        "comments": int(d.get("num_comments") or 0),
                        "url": f"https://www.reddit.com{d.get('permalink', '')}",
                    }
                )
            return posts
        except Exception:
            return []

    async def _fetch_stocktwits(self, client: httpx.AsyncClient, symbol: str) -> list[dict[str, Any]]:
        for suffix in (f"{symbol}.NS", symbol):
            url = f"https://api.stocktwits.com/api/2/streams/symbol/{quote_plus(suffix)}.json"
            try:
                res = await client.get(url)
                if res.status_code != 200:
                    continue
                msgs = res.json().get("messages") or []
                posts: list[dict[str, Any]] = []
                for m in msgs[:8]:
                    body = str(m.get("body") or "").strip()
                    if not body:
                        continue
                    ent_sent = ((m.get("entities") or {}).get("sentiment") or {}).get("basic")
                    posts.append(
                        {
                            "platform": "StockTwits",
                            "community": suffix,
                            "text": body[:240],
                            "tag": str(ent_sent) if ent_sent else "",
                            "score": 1,
                            "comments": 0,
                        }
                    )
                if posts:
                    return posts
            except Exception as exc:
                logger.debug("stocktwits_fetch_failed", symbol=suffix, error=str(exc))
                continue
        return []

    @staticmethod
    def _dedup_headlines(items: list[dict[str, str]]) -> list[dict[str, str]]:
        seen: set[str] = set()
        out: list[dict[str, str]] = []
        for it in items:
            key = re.sub(r"[^a-z0-9]", "", it["title"].lower())[:60]
            if key and key not in seen:
                seen.add(key)
                out.append(it)
        return out

    @staticmethod
    def _score_bundle(
        *,
        symbol: str,
        headlines: list[dict[str, str]],
        social_posts: list[dict[str, Any]],
        reddit_count: int,
        stocktwits_count: int,
        delivery_accumulation_score: float,
    ) -> NewsAndSocialBundle:
        catalyst_alerts: list[str] = []
        hard_pos = False
        hard_neg = False

        # Score News
        scored_headlines: list[dict[str, Any]] = []
        news_delta_sum = 0.0
        for h in headlines:
            delta, pos_hits, neg_hits, _ = _score_text_sentiment(h["title"])
            news_delta_sum += delta
            lower_t = h["title"].lower()
            for hp in _HARD_POSITIVE_CATALYSTS:
                if hp in lower_t:
                    hard_pos = True
                    catalyst_alerts.append(f"POSITIVE_CATALYST: {h['title'][:120]}")
                    break
            for hn in _HARD_NEGATIVE_BLOCKERS:
                if hn in lower_t:
                    hard_neg = True
                    catalyst_alerts.append(f"HARD_BEARISH_NEWS: {h['title'][:120]}")
                    break
            tag = "BULLISH" if delta > 0.5 else ("BEARISH" if delta < -0.5 else "NEUTRAL")
            scored_headlines.append({**h, "sentiment": tag, "hits": pos_hits + neg_hits})

        news_score: float | None
        if headlines:
            avg_news_delta = news_delta_sum / len(headlines)
            news_score = max(5.0, min(95.0, 56.0 + avg_news_delta * 13.0))
        else:
            news_score = None

        # Score Social Media & Hype / Pump-Trap
        scored_posts: list[dict[str, Any]] = []
        social_delta_sum = 0.0
        hype_hits_total = 0.0
        for p in social_posts:
            delta, _, _, hype_pts = _score_text_sentiment(str(p.get("text") or ""))
            tag = str(p.get("tag") or "").upper()
            if tag == "BULLISH":
                delta += 1.2
            elif tag == "BEARISH":
                delta -= 1.2
            social_delta_sum += delta
            hype_hits_total += hype_pts
            sent_lbl = "BULLISH" if delta > 0.4 else ("BEARISH" if delta < -0.4 else "NEUTRAL")
            scored_posts.append({**p, "sentiment": sent_lbl})

        total_social = len(social_posts)
        social_score: float | None
        if total_social > 0:
            avg_soc_delta = social_delta_sum / total_social
            social_score = max(5.0, min(95.0, 54.0 + avg_soc_delta * 13.0))
        else:
            social_score = None

        buzz_score = min(100.0, (len(headlines) * 5.0) + (total_social * 7.5))
        hype_score = min(100.0, (hype_hits_total / max(1, total_social)) * 45.0 + (total_social * 3.0))

        # Pump-and-dump / Euphoria divergence trap:
        # High retail spam/euphoria while institutional delivery/accumulation is weak (< 52)
        pump_trap_risk = bool(
            (hype_hits_total >= 2.0 and delivery_accumulation_score < 55.0)
            or (
                social_score is not None
                and social_score >= 82.0
                and total_social >= 4
                and delivery_accumulation_score < 50.0
            )
        )
        if pump_trap_risk:
            catalyst_alerts.append(
                "PUMP_TRAP_WARNING: Elevated retail social hype diverges from weak institutional accumulation."
            )

        if hard_neg and news_score is not None:
            news_score = min(news_score, 25.0)

        # Combine over available components only (60% News + 40% Social,
        # minus pump penalty if trapped). Both missing -> no sentiment input.
        combined: float | None
        if news_score is not None and social_score is not None:
            combined = (news_score * 0.60) + (social_score * 0.40)
        elif news_score is not None:
            combined = news_score
        elif social_score is not None:
            combined = social_score
        else:
            combined = None
        if combined is not None:
            combined = round(max(5.0, min(95.0, combined - (18.0 if pump_trap_risk else 0.0))), 2)

        if headlines and social_posts:
            status = "LIVE"
        elif headlines or social_posts:
            status = "PARTIAL"
        else:
            status = "UNAVAILABLE"

        return NewsAndSocialBundle(
            symbol=symbol,
            news_score=round(news_score, 2) if news_score is not None else None,
            social_score=round(social_score, 2) if social_score is not None else None,
            combined_sentiment_score=combined,
            buzz_score=round(buzz_score, 2),
            news_count=len(headlines),
            social_mentions=total_social,
            reddit_mentions=reddit_count,
            stocktwits_mentions=stocktwits_count,
            hard_positive_catalyst=hard_pos,
            hard_negative_catalyst=hard_neg,
            pump_trap_risk=pump_trap_risk,
            hype_score=round(hype_score, 2),
            catalyst_alerts=list(dict.fromkeys(catalyst_alerts))[:5],
            headlines=scored_headlines,
            social_posts=scored_posts[:6],
            source_status=status,
            fetched_at=utc_now().isoformat(),
        )
