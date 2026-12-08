from flask import Flask, render_template, request, jsonify
import math
import heapq
import os
import sys
import threading
import time
import types
from datetime import datetime, timezone
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor

# token-intelligence backend: Robinhood (Transfer-replay + swap read, validated vs GMGN)
import rh_pipeline as P
import rh_holder_features as HF
import rh_curve_swaps as CS

# shared EVM helpers from the BSC pipeline (verified code, imported, not rebuilt):
#   token_transfers : Transfer logs WITH tx hash + log index (every block covered
#                     or it raises); also the whole BSC path below
import bsc_core as C
from bsc_rpc import Pool, Endpoint, load_endpoints, head as bsc_head, block_ts as bsc_block_ts

# The Robinhood collector's own code, for ETH/USD (rh_collect_V2.eth_usd, the
# price every RH row was built with) and the buyer attribution of
# unique_buyers_15 (rh_backfill_v2.buy_txs). rh_collect_V2 imports
# rh_mcap_cache, which only its batch collector writes with: an empty stand-in
# is used ONLY if that file is not on this server; nothing here calls it.
try:
    import rh_mcap_cache  # noqa: F401
except ImportError:
    sys.modules["rh_mcap_cache"] = types.ModuleType("rh_mcap_cache")
import rh_collect_V2 as B
import rh_backfill_v2 as V2

# Tracks background job states: {job_id: {"status": "processing"|"completed"|"error", "result": {...}}}
JOB_STORE = {}
TIMELINE_STORE = {}
TIMELINE_STORE_MAX = 50
background_executor = ThreadPoolExecutor(max_workers=2)
# Timeline calculation is CPU-side after the one blockchain replay. Keep it on
# a separate, bounded lane so it cannot delay the primary intelligence result.
timeline_executor = ThreadPoolExecutor(max_workers=1)
_timeline_slots = threading.BoundedSemaphore(2)
_timeline_lock = threading.Lock()
app = Flask(__name__)

LAUNCH_TOPIC = ("0x8d4aad4953d0ca700d468f3753aa14432d1b35b43ec6409f051f"
                "b6aa43a89607")
SUPPORTED_CHAINS = ("robinhood", "bsc", "solana")


# --------------------------------------------------------------------------- #
# Usage log: one line per REAL action (a simulation someone ran, a new Token
# Intel search), never page-load runs or result polling. usage_log.csv.
# --------------------------------------------------------------------------- #
USAGE_LOG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "usage_log.csv")
_usage_lock = threading.Lock()


def log_usage(tool, detail=""):
    ip = (request.headers.get("X-Forwarded-For") or request.remote_addr or "").split(",")[0].strip()
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime())},{tool},{ip},{detail}\n"
    try:
        with _usage_lock:
            new = not os.path.exists(USAGE_LOG)
            with open(USAGE_LOG, "a", encoding="utf-8") as f:
                if new:
                    f.write("utc_time,tool,visitor_ip,detail\n")
                f.write(line)
    except OSError:
        pass                         # logging must never break the app


def _parse_exact_snapshot_time(value):
    """Parse an ISO-8601 snapshot time that explicitly includes a UTC offset.

    The browser sends an ISO string produced from the selected local date/time
    plus the user's chosen UTC offset. Naive timestamps are rejected so the
    server timezone can never silently change the requested snapshot.
    """
    if value in (None, ""):
        return None, None
    raw = str(value).strip()
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        raise ValueError("Choose a valid date and time.")
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("Exact snapshot time must include its UTC offset.")
    utc = parsed.astimezone(timezone.utc)
    return int(utc.timestamp()), utc.isoformat(timespec="seconds").replace("+00:00", "Z")


def binomial_pmf(n, k, p):
    return math.comb(n, k) * (p**k) * ((1 - p) ** (n - k))


# --------------------------------------------------------------------------- #
# Research articles: research/index.json lists them, research/<slug>.html holds
# each body (pre-rendered from markdown), static/research/<slug>.png the cover.
# --------------------------------------------------------------------------- #
import json  # noqa: E402
from flask import abort  # noqa: E402

SECTIONS = {"robinhood": "Robinhood Chain", "bnb": "BNB Chain", "solana": "Solana"}
RESEARCH_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "research")


def _research_index():
    try:
        with open(os.path.join(RESEARCH_DIR, "index.json"), encoding="utf-8") as f:
            arts = json.load(f)
    except (OSError, ValueError):
        return []
    for a in arts:
        a.setdefault("section", "bnb")
        a["section_name"] = SECTIONS.get(a["section"], a["section"])
    return sorted(arts, key=lambda a: (list(SECTIONS).index(a["section"]) if a["section"] in SECTIONS else 99, a["ep"]))


@app.route('/')
def home():
    return render_template('index.html', articles=_research_index(), sections=SECTIONS)


@app.route('/robots.txt')
def robots():
    body = "User-agent: *\nAllow: /\nDisallow: /api/\n\nSitemap: https://seekal.fun/sitemap.xml\n"
    return app.response_class(body, mimetype="text/plain")


@app.route('/sitemap.xml')
def sitemap():
    urls = ["https://seekal.fun/"] + [f"https://seekal.fun/research/{a['slug']}" for a in _research_index()]
    body = ('<?xml version="1.0" encoding="UTF-8"?>\n'
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
            + "".join(f"  <url><loc>{u}</loc></url>\n" for u in urls) + "</urlset>\n")
    return app.response_class(body, mimetype="application/xml")


@app.route('/research/<slug>')
def research_article(slug):
    every = _research_index()
    me = next((a for a in every if a["slug"] == slug), None)
    if me is None:                       # only slugs from the index: no path tricks
        abort(404)
    arts = [a for a in every if a["section"] == me["section"]]
    pos = arts.index(me)
    with open(os.path.join(RESEARCH_DIR, slug + ".html"), encoding="utf-8") as f:
        body = f.read()
    return render_template('article.html', a=arts[pos], body=body,
                           prev=arts[pos - 1] if pos > 0 else None,
                           next=arts[pos + 1] if pos + 1 < len(arts) else None)


@app.route('/api/simulate', methods=['POST'])
def simulate():
    data = request.json or {}
    if not data.get('auto'):         # the page's own run on load is not a use
        log_usage("simulator")
    capital = float(data.get('capital', 100))
    sl_pct = float(data.get('sl_pct', 70))
    tp_mult = float(data.get('tp_mult', 10))
    win_rate_pct = float(data.get('win_rate', 66.66))
    n_trades = int(data.get('n_trades', 10))

    p = win_rate_pct / 100.0
    loss_amount = -1.0 * capital * (sl_pct / 100.0)
    profit_amount = (capital * tp_mult) - capital

    ev_per_trade = (p * profit_amount) + ((1.0 - p) * loss_amount)

    outcomes = []
    for wins in range(n_trades + 1):
        losses = n_trades - wins
        prob = binomial_pmf(n_trades, wins, p)
        total_pnl = (wins * profit_amount) + (losses * loss_amount)
        outcomes.append({"wins": wins, "losses": losses,
                         "prob": prob, "pnl": total_pnl})

    return jsonify({
        "ev_per_trade": ev_per_trade,
        "total_ev": ev_per_trade * n_trades,
        "outcomes": outcomes
    })


# --------------------------------------------------------------------------- #
# Token intelligence: holder + trade metrics at ANY historical age of the coin.
# Inputs: chain + token address + age. The snapshot moment is launch time +
# age on REAL block timestamps (never a block count).
# --------------------------------------------------------------------------- #

def _rpc_solid(payload, tries=6):
    """RPC with retry; short timeout so the web request can't hang."""
    last = None
    for i in range(tries):
        try:
            j = P.post_rpc(payload, timeout=10)
            if isinstance(j, dict) and j.get("error"):
                raise RuntimeError(j["error"])
            return j
        except Exception as e:                              # noqa: BLE001
            last = e
            if i == tries - 1:
                raise
            time.sleep(1.0)
    raise last

