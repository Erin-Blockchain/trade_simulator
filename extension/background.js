'use strict';

const SEEKAL_ORIGIN = 'https://seekal.fun';
const DEXSCREENER_API = 'https://api.dexscreener.com';
const POLL_INTERVAL_MS = 1800;
const SNAPSHOT_TIMEOUT_MS = 8 * 60 * 1000;
const TIMELINE_TIMEOUT_MS = 5 * 60 * 1000;
const FETCH_TIMEOUT_MS = 25 * 1000;
const activeRequests = new Map();

// The toolbar action reopens the existing panel without restarting its request.
chrome.action.onClicked.addListener((tab) => {
  if (typeof tab?.id !== 'number') return;
  chrome.tabs.sendMessage(tab.id, { type: 'SEEKAL_SHOW_PANEL' }).catch(() => {});
});

const sleep = (ms, signal) => new Promise((resolve, reject) => {
  if (signal?.aborted) {
    reject(new Error('Request cancelled.'));
    return;
  }
  const finish = () => {
    signal?.removeEventListener('abort', cancel);
    resolve();
  };
  const cancel = () => {
    clearTimeout(timer);
    signal?.removeEventListener('abort', cancel);
    reject(new Error('Request cancelled.'));
  };
  const timer = setTimeout(finish, ms);
  signal?.addEventListener('abort', cancel, { once: true });
});

function throwIfCancelled(signal) {
  if (signal?.aborted) throw new Error('Request cancelled.');
}

function sendProgress(tabId, stage, message) {
  if (typeof tabId !== 'number') return;
  chrome.tabs.sendMessage(tabId, {
    type: 'SEEKAL_PROGRESS',
    stage,
    message
  }).catch(() => {});
}

async function fetchJson(url, options = {}) {
  const externalSignal = options.signal;
  const fetchOptions = { ...options };
  delete fetchOptions.signal;

  const controller = new AbortController();
  const abortFromParent = () => controller.abort();
  if (externalSignal?.aborted) controller.abort();
  else externalSignal?.addEventListener('abort', abortFromParent, { once: true });

  const timeout = setTimeout(() => controller.abort(), FETCH_TIMEOUT_MS);
  try {
    const response = await fetch(url, {
      ...fetchOptions,
      signal: controller.signal,
      cache: 'no-store',
      credentials: 'omit'
    });
    const text = await response.text();
    let data;
    try {
      data = text ? JSON.parse(text) : {};
    } catch {
      throw new Error(`Seekal returned a non-JSON response (HTTP ${response.status}).`);
    }
    return { response, data };
  } catch (error) {
    if (externalSignal?.aborted) throw new Error('Request cancelled.');
    if (error && error.name === 'AbortError') {
      throw new Error('The request to Seekal timed out. Please try again.');
    }
    throw error;
  } finally {
    clearTimeout(timeout);
    externalSignal?.removeEventListener('abort', abortFromParent);
  }
}

function isSolanaPubkey(value) {
  const alphabet = '123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz';
  if (typeof value !== 'string' || !/^[1-9A-HJ-NP-Za-km-z]{32,44}$/.test(value)) return false;
  let n = 0n;
  for (const char of value) {
    const digit = alphabet.indexOf(char);
    if (digit < 0) return false;
    n = n * 58n + BigInt(digit);
  }
  const significantBytes = n === 0n ? 0 : Math.ceil(n.toString(16).length / 2);
  const leadingZeroBytes = (value.match(/^1*/) || [''])[0].length;
  return leadingZeroBytes + significantBytes === 32;
}

function isValidTokenAddress(chain, token) {
  return chain === 'solana' ? isSolanaPubkey(token) : /^0x[a-fA-F0-9]{40}$/.test(token || '');
}

function validatePayload(payload) {
  if (!payload || !['bsc', 'robinhood', 'solana'].includes(payload.chain)) {
    throw new Error('Seekal supports BNB Chain, Robinhood Chain and Solana.');
  }
  if (!isValidTokenAddress(payload.chain, payload.token)) {
    throw new Error(payload.chain === 'solana'
      ? 'Could not identify a valid 32-byte Solana mint address.'
      : 'Could not identify a valid EVM token contract on this page.');
  }
  if (!Number.isFinite(Number(payload.age)) || Number(payload.age) <= 0) {
    throw new Error('Enter an age greater than zero.');
  }
  if (!['min', 'hour'].includes(payload.unit)) {
    throw new Error('Choose minutes or hours.');
  }
}

