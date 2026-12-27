"""Read-only cTrader DEMO bid/ask sampler. This module cannot place or modify trades."""
from __future__ import annotations

import json
import os
import statistics
import time
from datetime import datetime, timezone

from twisted.internet import reactor
from ctrader_open_api import Client, EndPoints, Protobuf
from ctrader_open_api.messages.OpenApiMessages_pb2 import (
    ProtoOAAccountAuthReq, ProtoOAAccountAuthRes,
    ProtoOAApplicationAuthReq, ProtoOAApplicationAuthRes,
    ProtoOAErrorRes, ProtoOAGetAccountListByAccessTokenReq,
    ProtoOAGetAccountListByAccessTokenRes, ProtoOASymbolsListReq,
    ProtoOASymbolsListRes, ProtoOASymbolByIdReq, ProtoOASymbolByIdRes,
    ProtoOASubscribeSpotsReq, ProtoOASubscribeSpotsRes,
    ProtoOAUnsubscribeSpotsReq, ProtoOASpotEvent,
)
from ctrader_open_api.tcpProtocol import TcpProtocol

SAMPLE_SECONDS = 60
MAX_QUOTE_AGE_SECONDS = 15
MAX_FUTURE_SKEW_SECONDS = 10
WANTED = ("EURUSD", "GBPUSD", "GBPJPY", "XAUUSD", "BTCUSD")
SCALE = 100000.0
required = ("CTRADER_CLIENT_ID", "CTRADER_CLIENT_SECRET", "CTRADER_ACCESS_TOKEN", "CTRADER_ACCOUNT_ID")
missing = [key for key in required if not os.environ.get(key, "").strip()]
if missing:
    raise SystemExit("Missing required GitHub Actions secrets: " + ", ".join(missing))

account_id = int(os.environ["CTRADER_ACCOUNT_ID"].strip())
state = {
    "finished": False, "success": False, "account_is_demo": False,
    "symbols": {}, "names": {}, "samples": {name: [] for name in WANTED},
    "stale_quote_count": {name: 0 for name in WANTED},
    "missing_timestamp_count": {name: 0 for name in WANTED},
    "latest_stale_quote": {name: None for name in WANTED},
    "subscription_requested": False,
}
port = next((int(getattr(EndPoints, name)) for name in
             ("PROTOBUF_PORT", "PROTOBUF_DEMO_PORT", "PROTOBUF_LIVE_PORT")
             if getattr(EndPoints, name, None) is not None), 5035)
client = Client(EndPoints.PROTOBUF_DEMO_HOST, port, TcpProtocol)


def finish(ok: bool, message: str) -> None:
    if state["finished"]:
        return
    state["finished"] = True
    state["success"] = ok
    if state["subscription_requested"]:
        try:
            req = ProtoOAUnsubscribeSpotsReq()
            req.ctidTraderAccountId = account_id
            for symbol_id in state["symbols"].values():
                req.symbolId.append(int(symbol_id))
            client.send(req)
        except Exception:
            pass
    report = {
        "mode": "READ_ONLY_DEMO_SPREAD_SAMPLING",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "sample_window_seconds": SAMPLE_SECONDS,
        "quote_freshness_max_age_seconds": MAX_QUOTE_AGE_SECONDS,
        "future_timestamp_tolerance_seconds": MAX_FUTURE_SKEW_SECONDS,
        "account_environment": "DEMO",
        "trading_requests_sent": False,
        "symbols": {},
    }
    for name in WANTED:
        rows = state["samples"][name]
        spreads = [row["spread_price"] for row in rows]
        pips = [row["spread_pips"] for row in rows]
        report["symbols"][name] = {
            "ctrader_symbol_name": state["names"].get(name),
            "symbol_id_available": name in state["symbols"],
            "samples_with_fresh_bid_and_ask": len(rows),
            "stale_quote_events": state["stale_quote_count"][name],
            "events_missing_server_timestamp": state["missing_timestamp_count"][name],
            "latest_fresh": rows[-1] if rows else None,
            "latest_stale_quote": state["latest_stale_quote"][name],
            "data_status": "FRESH" if rows else ("STALE_ONLY" if state["stale_quote_count"][name] else "NO_FRESH_QUOTES"),
            "spread_price_min": round(min(spreads), 8) if spreads else None,
            "spread_price_median": round(statistics.median(spreads), 8) if spreads else None,
            "spread_price_max": round(max(spreads), 8) if spreads else None,
            "spread_pips_min": round(min(pips), 5) if pips else None,
            "spread_pips_median": round(statistics.median(pips), 5) if pips else None,
            "spread_pips_max": round(max(pips), 5) if pips else None,
            "samples": rows,
        }
    with open("ctrader_demo_spread_report.json", "w", encoding="utf-8") as handle:
        json.dump(report, handle, indent=2, sort_keys=True)
    print("CTRADER_DEMO_SPREAD_REPORT=" + json.dumps(report, sort_keys=True))
    print(message)
    try:
        client.stopService()
    except Exception:
        pass
    if reactor.running:
        reactor.callLater(0.2, reactor.stop)


