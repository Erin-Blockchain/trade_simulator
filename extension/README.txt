SEEKAL — EMBEDDED INTELLIGENCE
==============================
Version: 0.4.0

WHAT THIS EXTENSION DOES
------------------------
The extension adds a read-only Seekal intelligence panel to supported token
pages. It reads the current chain and token/pair identifier, then contacts the
Seekal backend only after the user clicks the intelligence button.

Supported chart sites:
- GMGN (existing BNB Chain, Robinhood Chain, and Solana routes)
- DEX Screener (existing EVM routes and Solana pair routes)
- Native Pump.fun coin pages: https://pump.fun/coin/<mint> and
  https://www.pump.fun/coin/<mint>

Supported launchpad origins:
- BNB Chain: Flap TokenCreated event, using the existing Seekal BSC verifier.
- Robinhood Chain: Puns TokenLaunched event, using the existing Seekal RH verifier.
- Solana: Pump.fun create/create_v2 event, using the new Seekal Solana verifier.

HOW SOLANA PAGE DETECTION WORKS
------------------------------
- On Pump.fun /coin/<mint> pages, the mint is read directly from the URL.
- On GMGN Solana token pages, the Base58 mint is read from the Solana route.
- On DEX Screener /solana/<pair> pages, the pair is resolved through the DEX
  Screener pair API to its token mint.
- Solana addresses remain case-sensitive Base58 strings throughout the
  extension and API request. Only EVM addresses are lowercased.
- A mint is not accepted merely because it ends in "pump". The backend must
  verify the exact mint in a Pump.fun create/create_v2 launch event.
- Other Solana launchpads and unrelated DEX launches are not supported.
  PumpSwap is followed only when it is the pool associated with that same
  Pump.fun token's graduation.

REQUEST FLOW
------------
1. Identify the chain and token/pair/mint from the current page.
2. Resolve DEX Screener pair pages to the underlying token mint.
3. Ask https://seekal.fun/api/launchpad/verify to verify the launchpad.
4. Only when verification succeeds, request the selected historical snapshot
   and timeline from the existing Seekal API.

The extension does not use the user's personal collector database, CSV files,
launch shortlist, 30-minute research gate, five-hour collection window, or
60-day personal data collection. Seekal reconstructs the requested history
on demand from blockchain data using its own isolated Solana cache.

INSTALL
-------
1. Extract this ZIP.
2. Open chrome://extensions.
3. Enable Developer mode.
4. Click Load unpacked and select the extracted folder containing manifest.json.
5. Reload any already-open GMGN or DEX Screener tabs, then open a Pump.fun
   token page to test native Pump.fun detection.

BACKEND REQUIREMENT
-------------------
The updated Seekal website/backend must be deployed before Solana intelligence
can work. The extension does not contain RPC, Helius, or CoinGecko API keys.

PRIVACY AND PERMISSIONS
-----------------------
The extension is read-only. It does not connect wallets, sign transactions,
place trades, or read wallet keys, seed phrases, cookies, or account credentials.
It reads the active page URL to identify the selected chart/token and sends
only the selected token, chain, and the user's chosen age/unit to Seekal.
DEX Screener pair routes may also call api.dexscreener.com to resolve the mint.

This is an unpacked development build. Live page layout/SPA behaviour should
be checked in Chrome after installation because third-party site markup can
change.