async function resolveDexScreenerPair(chainId, pairOrTokenAddress) {
  const address = String(pairOrTokenAddress || '').trim();
  const isSolana = chainId === 'solana';
  const validLookupAddress = isSolana
    ? /^[1-9A-Za-z]{32,44}$/.test(address)
    : /^0x[a-fA-F0-9]{40}$/.test(address);
  if (!validLookupAddress) {
    throw new Error(isSolana
      ? 'The DEX Screener page did not contain a valid Solana pair identifier.'
      : 'The DEX Screener page did not contain a valid EVM pair address.');
  }

  const pairUrl = `${DEXSCREENER_API}/latest/dex/pairs/${encodeURIComponent(chainId)}/${encodeURIComponent(address)}`;
  let result = await fetchJson(pairUrl);
  let pairs = Array.isArray(result.data?.pairs) ? result.data.pairs : [];

  if (!pairs.length) {
    const tokenPairsUrl = `${DEXSCREENER_API}/token-pairs/v1/${encodeURIComponent(chainId)}/${encodeURIComponent(address)}`;
    result = await fetchJson(tokenPairsUrl);
    pairs = Array.isArray(result.data) ? result.data : [];
    if (pairs.length) {
      const base = pairs[0]?.baseToken || {};
      const quote = pairs[0]?.quoteToken || {};
      const exact = isSolana
        ? [base, quote].find((token) => token.address === address)
        : [base, quote].find((token) => String(token.address || '').toLowerCase() === address.toLowerCase());
      const selected = exact || base;
      if (!isValidTokenAddress(chainId, selected.address || (isSolana ? '' : address))) {
        throw new Error('DEX Screener returned a token pair without a valid mint address.');
      }
      return {
        token: selected.address || address,
        symbol: selected.symbol || '',
        pair: pairs[0]?.pairAddress || address,
        source: 'DEX Screener token page'
      };
    }
  }

  if (!pairs.length) {
    throw new Error('Could not resolve this DEX Screener chart to a token mint.');
  }

  const pair = pairs[0];
  const base = pair.baseToken || {};
  const quote = pair.quoteToken || {};
  const quoteSymbols = new Set(isSolana
    ? ['SOL', 'WSOL', 'USDC', 'USDT', 'USD1', 'USDS']
    : ['WBNB', 'BNB', 'WETH', 'ETH', 'USDT', 'USDC', 'BUSD', 'DAI', 'WETH.e']);

  let selected = base;
  if (quoteSymbols.has(String(base.symbol || '').toUpperCase()) && quote.address) {
    selected = quote;
  }
  if (!isValidTokenAddress(chainId, selected.address || '')) {
    throw new Error('DEX Screener returned a pair without a valid token address.');
  }

  return {
    token: isSolana ? selected.address : selected.address.toLowerCase(),
    symbol: selected.symbol || '',
    pair: pair.pairAddress || address,
    source: 'DEX Screener pair'
  };
}

async function verifyLaunchpad(payload, tabId, signal) {
  const launchpad = payload.chain === 'bsc' ? 'Flap' : payload.chain === 'solana' ? 'Pump.fun' : 'Puns';
  sendProgress(tabId, 'verification', `Checking whether this token was launched through ${launchpad}…`);

  const { response, data } = await fetchJson(`${SEEKAL_ORIGIN}/api/launchpad/verify`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ token: payload.token, chain: payload.chain }),
    signal
  });

  if (!response.ok || data.error) {
    throw new Error(data.error || `Launchpad verification failed (HTTP ${response.status}).`);
  }
  if (typeof data.supported !== 'boolean') {
    throw new Error('Seekal returned an unexpected launchpad verification response.');
  }
  return data;
}

