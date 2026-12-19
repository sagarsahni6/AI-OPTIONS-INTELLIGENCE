"""Case-Based Trade Memory (RAG) retrieving historical setup analogs for Strategist & Judge."""

from __future__ import annotations

import math
from datetime import timedelta
from typing import Any

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.nim.client import NvidiaNIMClient
from app.core.text_safety import fence_untrusted_text, untrusted_text_block
from app.core.time_utils import to_utc, utc_now
from app.models.market import OptionChainSnapshot
from app.models.trading import TradeJournal
from app.risk.profit_gates import classify_strategy_sleeve

# Lightweight in-process embedding cache keyed by (text_signature, model_id)
_EMBED_CACHE: dict[str, list[float]] = {}
_MAX_EMBED_CACHE = 400


def _cosine_sim(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b, strict=False))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na <= 1e-12 or nb <= 1e-12:
        return 0.0
    return dot / (na * nb)


def _format_query_descriptor(snapshot: dict[str, Any]) -> str:
    reg = snapshot.get("regime") or {}
    vol = snapshot.get("volatility") or {}
    ind = snapshot.get("indicators") or {}
    chain = snapshot.get("option_chain") or {}
    cands = snapshot.get("scored_strategy_candidates") or []
    top_codes = ",".join(str(c.get("strategy_code")) for c in cands[:3] if c.get("strategy_code"))
    return (
        f"Instrument:{snapshot.get('instrument')} Regime:{reg.get('regime')} Bias:{reg.get('bias')} "
        f"Vol:{reg.get('volatility_regime')} ADX:{ind.get('adx_14')} Chop:{ind.get('choppiness_index')} "
        f"VRP:{vol.get('vrp_proxy_pct')} NetGEX:{chain.get('total_net_gex')} "
        f"PCR:{chain.get('pcr_oi')} TopStrategies:{top_codes}"
    )


def _format_journal_descriptor(row: dict[str, Any]) -> str:
    return (
        f"Citation:{row['citation_id']} Instrument:{row['underlying']} Regime:{row['market_regime']} "
        f"Sleeve:{row['structure_sleeve']} IVP:{row.get('ivp_at_entry')} Strategy:{row['strategy_code']} "
        f"Outcome:{row['outcome_status']} PnL:{row['net_pnl_inr']:.0f} Chain:{row.get('chain_snapshot_ref')}"
    )


def _token_similarity(query_tokens: set[str], row_tokens: set[str]) -> float:
    if not query_tokens or not row_tokens:
        return 0.0
    inter = len(query_tokens & row_tokens)
    union = len(query_tokens | row_tokens)
    return inter / max(1, union)