def _latest_block_safe(tries=2):
    """eth_blockNumber routed through post_rpc, so _ep_cool is honoured.
    P.latest_block() bypasses that (raw rpc() with no endpoint resting),
    which is what makes the SECOND run fail: endpoint cooldowns set during
    the first run's hundreds of post_rpc calls are ignored, every attempt
    hits a 429, and P.rpc() spins ~250 s before raising."""
    j = _rpc_solid({"jsonrpc": "2.0", "id": 1,
                    "method": "eth_blockNumber", "params": []}, tries=tries)
    return int(j["result"], 16)

def _money(x):
    return round(float(x), 2)


def _order_sizes(rows):
    """(avg_buy_usd, avg_sell_usd, n_buys, n_sells): the app's existing formula."""
    buy_vol = sum(r["quote_usd"] for r in rows if r["side"] == "buy")
    sell_vol = sum(r["quote_usd"] for r in rows if r["side"] == "sell")
    n_buys = sum(1 for r in rows if r["side"] == "buy")
    n_sells = sum(1 for r in rows if r["side"] == "sell")
    return ((buy_vol / n_buys) if n_buys else 0.0,
            (sell_vol / n_sells) if n_sells else 0.0, n_buys, n_sells)


_FN = []


def _bsc_feat_new():
    """bsc_feat_new holds features_ab (largest buy/sell, top5 buyer share).
    It parses argv at import, so give it a dummy one (the same trick
    bsc_feat_new itself uses to import bsc_lp15_test). It also imports
    bsc_watch_verify, which only its CLI uses: an empty stand-in is put in
    place ONLY if that file is not on this server; nothing here calls it."""
    if not _FN:
        try:
            import bsc_watch_verify  # noqa: F401
        except ImportError:
            sys.modules["bsc_watch_verify"] = types.ModuleType("bsc_watch_verify")
        saved = sys.argv
        sys.argv = ["bsc_feat_new.py", "_seekal_"]
        try:
            import bsc_feat_new
        finally:
            sys.argv = saved
        _FN.append(bsc_feat_new)
    return _FN[0]


# =========================================================================== #
# ROBINHOOD
# =========================================================================== #

_LAUNCH_CACHE = {}      # token -> (lblock, curve, deployer); launches never change
_RH_POOL = []

# Launchpad eligibility is immutable for a token. Cache positive checks for a
# day and negative checks briefly so browsing unsupported tokens does not
# repeatedly scan the same launch history.
_LAUNCH_VERIFY_CACHE = {}  # (chain, token) -> (expires_at, response)
_LAUNCH_VERIFY_LOCK = threading.Lock()
_LAUNCH_VERIFY_POSITIVE_TTL = 24 * 60 * 60
_LAUNCH_VERIFY_NEGATIVE_TTL = 5 * 60


def _rh_pool():
    """bsc_rpc Pool over the Robinhood endpoints, only for the Transfer read
    (bsc_core.token_transfers: every block covered or it raises)."""
    if not _RH_POOL:
        _RH_POOL.append(Pool([Endpoint(u) for u in P.RH_RPC_URLS]))
    return _RH_POOL[0]


def _find_launch(token):
    """Return (lblock, curve, deployer) from the TokenLaunched event, cached
    (a launch never changes). Returns (None, None, None) if not found."""
    tok = token.lower()
    if tok in _LAUNCH_CACHE:
        return _LAUNCH_CACHE[tok]
    tt = "0x" + "0" * 24 + tok[2:]
    tip = _latest_block_safe() 
    lo = tip
    while lo > tip - 3_000_000:
        frm = max(lo - 300_000, tip - 3_000_000)
        j = _rpc_solid({"jsonrpc": "2.0", "id": 1, "method": "eth_getLogs",
                        "params": [{"address": P.PONS_FACTORIES[0][1],
                                    "topics": [LAUNCH_TOPIC, tt],
                                    "fromBlock": hex(frm),
                                    "toBlock": hex(lo)}]})
        res = (j or {}).get("result") or []
        if res:
            lg = res[0]
            lblock = int(lg["blockNumber"], 16)
            curve = ("0x" + lg["topics"][2][-40:]).lower()
            deployer = ("0x" + lg["topics"][3][-40:]).lower()
            _LAUNCH_CACHE[tok] = (lblock, curve, deployer)
            return lblock, curve, deployer
        lo = frm - 1
    return None, None, None


def V3_per_tx(transfers, bmax):
    """rh_backfill_v3._per_tx: tx -> {address: net token change} up to bmax."""
    d = defaultdict(lambda: defaultdict(int))
    for blk, f, t, a, tx, _li in transfers:
        if blk <= bmax:
            d[tx][f] -= a
            d[tx][t] += a
    return d


class _Const(dict):
    def __init__(self, v): self._v = v
    def get(self, *_a, **_k): return self._v