async function pollSnapshot(payload, tabId, signal) {
  const deadline = Date.now() + SNAPSHOT_TIMEOUT_MS;
  sendProgress(tabId, 'snapshot', 'Starting Seekal historical replay…');

  while (Date.now() < deadline) {
    throwIfCancelled(signal);
    const { response, data } = await fetchJson(`${SEEKAL_ORIGIN}/api/intel`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
      signal
    });

    if (response.status === 202 || data.status === 'processing') {
      sendProgress(tabId, 'snapshot', data.message || 'Reconstructing token activity…');
      await sleep(POLL_INTERVAL_MS, signal);
      continue;
    }

    if (!response.ok || data.error) {
      throw new Error(data.error || `Seekal intelligence request failed (HTTP ${response.status}).`);
    }

    if (data.token && data.chain) {
      return data;
    }

    throw new Error('Seekal returned an unexpected intelligence response.');
  }
  throw new Error('The intelligence request is taking longer than expected. Please try again.');
}

async function pollTimeline(payload, tabId, signal) {
  const deadline = Date.now() + TIMELINE_TIMEOUT_MS;
  sendProgress(tabId, 'timeline', 'Snapshot ready. Building the launch timeline…');

  while (Date.now() < deadline) {
    throwIfCancelled(signal);
    const { response, data } = await fetchJson(`${SEEKAL_ORIGIN}/api/intel/timeline`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
      signal
    });

    if (response.status === 202 || ['processing', 'waiting'].includes(data.status)) {
      sendProgress(tabId, 'timeline', data.message || 'Calculating historical intervals…');
      await sleep(1500, signal);
      continue;
    }

    if (!response.ok || data.error) {
      throw new Error(data.error || `Timeline request failed (HTTP ${response.status}).`);
    }

    if (data.status === 'completed' && Array.isArray(data.points)) {
      return data;
    }
    throw new Error('Seekal returned an unexpected timeline response.');
  }
  throw new Error('The snapshot is ready, but the timeline is taking longer than expected.');
}

async function runSeekal(payload, tabId, signal) {
  validatePayload(payload);
  const request = {
    token: payload.chain === 'solana' ? payload.token : payload.token.toLowerCase(),
    chain: payload.chain,
    age: Number(payload.age),
    unit: payload.unit
  };
  // Never send an intelligence replay for an arbitrary token on a supported
  // chain. First verify its launch event against the server's configured
  // Puns factory (Robinhood), Flap Portal (BSC), or Pump.fun create event (Solana).
  const verification = await verifyLaunchpad(request, tabId, signal);
  throwIfCancelled(signal);
  if (!verification.supported) {
    return { supported: false, verification };
  }

  sendProgress(tabId, 'snapshot', `Verified ${verification.launchpad} launch. Starting intelligence…`);
  const snapshot = await pollSnapshot(request, tabId, signal);
  throwIfCancelled(signal);
  let timeline = null;
  let timelineWarning = '';
  try {
    timeline = await pollTimeline(request, tabId, signal);
  } catch (error) {
    if (signal?.aborted) throw new Error('Request cancelled.');
    timelineWarning = error?.message || 'Timeline could not be generated.';
  }
  throwIfCancelled(signal);
  return { supported: true, verification, snapshot, timeline, timelineWarning };
}

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  if (!message) return false;

  if (message.type === 'SEEKAL_RESOLVE_DEX_PAIR') {
    const chain = message.payload?.chain;
    const address = message.payload?.address;
    if (!['bsc', 'robinhood', 'solana'].includes(chain)) {
      sendResponse({ ok: false, error: 'Seekal supports BNB Chain, Robinhood Chain and Solana.' });
      return false;
    }
    resolveDexScreenerPair(chain, address)
      .then((result) => sendResponse({ ok: true, result }))
      .catch((error) => sendResponse({ ok: false, error: error?.message || 'Could not resolve this chart.' }));
    return true;
  }

  if (message.type === 'SEEKAL_RUN_INTELLIGENCE') {
    const tabId = sender?.tab?.id;
    const controller = new AbortController();
    if (typeof tabId === 'number') {
      activeRequests.get(tabId)?.abort();
      activeRequests.set(tabId, controller);
    }
    runSeekal(message.payload || {}, tabId, controller.signal)
      .then((result) => sendResponse({ ok: true, result }))
      .catch((error) => sendResponse({ ok: false, error: error?.message || 'Seekal request failed.' }))
      .finally(() => {
        if (typeof tabId === 'number' && activeRequests.get(tabId) === controller) {
          activeRequests.delete(tabId);
        }
      });
    return true;
  }

  return false;
});