async def retrieve_similar_trade_analogs(
    db: AsyncSession,
    *,
    snapshot: dict[str, Any],
    nim_client: NvidiaNIMClient | None = None,
    lookback_days: int = 60,
    top_k: int = 3,
    use_embeddings: bool = True,
) -> dict[str, Any]:
    """Retrieve the top-k closest historical logical trades to the current market/strategy snapshot."""
    cutoff = utc_now() - timedelta(days=max(7, lookback_days))
    rows = list(
        (
            await db.scalars(
                select(TradeJournal)
                .where(TradeJournal.exit_ts >= cutoff)
                .order_by(desc(TradeJournal.exit_ts))
                .limit(240)
            )
        ).all()
    )
    if not rows:
        return {
            "analog_count": 0,
            "analog_win_rate_pct": None,
            "analog_avg_pnl_inr": None,
            "analogs": [],
            "lessons_summary": "No closed journal analogs available yet.",
        }

    # Group multi-leg basket rows into single logical trades
    grouped: dict[str, list[TradeJournal]] = {}
    for r in rows:
        snap = r.decision_snapshot or {}
        b_id = str(snap.get("basket_id") or "").strip()
        if b_id:
            gid = f"basket:{b_id}"
        else:
            gid = f"single:{r.id}"
        grouped.setdefault(gid, []).append(r)

    logical: list[dict[str, Any]] = []
    cur_ivp_raw = (snapshot.get("volatility") or {}).get("iv_percentile")
    cur_ivp = float(cur_ivp_raw) if cur_ivp_raw is not None else None
    cur_sleeve = classify_strategy_sleeve(
        strategy_code=str((snapshot.get("scored_strategy_candidates") or [{}])[0].get("strategy_code") or "") or None
    )

    # Preload recorded OptionChainSnapshot timestamps per underlying for chain-anchored corpus provenance
    chain_snaps = list(
        (
            await db.scalars(
                select(OptionChainSnapshot)
                .where(OptionChainSnapshot.snapshot_ts >= cutoff)
                .order_by(desc(OptionChainSnapshot.snapshot_ts))
                .limit(120)
            )
        ).all()
    )

    for gid, legs in grouped.items():
        head = legs[0]
        snap_meta = dict(head.decision_snapshot or {})
        net_pnl = sum(float(x.net_pnl_inr) for x in legs)
        entry_ts = min((x.entry_ts for x in legs if x.entry_ts is not None), default=None)
        exit_ts = max((x.exit_ts for x in legs if x.exit_ts is not None), default=None)
        hold_m = (
            round(max(0.0, (exit_ts - entry_ts).total_seconds() / 60.0), 1)
            if (entry_ts is not None and exit_ts is not None)
            else 0.0
        )
        u_code = str(head.underlying_name or "").upper()
        matched_chain_ref = snap_meta.get("chain_snapshot_id") or None
        if not matched_chain_ref and entry_ts is not None:
            e_utc = to_utc(entry_ts)
            closest = min(
                [cs for cs in chain_snaps if cs.underlying_name.upper() == u_code],
                key=lambda cs: abs((to_utc(cs.snapshot_ts) - e_utc).total_seconds()),
                default=None,
            )
            if closest is not None:
                matched_chain_ref = f"OCS-{str(closest.id)[:8]}@{to_utc(closest.snapshot_ts).isoformat()}"

        raw_entry_ivp = snap_meta.get("iv_percentile")
        ivp_val = float(raw_entry_ivp) if raw_entry_ivp is not None else None
        strat_up = str(head.strategy_code or "").upper()
        logical.append(
            {
                "gid": gid,
                "citation_id": f"TJ-{str(head.id)[:8]}",
                "journal_id": str(head.id),
                "underlying": u_code,
                "strategy_code": strat_up,
                "structure_sleeve": classify_strategy_sleeve(strategy_code=strat_up),
                "ivp_at_entry": ivp_val,
                "chain_snapshot_ref": matched_chain_ref,
                "market_regime": str(head.market_regime or "UNKNOWN").upper(),
                "outcome_status": "WIN" if net_pnl > 0 else ("LOSS" if net_pnl < 0 else "BREAKEVEN"),
                "net_pnl_inr": round(net_pnl, 2),
                "hold_minutes": hold_m,
                "notes": fence_untrusted_text(head.notes, label="JOURNAL_NOTE", max_length=90),
                "notes_untrusted_data": untrusted_text_block(
                    head.notes, label="JOURNAL_NOTE", max_length=90
                ),
                "exit_ts": exit_ts.isoformat() if exit_ts else None,
            }
        )

    query_text = _format_query_descriptor(snapshot)
    cand_codes = {
        str(c.get("strategy_code") or "").upper()
        for c in (snapshot.get("scored_strategy_candidates") or [])[:5]
    }
    cur_reg = str((snapshot.get("regime") or {}).get("regime") or "").upper()
    cur_sym = str(snapshot.get("instrument") or "").upper()

    # Pre-score structurally first to limit embeddings to <= 20 closest candidates
    pre_scored: list[tuple[float, dict[str, Any]]] = []
    q_toks = set(query_text.upper().replace(":", " ").replace(",", " ").split())
    for item in logical:
        struct_s = 0.0
        if item["strategy_code"] in cand_codes:
            struct_s += 0.30
        elif item["structure_sleeve"] == cur_sleeve:
            struct_s += 0.18
        if item["market_regime"] == cur_reg:
            struct_s += 0.25
        if cur_ivp is not None and item.get("ivp_at_entry") is not None:
            ivp_diff = abs(float(item["ivp_at_entry"]) - cur_ivp)
            struct_s += max(0.0, 0.25 * (1.0 - min(ivp_diff, 50.0) / 50.0))
        if item["underlying"] == cur_sym:
            struct_s += 0.12
        row_text = _format_journal_descriptor(item)
        r_toks = set(row_text.upper().replace(":", " ").split())
        pre_scored.append((struct_s + 0.08 * _token_similarity(q_toks, r_toks), item))

    pre_scored.sort(key=lambda pair: pair[0], reverse=True)
    shortlist = [item for _, item in pre_scored[:20]]

    # Refine similarity via NIM embeddings if configured and enabled
    sim_by_gid: dict[str, float] = {item["gid"]: score for score, item in pre_scored[:20]}
    if use_embeddings and nim_client is not None and nim_client.is_configured() and shortlist:
        missing_texts: list[str] = []
        missing_keys: list[str] = []
        text_by_gid: dict[str, str] = {}
        for item in shortlist:
            txt = _format_journal_descriptor(item)
            text_by_gid[item["gid"]] = txt
            ck = f"{item['gid']}:{item['net_pnl_inr']}"
            if ck not in _EMBED_CACHE:
                missing_texts.append(txt)
                missing_keys.append(ck)

        # Embed query + any uncached historical descriptors in a single fast batch
        batch_inputs = [query_text, *missing_texts]
        vecs = await nim_client.embed_texts(batch_inputs, timeout_seconds=5.0)
        if vecs and len(vecs) == len(batch_inputs):
            q_vec = vecs[0]
            for ck, vec in zip(missing_keys, vecs[1:], strict=False):
                if len(_EMBED_CACHE) >= _MAX_EMBED_CACHE:
                    _EMBED_CACHE.clear()
                _EMBED_CACHE[ck] = vec
            for item in shortlist:
                ck = f"{item['gid']}:{item['net_pnl_inr']}"
                item_vec = _EMBED_CACHE.get(ck)
                if item_vec:
                    emb_sim = _cosine_sim(q_vec, item_vec)
                    sim_by_gid[item["gid"]] = round((sim_by_gid[item["gid"]] * 0.55) + (emb_sim * 0.45), 4)

    ranked = sorted(shortlist, key=lambda it: sim_by_gid.get(it["gid"], 0.0), reverse=True)[:top_k]
    if not ranked:
        return {
            "analog_count": 0,
            "analog_win_rate_pct": None,
            "analog_avg_pnl_inr": None,
            "analogs": [],
            "lessons_summary": "No matching trade analogs found.",
        }

    wins = sum(1 for a in ranked if a["net_pnl_inr"] > 0)
    win_rate = round((wins / len(ranked)) * 100.0, 1)
    avg_pnl = round(sum(a["net_pnl_inr"] for a in ranked) / len(ranked), 2)
    summary_parts = [
        (
            f"[{a['citation_id']}] {a['underlying']} {a['strategy_code']}"
            f"@{a['market_regime']}->{a['outcome_status']}(₹{a['net_pnl_inr']:+.0f})"
        )
        for a in ranked
    ]
    return {
        "corpus": "TRADE_JOURNAL_AND_RECORDED_CHAINS",
        "external_tips_excluded": True,
        "analog_count": len(ranked),
        "cited_trade_ids": [str(a["citation_id"]) for a in ranked],
        "analog_win_rate_pct": win_rate,
        "analog_avg_pnl_inr": avg_pnl,
        "analogs": ranked,
        "lessons_summary": f"Top-{len(ranked)} analogs ({win_rate:.0f}% win, avg ₹{avg_pnl:+.0f}): "
        + "; ".join(summary_parts),
    }