def rh_intel(token, age_min, return_timeline_data=False, target_ts=None):
    lblock, curve, deployer = _find_launch(token)
    if lblock is None:
        raise LookupError("Launch event not found for this token.")
    factory = P.PONS_FACTORIES[0][1].lower()

    tip = _latest_block_safe()
    tip_ts = CS._block_ts_req(_rpc_solid, tip)
    launch_ts = CS._block_ts_req(_rpc_solid, lblock)
    requested_end_ts = int(target_ts) if target_ts is not None else int(launch_ts + age_min * 60)
    if requested_end_ts < launch_ts:
        raise LookupError("Selected snapshot time is before this token's launch.")
    end_ts = requested_end_ts

    # Snapshot = the last block stamped at or before the requested UTC time
    # (or launch + age in the original age-based mode).
    capped = end_ts + 1 > tip_ts
    if capped:
        b_end, end_ts = tip, tip_ts
    else:
        b_end = CS.find_block_at_ts(_rpc_solid, end_ts + 1, lblock, launch_ts,
                                    tip, tip_ts) - 1
    coin_age_now_min = (tip_ts - launch_ts) / 60.0
    effective_age_min = max(0.0, (end_ts - launch_ts) / 60.0)

    lt = CS.launched_token(_rpc_solid, token) or {}
    pair = (lt.get("pairToken") or CS.NATIVE).lower()
    # quote priced as the collector / backfills do: ETH/USD from
    # rh_collect_V2.eth_usd (raises if Binance has no price within 1 h, never a
    # made-up number), non-ETH pairs via resolve_quote with the same days
    qscale, qprice, _, _ = CS.resolve_quote(_rpc_solid, pair, B.eth_usd(end_ts),
                                            ts=end_ts, days=B.PAIR_SERIES_DAYS)

    with ThreadPoolExecutor(max_workers=2) as ex:
        f_rows = ex.submit(
            CS.build_stitched_once, _rpc_solid, token, curve, lblock, b_end,
            block_times=_Const(end_ts), quote_price=lambda t: qprice,
            quote_scale=qscale, supply=1_000_000_000, log_chunk=10000,
            pause=0.0, launched=lt)
        # Transfer logs once, with tx/log index; the 4-tuple view feeds HF
        f_trs = ex.submit(C.token_transfers, _rh_pool(), token, lblock, b_end)
        rows = f_rows.result()
        trs = f_trs.result()

    feats = HF.compute(_rpc_solid, token, curve, deployer, factory, lblock, b_end,
                       transfers=[(b, f, t, a) for b, f, t, a, _tx, _li in trs]) or {}
    avg_buy, avg_sell, n_buys, n_sells = _order_sizes(rows)

    liquidity = CS.liq_15(_rpc_solid, token, lt, pair, rows, lblock, b_end,
                          qprice, qscale, log_chunk=10000, pause=0.0) if rows else 0.0

    # Robinhood's own definitions (rh_backfill_v2 / rh_backfill_v3 / rh_feat_raw):
    #   system = dead/zero, token, curve, v4 PoolManager, v4 hook, factory
    #   venues = the curve, plus the PoolManager once the window has v4 trades
    pm, hook = CS.V4_POOL_MANAGER.lower(), CS.V4_MEME_HOOK.lower()
    system = V2.DEAD | {token.lower(), curve, pm, hook, factory}
    venues = {curve} | ({pm} if any(r["venue"] == "v4" for r in rows) else set())
    # unique_buyers: rh_backfill_v2 window() -> len(per_wallet) over V2.buy_txs
    unique_buyers = len({w for b, w, _tx in V2.buy_txs(trs, token.lower(), venues, system)
                         if b <= b_end})
    # repeat_buyer_pct: rh_backfill_v3 window(), the same lines (that module
    # can't be imported here: it sets CS.PER_TX = False for the whole process)
    blk_of = {tx: blk for blk, _f, _t, _a, tx, _li in trs}
    sb = []
    for tx, d in V3_per_tx(trs, b_end).items():
        if -sum(d.get(v, 0) for v in venues) <= 0:
            continue
        c = [(n, a) for a, n in d.items() if n > 0 and a not in system | venues]
        if c:
            sb.append((blk_of[tx], max(c)[1]))
    per = Counter(b for _, b in sb)
    repeat_pct = round(100 * sum(1 for c in per.values() if c >= 2) / len(per), 4) if per else 0.0
    # largest buy / sell, top 5 buyer share: rh_feat_raw.features reads its
    # rows from saved raw files, so the same formulas run through
    # bsc_feat_new.features_ab (its line-for-line port) with rh_feat_raw's
    # skip set: system | {curve, PoolManager}
    skip = system | {curve, pm}
    ab = _bsc_feat_new().features_ab(rows, trs, token.lower(), launch_ts, deployer, skip,
                                     full=max(1, math.ceil(effective_age_min)), empty_ok=True)

    out = {
        "launch_block": lblock, "target_block": b_end,
        "coin_age_now_min": round(coin_age_now_min, 1),
        "holders": feats.get("holders", 0),
        "top10_pct": feats.get("top10_pct", 0.0),
        "dev_pct": feats.get("dev_pct", 0.0),
        "avg_buy_usd": _money(avg_buy), "avg_sell_usd": _money(avg_sell),
        "n_buys": n_buys, "n_sells": n_sells,
        "trades": len(rows),
        "unique_buyers": unique_buyers,
        "repeat_buyer_pct": repeat_pct,
        "liquidity_usd": _money(liquidity),
        "largest_buy_usd": ab["largest_buy_usd_15"],
        "largest_sell_usd": ab["largest_sell_usd_15"],
        "top5_buyer_share": ab["top5_buyer_share_15"],
    }
    if capped:
        out["note"] = f"Coin is only {coin_age_now_min:.1f} min old; showing data at its current age."
    if return_timeline_data:
        timeline_state = {
            "token": token.lower(), "rows": [dict(r) for r in rows], "transfers": trs,
            "launch_ts": launch_ts, "end_ts": end_ts, "launch_block": lblock,
            "target_block": b_end, "curve": curve, "deployer": deployer,
            "factory": factory, "pair": pair, "launched": lt,
            "quote_price": qprice, "quote_scale": qscale,
            "final_metrics": dict(out),
        }
        return out, timeline_state
    return out


# =========================================================================== #
# BSC (Flap)
# =========================================================================== #
# Endpoints come from bsc_rpc_endpoints.txt (one URL per line). NOT
# rpc_endpoints.txt: rh_pipeline reads that file as its ROBINHOOD endpoints.
# The Portal cache (bsc_portal.sqlite) starts empty here and fills only with
# the block ranges users have searched, like the collector's cache.

BSC_RPC_FILE = os.environ.get("BSC_RPC_FILE", "bsc_rpc_endpoints.txt")
BSC_DB = os.environ.get("BSC_PORTAL_DB", "bsc_portal.sqlite")
# how far back the launch search walks from the chain head
BSC_LAUNCH_LOOKBACK_DAYS = float(os.environ.get("BSC_LAUNCH_LOOKBACK_DAYS", "75"))
BSC_LAUNCH_WINDOW = 200_000          # blocks per backward step (~25 h)

_BSC = {}
_BSC_LOCK = threading.Lock()


def _bsc():
    with _BSC_LOCK:
        if not _BSC:
            if not os.path.exists(BSC_RPC_FILE):
                raise RuntimeError(f"BSC not configured: {BSC_RPC_FILE} is missing on this server.")
            urls = [l.strip() for l in open(BSC_RPC_FILE, encoding="utf-8")
                    if l.strip() and not l.strip().startswith("#")]
            if not urls:
                raise RuntimeError(f"BSC not configured: {BSC_RPC_FILE} has no URLs.")
            _BSC["pool"] = Pool(load_endpoints(urls))
            _BSC["store"] = C.PortalStore(BSC_DB)
            _BSC["pricer"] = C.QuotePricer()
        return _BSC["pool"], _BSC["store"], _BSC["pricer"]


def _bsc_mint_block(pool, token, hb):
    """Block of the token's FIRST mint (Transfer from 0x0). Flap mints inside
    the launch tx, so this is the launch block. Walks back from the head one
    window at a time; after the first hit it keeps going until a window is
    empty, so the earliest mint is returned, not just the latest one."""
    from bsc_rpc import scan_logs
    zero_topic = "0x" + "0" * 64
    floor = max(1, hb - int(BSC_LAUNCH_LOOKBACK_DAYS * 86400 / 0.45))
    hi, first = hb, None
    while hi >= floor:
        lo = max(floor, hi - BSC_LAUNCH_WINDOW + 1)
        logs = scan_logs(pool, token, [C.TRANSFER, zero_topic], lo, hi, chunk=50_000,
                         concurrency=4, label=f"mint {token[:8]}")
        if logs:
            first = min(C.h2i(l["blockNumber"]) for l in logs)
        elif first is not None:
            break
        hi = lo - 1
    return first