def on_connected(_client):
    print("Connected to cTrader DEMO endpoint; authenticating application only.")
    req = ProtoOAApplicationAuthReq()
    req.clientId = os.environ["CTRADER_CLIENT_ID"].strip()
    req.clientSecret = os.environ["CTRADER_CLIENT_SECRET"].strip()
    client.send(req)


def on_disconnected(_client, _reason):
    if not state["finished"]:
        finish(False, "Disconnected before spread sampling completed.")


def on_message(_client, message):
    kind = message.payloadType
    if kind == ProtoOAErrorRes().payloadType:
        error = Protobuf.extract(message)
        finish(False, "cTrader API error: " + str(getattr(error, "errorCode", "UNKNOWN")))
        return

    if kind == ProtoOAApplicationAuthRes().payloadType:
        req = ProtoOAGetAccountListByAccessTokenReq()
        req.accessToken = os.environ["CTRADER_ACCESS_TOKEN"].strip()
        client.send(req)
        return

    if kind == ProtoOAGetAccountListByAccessTokenRes().payloadType:
        response = Protobuf.extract(message)
        ids = [int(x.ctidTraderAccountId) for x in getattr(response, "ctidTraderAccount", [])]
        if account_id not in ids:
            finish(False, "Configured DEMO account is not authorized by this access token.")
            return
        req = ProtoOAAccountAuthReq()
        req.ctidTraderAccountId = account_id
        req.accessToken = os.environ["CTRADER_ACCESS_TOKEN"].strip()
        client.send(req)
        return

    if kind == ProtoOAAccountAuthRes().payloadType:
        response = Protobuf.extract(message)
        if int(getattr(response, "ctidTraderAccountId", 0)) != account_id or bool(getattr(response, "isLive", False)):
            finish(False, "Safety stop: account identity or DEMO status did not match.")
            return
        state["account_is_demo"] = True
        print("DEMO account authenticated. Requesting symbol list; no trading messages are used.")
        req = ProtoOASymbolsListReq()
        req.ctidTraderAccountId = account_id
        client.send(req)
        return

    if kind == ProtoOASymbolsListRes().payloadType:
        response = Protobuf.extract(message)
        all_symbols = list(getattr(response, "symbol", []))
        chosen = {}
        for wanted in WANTED:
            exact = [s for s in all_symbols if str(getattr(s, "symbolName", "")).upper() == wanted]
            matches = exact or [s for s in all_symbols if wanted in str(getattr(s, "symbolName", "")).upper()]
            if wanted == "XAUUSD" and not matches:
                matches = [s for s in all_symbols if "GOLD" == str(getattr(s, "symbolName", "")).upper()]
            if matches:
                chosen[wanted] = matches[0]
        if not chosen:
            finish(False, "No matching DEMO symbols were found.")
            return
        state["symbols"] = {name: int(item.symbolId) for name, item in chosen.items()}
        req = ProtoOASymbolByIdReq()
        req.ctidTraderAccountId = account_id
        for item in chosen.values():
            req.symbolId.append(int(item.symbolId))
        client.send(req)
        return

    if kind == ProtoOASymbolByIdRes().payloadType:
        response = Protobuf.extract(message)
        metadata = {}
        for item in getattr(response, "symbol", []):
            symbol_id = int(getattr(item, "symbolId", 0))
            for name, wanted_id in state["symbols"].items():
                if symbol_id == wanted_id:
                    metadata[name] = {
                        "name": str(getattr(item, "symbolName", name)),
                        "digits": int(getattr(item, "digits", 5)),
                        "pipPosition": int(getattr(item, "pipPosition", 0)),
                    }
                    state["names"][name] = metadata[name]["name"]
        state["metadata"] = metadata
        req = ProtoOASubscribeSpotsReq()
        req.ctidTraderAccountId = account_id
        req.subscribeToSpotTimestamp = True
        for symbol_id in state["symbols"].values():
            req.symbolId.append(int(symbol_id))
        state["subscription_requested"] = True
        client.send(req)
        print("Subscribed to DEMO spot bid/ask quotes for: " + ", ".join(state["names"].values()))
        reactor.callLater(SAMPLE_SECONDS, lambda: finish(
            all(state["samples"][name] for name in state["symbols"]),
            "Spread sampling window finished. No order, position, or trading request was sent."
        ))
        return

    if kind == ProtoOASubscribeSpotsRes().payloadType:
        print("cTrader accepted the read-only spot subscription.")
        return

    if kind == ProtoOASpotEvent().payloadType:
        event = Protobuf.extract(message)
        symbol_id = int(getattr(event, "symbolId", 0))
        matched = next((name for name, sid in state["symbols"].items() if sid == symbol_id), None)
        if not matched:
            return
        try:
            has_bid = event.HasField("bid")
            has_ask = event.HasField("ask")
        except (AttributeError, ValueError):
            has_bid = getattr(event, "bid", 0) > 0
            has_ask = getattr(event, "ask", 0) > 0
        if not (has_bid and has_ask):
            return
        bid = float(event.bid) / SCALE
        ask = float(event.ask) / SCALE
        if bid <= 0 or ask <= 0 or ask < bid:
            return
        meta = state["metadata"].get(matched, {})
        server_ms = int(getattr(event, "timestamp", 0)) or 0
        if not server_ms:
            state["missing_timestamp_count"][matched] += 1
            return
        server_ts = server_ms / 1000.0
        age_seconds = time.time() - server_ts
        quote_record = {
            "received_at_utc": datetime.now(timezone.utc).isoformat(),
            "server_timestamp_raw": server_ms,
            "quote_age_seconds": round(age_seconds, 3),
            "bid": round(bid, int(meta.get("digits", 5))),
            "ask": round(ask, int(meta.get("digits", 5))),
            "spread_price": round(ask - bid, 8),
        }
        if age_seconds > MAX_QUOTE_AGE_SECONDS or age_seconds < -MAX_FUTURE_SKEW_SECONDS:
            state["stale_quote_count"][matched] += 1
            state["latest_stale_quote"][matched] = quote_record
            return
        spread = ask - bid
        pip_position = int(meta.get("pipPosition", 0))
        state["samples"][matched].append({
            **quote_record,
            "spread_pips": round(spread * (10 ** pip_position), 5),
        })


client.setConnectedCallback(on_connected)
client.setDisconnectedCallback(on_disconnected)
client.setMessageReceivedCallback(on_message)
reactor.callLater(120, lambda: finish(False, "Timed out before completing the DEMO spread sample."))
client.startService()
reactor.run()
if not state["success"]:
    raise SystemExit("Read-only cTrader DEMO spread sampling failed.")
