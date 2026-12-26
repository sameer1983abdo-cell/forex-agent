import hashlib
import json
import os
import time
import urllib.request
from datetime import datetime, timezone
from typing import Any

from ctrader_open_api import Client, EndPoints, Protobuf
from ctrader_open_api.messages.OpenApiCommonMessages_pb2 import ProtoHeartbeatEvent
from ctrader_open_api.messages.OpenApiMessages_pb2 import (
    ProtoOAAccountAuthReq,
    ProtoOAAccountAuthRes,
    ProtoOAAmendPositionSLTPReq,
    ProtoOAApplicationAuthReq,
    ProtoOAApplicationAuthRes,
    ProtoOAErrorRes,
    ProtoOAExecutionEvent,
    ProtoOANewOrderReq,
    ProtoOAOrderErrorEvent,
    ProtoOAReconcileReq,
    ProtoOAReconcileRes,
    ProtoOASpotEvent,
    ProtoOASubscribeSpotsReq,
    ProtoOASymbolByIdReq,
    ProtoOASymbolByIdRes,
    ProtoOASymbolsListReq,
    ProtoOASymbolsListRes,
)
from ctrader_open_api.messages.OpenApiModelMessages_pb2 import (
    ProtoOAOrderType,
    ProtoOATradeSide,
)
from ctrader_open_api.tcpProtocol import TcpProtocol
from twisted.internet import reactor, task

from ctrader_token_manager import TokenRefreshError, refresh_if_needed

SIGNAL_FILE = os.getenv("SIGNAL_FILE", "signal.json")
SIGNAL_URL = os.getenv(
    "SIGNAL_URL",
    "https://raw.githubusercontent.com/sameer1983abdo-cell/"
    "forex-agent/refs/heads/main/signal.json",
)
CONFIG_FILE = os.getenv("CONFIG_FILE", "strategy_config.json")
STATE_FILE = os.getenv("LAST_SIGNAL_FILE", "last_executed_signal.json")
BE_STATE_FILE = os.getenv("BE_STATE_FILE", "be_protected_positions.json")

DEFAULT_VOLUME_LOTS = 0.01
CTRADER_PRICE_SCALE = 100_000
EXECUTION_TIMEOUT_SECONDS = int(os.getenv("EXECUTION_TIMEOUT_SECONDS", "45"))
COOLDOWN_MINUTES = int(os.getenv("COOLDOWN_MINUTES", "240"))
MAX_PER_SYMBOL = int(os.getenv("MAX_PER_SYMBOL", "1"))
MAX_TOTAL_OPEN_POSITIONS = int(os.getenv("MAX_TOTAL_OPEN_POSITIONS", "3"))
HALF_TP_RATIO = float(os.getenv("HALF_TP_RATIO", "0.5"))


def load_json_file(path: str, default: dict[str, Any]) -> dict[str, Any]:
    if not os.path.exists(path):
        return dict(default)
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else dict(default)
    except (json.JSONDecodeError, OSError):
        return dict(default)


def save_json_file(path: str, data: dict[str, Any]) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")


def load_strategy_config(path: str = CONFIG_FILE) -> dict[str, Any]:
    defaults: dict[str, Any] = {
        "volume_lots": DEFAULT_VOLUME_LOTS,
        "max_volume_lots": DEFAULT_VOLUME_LOTS,
        "default_sl_pips": 25,
        "default_tp_pips": 50,
        "half_tp_be": True,
        "default_be_buffer_pips": 5,
    }
    loaded = load_json_file(path, {})
    for k, v in loaded.items():
        if v is not None:
            defaults[k] = v

    vol = float(defaults.get("volume_lots", DEFAULT_VOLUME_LOTS))
    max_vol = float(defaults.get("max_volume_lots", DEFAULT_VOLUME_LOTS))
    defaults["volume_lots"] = min(max(vol, 0.01), max(max_vol, 0.01))
    return defaults


def fetch_signal_data() -> dict[str, Any]:
    if os.path.exists(SIGNAL_FILE):
        local_data = load_json_file(SIGNAL_FILE, {})
        if local_data:
            return local_data

    req = urllib.request.Request(
        SIGNAL_URL,
        headers={"Cache-Control": "no-cache", "User-Agent": "forex-agent-executor"},
    )
    with urllib.request.urlopen(req, timeout=15) as response:
        parsed = json.loads(response.read().decode("utf-8"))
        return parsed if isinstance(parsed, dict) else {}


