"""Successful direct TON/KINGY swaps from tracked pool events."""
import re
import time
from urllib.parse import urlencode

from assets import MASTER_RAW, fetch, raw_address, token_amount, native_amount
from scripts.project_runtime import canonical_address

PRIMARY = 'EQDsIxN6kTHNTzkW-KDAFoOd7uK8IV_qhw8wR5NkYH1Gh_SQ'
POOLS = {'EQDsIxN6kTHNTzkW-KDAFoOd7uK8IV_qhw8wR5NkYH1Gh_SQ': ('dedust', 'DeDust'), 'EQD8Zv0FSwt5vnN7ce0DWUmvuRga9uLBqKD2FzlwuUo0b-qf': ('stonfi', 'STON.fi'), 'EQAbjTl9T_2N-8-8suzh6aR-vVorACGAhtf2d4w0FC21CYM4': ('stonfi', 'STON.fi')}
TX_HASH = re.compile(r"[a-f0-9]{64}")


def dedust_row(transaction, pool):
    """Use executed pool amounts, excluding attached gas and router refunds."""
    address = canonical_address(pool)
    if raw_address(transaction['account']['address']) != address:
        raise ValueError('Swap transaction belongs to another pool')
    if not transaction['success'] or transaction['aborted']:
        return None
    if (transaction.get('in_msg') or {}).get('bounced'):
        return None
    matches = []
    for message in transaction.get('out_msgs', []):
        if message.get('decoded_op_name') != 'dedust_swap' or message.get('destination') is not None:
            continue
        if raw_address(message['source']['address']) != address:
            raise ValueError('Swap log source mismatch')
        body = message['decoded_body']
        def asset(value):
            if value['sum_type'] == 'Native':
                return 'native'
            if value['sum_type'] == 'Jetton':
                jetton = value['jetton']
                return raw_address(f"{jetton['workchain_id']}:{jetton['address']}")
            return None
        source, target = asset(body['asset_in']), asset(body['asset_out'])
        if (source, target) == ('native', MASTER_RAW):
            kind, jetton, gram = 'buy', body['amount_out'], body['amount_in']
        elif (source, target) == (MASTER_RAW, 'native'):
            kind, jetton, gram = 'sell', body['amount_in'], body['amount_out']
        else:
            continue
        jetton, gram = token_amount(jetton), native_amount(gram)
        if jetton == '0' or gram == '0':
            raise ValueError('Empty executed swap')
        tx = transaction['hash']
        if not TX_HASH.fullmatch(tx):
            raise ValueError('Invalid swap transaction hash')
        matches.append({'kind': kind, 'time': int(transaction['utime']), 'tx': tx,
                        'lt': str(transaction['lt']),
                        'wallet': raw_address(body['field4']['sender_addr']),
                        'tokenAmount': jetton, 'ton': gram, 'dex': POOLS[pool][1],
                        'pool': pool, 'amountSource': 'dedust_swap'})
    if len(matches) > 1:
        raise ValueError('Ambiguous pool swap logs')
    return matches[0] if matches else None


def pool_page(pool, before=None):
    """DeDust live updates and archive backfill use the same pool proof."""
    params = {'limit': 100}
    if before is not None:
        params['before_lt'] = before
    if POOLS[pool][0] == 'dedust':
        page = fetch(f'/blockchain/accounts/{pool}/transactions?' + urlencode(params))
        transactions = page['transactions']
        events = [{'timestamp': t['utime'], 'lt': str(t['lt']),
                   'in_progress': False, 'transaction': t} for t in transactions]
        return {'events': events, 'next_from': min(int(t['lt']) for t in transactions)
                if len(transactions) == 100 else 0}
    return fetch(f'/accounts/{pool}/events?' + urlencode(params))


def swap_rows(event, pool):
    if event["in_progress"]:
        return
    dex, label = POOLS[pool]
    if dex == 'dedust':
        row = dedust_row(event['transaction'], pool)
        if row:
            yield row
        return
    for action in event["actions"]:
        if action["type"] != "JettonSwap" or action["status"] != "ok":
            continue
        swap = action["JettonSwap"]
        if swap["dex"] != dex:
            continue
        source = (swap.get("jetton_master_in") or {}).get("address")
        target = (swap.get("jetton_master_out") or {}).get("address")
        if target == MASTER_RAW and source is None and swap.get("ton_in"):
            kind, jetton, gram = "buy", swap["amount_out"], swap["ton_in"]
        elif source == MASTER_RAW and target is None and swap.get("ton_out"):
            kind, jetton, gram = "sell", swap["amount_in"], swap["ton_out"]
        else:
            continue
        # The action's first underlying transaction also distinguishes actions in one trace.
        tx = action["base_transactions"][0]
        if not TX_HASH.fullmatch(tx):
            raise ValueError("Invalid swap transaction hash")
        jetton, gram = token_amount(jetton), native_amount(gram)
        if jetton != "0" and gram != "0":
            yield {"kind": kind, "time": int(event["timestamp"]), "tx": tx,
                   "lt": str(event["lt"]), "wallet": raw_address(swap["user_wallet"]["address"]),
                   "tokenAmount": jetton, "ton": gram, "dex": label, "pool": pool}


def collect_pool(pool, start, end, max_pages):
    rows = {}
    before = None
    for _ in range(max_pages):
        page = pool_page(pool, before)
        events = page["events"]
        for event in events:
            if start <= event["timestamp"] <= end:
                for row in swap_rows(event, pool):
                    rows[row["tx"]] = row
        if not events or min(e["timestamp"] for e in events) < start:
            return rows, start
        cursor = int(page["next_from"])
        if not cursor:
            return rows, start
        if before is not None and cursor >= before:
            raise ValueError("Pool event cursor did not advance")
        before = cursor
        time.sleep(1)
    raise RuntimeError(f"Pool history page limit reached: {pool}")


def collect(previous, cutoff, now, max_pages=180):
    # Bootstrap a bounded recent window; the separate backfill extends it.
    start = max(cutoff, previous["asOf"] - 6 * 3600) if previous.get("asOf") else max(cutoff, now - 86400)
    rows = {row["tx"]: row for row in previous.get("rows", []) if cutoff <= row["time"] < start}
    for pool in POOLS:
        fresh, _ = collect_pool(pool, start, now, max_pages)
        for tx, row in fresh.items():
            if tx not in rows or pool == PRIMARY:
                rows[tx] = row
    since = max(cutoff, min(start, previous.get("since", start)))
    return {"rows": sorted(rows.values(), key=lambda r: (r["time"], int(r["lt"]), r["tx"]), reverse=True),
            "since": since, "asOf": now}


def rates():
    data = fetch("/coins/the-open-network/market_chart?vs_currency=usd&days=365",
                 api="https://api.coingecko.com/api/v3")
    # CoinGecko returns daily closes at UTC boundaries and a final intraday quote.
    prices = [[int(ms) // 1000, float(usd)] for ms, usd in data["prices"]]
    if len(prices) < 2 or any(not 0 < price < 1000 for _, price in prices):
        raise ValueError("Invalid TON/USD history")
    return sorted(prices)
