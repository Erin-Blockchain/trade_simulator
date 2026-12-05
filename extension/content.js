(() => {
  'use strict';

  const ROOT_ID = 'seekal-embedded-intelligence-root';
  const EVM_ADDRESS_RE = /^0x[a-fA-F0-9]{40}$/;
  const SOLANA_ADDRESS_RE = /^[1-9A-HJ-NP-Za-km-z]{32,44}$/;
  const DEX_SOLANA_PAIR_RE = /^[1-9A-Za-z]{32,44}$/;
  const SUPPORTED_CHAINS = new Set(['bsc', 'robinhood', 'solana']);
  const BASE58_ALPHABET = '123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz';

  function isSolanaPubkey(value) {
    if (typeof value !== 'string' || !SOLANA_ADDRESS_RE.test(value)) return false;
    let n = 0n;
    for (const char of value) {
      const digit = BASE58_ALPHABET.indexOf(char);
      if (digit < 0) return false;
      n = n * 58n + BigInt(digit);
    }
    const significantBytes = n === 0n ? 0 : Math.ceil(n.toString(16).length / 2);
    const leadingZeroBytes = (value.match(/^1*/) || [''])[0].length;
    return leadingZeroBytes + significantBytes === 32;
  }
  const METRICS = [
    ['holders', 'Holders', 'number'],
    ['top10_pct', 'Top 10 Supply', 'percent'],
    ['dev_pct', 'Dev Holding', 'percent'],
    ['trades', 'Trades', 'number'],
    ['unique_buyers', 'Unique Buyers', 'number'],
    ['repeat_buyer_pct', 'Repeat Buyers', 'percent'],
    ['avg_buy_usd', 'Average Buy Size', 'money'],
    ['avg_sell_usd', 'Average Sell Size', 'money'],
    ['liquidity_usd', 'Liquidity', 'money'],
    ['largest_buy_usd', 'Largest Buy', 'money'],
    ['largest_sell_usd', 'Largest Sell', 'money'],
    ['top5_buyer_share_pct', 'Top 5 Buyer Share', 'percent']
  ];

  let host = null;
  let shadow = null;
  let lastPageKey = '';
  let currentPage = null;
  let latestTimeline = null;
  let observer = null;
  let syncTimer = null;
  let currentRequest = 0;

  const fmtNumber = (value) => Number(value || 0).toLocaleString(undefined, { maximumFractionDigits: 0 });
  const fmtMoney = (value) => '$' + Number(value || 0).toLocaleString(undefined, { maximumFractionDigits: 2 });
  const fmtPercent = (value) => Number(value || 0).toFixed(2) + '%';

  function chainFromSlug(slug) {
    const value = String(slug || '').toLowerCase().replace(/[_\s]/g, '-');
    if (['bsc', 'bnb', 'bnb-chain', 'bnb-smart-chain', 'binance-smart-chain'].includes(value)) return 'bsc';
    if (['robinhood', 'robinhood-chain', 'robinhoodchain', 'rh'].includes(value)) return 'robinhood';
    if (['sol', 'solana', 'solana-mainnet'].includes(value)) return 'solana';
    return value;
  }

  function getPageIdentity() {
    const hostName = location.hostname.toLowerCase();
    const isGmgn = hostName === 'gmgn.ai' || hostName.endsWith('.gmgn.ai');
    const isDex = hostName === 'dexscreener.com' || hostName.endsWith('.dexscreener.com');
    const isPumpFun = hostName === 'pump.fun' || hostName === 'www.pump.fun';
    if (!isGmgn && !isDex && !isPumpFun) return null;

    const parts = location.pathname.split('/').filter(Boolean).map((part) => {
      try { return decodeURIComponent(part); } catch { return part; }
    });

    if (isPumpFun) {
      // Native Pump.fun coin pages use /coin/<mint>. Keep Base58 case exactly.
      const coinIndex = parts.findIndex((part) => part.toLowerCase() === 'coin');
      let address = coinIndex >= 0 ? (parts[coinIndex + 1] || '') : '';
      if (!address) {
        const params = new URLSearchParams(location.search);
        address = params.get('mint') || params.get('outputCurrency') || params.get('token') || '';
      }
      if (!isSolanaPubkey(address)) return null;
      return {
        site: 'Pump.fun', chain: 'solana', chainSlug: 'solana', address,
        isPairRoute: false, key: `Pump.fun|solana|${address}`
      };
    }

    let chainSlug = '';
    let address = '';
    let isPairRoute = false;

    if (isGmgn) {
      const tokenIndex = parts.findIndex((part) => ['token', 'pool'].includes(part.toLowerCase()));
      if (tokenIndex > 0) chainSlug = parts[tokenIndex - 1];
      else if (parts.length) chainSlug = parts[0];
      address = parts.find((part) => EVM_ADDRESS_RE.test(part) || SOLANA_ADDRESS_RE.test(part)) || '';
      if (!address) {
        const matches = [location.pathname, location.search].join(' ').match(/0x[a-fA-F0-9]{40}|[1-9A-HJ-NP-Za-km-z]{32,44}/g) || [];
        address = matches[0] || '';
      }
      isPairRoute = false;
    } else {
      chainSlug = parts[0] || '';
      const chain = chainFromSlug(chainSlug);
      isPairRoute = !(parts.some((part) => part.toLowerCase() === 'token'));
      if (chain === 'solana') {
        // DEX Screener's Solana route normally carries a pool/pair id, not the mint.
        address = parts[1] || '';
        if (!address) {
          const matches = [location.pathname, location.search].join(' ').match(/[1-9A-Za-z]{32,44}/g) || [];
          address = matches[0] || '';
        }
      } else {
        const matches = [location.pathname, location.search].join(' ').match(/0x[a-fA-F0-9]{40}/g) || [];
        address = matches[0] || parts.find((part) => EVM_ADDRESS_RE.test(part)) || '';
      }
    }

    const chain = chainFromSlug(chainSlug);
    const validAddress = chain === 'solana'
      ? (isDex && isPairRoute ? DEX_SOLANA_PAIR_RE.test(address) : isSolanaPubkey(address))
      : EVM_ADDRESS_RE.test(address);
    if (!validAddress) return null;

    const site = isGmgn ? 'GMGN' : 'DEX Screener';
    const normalizedAddress = chain === 'solana' ? address : address.toLowerCase();
    return {
      site, chain, chainSlug: chainSlug.toLowerCase(), address: normalizedAddress,
      isPairRoute,
      key: `${site}|${chain}|${normalizedAddress}`
    };
  }

  function chartAnchor() {
    const selector = [
      '[data-testid*="chart" i]',
      '[class*="chart-container" i]',
      '[class*="chart-wrapper" i]',
      '[class*="tradingview" i]',
      '[class*="kline" i]',
      'canvas',
      'iframe',
      'svg'
    ].join(',');

    const candidates = Array.from(document.querySelectorAll(selector)).filter((element) => {
      if (host && (element === host || host.contains(element))) return false;
      const rect = element.getBoundingClientRect();
      const style = getComputedStyle(element);
      return rect.width >= 360 && rect.height >= 170 &&
        rect.bottom > 0 && rect.top < window.innerHeight * 3 &&
        style.display !== 'none' && style.visibility !== 'hidden';
    });

    if (!candidates.length) return null;
    candidates.sort((a, b) => {
      const score = (el) => {
        const r = el.getBoundingClientRect();
        const name = `${el.id || ''} ${typeof el.className === 'string' ? el.className : ''}`;
        const keyword = /chart|tradingview|kline|candlestick|price-graph/i.test(name) ? 1.7 : 1;
        const tagBonus = ['CANVAS', 'IFRAME'].includes(el.tagName) ? 1.2 : 1;
        return r.width * r.height * keyword * tagBonus;
      };
      return score(b) - score(a);
    });

    const candidate = candidates[0];
    const candidateName = `${candidate.id || ''} ${typeof candidate.className === 'string' ? candidate.className : ''}`;
    const named = candidate.closest('[data-testid*="chart" i], [class*="chart-container" i], [class*="chart-wrapper" i], [class*="tradingview" i], [class*="kline" i]');
    if (named && !(host && named.contains(host))) return named;

    let node = candidate;
    for (let i = 0; i < 5 && node.parentElement; i++) {
      const parent = node.parentElement;
      const rect = parent.getBoundingClientRect();
      if (rect.width >= 360 && rect.height >= 200 && rect.height <= 1100) {
        node = parent;
        const name = `${parent.id || ''} ${typeof parent.className === 'string' ? parent.className : ''}`;
        if (/chart|tradingview|kline|graph/i.test(name)) break;
      } else {
        break;
      }
    }
    return node;
  }

  function makeRoot() {
    host = document.createElement('div');
    host.id = ROOT_ID;
    host.style.cssText = 'display:block;width:100%;max-width:1400px;margin:18px auto 24px;position:relative;z-index:20;clear:both;';
    shadow = host.attachShadow({ mode: 'open' });
    shadow.innerHTML = `
      <style>
        :host{color-scheme:dark;font-family:Inter,ui-sans-serif,system-ui,-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;color:#eef2f0}
        *{box-sizing:border-box}
        .panel{background:#0d1210;border:1px solid #29332d;border-radius:13px;overflow:hidden;color:#eef2f0;box-shadow:0 8px 28px rgba(0,0,0,.18)}
        .top{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:15px 18px;border-bottom:1px solid #263029;background:linear-gradient(110deg,#111a14,#101512)}
        .brand{display:flex;align-items:center;gap:9px;min-width:0}.logo{width:31px;height:31px;padding:3px;border-radius:8px;background:#173323;display:grid;place-items:center;flex:none}.logo-mark{display:block;width:100%;height:100%;object-fit:contain}.name{font-size:13px;letter-spacing:.13em;font-weight:800}.sub{font-size:11px;color:#8c9b91;margin-top:3px}.top-actions{display:flex;align-items:center;gap:8px;flex:none}.close{display:grid;place-items:center;width:32px;height:32px;padding:0;border:1px solid #344239;border-radius:8px;background:#151d18;color:#c8d3cb;font:inherit;font-size:23px;font-weight:400;line-height:1;cursor:pointer}.close:hover{border-color:#8a514b;background:#281815;color:#ffb9af}.close:focus-visible{outline:2px solid #43c984;outline-offset:2px}
        .body{padding:16px 18px 18px}.context{display:flex;flex-wrap:wrap;align-items:center;gap:8px;color:#9ca9a0;font-size:11px;margin-bottom:14px}.token{font-family:ui-monospace,SFMono-Regular,monospace;color:#dce7df;background:#18221b;border:1px solid #2c3c31;padding:5px 8px;border-radius:6px;}
        .controls{display:flex;flex-wrap:wrap;align-items:end;gap:10px;margin:12px 0 14px}.field{display:flex;flex-direction:column;gap:5px}.field label{font-size:10px;color:#93a197;letter-spacing:.08em;text-transform:uppercase}.field input,.field select{height:36px;background:#151d18;color:#eaf1eb;border:1px solid #344239;border-radius:7px;padding:0 10px;font:inherit;font-size:12px;min-width:90px;outline:none}.field select{min-width:105px}.field input:focus,.field select:focus{border-color:#43c984}.run{height:36px;padding:0 17px;border:0;border-radius:7px;background:#39c981;color:#07130c;font-weight:800;font-size:11px;letter-spacing:.04em;cursor:pointer}.run:hover{background:#58d997}.run:disabled{opacity:.55;cursor:wait}.status{font-size:11px;color:#9eaaa2;min-height:17px;margin:4px 0 10px}.status.error{color:#ffb0a6}.status.unsupported{color:#e8c27a}.loading{display:none;align-items:center;gap:12px;padding:12px 0;color:#b6c3ba;font-size:11px}.loading img{width:116px;max-height:66px;object-fit:contain;border-radius:7px}.spinner{width:16px;height:16px;border:2px solid #344239;border-top-color:#42ce89;border-radius:50%;animation:spin .8s linear infinite}@keyframes spin{to{transform:rotate(360deg)}}
        .results{display:none}.metrics{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:8px;margin:13px 0 17px}.metric{background:#151d18;border:1px solid #28352d;border-radius:8px;padding:10px 11px;min-width:0}.metric-label{font-size:10px;color:#92a096;margin-bottom:6px}.metric-value{font-weight:750;font-size:16px;line-height:1.2;color:#f4f8f5;overflow-wrap:anywhere}.timeline-head{display:flex;justify-content:space-between;align-items:center;gap:10px;margin:18px 0 10px}.timeline-title{font-size:12px;font-weight:750;letter-spacing:.02em}.timeline-head select{max-width:190px;background:#151d18;color:#dfe9e1;border:1px solid #344239;border-radius:6px;padding:7px 9px;font-size:11px}.chart-wrap{position:relative;width:100%;height:260px;border:1px solid #253129;border-radius:9px;background:#101713;overflow:hidden}.chart-wrap svg{width:100%;height:100%;display:block;touch-action:pan-y}.tooltip{display:none;position:absolute;z-index:4;max-width:260px;min-width:210px;padding:10px 11px;background:#080d0a;border:1px solid #405248;border-radius:8px;box-shadow:0 8px 25px rgba(0,0,0,.42);pointer-events:none;white-space:pre-line;font:10px/1.55 ui-monospace,SFMono-Regular,monospace;color:#dce8df}.tooltip strong{color:#62df9e}.foot{font-size:10px;color:#718077;margin-top:8px}.empty{font-size:11px;color:#b5c0b8;padding:12px 0}.hidden{display:none!important}
        @media(max-width:720px){.body{padding:13px}.top{padding:13px}.metrics{grid-template-columns:repeat(2,minmax(0,1fr))}.metric-value{font-size:15px}.chart-wrap{height:230px}.controls{align-items:stretch}.field{flex:1}.field input,.field select{width:100%}.run{flex:1;min-width:150px}.timeline-head{align-items:flex-start;flex-direction:column}.timeline-head select{max-width:none;width:100%}}
      </style>
      <section class="panel" aria-label="Seekal embedded token intelligence">
        <header class="top">
          <div class="brand"><div class="logo"><img class="logo-mark" alt="Seekal logo" /></div><div><div class="name">SEEKAL INTELLIGENCE</div><div class="sub">Historical intelligence, directly on your chart</div></div></div>
          <div class="top-actions"><button class="close" id="seekal-close" type="button" aria-label="Close Seekal intelligence panel" title="Close">×</button></div>
        </header>
        <div class="body">
          <div class="context"><span class="platform"></span><span class="chain"></span><span class="token"></span></div>
          <div class="controls">
            <div class="field"><label for="seekal-age">Snapshot age</label><input id="seekal-age" type="number" min="0.01" step="1" value="15" /></div>
            <div class="field"><label for="seekal-unit">Unit</label><select id="seekal-unit"><option value="min">Minutes</option><option value="hour">Hours</option></select></div>
            <button class="run" id="seekal-run" type="button">VERIFY LAUNCHPAD &amp; LOAD INTELLIGENCE</button>
          </div>
          <div class="status" id="seekal-status" role="status" aria-live="polite">Candidate token detected. Seekal verifies the Puns, Flap or Pump.fun launch origin before requesting intelligence.</div>
          <div class="loading" id="seekal-loading"><img id="seekal-loading-gif" alt="Loading" /><span class="spinner"></span><span id="seekal-loading-text">Replaying historical events…</span></div>
          <div class="results" id="seekal-results">
            <div class="metrics" id="seekal-metrics"></div>
            <div class="timeline-head"><div class="timeline-title">INTELLIGENCE FROM LAUNCH</div><select id="seekal-plot-metric" aria-label="Metric to plot"></select></div>
            <div class="chart-wrap" id="seekal-chart-wrap"><svg id="seekal-chart" viewBox="0 0 780 260" preserveAspectRatio="none" role="img" aria-label="Historical intelligence timeline"></svg><div class="tooltip" id="seekal-tooltip"></div></div>
            <div class="foot" id="seekal-foot">Hover over a point to inspect the complete intelligence snapshot at that interval.</div>
          </div>
        </div>
      </section>`;

    shadow.querySelector('.logo-mark').src = chrome.runtime.getURL('icons/icon128.png');
    shadow.querySelector('#seekal-close').addEventListener('click', hidePanel);
    shadow.querySelector('#seekal-loading-gif').src = 'https://seekal.fun/static/loading.gif?v=2';
    shadow.querySelector('#seekal-loading-gif').addEventListener('error', (event) => {
      event.currentTarget.style.display = 'none';
    });

    const plotSelect = shadow.querySelector('#seekal-plot-metric');
    for (const [field, label] of METRICS) {
      const option = document.createElement('option');
      option.value = field;
      option.textContent = label;
      plotSelect.appendChild(option);
    }
    shadow.querySelector('#seekal-run').addEventListener('click', runQuery);
    plotSelect.addEventListener('change', () => {
      if (latestTimeline) renderChart(latestTimeline);
    });
  }

  function mountRoot() {
    if (!host) makeRoot();
    const anchor = chartAnchor();
    if (anchor && anchor.parentElement) {
      if (host.previousElementSibling !== anchor) anchor.insertAdjacentElement('afterend', host);
      return;
    }
    const main = document.querySelector('main') || document.querySelector('[role="main"]') || document.body;
    if (host.parentElement !== main) main.appendChild(host);
  }

  function removeRoot() {
    currentRequest += 1;
    if (host?.isConnected) host.remove();
    host = null;
    shadow = null;
    latestTimeline = null;
  }

  function hidePanel() {
    // Hiding the panel must not interrupt the request or discard its current UI state.
    if (host?.isConnected) host.style.display = 'none';
  }

  function showPanel() {
    if (!host?.isConnected) {
      refreshIdentity().then(() => {
        if (host?.isConnected) {
          host.style.display = 'block';
          mountRoot();
        }
      });
      return;
    }
    host.style.display = 'block';
    mountRoot();
  }

  function configurePanel(identity) {
    if (!shadow) return;
    shadow.querySelector('.platform').textContent = identity.site;
    shadow.querySelector('.chain').textContent = ({ bsc: 'BNB Chain · Flap', robinhood: 'Robinhood Chain · Puns', solana: 'Solana · Pump.fun' })[identity.chain] || identity.chain;
    const token = shadow.querySelector('.token');
    token.textContent = `${identity.address.slice(0, 8)}…${identity.address.slice(-6)}`;
    token.title = identity.address;
    shadow.querySelector('#seekal-run').dataset.chain = identity.chain;
  }

  async function refreshIdentity() {
    const identity = getPageIdentity();
    if (!identity) {
      if (host) removeRoot();
      lastPageKey = '';
      currentPage = null;
      return;
    }
    if (!SUPPORTED_CHAINS.has(identity.chain)) {
      if (host) removeRoot();
      lastPageKey = identity.key;
      currentPage = identity;
      return;
    }
    if (identity.key !== lastPageKey) {
      removeRoot();
      lastPageKey = identity.key;
      currentPage = identity;
      makeRoot();
      configurePanel(identity);
      mountRoot();
    } else if (!host?.isConnected) {
      makeRoot();
      configurePanel(identity);
      mountRoot();
    }
  }

  async function resolveToken() {
    if (!currentPage) throw new Error('Could not identify the current token page.');
    if (currentPage.site === 'GMGN' || !currentPage.isPairRoute) {
      return { token: currentPage.address, symbol: '', source: currentPage.site };
    }
    const response = await chrome.runtime.sendMessage({
      type: 'SEEKAL_RESOLVE_DEX_PAIR',
      payload: { chain: currentPage.chain, address: currentPage.address }
    });
    if (!response?.ok) throw new Error(response?.error || 'Could not resolve the DEX Screener pair.');
    return response.result;
  }

  async function runQuery() {
    if (!currentPage || !shadow) return;
    const button = shadow.querySelector('#seekal-run');
    const status = shadow.querySelector('#seekal-status');
    const loading = shadow.querySelector('#seekal-loading');
    const loadingText = shadow.querySelector('#seekal-loading-text');
    const results = shadow.querySelector('#seekal-results');
    const age = Number(shadow.querySelector('#seekal-age').value);
    const unit = shadow.querySelector('#seekal-unit').value;
    if (!Number.isFinite(age) || age <= 0) {
      status.className = 'status error';
      status.textContent = 'Enter a snapshot age greater than zero.';
      return;
    }

    const requestId = ++currentRequest;
    button.disabled = true;
    status.className = 'status';
    status.textContent = 'Identifying the token contract and checking its launchpad…';
    loading.style.display = 'flex';
    loadingText.textContent = 'Preparing historical intelligence…';
    results.style.display = 'none';

    try {
      const resolved = await resolveToken();
      if (requestId !== currentRequest) return;
      if (!(currentPage.chain === 'solana' ? isSolanaPubkey(resolved.token || '') : EVM_ADDRESS_RE.test(resolved.token || ''))) throw new Error('Could not identify a valid token address.');
      status.textContent = resolved.symbol ? `${resolved.symbol} · ${resolved.token}` : resolved.token;
      loadingText.textContent = 'Replaying historical events…';

      const response = await chrome.runtime.sendMessage({
        type: 'SEEKAL_RUN_INTELLIGENCE',
        payload: { token: resolved.token, chain: currentPage.chain, age, unit }
      });
      if (requestId !== currentRequest) return;
      if (!response?.ok) throw new Error(response?.error || 'Seekal intelligence request failed.');

      const result = response.result || {};
      if (result.supported !== true) {
        latestTimeline = null;
        results.style.display = 'none';
        shadow.querySelector('#seekal-chart').innerHTML = '';
        button.textContent = 'CHECK LAUNCHPAD AGAIN';
        status.className = 'status unsupported';
        status.textContent = result.verification?.message ||
          'This token was not verified as a Puns, Flap or Pump.fun launch. No intelligence request was made.';
        return;
      }

      const { snapshot, timeline, timelineWarning, verification } = result;
      button.textContent = 'RELOAD SEEKAL INTELLIGENCE';
      renderSnapshot(snapshot);
      if (timeline) {
        latestTimeline = timeline;
        renderChart(timeline);
        shadow.querySelector('#seekal-foot').textContent = `Historical snapshot from launch to ${age} ${unit === 'hour' ? 'hour(s)' : 'minute(s)'}. Hover over the graph to inspect all metrics.`;
      } else {
        latestTimeline = null;
        shadow.querySelector('#seekal-chart').innerHTML = '';
        shadow.querySelector('#seekal-foot').textContent = timelineWarning || 'The snapshot is ready, but its timeline could not be generated.';
      }
      results.style.display = 'block';
      status.textContent = `${verification?.launchpad || 'Supported'} launch verified. Intelligence snapshot ready.`;
    } catch (error) {
      status.className = 'status error';
      status.textContent = error?.message || 'Could not load Seekal intelligence.';
    } finally {
      if (requestId === currentRequest) {
        loading.style.display = 'none';
        button.disabled = false;
      }
    }
  }

  function renderSnapshot(snapshot) {
    const container = shadow.querySelector('#seekal-metrics');
    container.innerHTML = '';
    const values = {
      holders: fmtNumber(snapshot.holders),
      top10_pct: fmtPercent(snapshot.top10_pct),
      dev_pct: fmtPercent(snapshot.dev_pct),
      trades: fmtNumber(snapshot.trades),
      unique_buyers: fmtNumber(snapshot.unique_buyers),
      repeat_buyer_pct: fmtPercent(snapshot.repeat_buyer_pct),
      avg_buy_usd: fmtMoney(snapshot.avg_buy_usd),
      avg_sell_usd: fmtMoney(snapshot.avg_sell_usd),
      liquidity_usd: fmtMoney(snapshot.liquidity_usd),
      largest_buy_usd: fmtMoney(snapshot.largest_buy_usd),
      largest_sell_usd: fmtMoney(snapshot.largest_sell_usd),
      top5_buyer_share_pct: fmtPercent(Number(snapshot.top5_buyer_share || 0) * 100)
    };
    for (const [field, label] of METRICS) {
      const card = document.createElement('div');
      card.className = 'metric';
      const name = document.createElement('div');
      name.className = 'metric-label';
      name.textContent = label;
      const value = document.createElement('div');
      value.className = 'metric-value';
      value.textContent = values[field] ?? '—';
      card.append(name, value);
      container.appendChild(card);
    }
  }

  function metricValue(point, field) {
    if (field === 'top5_buyer_share_pct') return Number(point.top5_buyer_share_pct || 0);
    return Number(point[field] || 0);
  }

  function renderChart(timeline) {
    const svg = shadow.querySelector('#seekal-chart');
    const tooltip = shadow.querySelector('#seekal-tooltip');
    const wrap = shadow.querySelector('#seekal-chart-wrap');
    const field = shadow.querySelector('#seekal-plot-metric').value || 'holders';
    const metric = METRICS.find((item) => item[0] === field) || METRICS[0];
    const points = Array.isArray(timeline.points) ? timeline.points : [];
    if (!points.length) {
      svg.innerHTML = '';
      return;
    }

    const W = 780, H = 260, left = 58, right = 18, top = 16, bottom = 36;
    const plotW = W - left - right, plotH = H - top - bottom;
    const values = points.map((point) => metricValue(point, field));
    let minY = Math.min(0, ...values);
    let maxY = Math.max(...values);
    if (maxY <= minY) maxY = minY + 1;
    const xMax = Math.max(1, Number(points[points.length - 1].x) || 1);
    const x = (value) => left + (Number(value || 0) / xMax) * plotW;
    const y = (value) => top + (1 - ((value - minY) / (maxY - minY))) * plotH;
    const path = points.map((point, index) => `${index ? 'L' : 'M'}${x(point.x).toFixed(2)},${y(metricValue(point, field)).toFixed(2)}`).join(' ');
    const area = `${path} L${x(points[points.length - 1].x).toFixed(2)},${(top + plotH).toFixed(2)} L${left},${(top + plotH).toFixed(2)} Z`;
    const unitLabel = timeline.unit === 'hour' ? 'hr' : 'min';
    const fmtAxis = (value) => metric[2] === 'money' ? '$' + Number(value).toLocaleString(undefined, { maximumFractionDigits: 0 }) : metric[2] === 'percent' ? Number(value).toFixed(0) + '%' : fmtNumber(value);
    const ticks = Array.from({ length: 5 }, (_, i) => minY + (maxY - minY) * i / 4);
    const tickMarkup = ticks.map((tick) => {
      const yy = y(tick);
      return `<line x1="${left}" y1="${yy}" x2="${W - right}" y2="${yy}" stroke="#27342c" stroke-width="1"/><text x="${left - 9}" y="${yy + 3}" text-anchor="end" fill="#87968b" font-size="10">${escapeSvg(fmtAxis(tick))}</text>`;
    }).join('');
    const xTicks = Array.from({ length: 6 }, (_, i) => xMax * i / 5);
    const xMarkup = xTicks.map((tick) => `<text x="${x(tick)}" y="${H - 10}" text-anchor="middle" fill="#87968b" font-size="10">${tick.toLocaleString(undefined, { maximumFractionDigits: 1 })} ${unitLabel}</text>`).join('');
    const markerMarkup = points.length <= 150 ? points.map((point) => `<circle cx="${x(point.x)}" cy="${y(metricValue(point, field))}" r="2.4" fill="#54d795"/>`).join('') : '';
    svg.innerHTML = `${tickMarkup}${xMarkup}<path d="${area}" fill="rgba(57,201,129,.10)"/><path d="${path}" fill="none" stroke="#48d58f" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"/>${markerMarkup}<line id="seekal-hover-line" x1="${left}" y1="${top}" x2="${left}" y2="${top + plotH}" stroke="#b6e9cd" stroke-dasharray="4 4" opacity="0"/><circle id="seekal-hover-dot" cx="${left}" cy="${top}" r="5" fill="#ffffff" stroke="#39c981" stroke-width="2" opacity="0"/><rect id="seekal-hit-area" x="${left}" y="${top}" width="${plotW}" height="${plotH}" fill="transparent" pointer-events="all"/>`;

    const hitArea = svg.querySelector('#seekal-hit-area');
    hitArea.addEventListener('pointermove', (event) => {
      const rect = svg.getBoundingClientRect();
      const localX = ((event.clientX - rect.left) / rect.width) * W;
      const ratio = Math.max(0, Math.min(1, (localX - left) / plotW));
      const targetX = ratio * xMax;
      let low = 0, high = points.length - 1;
      while (low < high) {
        const mid = (low + high) >> 1;
        if (Number(points[mid].x) < targetX) low = mid + 1;
        else high = mid;
      }
      const index = low > 0 && Math.abs(Number(points[low - 1].x) - targetX) < Math.abs(Number(points[low].x) - targetX) ? low - 1 : low;
      const point = points[index];
      const px = x(point.x), py = y(metricValue(point, field));
      const line = svg.querySelector('#seekal-hover-line');
      const dot = svg.querySelector('#seekal-hover-dot');
      line.setAttribute('x1', px); line.setAttribute('x2', px); line.setAttribute('opacity', '0.8');
      dot.setAttribute('cx', px); dot.setAttribute('cy', py); dot.setAttribute('opacity', '1');
      const ageLabel = point.label || `${point.x} ${unitLabel}`;
      const lines = [
        `${ageLabel} since launch`,
        `Holders: ${fmtNumber(point.holders)}`,
        `Top 10 Supply: ${fmtPercent(point.top10_pct)}`,
        `Dev Holding: ${fmtPercent(point.dev_pct)}`,
        `Trades: ${fmtNumber(point.trades)}`,
        `Unique Buyers: ${fmtNumber(point.unique_buyers)}`,
        `Repeat Buyers: ${fmtPercent(point.repeat_buyer_pct)}`,
        `Average Buy: ${fmtMoney(point.avg_buy_usd)} (${fmtNumber(point.n_buys)} buys)`,
        `Average Sell: ${fmtMoney(point.avg_sell_usd)} (${fmtNumber(point.n_sells)} sells)`,
        `Liquidity: ${fmtMoney(point.liquidity_usd)}`,
        `Largest Buy: ${fmtMoney(point.largest_buy_usd)}`,
        `Largest Sell: ${fmtMoney(point.largest_sell_usd)}`,
        `Top 5 Buyer Share: ${fmtPercent(point.top5_buyer_share_pct)}`
      ];
      tooltip.textContent = lines.join('\n');
      tooltip.style.display = 'block';
      const wrapRect = wrap.getBoundingClientRect();
      const leftPx = Math.min(wrapRect.width - 272, Math.max(5, event.clientX - wrapRect.left + 12));
      const topPx = Math.min(wrapRect.height - 190, Math.max(5, event.clientY - wrapRect.top - 12));
      tooltip.style.left = `${leftPx}px`;
      tooltip.style.top = `${topPx}px`;
    });
    hitArea.addEventListener('pointerleave', () => {
      tooltip.style.display = 'none';
      svg.querySelector('#seekal-hover-line')?.setAttribute('opacity', '0');
      svg.querySelector('#seekal-hover-dot')?.setAttribute('opacity', '0');
    });
  }

  function escapeSvg(value) {
    return String(value).replace(/[&<>"']/g, (char) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[char]));
  }

  chrome.runtime.onMessage.addListener((message) => {
    if (message?.type === 'SEEKAL_SHOW_PANEL') {
      showPanel();
      return;
    }
    if (message?.type === 'SEEKAL_PROGRESS' && shadow) {
      const text = shadow.querySelector('#seekal-loading-text');
      const status = shadow.querySelector('#seekal-status');
      if (text) text.textContent = message.message || 'Working…';
      if (status) status.textContent = message.message || 'Working…';
    }
  });

  function scheduleSync() {
    clearTimeout(syncTimer);
    syncTimer = setTimeout(() => refreshIdentity().then(mountRootIfNeeded), 500);
  }

  function mountRootIfNeeded() {
    if (host?.isConnected && currentPage?.key === lastPageKey) {
      const anchor = chartAnchor();
      if (anchor && host.previousElementSibling !== anchor) {
        anchor.insertAdjacentElement('afterend', host);
      }
    }
  }

  refreshIdentity().then(() => mountRootIfNeeded());
  observer = new MutationObserver(scheduleSync);
  observer.observe(document.documentElement, { childList: true, subtree: true });
  window.addEventListener('popstate', scheduleSync);
  window.addEventListener('hashchange', scheduleSync);
})();