def _fill_portal(pool, store, b0, b1):
    """Make every Portal event in [b0, b1] available in the store.
    Complete 2,000-block segments go through store.ensure as always (cached
    and marked done). The newest, still-open segment can't be marked done, so
    its blocks up to b1 are read straight from the chain and loaded with
    store._ingest(logs, None): the store's own no-segment path (the live
    watcher's). When that segment completes, a later ensure reads it whole;
    rows are keyed (tx, log index), so nothing is counted twice."""
    from bsc_rpc import scan_logs
    last_ok = ((store.safe_head + 1) // C.SEG) * C.SEG - 1   # last block of the last complete segment
    if b0 <= last_ok:
        store.ensure(pool, b0, min(b1, last_ok))
    t0 = max(b0, last_ok + 1)
    if t0 <= b1:
        logs = scan_logs(pool, C.PORTAL, C.STORE_TOPICS, t0, b1, chunk=C.SEG, concurrency=4,
                         label=f"portal tail {t0}")
        store._ingest(logs, None)


class _Filled:
    """The store, for C.stitched, after _fill_portal already loaded the range:
    its own ensure() would refuse the still-open segment (NotReady)."""
    def __init__(self, store):
        self._s = store

    def ensure(self, *_a, **_k):
        return 0

    def __getattr__(self, k):
        return getattr(self._s, k)


class _AgeClock(C.Clock):
    """C.Clock cut at the snapshot: any moment at or after launch + age maps to
    the snapshot block. bsc_core's feature functions also look at +5/+10/+15
    min; for a younger snapshot those are later than it, so they just see the
    snapshot (none of the numbers shown come from those windows). Before the
    snapshot it is C.Clock unchanged, except near the chain head, where the
    store may hold no trade after the moment yet: then the search is bounded
    by the safe head (real block timestamps, as last_block_le does)."""
    def __init__(self, pool, lb, lu, store, safe_block, safe_ts):
        super().__init__(pool, lb, lu, store)
        self.safe_block, self.safe_ts = safe_block, safe_ts
        self.end_ts = self.b_end = None

    def last_block(self, ts):
        if self.end_ts is not None and ts >= self.end_ts:
            return self.b_end
        if ts >= self.safe_ts:
            return self.safe_block
        if ts not in self.last and self.store.ts_bracket(ts)[1] is None:
            lo, hi = self.lb, self.safe_block           # ts(lo) <= ts < ts(hi)
            while hi - lo > 1:
                mid = (lo + hi) // 2
                if bsc_block_ts(self.pool, mid) <= ts:
                    lo = mid
                else:
                    hi = mid
            self.last[ts] = lo
        return super().last_block(ts)


def _bsc_launch(pool, store, token):
    L = store.launch(token)
    if L:
        return L
    hb = bsc_head(pool)
    store.safe_head = hb - 20
    mb = _bsc_mint_block(pool, token, store.safe_head)
    if mb is None:
        raise LookupError("No mint found for this token on BSC "
                          f"(searched the last {BSC_LAUNCH_LOOKBACK_DAYS:g} days). "
                          "If it launched seconds ago, try again shortly.")
    _fill_portal(pool, store, mb, mb)       # the launch block's Portal events
    L = store.launch(token)
    if not L:
        raise LookupError("This token is not a Flap launch (no TokenCreated in its mint block).")
    return L


def _verify_launchpad(chain, token):
    """Verify a token against the exact launch source used by its intel path.

    Robinhood: TokenLaunched event emitted by P.PONS_FACTORIES[0].
    BSC: TokenCreated launch parsed from the configured Flap Portal (C.PORTAL)
         in the token's first-mint block, via _bsc_launch / PortalStore.
    """
    chain = str(chain).lower()
    token = str(token).strip()
    # EVM addresses are case-insensitive; Solana base58 addresses are not.
    if chain != "solana":
        token = token.lower()
    cache_key = (chain, token)
    now = time.time()

    with _LAUNCH_VERIFY_LOCK:
        cached = _LAUNCH_VERIFY_CACHE.get(cache_key)
        if cached and cached[0] > now:
            return dict(cached[1])
        if cached:
            _LAUNCH_VERIFY_CACHE.pop(cache_key, None)

    if chain == "robinhood":
        launch_block, _curve, _deployer = _find_launch(token)
        if launch_block is None:
            result = {
                "supported": False,
                "chain": chain,
                "launchpad": "Puns",
                "message": "This token was not found in the configured Puns factory launch events.",
            }
            ttl = _LAUNCH_VERIFY_NEGATIVE_TTL
        else:
            result = {
                "supported": True,
                "chain": chain,
                "launchpad": "Puns",
                "launch_block": int(launch_block),
                "factory": P.PONS_FACTORIES[0][1].lower(),
                "message": "Verified Puns launch.",
            }
            ttl = _LAUNCH_VERIFY_POSITIVE_TTL

    elif chain == "bsc":
        pool, store, _pricer = _bsc()
        try:
            launch = _bsc_launch(pool, store, token)
        except LookupError as exc:
            result = {
                "supported": False,
                "chain": chain,
                "launchpad": "Flap",
                "message": (
                    "This token could not be verified as a Flap launch. "
                    "It may belong to another launchpad or fall outside the configured launch-search range."
                ),
                "detail": str(exc),
            }
            ttl = _LAUNCH_VERIFY_NEGATIVE_TTL
        else:
            result = {
                "supported": True,
                "chain": chain,
                "launchpad": "Flap",
                "launch_block": int(launch["block"]),
                "portal": C.PORTAL.lower(),
                "message": "Verified Flap launch.",
            }
            ttl = _LAUNCH_VERIFY_POSITIVE_TTL
    elif chain == "solana":
        from solana_seekal import verify_solana_launch
        result = verify_solana_launch(token)
        ttl = (_LAUNCH_VERIFY_POSITIVE_TTL if result.get("supported")
               else _LAUNCH_VERIFY_NEGATIVE_TTL)
    else:
        raise ValueError("Unsupported chain.")

    with _LAUNCH_VERIFY_LOCK:
        _LAUNCH_VERIFY_CACHE[cache_key] = (time.time() + ttl, dict(result))
    return result


def bsc_intel(token, age_min, return_timeline_data=False, target_ts=None):
    """The collector's steps (bsc_core._stage_30) with the end moment set to
    launch + age instead of +30:00; no gate. Any age, up to the coin's current
    age (like Robinhood). Every number comes from the collector's own functions."""
    FN = _bsc_feat_new()
    pool, store, pricer = _bsc()
    tok = token.lower()
    L = _bsc_launch(pool, store, tok)
    if L["migrator"] == 3:
        raise LookupError("Graduated to a PancakeSwap Infinity CL pool: not supported.")
    lu, lb = int(L["ts"]), int(L["block"])

    hb = bsc_head(pool)
    store.safe_head = safe = hb - 20          # ~9 s behind the head: settled blocks only
    safe_ts = bsc_block_ts(pool, safe)
    coin_age_now_min = (safe_ts - lu) / 60.0

    requested_end_ts = int(target_ts) if target_ts is not None else int(lu + age_min * 60)
    if requested_end_ts < lu:
        raise LookupError("Selected snapshot time is before this token's launch.")
    end_ts = requested_end_ts
    capped = end_ts >= safe_ts
    if capped:
        end_ts = safe_ts
    effective_age_min = max(0.0, (end_ts - lu) / 60.0)
    clock = _AgeClock(pool, lb, lu, store, safe, safe_ts)
    if capped:
        b_end = safe
        _fill_portal(pool, store, lb, b_end)
    else:
        last_ok = ((safe + 1) // C.SEG) * C.SEG - 1
        if last_ok >= lb and end_ts < bsc_block_ts(pool, last_ok):
            b_end = clock.last_block(end_ts)      # every block stamped <= launch + age
            _fill_portal(pool, store, lb, b_end)
        else:                                     # snapshot inside the open segment
            _fill_portal(pool, store, lb, safe)
            b_end = clock.last_block(end_ts)
    clock.end_ts, clock.b_end = end_ts, b_end
    F = effective_age_min
    F = int(F) if float(F).is_integer() else F

    q, qsrc, qage = pricer.usd(L["quote"], end_ts, rpc=pool, block_fn=lambda: b_end, closed=True)
    qdec = C.erc20_decimals(pool, L["quote"])
    trs = C.token_transfers(pool, tok, lb, b_end)
    rows, grad, _exc, _dir = C.stitched(pool, _Filled(store), L, lb, b_end, qdec, lambda: trs)

    w = []
    for r in C._window(rows, end_ts, clock):
        r = dict(r)
        r["price_usd"] = r["price_q"] * q
        r["quote_usd"] = r["quote"] * q
        r["usd_per_quote"] = q
        w.append(r)

    dev = C.launch_sender(pool, L)
    g = grad if (grad and grad["block"] <= b_end) else None
    venues = {C.PORTAL} | ({g["pool"].lower()} if g else set())
    f15 = C.features_15(w, L, lu, trs, dev, venues, clock, full=F, empty_ok=True)
    v2, _early = C.features_v2(w, L, lu, trs, dev, venues, clock, q,
                               g["block"] if g else None,
                               bsc_block_ts(pool, g["block"]) if g else None, full=F)
    liquidity = round(2 * w[-1]["reserve_q"] * q, 2) if w else 0.0

    # features_ab needs a time on every row: PancakeSwap V2 rows carry only a block
    wt = [dict(r) for r in w]
    FN._times(pool, wt)
    wt.sort(key=lambda r: (r["t"], r["block"], r.get("li", 0)))
    skip = ({C.ZERO, C.DEAD, tok, C.PORTAL, C.VAULT_PORTAL, C.TAX_TOKEN_HELPER} | venues
            | C.tax_holders(trs, tok))
    ab = FN.features_ab(wt, trs, tok, lu, dev, skip, full=max(1, math.ceil(F)), empty_ok=True)
    avg_buy, avg_sell, n_buys, n_sells = _order_sizes(w)

    out = {
        "launch_block": lb, "target_block": b_end,
        "coin_age_now_min": round(coin_age_now_min, 1),
        "holders": f15["holders"], "top10_pct": f15["top10_pct"], "dev_pct": f15["dev_pct"],
        "avg_buy_usd": _money(avg_buy), "avg_sell_usd": _money(avg_sell),
        "n_buys": n_buys, "n_sells": n_sells,
        "trades": f15[f"trades_{F}"],
        "unique_buyers": v2[f"unique_buyers_{F}"],
        "repeat_buyer_pct": f15["repeat_buyer_pct"],
        "liquidity_usd": liquidity,
        "largest_buy_usd": ab["largest_buy_usd_15"],
        "largest_sell_usd": ab["largest_sell_usd_15"],
        "top5_buyer_share": ab["top5_buyer_share_15"],
        "quote_src": qsrc,
    }
    if capped:
        out["note"] = f"Coin is only {coin_age_now_min:.1f} min old; showing data at its current age."
    if return_timeline_data:
        timeline_state = {
            "token": tok, "rows": wt, "transfers": trs,
            "launch": L, "launch_ts": lu, "end_ts": end_ts,
            "launch_block": lb, "target_block": b_end,
            "dev": dev, "grad": g, "quote_usd": q,
            "final_metrics": dict(out),
        }
        return out, timeline_state
    return out


# =========================================================================== #
# Historical timeline: calculate every minute/hour from the SAME event replay.
# No repeated per-minute blockchain scans are performed.
# =========================================================================== #
TIMELINE_MAX_POINTS = 1500


class TimelineLimitError(ValueError):
    """The requested resolution would create an impractically large chart."""


def _timeline_transfer_groups(transfers, block_timestamps=None):
    """Collapse ERC-20 transfer logs by transaction while preserving event order.

    Robinhood supplies exact block timestamps for transfer blocks. BSC instead
    advances transfers by block number against an _AgeClock at each chart point;
    this avoids fetching one block header for every transfer block.
    """
    block_timestamps = block_timestamps or {}
    by_tx = {}
    for item in transfers:
        blk, frm, to, amount, tx, li = item
        tx = str(tx).lower()
        group = by_tx.get(tx)
        if group is None:
            block = int(blk)
            group = {
                "tx": tx, "block": block, "ts": block_timestamps.get(block),
                "events": [], "net": defaultdict(int), "mint_total": 0,
                "mint_to": defaultdict(int),
            }
            by_tx[tx] = group
        group["events"].append(item)
        frm, to, amount = frm.lower(), to.lower(), int(amount)
        group["net"][frm] -= amount
        group["net"][to] += amount
        if frm == C.ZERO:
            group["mint_total"] += amount
            group["mint_to"][to] += amount
    groups = list(by_tx.values())
    groups.sort(key=lambda g: (g["block"], min(int(e[5]) for e in g["events"])))
    for group in groups:
        group["net"] = dict(group["net"])
        group["mint_to"] = dict(group["mint_to"])
    return groups, by_tx


def _timeline_ages(effective_age_min, unit):
    step = 1.0 if unit == "min" else 60.0
    ages = [0.0]
    whole_steps = int(effective_age_min // step)
    ages.extend(i * step for i in range(1, whole_steps + 1))
    if effective_age_min > 0 and abs(ages[-1] - effective_age_min) > 1e-7:
        ages.append(float(effective_age_min))
    if len(ages) > TIMELINE_MAX_POINTS:
        guidance = (
            "Select Hours to view a longer history."
            if unit == "min" else
            "This history is too long for the current hourly chart limit."
        )
        raise TimelineLimitError(
            f"This {unit}-by-{unit} timeline would contain {len(ages)-1:,} intervals. "
            f"The chart limit is {TIMELINE_MAX_POINTS:,} points. {guidance}"
        )
    return ages


def _heap_top_k_total(heap, versions, values, k):
    """Sum the k largest current values using a versioned lazy max-heap."""
    selected = []
    while heap and len(selected) < k:
        item = heapq.heappop(heap)
        neg_value, address, version = item
        if (versions.get(address) == version
                and values.get(address) == -neg_value):
            selected.append(item)
    total = sum(-item[0] for item in selected)
    for item in selected:
        heapq.heappush(heap, item)

    # Bound stale heap growth after frequently updated wallets.
    if len(heap) > max(4096, 4 * len(values) + 100):
        heap[:] = [(-value, address, versions.get(address, 0))
                   for address, value in values.items()]
        heapq.heapify(heap)
    return total


def _timeline_snapshot(positive, balances, supply, dev, unique_buyers,
                       repeat_pct, top5_share, top10_raw, buy_vol, sell_vol,
                       n_buys, n_sells, trades, largest_buy, largest_sell,
                       liquidity):
    dev_balance = max(int(balances.get(dev, 0)), 0) if dev else 0
    denom = max(float(supply), 0.0)
    return {
        "holders": len(positive),
        "top10_pct": round(top10_raw / denom * 100, 4) if denom else 0.0,
        "dev_pct": round(dev_balance / denom * 100, 4) if denom else 0.0,
        "avg_buy_usd": round(buy_vol / n_buys, 2) if n_buys else 0.0,
        "avg_sell_usd": round(sell_vol / n_sells, 2) if n_sells else 0.0,
        "n_buys": n_buys, "n_sells": n_sells, "trades": trades,
        "unique_buyers": len(unique_buyers),
        "repeat_buyer_pct": round(repeat_pct, 4),
        "liquidity_usd": round(max(float(liquidity), 0.0), 2),
        "largest_buy_usd": round(largest_buy, 2),
        "largest_sell_usd": round(largest_sell, 2),
        "top5_buyer_share_pct": round(top5_share, 4),
    }


def _build_timeline_from_state(chain, state, requested_age_min, unit):
    if chain == "solana":
        from solana_seekal import build_solana_timeline
        return build_solana_timeline(state, requested_age_min, unit)
    token = state["token"].lower()
    launch_ts = int(state["launch_ts"])
    end_ts = int(state["end_ts"])
    effective_age_min = max(0.0, min(float(requested_age_min), (end_ts - launch_ts) / 60.0))
    ages = _timeline_ages(effective_age_min, unit)

    rows = [dict(r) for r in state["rows"]]
    transfers = state["transfers"]

    if chain == "robinhood":
        needed = {int(r["block"]) for r in rows}
        needed.update(int(t[0]) for t in transfers)
        bt = CS.block_timestamp_batch(_rpc_solid, sorted(needed))
        for blk in sorted(needed):
            if bt.get(blk) is None:
                bt[blk] = CS._block_ts_req(_rpc_solid, blk)
        for row in rows:
            row["t"] = bt[int(row["block"])]

        launched = state["launched"] or {}
        pair = state["pair"].lower()
        qprice, qscale = float(state["quote_price"]), float(state["quote_scale"])
        curve, deployer, factory = state["curve"].lower(), state["deployer"].lower(), state["factory"].lower()
        pm, hook = CS.V4_POOL_MANAGER.lower(), CS.V4_MEME_HOOK.lower()
        holder_system_base = set(HF.DEAD) | {curve, token, HF.V4_POOL_MANAGER, factory, deployer}
        buyer_system_base = set(V2.DEAD) | {token, curve, pm, hook, factory}
        top5_skip_base = buyer_system_base | {curve, pm}
        first_v4_ts = min((int(r["t"]) for r in rows if r.get("venue") == "v4"), default=None)

        v4_logs = []
        fee, tick = launched.get("poolFee"), launched.get("tickSpacing")
        if first_v4_ts is not None and fee is not None and tick is not None:
            pool_id = CS.compute_pool_id(token, pair, fee, tick)
            v4_logs = CS.v4_swap_logs(
                _rpc_solid, pool_id, int(state["launch_block"]), int(state["target_block"]),
                log_chunk=10000, pause=0.0
            ) or []
            v4_logs.sort(key=lambda lg: (int(lg["blockNumber"], 16), int(lg.get("logIndex", "0x0"), 16)))
            v4_blocks = {int(lg["blockNumber"], 16) for lg in v4_logs}
            v4_bt = CS.block_timestamp_batch(_rpc_solid, sorted(v4_blocks))
            for blk in sorted(v4_blocks):
                if v4_bt.get(blk) is None:
                    v4_bt[blk] = CS._block_ts_req(_rpc_solid, blk)
            for lg in v4_logs:
                lg["_seekal_ts"] = v4_bt[int(lg["blockNumber"], 16)]

        def venues_at(ts):
            return {curve} | ({pm} if first_v4_ts is not None and ts >= first_v4_ts else set())

        supply_fixed = HF.SUPPLY
        dev = deployer
        zero_address = HF.ZERO
        dynamic_system_base = holder_system_base
    else:
        pool, store, _pricer = _bsc()
        # Do not fetch a block header for every transfer block. A busy token can
        # have thousands of distinct transfer blocks; batching all of them was
        # causing provider 429s and incomplete Infura batch replies. Use the
        # same timestamp-bracketed block clock as the BSC feature pipeline to
        # find the last block at each requested minute/hour boundary instead.
        launch_block = int(state["launch_block"])
        target_block = int(state["target_block"])
        timeline_clock = _AgeClock(
            pool, launch_block, launch_ts, store, target_block, end_ts
        )
        timeline_clock.end_ts = end_ts
        timeline_clock.b_end = target_block

        dev = (state["dev"] or "").lower()
        qprice = float(state["quote_usd"])
        grad = state.get("grad")
        grad_block = int(grad["block"]) if grad else None
        grad_ts = bsc_block_ts(pool, grad_block) if grad else None
        pm = None
        holder_system_base = {C.ZERO, C.DEAD, token, C.PORTAL, C.VAULT_PORTAL, C.TAX_TOKEN_HELPER, dev}
        buyer_system_base = {C.ZERO, C.DEAD, token, C.PORTAL, C.VAULT_PORTAL, C.TAX_TOKEN_HELPER}
        top5_skip_base = {C.ZERO, C.DEAD, token, C.PORTAL, C.VAULT_PORTAL, C.TAX_TOKEN_HELPER}
        dynamic_system_base = holder_system_base
        zero_address = C.ZERO

        # BSC rows normally already carry exact timestamps from FN._times in
        # bsc_intel. Resolve any missing row timestamps together, not one by one.
        missing_row_blocks = sorted({
            int(row["block"]) for row in rows if row.get("t") is None
        })
        if missing_row_blocks:
            missing_row_times = C.block_times(pool, missing_row_blocks)
            for row in rows:
                if row.get("t") is None:
                    row["t"] = missing_row_times[int(row["block"])]

        def venues_at(ts):
            if grad and grad_ts is not None and ts >= grad_ts:
                return {C.PORTAL, str(grad["pool"]).lower()}
            return {C.PORTAL}

    rows.sort(key=lambda r: (int(r.get("t") or launch_ts), int(r.get("block", 0)), int(r.get("li", 0))))
    transfer_timestamps = bt if chain == "robinhood" else None
    groups, groups_by_tx = _timeline_transfer_groups(transfers, transfer_timestamps)

    balances = defaultdict(int)
    positive = {}
    holder_heap = []
    holder_versions = defaultdict(int)
    unique_buyers = set()
    repeat_counts = Counter()
    repeat_buyer_total = 0
    repeat_buyer_ge2 = 0
    buyer_volumes = defaultdict(float)
    buyer_vol_heap = []
    buyer_vol_versions = defaultdict(int)
    buyer_volume_total = 0.0
    buy_vol = sell_vol = 0.0
    n_buys = n_sells = trades = 0
    largest_buy = largest_sell = 0.0
    curve_net = 0.0
    latest_bsc_row = None
    v4_idx = 0
    latest_v4_log = None
    row_idx = group_idx = 0
    minted = destroyed = 0
    current_tax_holders = set()
    points = []

    active_venues = set(venues_at(launch_ts))

    def remove_excluded(addresses):
        for address in addresses:
            if address in positive:
                positive.pop(address, None)
                holder_versions[address] += 1

    def apply_balance(address, delta, venues):
        old = balances.get(address, 0)
        new = old + int(delta)
        balances[address] = new
        holder_versions[address] += 1
        version = holder_versions[address]
        if (address in dynamic_system_base or address in venues
                or address in current_tax_holders):
            positive.pop(address, None)
        elif new > 0:
            positive[address] = new
            heapq.heappush(holder_heap, (-new, address, version))
        else:
            positive.pop(address, None)

    for elapsed_min in ages:
        target_ts = launch_ts + int(round(elapsed_min * 60))
        # BSC transfer groups are ordered by block. Resolve only the block
        # boundary for this chart point, rather than requesting timestamps for
        # every transfer block in the token's history.
        bsc_last_block = timeline_clock.last_block(target_ts) if chain == "bsc" else None

        while group_idx < len(groups):
            group = groups[group_idx]
            if chain == "bsc":
                if int(group["block"]) > bsc_last_block:
                    break
                grad_pool = str(grad["pool"]).lower() if grad else None
                venues = ({C.PORTAL, grad_pool}
                          if grad_pool and grad_block is not None
                          and int(group["block"]) >= grad_block else {C.PORTAL})
            else:
                if int(group["ts"]) > target_ts:
                    break
                venues = venues_at(int(group["ts"]))
            newly_active_venues = venues - active_venues
            if newly_active_venues:
                remove_excluded(newly_active_venues)
            active_venues.update(newly_active_venues)

            for _blk, frm, to, amount, _tx, _li in group["events"]:
                frm, to, amount = frm.lower(), to.lower(), int(amount)
                if chain == "bsc" and frm == token:
                    current_tax_holders.add(to)
                    if to in positive:
                        positive.pop(to, None)
                        holder_versions[to] += 1
                if frm == zero_address:
                    minted += amount
                if to == zero_address and frm != zero_address:
                    destroyed += amount
                apply_balance(frm, -amount, venues)
                apply_balance(to, amount, venues)

            net = group["net"]
            net_venues = sum(int(net.get(v, 0)) for v in venues)
            cands = [(int(n), a) for a, n in net.items() if int(n) > 0 and a not in (buyer_system_base | venues)]
            buyer = max(cands)[1] if cands else None

            if chain == "robinhood":
                unique_condition = (-net_venues + int(group["mint_total"])) > 0
            else:
                minted_into_venues = sum(int(group["mint_to"].get(v, 0)) for v in venues)
                unique_condition = (-net_venues + minted_into_venues) > 0
            if unique_condition and buyer:
                unique_buyers.add(buyer)
            if -net_venues > 0 and buyer:
                old_count = repeat_counts[buyer]
                repeat_counts[buyer] = old_count + 1
                if old_count == 0:
                    repeat_buyer_total += 1
                elif old_count == 1:
                    repeat_buyer_ge2 += 1

            group_idx += 1

        # Process all trade rows at or before this snapshot after transfer
        # transaction nets are available for exact buyer attribution.
        while row_idx < len(rows) and int(rows[row_idx].get("t") or launch_ts) <= target_ts:
            row = rows[row_idx]
            row_time = int(row.get("t") or launch_ts)
            venues = venues_at(row_time)
            tx = str(row.get("tx") or "").lower()
            group = groups_by_tx.get(tx)
            net = group["net"] if group else {}
            side = row["side"]
            amount_usd = float(row.get("quote_usd") or 0.0)
            if side == "buy":
                buy_vol += amount_usd
                n_buys += 1
                largest_buy = max(largest_buy, amount_usd)
                candidates = [
                    (int(n), a) for a, n in net.items()
                    if int(n) > 0 and a not in top5_skip_base and a not in venues
                    and (chain != "bsc" or a not in current_tax_holders)
                ]
                if candidates:
                    buyer = max(candidates)[1]
                    new_buyer_volume = buyer_volumes[buyer] + amount_usd
                    buyer_volumes[buyer] = new_buyer_volume
                    buyer_volume_total += amount_usd
                    buyer_vol_versions[buyer] += 1
                    heapq.heappush(
                        buyer_vol_heap,
                        (-new_buyer_volume, buyer, buyer_vol_versions[buyer])
                    )
            else:
                sell_vol += amount_usd
                n_sells += 1
                largest_sell = max(largest_sell, amount_usd)

            trades += 1
            if chain == "robinhood":
                if row.get("venue") == "curve":
                    q = float(row.get("net_quote_usd", row.get("quote_usd", 0.0)))
                    curve_net += q if side == "buy" else -q
            else:
                latest_bsc_row = row
            row_idx += 1

        if chain == "robinhood":
            while v4_idx < len(v4_logs) and int(v4_logs[v4_idx]["_seekal_ts"]) <= target_ts:
                latest_v4_log = v4_logs[v4_idx]
                v4_idx += 1
            has_v4_trade = first_v4_ts is not None and target_ts >= first_v4_ts
            if has_v4_trade and latest_v4_log is not None and fee is not None and tick is not None:
                quote_side = CS.v4_eth_side_at(latest_v4_log, token, pair) * (1e18 / qscale)
                liquidity = 2.0 * quote_side * qprice
            else:
                liquidity = 2.0 * max(curve_net, 0.0)
            supply = supply_fixed
        else:
            liquidity = (2.0 * float(latest_bsc_row.get("reserve_q", 0.0)) * qprice
                         if latest_bsc_row else 0.0)
            supply = max(float(minted - destroyed), 0.0)

        # A venue can become a system address at graduation/migration even when
        # no token transfer occurs at that exact snapshot boundary.
        snapshot_venues = venues_at(target_ts)
        newly_active_venues = snapshot_venues - active_venues
        if newly_active_venues:
            remove_excluded(newly_active_venues)
            active_venues.update(newly_active_venues)

        top10_raw = _heap_top_k_total(holder_heap, holder_versions, positive, 10)
        repeat_pct = (100.0 * repeat_buyer_ge2 / repeat_buyer_total
                      if repeat_buyer_total else 0.0)
        top5_volume = _heap_top_k_total(
            buyer_vol_heap, buyer_vol_versions, buyer_volumes, 5
        )
        top5_share = (100.0 * top5_volume / buyer_volume_total
                      if buyer_volume_total else 0.0)
        snap = _timeline_snapshot(
            positive, balances, supply, dev, unique_buyers,
            repeat_pct, top5_share, top10_raw, buy_vol, sell_vol,
            n_buys, n_sells, trades, largest_buy, largest_sell, liquidity
        )
        x = elapsed_min if unit == "min" else elapsed_min / 60.0
        label = f"{x:g} {'min' if unit == 'min' else 'hr'}"
        points.append({"x": round(x, 4), "age_min": round(elapsed_min, 4), "label": label, **snap})

    final = state.get("final_metrics") or {}
    if points and final:
        final_fields = {
            "holders": "holders",
            "top10_pct": "top10_pct",
            "dev_pct": "dev_pct",
            "avg_buy_usd": "avg_buy_usd",
            "avg_sell_usd": "avg_sell_usd",
            "n_buys": "n_buys",
            "n_sells": "n_sells",
            "trades": "trades",
            "unique_buyers": "unique_buyers",
            "repeat_buyer_pct": "repeat_buyer_pct",
            "liquidity_usd": "liquidity_usd",
            "largest_buy_usd": "largest_buy_usd",
            "largest_sell_usd": "largest_sell_usd",
        }
        for chart_field, result_field in final_fields.items():
            if result_field in final:
                points[-1][chart_field] = final[result_field]
        if "top5_buyer_share" in final:
            points[-1]["top5_buyer_share_pct"] = round(
                float(final["top5_buyer_share"] or 0.0) * 100.0, 4
            )

    return {
        "status": "completed", "chain": chain, "unit": unit,
        "x_label": "Minutes since launch" if unit == "min" else "Hours since launch",
        "points": points,
    }


def _set_timeline_entry(job_key, entry):
    """Refresh a timeline entry and keep this in-memory cache bounded."""
    with _timeline_lock:
        TIMELINE_STORE.pop(job_key, None)
        TIMELINE_STORE[job_key] = entry
        while len(TIMELINE_STORE) > TIMELINE_STORE_MAX:
            oldest_key = next(iter(TIMELINE_STORE))
            if oldest_key == job_key and len(TIMELINE_STORE) > 1:
                oldest_key = next(key for key in TIMELINE_STORE if key != job_key)
            TIMELINE_STORE.pop(oldest_key, None)
            JOB_STORE.pop(oldest_key, None)


def _run_timeline_job(job_key, chain, state, age_min, unit):
    try:
        result = _build_timeline_from_state(chain, state, age_min, unit)
        _set_timeline_entry(job_key, {"status": "completed", "result": result})
    except (TimelineLimitError, ValueError) as exc:
        _set_timeline_entry(job_key, {"status": "error", "message": str(exc)})
    except Exception:
        import traceback
        print(f"[intel-timeline] {chain} {state.get('token')} failed:", flush=True)
        traceback.print_exc()
        _set_timeline_entry(job_key, {
            "status": "error",
            "message": "The snapshot is ready, but its timeline could not be generated."
        })
    finally:
        _timeline_slots.release()


def _queue_timeline_job(job_key, chain, state, age_min, unit):
    _set_timeline_entry(job_key, {"status": "processing"})
    if not _timeline_slots.acquire(blocking=False):
        _set_timeline_entry(job_key, {
            "status": "error",
            "message": "The timeline queue is busy. The snapshot is ready; please run the query again for its graph."
        })
        return
    try:
        timeline_executor.submit(_run_timeline_job, job_key, chain, state, age_min, unit)
    except Exception:
        _timeline_slots.release()
        _set_timeline_entry(job_key, {
            "status": "error",
            "message": "The snapshot is ready, but its timeline could not be queued."
        })


# =========================================================================== #
# What a visitor sees when a query fails. Details stay in the server log.
GENERIC_ERROR = "Couldn't load this coin right now. Please try again in a minute."
SKIP_MESSAGES = {
    "unpriceable_quote": "This coin's trading pair has no USD price, so it can't be shown.",
    "unsupported_venue": "This coin trades on a pool type Seekal doesn't support yet.",
    "too_many_transfers": "This coin has too many token transfers to replay.",
}


@app.route('/api/launchpad/verify', methods=['POST'])
def verify_launchpad():
    """Confirm the token belongs to Seekal's configured launchpad on its chain.

    This is intentionally called only after a user clicks the extension button:
    BSC verification may need a first-mint history scan, so it should not run
    automatically for every chart a user browses.
    """
    data = request.get_json(silent=True) or {}
    chain = (data.get("chain") or "").strip().lower()
    token = (data.get("token") or "").strip()
    if chain != "solana":
        token = token.lower()

    if chain not in SUPPORTED_CHAINS:
        return jsonify({"error": "Seekal supports Robinhood Chain, BNB Chain and Solana."}), 400
    if chain == "solana":
        from solana_seekal import is_solana_pubkey
        valid_token = is_solana_pubkey(token)
    else:
        valid_token = token.startswith("0x") and len(token) == 42
    if not valid_token:
        return jsonify({"error": "Enter a valid token address for the selected chain."}), 400

    try:
        result = _verify_launchpad(chain, token)
        return jsonify(result)
    except Exception:
        import traceback
        print(f"[launchpad-verify] {chain} {token} failed:", flush=True)
        traceback.print_exc()
        return jsonify({
            "error": "Seekal could not verify this token's launchpad right now. Please try again."
        }), 503


@app.route('/api/intel', methods=['POST'])
def intel():
    try:
        data = request.get_json(silent=True) or {}
        chain = (data.get('chain') or 'robinhood').strip().lower()
        token = (data.get('token') or '').strip()
        if chain != "solana":
            token = token.lower()

        raw_unit = (data.get('unit') or 'min').lower()
        if raw_unit in ('hour', 'hours', 'hr', 'h'):
            unit = 'hour'
        elif raw_unit in ('min', 'minute', 'minutes'):
            unit = 'min'
        else:
            return jsonify({"error": "Choose minutes or hours for the timeline."}), 400

        try:
            target_ts, target_time_utc = _parse_exact_snapshot_time(data.get('target_time'))
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        if target_ts is not None and target_ts > int(time.time()):
            return jsonify({"error": "Selected snapshot time cannot be in the future."}), 400

        if target_ts is None:
            try:
                age = float(data.get('age', 15))
            except (TypeError, ValueError):
                return jsonify({"error": "Enter a valid age."}), 400
            if not math.isfinite(age) or age <= 0:
                return jsonify({"error": "Age must be greater than 0."}), 400
            age_min = age * 60 if unit == 'hour' else age
            job_key = f"{chain}_{token}_{age_min}_{unit}"
            query_mode = "age"
        else:
            age = None
            age_min = 0.0  # each chain computes elapsed age from its verified launch time
            job_key = f"{chain}_{token}_utc_{target_ts}_{unit}"
            query_mode = "exact_time"

        # 1. Return completed data instantly if cached.
        if job_key in JOB_STORE and JOB_STORE[job_key].get("status") == "completed":
            res = JOB_STORE[job_key]["result"]
            # Age-mode queries that were capped by a young token can refresh
            # on a later request. An exact-time query is immutable: keep the
            # best chain state already obtained for that exact requested time.
            if res.get("note") and query_mode == "age":
                del JOB_STORE[job_key]
                with _timeline_lock:
                    TIMELINE_STORE.pop(job_key, None)
            else:
                return jsonify(res)

        # 2. If a background job is actively running, keep polling the same key.
        if job_key in JOB_STORE and JOB_STORE[job_key].get("status") == "processing":
            return jsonify({"status": "processing",
                            "progress": JOB_STORE[job_key].get("progress", 0),
                            "message": "Historical replay in progress..."}), 202

        # 3. If a previous run failed, clear it and return the error.
        if job_key in JOB_STORE and JOB_STORE[job_key].get("status") == "error":
            err_msg = JOB_STORE[job_key].get("message")
            del JOB_STORE[job_key]
            return jsonify({"error": err_msg}), 500

        if chain not in SUPPORTED_CHAINS:
            return jsonify({"error": f"Chain '{chain}' not supported yet."}), 400
        if chain == "solana":
            from solana_seekal import is_solana_pubkey
            valid_token = is_solana_pubkey(token)
        else:
            valid_token = token.startswith('0x') and len(token) == 42
        if not valid_token:
            return jsonify({"error": "Enter a valid token address for the selected chain."}), 400

        detail = (f"{chain} {token} at {target_time_utc}" if target_ts is not None
                  else f"{chain} {token} {age_min:g}min")
        log_usage("token_intel", detail)
        JOB_STORE[job_key] = {"status": "processing", "progress": 0}

        def run_background_job():
            try:
                if chain == "solana":
                    from solana_seekal import solana_intel
                    fn = solana_intel
                else:
                    fn = bsc_intel if chain == "bsc" else rh_intel
                metrics, timeline_state = fn(
                    token, age_min, return_timeline_data=True, target_ts=target_ts
                )
                actual_age_min = max(
                    0.0,
                    (int(timeline_state["end_ts"]) - int(timeline_state["launch_ts"])) / 60.0
                )
                snapshot_ts = int(timeline_state["end_ts"])
                out = {
                    "token": token, "chain": chain, "unit": unit,
                    "query_mode": query_mode,
                    "age": age, "age_min": actual_age_min,
                    "requested_target_time_utc": target_time_utc,
                    "snapshot_time_utc": datetime.fromtimestamp(
                        snapshot_ts, timezone.utc
                    ).isoformat(timespec="seconds").replace("+00:00", "Z"),
                    **metrics,
                }
                JOB_STORE[job_key] = {"status": "completed", "result": out}
                _queue_timeline_job(job_key, chain, timeline_state, actual_age_min, unit)
            except LookupError as e:
                JOB_STORE[job_key] = {"status": "error", "message": str(e)}
            except C.Skip as e:
                print(f"[intel] {chain} {token} skipped: {e}", flush=True)
                JOB_STORE[job_key] = {"status": "error",
                                      "message": SKIP_MESSAGES.get(e.outcome, GENERIC_ERROR)}
            except Exception:
                import traceback
                print(f"[intel] {chain} {token} age {age_min:g} min failed:", flush=True)
                traceback.print_exc()
                JOB_STORE[job_key] = {"status": "error", "message": GENERIC_ERROR}

        background_executor.submit(run_background_job)
        return jsonify({"status": "processing", "message": "Initial scan initiated..."}), 202

    except Exception:
        import traceback
        traceback.print_exc()
        return jsonify({"error": GENERIC_ERROR}), 500

@app.route('/api/intel/timeline', methods=['POST'])
def intel_timeline():
    """Return the launch-to-snapshot timeline for the same age/time query."""
    data = request.get_json(silent=True) or {}
    chain = (data.get('chain') or 'robinhood').strip().lower()
    token = (data.get('token') or '').strip()
    if chain != "solana":
        token = token.lower()
    unit = (data.get('unit') or 'min').lower()
    if unit in ('hour', 'hours', 'hr', 'h'):
        unit_key = 'hour'
    elif unit in ('min', 'minute', 'minutes'):
        unit_key = 'min'
    else:
        return jsonify({"error": "Invalid timeline interval."}), 400

    try:
        target_ts, _target_time_utc = _parse_exact_snapshot_time(data.get('target_time'))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    if target_ts is not None and target_ts > int(time.time()):
        return jsonify({"error": "Selected snapshot time cannot be in the future."}), 400

    if chain == "solana":
        from solana_seekal import is_solana_pubkey
        valid_token = is_solana_pubkey(token)
    else:
        valid_token = token.startswith('0x') and len(token) == 42
    if chain not in SUPPORTED_CHAINS or not valid_token:
        return jsonify({"error": "Invalid chain or token address."}), 400

    if target_ts is not None:
        job_key = f"{chain}_{token}_utc_{target_ts}_{unit_key}"
    else:
        try:
            age = float(data.get('age', 15))
        except (TypeError, ValueError):
            return jsonify({"error": "Invalid age."}), 400
        age_min = age * 60 if unit_key == 'hour' else age
        if not math.isfinite(age_min) or age_min <= 0:
            return jsonify({"error": "Invalid timeline interval."}), 400
        job_key = f"{chain}_{token}_{age_min}_{unit_key}"

    with _timeline_lock:
        entry = TIMELINE_STORE.get(job_key)
    if not entry:
        return jsonify({"status": "waiting", "message": "Waiting for the snapshot replay to finish."}), 202
    if entry.get("status") == "processing":
        return jsonify({"status": "processing", "message": "Building the launch timeline."}), 202
    if entry.get("status") == "error":
        return jsonify({"error": entry.get("message", "Timeline could not be generated.")}), 500
    return jsonify(entry.get("result") or {"error": "Timeline result is missing."})

if __name__ == '__main__':
    app.run(debug=True)