def extract_active_signal_payload(data: dict[str, Any]) -> dict[str, Any] | None:
    status = str(data.get("status", "")).strip().upper()
    if status == "WAIT":
        return None

    signals_list = data.get("signals")
    if isinstance(signals_list, list) and signals_list:
        first_sig = signals_list[0]
        if isinstance(first_sig, dict):
            merged = dict(first_sig)
            merged.setdefault("status", status or "ACTIVE")
            if data.get("updated_at_utc") and "timestamp" not in merged:
                merged["timestamp"] = data["updated_at_utc"]
            return merged

    if data.get("asset") or data.get("symbol") or data.get("symbol_name"):
        return data

    return None


def build_fingerprint(raw: dict[str, Any]) -> str:
    clean = {k: v for k, v in raw.items() if k not in {"id", "signal_id", "timestamp"}}
    payload = json.dumps(clean, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def get_signal_id(data: dict[str, Any]) -> str:
    signal_id = str(data.get("id") or data.get("signal_id") or "").strip()
    if signal_id:
        return signal_id
    asset = (
        str(data.get("asset") or data.get("symbol") or data.get("symbol_name") or "")
        .strip()
        .upper()
    )
    action = (
        str(data.get("action") or data.get("side") or data.get("trade_side") or "")
        .strip()
        .upper()
    )
    candle_ts = data.get("candle_ts")
    if asset and action and candle_ts:
        return f"{asset}:{action}:{candle_ts}"
    return build_fingerprint(data)


def load_execution_state(path: str = STATE_FILE) -> dict[str, Any]:
    state = load_json_file(
        path,
        {
            "executed_ids": [],
            "executed_fingerprints": [],
            "recent_trades": [],
        },
    )
    state.setdefault("executed_ids", [])
    state.setdefault("executed_fingerprints", [])
    state.setdefault("recent_trades", [])
    return state


def save_execution_state(
    state: dict[str, Any],
    signal_id: str,
    fingerprint: str,
    order_info: dict[str, Any],
    position_id: str | int | None = None,
    path: str = STATE_FILE,
) -> None:
    if signal_id and signal_id not in state["executed_ids"]:
        state["executed_ids"].append(signal_id)
    if fingerprint and fingerprint not in state["executed_fingerprints"]:
        state["executed_fingerprints"].append(fingerprint)

    state["recent_trades"].append(
        {
            "signal_id": signal_id,
            "symbol": order_info["symbol_name"],
            "side": order_info["trade_side"],
            "lots": order_info["lots"],
            "sl_pips": order_info["sl_pips"],
            "tp_pips": order_info["tp_pips"],
            "half_tp_be": order_info.get("half_tp_be", True),
            "be_buffer_pips": order_info.get("be_buffer_pips", 5),
            "position_id": str(position_id) if position_id is not None else None,
            "fingerprint": fingerprint,
            "timestamp": time.time(),
            "executed_at_utc": datetime.now(timezone.utc).isoformat(),
        }
    )

    state["executed_ids"] = state["executed_ids"][-200:]
    state["executed_fingerprints"] = state["executed_fingerprints"][-200:]
    state["recent_trades"] = state["recent_trades"][-100:]
    state["last_signal_id"] = signal_id
    state["last_fingerprint"] = fingerprint
    save_json_file(path, state)


def check_signal_allowed(
    signal_id: str,
    fingerprint: str,
    symbol: str,
    side: str,
    state: dict[str, Any],
) -> tuple[bool, str]:
    if not symbol or side not in {"BUY", "SELL"}:
        return False, "بيانات الإشارة غير مكتملة أو غير صالحة للتنفيذ."

    if signal_id and signal_id in state.get("executed_ids", []):
        return False, f"الإشارة ({signal_id}) تم التعامل معها مسبقاً. تم تجاهل التكرار."

    now_ts = time.time()
    cooldown_sec = COOLDOWN_MINUTES * 60
    for trade in reversed(state.get("recent_trades", [])):
        if trade.get("symbol") == symbol and trade.get("side") == side:
            elapsed = now_ts - float(trade.get("timestamp", 0))
            if elapsed < cooldown_sec:
                remaining_min = int((cooldown_sec - elapsed) / 60) + 1
                return (
                    False,
                    f"تم فتح صفقة {side} على {symbol} مؤخراً؛ متبقٍ {remaining_min} دقيقة على انتهاء فترة الحظر.",
                )
            break

    return True, "الإشارة مبدئياً صالحة؛ سيتم التحقق من المراكز المفتوحة في cTrader."


def resolve_symbol_entry(symbols: list[Any], requested_name: str) -> Any:
    target = requested_name.strip().upper()
    exact_matches = [s for s in symbols if str(s.symbolName).upper() == target]
    if exact_matches:
        return exact_matches[0]

    if target in {"GOLD", "XAU", "XAUUSD"}:
        for candidate in ("XAUUSD", "GOLD"):
            for s in symbols:
                if str(s.symbolName).upper() == candidate:
                    return s
        for s in symbols:
            name_upper = str(s.symbolName).upper()
            if "XAU" in name_upper or "GOLD" in name_upper:
                return s

    for s in symbols:
        if target and target in str(s.symbolName).upper():
            return s
    return None


def get_protobuf_port() -> int:
    for attr in ("PROTOBUF_PORT", "PROTOBUF_DEMO_PORT", "PROTOBUF_LIVE_PORT"):
        val = getattr(EndPoints, attr, None)
        if val is not None:
            return int(val)
    return 5035


def calculate_api_volume(
    lots: float, lot_size: int, min_volume: int, step_volume: int
) -> int:
    raw_vol = lots * float(lot_size)
    if step_volume > 0:
        steps = max(1, int(round(raw_vol / float(step_volume))))
        vol = steps * int(step_volume)
    else:
        vol = max(1, int(round(raw_vol)))
    if min_volume > 0:
        vol = max(vol, int(min_volume))
    return vol


def calculate_pip_size(symbol_name: str, pip_position: int) -> float:
    symbol_upper = symbol_name.strip().upper()
    if "BTC" in symbol_upper:
        return 1.0
    if "XAU" in symbol_upper or "GOLD" in symbol_upper:
        return 10 ** (-pip_position) if pip_position > 0 else 0.01
    return 10 ** (-pip_position) if pip_position > 0 else 0.0001


def calculate_sl_tp_price_distances(
    symbol_name: str,
    pip_position: int,
    sl_pips: float,
    tp_pips: float,
) -> tuple[float, float]:
    symbol_upper = symbol_name.strip().upper()
    sl_val = max(0.0, float(sl_pips))
    tp_val = max(0.0, float(tp_pips))

    if "BTC" in symbol_upper:
        sl_dist = min(sl_val, 400.0) if sl_val >= 20.0 else sl_val * 10.0
        tp_dist = min(tp_val, 800.0) if tp_val >= 20.0 else tp_val * 10.0
        return sl_dist, tp_dist

    pip_size = calculate_pip_size(symbol_name, pip_position)
    return sl_val * pip_size, tp_val * pip_size


def normalize_position_price(raw_val: Any, sym_name: str) -> float:
    if raw_val is None:
        return 0.0
    val = float(raw_val)
    if val <= 0:
        return 0.0
    sym_upper = sym_name.strip().upper()
    # إذا كانت القيمة أكبر من الحد الطبيعي لسعر السوق للأصل فهذا يعني أنها مضروبة بمقياس cTrader
    if "BTC" in sym_upper and val > 500_000:
        return val / CTRADER_PRICE_SCALE
    if ("XAU" in sym_upper or "GOLD" in sym_upper) and val > 20_000:
        return val / CTRADER_PRICE_SCALE
    if "JPY" in sym_upper and val > 1_000:
        return val / CTRADER_PRICE_SCALE
    if "JPY" not in sym_upper and "BTC" not in sym_upper and "XAU" not in sym_upper and "GOLD" not in sym_upper and val > 20:
        return val / CTRADER_PRICE_SCALE
    return val


def run_ctrader_session(
    creds: dict[str, Any],
    order_info: dict[str, Any] | None = None,
    exec_state: dict[str, Any] | None = None,
) -> tuple[bool, str | int | None]:
    target_symbol = (order_info or {}).get("symbol_name", "")
    default_pip_pos = (
        4
        if len(target_symbol) == 6 and "JPY" not in target_symbol.upper()
        else 2
    )
    be_state = load_json_file(BE_STATE_FILE, {"protected_ids": []})
    protected_ids: set[str] = set(str(x) for x in be_state.get("protected_ids", []))

    state: dict[str, Any] = {
        "done": False,
        "success": False,
        "position_id": None,
        "account_authorized": False,
        "order_sent": False,
        "target_symbol_id": None,
        "target_symbol_name": target_symbol,
        "open_positions": [],
        "symbol_meta": {},
        "spot_prices": {},
        "be_checks_done": False,
        "be_modified_any": False,
        "pip_position": default_pip_pos,
        "lot_size": 100000,
        "min_volume": 100,
        "step_volume": 100,
    }
    client = Client(EndPoints.PROTOBUF_DEMO_HOST, get_protobuf_port(), TcpProtocol)
    heartbeat_loop = task.LoopingCall(lambda: client.send(ProtoHeartbeatEvent()))

    def finish(ok: bool, message: str = "", pos_id: str | int | None = None) -> None:
        if state["done"]:
            return
        state["done"] = True
        state["success"] = ok
        if pos_id is not None:
            state["position_id"] = pos_id
        if state["be_modified_any"]:
            be_state["protected_ids"] = sorted(protected_ids)[-300:]
            save_json_file(BE_STATE_FILE, be_state)
        if message:
            print(message)
        if heartbeat_loop.running:
            heartbeat_loop.stop()
        if reactor.running:
            reactor.callLater(0.2, reactor.stop)

    def send_market_order() -> None:
        if not order_info or state["order_sent"] or state["target_symbol_id"] is None:
            return
        side = (
            ProtoOATradeSide.BUY
            if order_info["trade_side"] == "BUY"
            else ProtoOATradeSide.SELL
        )
        api_volume = calculate_api_volume(
            float(order_info["lots"]),
            state["lot_size"],
            state["min_volume"],
            state["step_volume"],
        )

        sl_price_dist, tp_price_dist = calculate_sl_tp_price_distances(
            symbol_name=state["target_symbol_name"],
            pip_position=state["pip_position"],
            sl_pips=float(order_info["sl_pips"]),
            tp_pips=float(order_info["tp_pips"]),
        )
        sl_rel = max(0, int(round(sl_price_dist * CTRADER_PRICE_SCALE)))
        tp_rel = max(0, int(round(tp_price_dist * CTRADER_PRICE_SCALE)))

        order_req = ProtoOANewOrderReq()
        order_req.ctidTraderAccountId = creds["account_id"]
        order_req.symbolId = state["target_symbol_id"]
        order_req.orderType = ProtoOAOrderType.MARKET
        order_req.tradeSide = side
        order_req.volume = api_volume
        order_req.comment = "forex-agent-demo"
        if sl_rel > 0:
            order_req.relativeStopLoss = sl_rel
        if tp_rel > 0:
            order_req.relativeTakeProfit = tp_rel

        state["order_sent"] = True
        print(
            f"إرسال أمر {order_info['trade_side']} للرمز {state['target_symbol_name']} "
            f"(ID: {state['target_symbol_id']}) بعدد لوتات {order_info['lots']} "
            f"(cTrader volume={api_volume}, sl_price_dist={sl_price_dist}, "
            f"tp_price_dist={tp_price_dist}, relativeSL={sl_rel}, relativeTP={tp_rel})..."
        )
        client.send(order_req)

    def find_matching_trade_config(
        pos_id_str: str, sym_name: str, side_str: str
    ) -> dict[str, Any]:
        recent = list((exec_state or {}).get("recent_trades", []))
        for t in reversed(recent):
            if str(t.get("position_id") or "") == pos_id_str and pos_id_str:
                return t
        for t in reversed(recent):
            if (
                str(t.get("symbol") or "").upper() == sym_name.upper()
                and str(t.get("side") or "").upper() == side_str
            ):
                return t
        return {"half_tp_be": True, "be_buffer_pips": 5, "tp_pips": 50}

    def evaluate_and_apply_half_tp_be() -> None:
        if state["be_checks_done"]:
            return
        state["be_checks_done"] = True

        amended_count = 0
        for pos in state["open_positions"]:
            pos_id = getattr(pos, "positionId", None)
            if pos_id is None:
                continue
            pos_id_str = str(pos_id)
            if pos_id_str in protected_ids:
                continue

            td = getattr(pos, "tradeData", None)
            sym_id = int(getattr(td, "symbolId", -1))
            side_val = getattr(td, "tradeSide", None)
            side_str = "BUY" if side_val == ProtoOATradeSide.BUY else "SELL"

            meta = state["symbol_meta"].get(sym_id, {})
            sym_name = meta.get("name", f"SYM_{sym_id}")
            pip_pos = int(meta.get("pip_position", 2))
            pip_size = calculate_pip_size(sym_name, pip_pos)

            t_cfg = find_matching_trade_config(pos_id_str, sym_name, side_str)
            if not t_cfg.get("half_tp_be", True):
                continue

            entry_raw = getattr(pos, "price", None)
            tp_raw = getattr(pos, "takeProfit", None)
            spot = state["spot_prices"].get(sym_id)
            if entry_raw is None or spot is None:
                continue

            entry_price = normalize_position_price(entry_raw, sym_name)
            current_price = spot["bid"] if side_str == "BUY" else spot["ask"]
            if entry_price <= 0 or current_price <= 0:
                continue

            tp_price = normalize_position_price(tp_raw, sym_name)
            if tp_price > 0:
                full_tp_dist = abs(tp_price - entry_price)
            else:
                tp_pips = float(t_cfg.get("tp_pips") or 50)
                _, full_tp_dist = calculate_sl_tp_price_distances(
                    sym_name, pip_pos, 0.0, tp_pips
                )

            if full_tp_dist <= 0:
                continue

            half_tp_dist = full_tp_dist * HALF_TP_RATIO
            moved_dist = (
                (current_price - entry_price)
                if side_str == "BUY"
                else (entry_price - current_price)
            )

            if moved_dist >= half_tp_dist:
                buffer_pips = float(t_cfg.get("be_buffer_pips") or 5)
                buffer_dist = buffer_pips * pip_size
                new_sl_price = (
                    entry_price + buffer_dist
                    if side_str == "BUY"
                    else entry_price - buffer_dist
                )
                if new_sl_price <= 0:
                    continue

                if side_str == "BUY" and new_sl_price >= current_price:
                    continue
                if side_str == "SELL" and new_sl_price <= current_price:
                    continue

                req = ProtoOAAmendPositionSLTPReq()
                req.ctidTraderAccountId = creds["account_id"]
                req.positionId = int(pos_id)
                req.stopLoss = round(new_sl_price * CTRADER_PRICE_SCALE)
                if tp_price > 0:
                    req.takeProfit = round(tp_price * CTRADER_PRICE_SCALE)
                client.send(req)
                protected_ids.add(pos_id_str)
                state["be_modified_any"] = True
                amended_count += 1
                print(
                    f"تأمين نصف الهدف (50% TP): نقل وقف الخسارة للصفقة #{pos_id_str} "
                    f"({sym_name} {side_str}) إلى سعر {new_sl_price:.5f} "
                    f"(الدخول {entry_price:.5f} + هامش {buffer_pips} نقطة)."
                )

        if order_info is None:
            finish(
                True,
                f"اكتمل فحص المراكز المفتوحة (تم تأمين {amended_count} صفقة عند 50% من الهدف).",
            )

    def on_message(_client: Any, msg: Any) -> None:
        payload_type = msg.payloadType

        if payload_type == ProtoOAErrorRes().payloadType:
            err = Protobuf.extract(msg)
            finish(
                False,
                f"خطأ من cTrader API [{err.errorCode}]: {err.description}",
            )
            return

        if payload_type == ProtoOAOrderErrorEvent().payloadType:
            oerr = Protobuf.extract(msg)
            finish(
                False,
                f"خطأ في تنفيذ الأمر [{getattr(oerr, 'errorCode', 'ORDER_ERROR')}]: "
                f"{getattr(oerr, 'description', str(oerr))}",
            )
            return

        if payload_type == ProtoOAApplicationAuthRes().payloadType:
            print("تم توثيق التطبيق مع cTrader بنجاح. جاري مصادقة الحساب التجريبي...")
            auth_req = ProtoOAAccountAuthReq()
            auth_req.ctidTraderAccountId = creds["account_id"]
            auth_req.accessToken = creds["access_token"]
            client.send(auth_req)

        elif payload_type == ProtoOAAccountAuthRes().payloadType:
            res = Protobuf.extract(msg)
            if getattr(res, "isLive", False):
                finish(False, "تم إيقاف التنفيذ فوراً: الحساب ليس حساب DEMO.")
                return
            state["account_authorized"] = True
            print(
                f"تمت المصادقة على الحساب التجريبي ({creds['account_id']}). "
                "جاري فحص الصفقات المفتوحة فعلياً..."
            )
            rec_req = ProtoOAReconcileReq()
            rec_req.ctidTraderAccountId = creds["account_id"]
            client.send(rec_req)

        elif payload_type == ProtoOAReconcileRes().payloadType:
            res = Protobuf.extract(msg)
            open_positions = list(getattr(res, "position", []))
            state["open_positions"] = open_positions
            print(f"عدد الصفقات المفتوحة حالياً في الحساب: {len(open_positions)}")

            if order_info is not None and len(open_positions) >= MAX_TOTAL_OPEN_POSITIONS:
                finish(
                    False,
                    f"تم إيقاف التنفيذ: يوجد {len(open_positions)} صفقات مفتوحة "
                    f"(الحد الأقصى الكلي: {MAX_TOTAL_OPEN_POSITIONS}).",
                )
                return

            sym_req = ProtoOASymbolsListReq()
            sym_req.ctidTraderAccountId = creds["account_id"]
            client.send(sym_req)

        elif payload_type == ProtoOASymbolsListRes().payloadType:
            if not state["account_authorized"]:
                return
            res = Protobuf.extract(msg)
            all_syms = list(res.symbol)
            for s in all_syms:
                state["symbol_meta"][int(s.symbolId)] = {
                    "name": str(s.symbolName),
                    "pip_position": int(getattr(s, "pipPosition", 2) or 2),
                }

            ids_to_inspect: set[int] = set()
            for p in state["open_positions"]:
                sid = int(getattr(getattr(p, "tradeData", None), "symbolId", -1))
                if sid > 0:
                    ids_to_inspect.add(sid)

            if order_info is not None and not state["order_sent"]:
                matched = resolve_symbol_entry(all_syms, order_info["symbol_name"])
                if matched is None:
                    finish(
                        False,
                        f"تعذّر العثور على الرمز ({order_info['symbol_name']}) في الحساب التجريبي.",
                    )
                    return

                state["target_symbol_id"] = int(matched.symbolId)
                state["target_symbol_name"] = str(matched.symbolName)
                ids_to_inspect.add(state["target_symbol_id"])

                same_symbol_open = [
                    p
                    for p in state["open_positions"]
                    if int(getattr(p.tradeData, "symbolId", -1))
                    == state["target_symbol_id"]
                ]
                if len(same_symbol_open) >= MAX_PER_SYMBOL:
                    finish(
                        False,
                        f"تم منع التكرار: يوجد بالفعل {len(same_symbol_open)} صفقة مفتوحة "
                        f"على {state['target_symbol_name']} في cTrader.",
                    )
                    return

            if ids_to_inspect:
                detail_req = ProtoOASymbolByIdReq()
                detail_req.ctidTraderAccountId = creds["account_id"]
                for sid in sorted(ids_to_inspect):
                    detail_req.symbolId.append(sid)
                client.send(detail_req)
            elif order_info is None:
                finish(True, "لا توجد صفقات مفتوحة تحتاج لمراقبة نصف الهدف حالياً.")

        elif payload_type == ProtoOASymbolByIdRes().payloadType:
            res = Protobuf.extract(msg)
            for sym in res.symbol:
                sid = int(sym.symbolId)
                pip_pos = int(
                    getattr(sym, "pipPosition", state["pip_position"])
                    or state["pip_position"]
                )
                state["symbol_meta"][sid] = {
                    "name": str(
                        getattr(
                            sym,
                            "symbolName",
                            state["symbol_meta"].get(sid, {}).get("name", f"SYM_{sid}"),
                        )
                    ),
                    "pip_position": pip_pos,
                }
                if sid == state["target_symbol_id"]:
                    state["pip_position"] = pip_pos
                    if getattr(sym, "lotSize", None):
                        state["lot_size"] = int(sym.lotSize)
                    if getattr(sym, "minVolume", None):
                        state["min_volume"] = int(sym.minVolume)
                    if getattr(sym, "stepVolume", None):
                        state["step_volume"] = int(sym.stepVolume)

            if order_info is not None and not state["order_sent"]:
                send_market_order()

            open_sids = sorted(
                {
                    int(getattr(getattr(p, "tradeData", None), "symbolId", -1))
                    for p in state["open_positions"]
                    if int(getattr(getattr(p, "tradeData", None), "symbolId", -1)) > 0
                }
            )
            if open_sids:
                sub_req = ProtoOASubscribeSpotsReq()
                sub_req.ctidTraderAccountId = creds["account_id"]
                for sid in open_sids:
                    sub_req.symbolId.append(sid)
                client.send(sub_req)
                reactor.callLater(2.0, evaluate_and_apply_half_tp_be)
            elif order_info is None:
                finish(True, "لا توجد صفقات مفتوحة لمراقبة نصف الهدف.")

        elif payload_type == ProtoOASpotEvent().payloadType:
            spot = Protobuf.extract(msg)
            sid = int(getattr(spot, "symbolId", -1))
            sym_name = state["symbol_meta"].get(sid, {}).get("name", "")
            bid_raw = getattr(spot, "bid", None)
            ask_raw = getattr(spot, "ask", None)
            prev = state["spot_prices"].get(sid, {"bid": 0.0, "ask": 0.0})
            bid_val = normalize_position_price(bid_raw, sym_name) if bid_raw else prev["bid"]
            ask_val = normalize_position_price(ask_raw, sym_name) if ask_raw else prev["ask"]
            if bid_val > 0 and ask_val <= 0:
                ask_val = bid_val
            if ask_val > 0 and bid_val <= 0:
                bid_val = ask_val
            if sid > 0 and (bid_val > 0 or ask_val > 0):
                state["spot_prices"][sid] = {"bid": bid_val, "ask": ask_val}

        elif payload_type == ProtoOAExecutionEvent().payloadType:
            exec_ev = Protobuf.extract(msg)
            exec_type_name = str(getattr(exec_ev, "executionType", ""))
            order_status = (
                str(getattr(exec_ev.order, "orderStatus", ""))
                if exec_ev.HasField("order")
                else ""
            )
            order_id = exec_ev.order.orderId if exec_ev.HasField("order") else None
            pos_id = (
                exec_ev.position.positionId if exec_ev.HasField("position") else None
            )
            print(
                f"تحديث تنفيذ: executionType={exec_type_name}, "
                f"orderStatus={order_status}, orderId={order_id}, positionId={pos_id}"
            )
            if pos_id:
                finish(
                    True,
                    f"تم فتح الصفقة بنجاح على الحساب التجريبي! رقم الصفقة (Position ID): {pos_id}",
                    pos_id=pos_id,
                )
            elif "ORDER_FILLED" in exec_type_name or "ORDER_ACCEPTED" in exec_type_name:
                finish(
                    True,
                    "تم قبول/تنفيذ الأمر على الحساب التجريبي بنجاح.",
                    pos_id=order_id,
                )
            elif (
                "REJECTED" in exec_type_name
                or "CANCELLED" in exec_type_name
                or "EXPIRED" in exec_type_name
            ):
                finish(False, f"تم رفض/إلغاء الأمر من الخادم: {exec_type_name}")

    def on_connected(_client: Any) -> None:
        print("تم الاتصال بخادم cTrader التجريبي. جاري توثيق التطبيق...")
        if not heartbeat_loop.running:
            heartbeat_loop.start(25, now=False)
        app_req = ProtoOAApplicationAuthReq()
        app_req.clientId = creds["client_id"]
        app_req.clientSecret = creds["client_secret"]
        client.send(app_req)

    def on_disconnected(_client: Any, reason: Any) -> None:
        if not state["done"]:
            finish(False, f"انقطع الاتصال بخادم cTrader: {reason}")

    client.setConnectedCallback(on_connected)
    client.setDisconnectedCallback(on_disconnected)
    client.setMessageReceivedCallback(on_message)

    reactor.callLater(
        EXECUTION_TIMEOUT_SECONDS,
        lambda: finish(False, "انتهت مهلة انتظار رد cTrader API."),
    )
    client.startService()
    reactor.run()
    return state["success"], state["position_id"]


def main() -> None:
    print("بدء فحص ملف الإشارات السحابية...")
    config = load_strategy_config(CONFIG_FILE)
    raw_data = fetch_signal_data()
    exec_state = load_execution_state(STATE_FILE)

    client_id = os.getenv("CTRADER_CLIENT_ID", "").strip()
    client_secret = os.getenv("CTRADER_CLIENT_SECRET", "").strip()
    # May be empty; refresh_if_needed can obtain a replacement from the refresh token.
    access_token = os.getenv("CTRADER_ACCESS_TOKEN", "").strip()
    account_id_raw = os.getenv("CTRADER_ACCOUNT_ID", "").strip()

    # Access tokens may be absent or expired; refresh_if_needed handles that
    # using the refresh token before any cTrader session is started.
    if not (client_id and client_secret and account_id_raw):
        print("تعذّر التنفيذ: أحد متغيرات cTrader الأساسية غير مضبوط.")
        return

    try:
        account_id = int(account_id_raw)
    except ValueError:
        print("تعذّر التنفيذ: CTRADER_ACCOUNT_ID يجب أن يكون رقماً صحيحاً.")
        return

    creds = {
        "client_id": client_id,
        "client_secret": client_secret,
        "access_token": access_token,
        "account_id": account_id,
    }

    try:
        creds["access_token"] = refresh_if_needed()
        print("تم التحقق من صلاحية رمز cTrader وتجديده عند الحاجة.")
    except TokenRefreshError as exc:
        print(f"تعذّر تأمين مصادقة cTrader؛ تم إيقاف المنفّذ دون إرسال أوامر: {exc}")
        return

    active_sig = extract_active_signal_payload(raw_data) if raw_data else None
    if active_sig is None:
        print(
            "الحالة الحالية WAIT: لا توجد إشارة تنفيذ جديدة؛ "
            "جاري فحص تأمين نصف الهدف للمراكز المفتوحة..."
        )
        run_ctrader_session(creds=creds, order_info=None, exec_state=exec_state)
        return

    fingerprint = build_fingerprint(active_sig)
    signal_id = get_signal_id(active_sig)

    symbol_name = (
        str(
            active_sig.get("symbol_name")
            or active_sig.get("asset")
            or active_sig.get("symbol")
            or ""
        )
        .strip()
        .upper()
    )
    action = (
        str(
            active_sig.get("trade_side")
            or active_sig.get("action")
            or active_sig.get("side")
            or ""
        )
        .strip()
        .upper()
    )

    allowed, reason = check_signal_allowed(
        signal_id, fingerprint, symbol_name, action, exec_state
    )
    if not allowed:
        print(reason)
        run_ctrader_session(creds=creds, order_info=None, exec_state=exec_state)
        return

    lots = float(active_sig.get("lots") or config["volume_lots"])
    sl_pips = (
        active_sig.get("sl_pips")
        if active_sig.get("sl_pips") is not None
        else config["default_sl_pips"]
    )
    tp_pips = (
        active_sig.get("tp_pips")
        if active_sig.get("tp_pips") is not None
        else config["default_tp_pips"]
    )
    half_tp_be = bool(
        active_sig.get("half_tp_be")
        if active_sig.get("half_tp_be") is not None
        else config.get("half_tp_be", True)
    )
    be_buffer_pips = float(
        active_sig.get("be_buffer_pips")
        if active_sig.get("be_buffer_pips") is not None
        else config.get("default_be_buffer_pips", 5)
    )

    order_preview = {
        "symbol_name": symbol_name,
        "trade_side": action,
        "lots": lots,
        "sl_pips": sl_pips,
        "tp_pips": tp_pips,
        "half_tp_be": half_tp_be,
        "be_buffer_pips": be_buffer_pips,
    }
    print("إشارة جديدة جاهزة:")
    print(json.dumps(order_preview, ensure_ascii=False, indent=2))

    executed, pos_id = run_ctrader_session(
        creds=creds,
        order_info=order_preview,
        exec_state=exec_state,
    )

    if executed:
        save_execution_state(
            state=exec_state,
            signal_id=signal_id,
            fingerprint=fingerprint,
            order_info=order_preview,
            position_id=pos_id,
            path=STATE_FILE,
        )
        print(f"تم حفظ حالة الإشارة ({signal_id}) بنجاح. رقم الصفقة: {pos_id}")
    else:
        print("لم يكتمل تنفيذ الصفقة؛ لن يتم تسجيل الإشارة كمنفّذة.")


if __name__ == "__main__":
    main()
