import os
import json
import datetime
import pytz
import subprocess
import pandas as pd
import asyncio
from jinja2 import Environment, FileSystemLoader
from ib_async import Stock, ExecutionFilter, util

TAKE_PROFIT_PCT = 0.10
STOP_LOSS_PCT = 0.10

def get_meta(symbol, meta_data):
    return meta_data.get(symbol, {'name': symbol, 'sector': 'Unknown'})

def to_yf_symbol(symbol, currency):
    if currency == 'AUD':
        return f"{symbol}.AX"
    return symbol.replace(' ', '-')

def fetch_aud_per_usd():
    """Returns how many AUD 1 USD buys (e.g., ~1.54). Falls back to 1.54 offline."""
    try:
        import yfinance as yf
        hist = yf.Ticker("AUDUSD=X").history(period="5d")
        if hist is not None and not hist.empty:
            rate = float(hist['Close'].iloc[-1])
            if rate > 0:
                return 1.0 / rate
    except Exception:
        pass
    return 1.54

def resolve_exit_from_yfinance(symbol, currency, avg_cost, start_date_str, end_date_str, fallback_price):
    """
    Checks daily High/Low between start_date and end_date to determine if
    +10% TP or -10% SL was hit, or returns market close on end_date.
    """
    try:
        import yfinance as yf
        yf_sym = to_yf_symbol(symbol, currency)
        start_dt = datetime.datetime.strptime(start_date_str[:10], '%Y-%m-%d').date()
        end_dt = datetime.datetime.strptime(end_date_str[:10], '%Y-%m-%d').date() + datetime.timedelta(days=2)
        df = yf.download(yf_sym, start=start_dt.isoformat(), end=end_dt.isoformat(), progress=False, auto_adjust=False)
        if df is None or df.empty:
            return fallback_price, 'Last Seen'
        if isinstance(df.columns, pd.MultiIndex):
            df.columns = df.columns.get_level_values(0)

        tp_price = avg_cost * (1.0 + TAKE_PROFIT_PCT)
        sl_price = avg_cost * (1.0 - STOP_LOSS_PCT)

        for _, row in df.iterrows():
            hi = float(row['High'])
            lo = float(row['Low'])
            if hi >= tp_price and lo <= sl_price:
                # Conservative: assume SL if both hit on same daily bar
                return round(sl_price, 2), 'SL (-10%)'
            if hi >= tp_price:
                return round(tp_price, 2), 'TP (+10%)'
            if lo <= sl_price:
                return round(sl_price, 2), 'SL (-10%)'

        close_price = float(df['Close'].iloc[-1])
        if close_price > 0:
            return round(close_price, 2), 'Market Close'
    except Exception as e:
        print(f"yfinance lookup failed for {symbol}: {e}")
    return fallback_price, 'Last Seen'

def compute_summary(ledger, aud_per_usd):
    """Computes Day-1 absolute & percentage P&L across all bot positions (Open + Closed)."""
    def agg(items, use_fx=False):
        cost = 0.0
        pnl = 0.0
        for it in items:
            mult = aud_per_usd if (use_fx and it['currency'] == 'USD') else 1.0
            cost += it['cost_basis'] * mult
            pnl += it['pnl_abs'] * mult
        pct = (pnl / cost * 100.0) if cost > 0 else 0.0
        return {'cost': round(cost, 2), 'pnl': round(pnl, 2), 'pct': round(pct, 2), 'count': len(items)}

    open_items = [x for x in ledger if x['status'] == 'OPEN']
    closed_items = [x for x in ledger if x['status'] == 'CLOSED']
    wins = sum(1 for x in closed_items if x['pnl_abs'] > 0)
    losses = sum(1 for x in closed_items if x['pnl_abs'] < 0)
    win_rate = round((wins / len(closed_items) * 100.0), 1) if closed_items else 0.0

    start_date = min((x['entry_date'][:10] for x in ledger), default='N/A')

    return {
        'start_date': start_date,
        'aud_per_usd': round(aud_per_usd, 4),
        'total_aud_equiv': agg(ledger, use_fx=True),
        'open_aud_equiv': agg(open_items, use_fx=True),
        'closed_aud_equiv': agg(closed_items, use_fx=True),
        'usd_total': agg([x for x in ledger if x['currency'] == 'USD']),
        'aud_total': agg([x for x in ledger if x['currency'] == 'AUD']),
        'usd_open': agg([x for x in open_items if x['currency'] == 'USD']),
        'aud_open': agg([x for x in open_items if x['currency'] == 'AUD']),
        'usd_closed': agg([x for x in closed_items if x['currency'] == 'USD']),
        'aud_closed': agg([x for x in closed_items if x['currency'] == 'AUD']),
        'wins': wins,
        'losses': losses,
        'win_rate': win_rate,
    }

def update_ledger(dir_path, positions, history, now_str, executions_by_sym, positions_ok, meta_data):
    ledger_path = os.path.join(dir_path, 'bot_ledger.json')
    ledger = []
    if os.path.exists(ledger_path):
        try:
            with open(ledger_path, 'r', encoding='utf-8') as f:
                ledger = json.load(f)
        except Exception as e:
            print(f"Error loading bot_ledger.json: {e}")

    # Resolve any pending_check historical entries once via yfinance
    for entry in ledger:
        if entry.get('status') == 'CLOSED' and entry.get('exit_source') == 'pending_check':
            fallback = entry.get('exit_price') or entry['avg_cost']
            exit_px, src = resolve_exit_from_yfinance(
                entry['symbol'], entry['currency'], entry['avg_cost'],
                entry.get('last_seen', entry['entry_date']),
                entry.get('exit_date') or now_str,
                fallback
            )
            entry['exit_price'] = round(exit_px, 4)
            entry['exit_source'] = src
            entry['pnl_abs'] = round((exit_px - entry['avg_cost']) * entry['quantity'], 2)
            entry['pnl_pct'] = round(((exit_px - entry['avg_cost']) / entry['avg_cost']) * 100.0, 2) if entry['avg_cost'] > 0 else 0.0

    current_by_sym = {p['symbol']: p for p in positions}

    # Update existing OPEN entries or mark CLOSED if gone from IBKR
    open_syms_in_ledger = set()
    for entry in ledger:
        if entry.get('status') != 'OPEN':
            continue
        sym = entry['symbol']
        if sym in current_by_sym:
            open_syms_in_ledger.add(sym)
            p = current_by_sym[sym]
            qty = float(p['quantity'])
            avg = float(p['avg_cost'])
            mkt = float(p['market_price']) if p['market_price'] > 0 else avg
            entry['quantity'] = qty
            entry['avg_cost'] = round(avg, 4)
            entry['cost_basis'] = round(qty * avg, 2)
            entry['last_seen'] = now_str
            entry['current_price'] = round(mkt, 4)
            entry['pnl_abs'] = round((mkt - avg) * qty, 2)
            entry['pnl_pct'] = round(((mkt - avg) / avg) * 100.0, 2) if avg > 0 else 0.0
        elif positions_ok:
            # Position was closed since last report
            qty = float(entry['quantity'])
            avg = float(entry['avg_cost'])
            exit_px = entry.get('current_price') or avg
            exit_dt = now_str
            exit_src = 'Last Seen'

            # 1. Check IBKR recent SLD executions
            sld_fills = executions_by_sym.get(sym, [])
            if sld_fills:
                tot_shares = sum(f['shares'] for f in sld_fills)
                if tot_shares > 0:
                    exit_px = sum(f['shares'] * f['price'] for f in sld_fills) / tot_shares
                    exit_dt = sld_fills[-1]['time']
                    exit_src = 'IBKR Fill'
            else:
                # 2. Check yfinance for TP/SL or close
                exit_px, exit_src = resolve_exit_from_yfinance(
                    sym, entry['currency'], avg,
                    entry.get('last_seen', entry['entry_date']),
                    now_str, exit_px
                )

            entry['status'] = 'CLOSED'
            entry['exit_date'] = exit_dt
            entry['exit_price'] = round(exit_px, 4)
            entry['current_price'] = None
            entry['exit_source'] = exit_src
            entry['pnl_abs'] = round((exit_px - avg) * qty, 2)
            entry['pnl_pct'] = round(((exit_px - avg) / avg) * 100.0, 2) if avg > 0 else 0.0

    # Add newly opened bot positions
    for sym, p in current_by_sym.items():
        if sym not in open_syms_in_ledger:
            qty = float(p['quantity'])
            avg = float(p['avg_cost'])
            mkt = float(p['market_price']) if p['market_price'] > 0 else avg
            entry_dt = p['rationale']['date'] if p.get('rationale') else now_str
            ledger.append({
                'id': f"{sym}_{entry_dt[:10]}_{len(ledger) + 1}",
                'symbol': sym,
                'currency': p['currency'],
                'status': 'OPEN',
                'quantity': qty,
                'avg_cost': round(avg, 4),
                'cost_basis': round(qty * avg, 2),
                'entry_date': entry_dt,
                'last_seen': now_str,
                'exit_date': None,
                'exit_price': None,
                'current_price': round(mkt, 4),
                'pnl_abs': round((mkt - avg) * qty, 2),
                'pnl_pct': round(((mkt - avg) / avg) * 100.0, 2) if avg > 0 else 0.0,
                'exit_source': None
            })

    with open(ledger_path, 'w', encoding='utf-8') as f:
        json.dump(ledger, f, indent=4)

    # Enrich copy for template display
    enriched = []
    for entry in ledger:
        item = dict(entry)
        cm = get_meta(item['symbol'], meta_data)
        item['name'] = cm.get('name', item['symbol'])
        item['sector'] = cm.get('sector', 'Unknown')
        enriched.append(item)

    return enriched

async def generate_and_push_report(ib):
    print("Starting generation...")
    DIR = os.path.dirname(os.path.abspath(__file__))
    now_str = datetime.datetime.now(pytz.timezone('Australia/Sydney')).strftime('%Y-%m-%d %H:%M:%S')
    
    print("1. Load Metadata")
    meta_data = {}
    try:
        with open(os.path.join(DIR, 'company_meta.json'), 'r', encoding='utf-8') as f:
            meta_data = json.load(f)
    except:
        pass
        
    print("2. Load History")
    history = []
    trades_path = os.path.join(DIR, 'trades.json')
    if os.path.exists(trades_path):
        try:
            with open(trades_path, 'r', encoding='utf-8') as f:
                history = json.load(f)
                for t in history:
                    cm = get_meta(t['symbol'], meta_data)
                    t['name'] = cm.get('name', t['symbol'])
                    t['sector'] = cm.get('sector', 'Unknown')
        except Exception as e:
            print(f"Error loading trades.json: {e}")

    print("3. PnL")
    accounts = ib.managedAccounts()
    account = accounts[0] if accounts else ''
    pnl = ib.reqPnL(account, '')
    await asyncio.sleep(2)
    unrealized_pnl = getattr(pnl, 'unrealizedPnL', 0.0)
    realized_pnl = getattr(pnl, 'realizedPnL', 0.0)
    if unrealized_pnl is None or pd.isna(unrealized_pnl): unrealized_pnl = 0.0
    if realized_pnl is None or pd.isna(realized_pnl): realized_pnl = 0.0
    ib.cancelPnL(account, '')

    # Fetch recent SLD executions for exact closed fill prices
    executions_by_sym = {}
    try:
        execs = await asyncio.wait_for(ib.reqExecutionsAsync(ExecutionFilter()), timeout=5.0)
        for ex in execs:
            if ex.execution.side == 'SLD':
                sym = ex.contract.symbol
                executions_by_sym.setdefault(sym, []).append({
                    'shares': float(ex.execution.shares),
                    'price': float(ex.execution.price),
                    'time': str(ex.execution.time)[:19]
                })
    except Exception as e:
        print(f"Could not fetch executions: {e}")

    print("4. Positions")
    positions = []
    raw_positions = ib.positions()
    positions_ok = bool(accounts)

    # Also recognize any symbol already tracked OPEN in bot_ledger.json even if trades.json rotated earlier
    ledger_open_syms = set()
    ledger_path = os.path.join(DIR, 'bot_ledger.json')
    if os.path.exists(ledger_path):
        try:
            with open(ledger_path, 'r', encoding='utf-8') as f:
                for row in json.load(f):
                    if row.get('status') == 'OPEN':
                        ledger_open_syms.add(row['symbol'])
        except Exception:
            pass

    for pos in raw_positions:
        print(f"Processing position: {pos.contract.symbol}")
        try:
            symbol = pos.contract.symbol
            qty = pos.position
            if qty == 0:
                continue
            cm = get_meta(symbol, meta_data)
            name = cm.get('name', symbol)
            sector = cm.get('sector', 'Unknown')
            currency = pos.contract.currency
            avg_cost = pos.avgCost
            
            rationale = None
            for trade in reversed(history):
                if trade['symbol'] == symbol:
                    rationale = trade
                    break
                    
            if not rationale and symbol not in ledger_open_syms:
                print(f"Skipping {symbol} (no rationale)")
                continue

            contract = pos.contract
            try:
                await asyncio.wait_for(ib.qualifyContractsAsync(contract), timeout=5.0)
            except Exception as e:
                print(f"Qualify timeout: {e}")
                pass
            
            ib.reqMarketDataType(3) 
            ticker = ib.reqMktData(contract, snapshot=True)
            for _ in range(50):
                await asyncio.sleep(0.1)
                if (not pd.isna(ticker.last) and ticker.last > 0) or (not pd.isna(ticker.bid) and ticker.bid > 0) or (not pd.isna(ticker.close) and ticker.close > 0):
                    break
                    
            price = ticker.last if (not pd.isna(ticker.last) and ticker.last > 0) else 0.0
            if price <= 0 or pd.isna(price):
                if not pd.isna(ticker.bid) and not pd.isna(ticker.ask) and ticker.bid > 0 and ticker.ask > 0:
                    price = (ticker.bid + ticker.ask) / 2
                elif not pd.isna(ticker.close) and ticker.close > 0:
                    price = ticker.close
                else:
                    price = 0.0
                    
            print(f"Fetching historical data for {symbol}...")
            try:
                bars = await asyncio.wait_for(ib.reqHistoricalDataAsync(
                    contract, endDateTime='', durationStr='60 D', barSizeSetting='1 day',
                    whatToShow='TRADES', useRTH=False, formatDate=1
                ), timeout=15.0)
            except asyncio.TimeoutError:
                print(f"Timeout getting historical data for {symbol} chart")
                bars = []
            
            if bars:
                df = util.df(bars)
                df['date'] = df['date'].astype(str)
            else:
                df = pd.DataFrame()
                try:
                    import yfinance as yf
                    yf_sym = to_yf_symbol(symbol, currency)
                    yf_df = yf.download(yf_sym, period="3mo", progress=False, auto_adjust=False)
                    if yf_df is not None and not yf_df.empty:
                        if isinstance(yf_df.columns, pd.MultiIndex):
                            yf_df.columns = yf_df.columns.get_level_values(0)
                        yf_df = yf_df.dropna(subset=['Open', 'High', 'Low', 'Close'])
                        df = pd.DataFrame({
                            'date': yf_df.index.strftime('%Y-%m-%d'),
                            'open': yf_df['Open'].astype(float).tolist(),
                            'high': yf_df['High'].astype(float).tolist(),
                            'low': yf_df['Low'].astype(float).tolist(),
                            'close': yf_df['Close'].astype(float).tolist(),
                        })
                except Exception as yf_err:
                    print(f"yfinance chart fallback failed for {symbol}: {yf_err}")

            chart_json = "{}"
            if not df.empty:
                df['SMA_50'] = df['close'].rolling(window=50).mean()

                # Fallback to latest daily close if live snapshot failed outside RTH or timed out
                if price <= 0:
                    last_bar_close = float(df['close'].iloc[-1])
                    if last_bar_close > 0:
                        price = last_bar_close
                
                trace_candle = {
                    'x': df['date'].astype(str).tolist(),
                    'open': df['open'].tolist(), 'high': df['high'].tolist(),
                    'low': df['low'].tolist(), 'close': df['close'].tolist(),
                    'type': 'candlestick', 'name': symbol
                }
                trace_sma = {
                    'x': df['date'].astype(str).tolist(),
                    'y': df['SMA_50'].tolist(),
                    'type': 'scatter', 'mode': 'lines',
                    'name': '50 SMA', 'line': {'color': 'blue'}
                }
                layout = {
                    'paper_bgcolor': 'rgba(0,0,0,0)', 'plot_bgcolor': 'rgba(0,0,0,0)',
                    'margin': {'l': 30, 'r': 30, 'b': 30, 't': 10},
                    'xaxis': {'rangeslider': {'visible': False}, 'gridcolor': '#334155'},
                    'yaxis': {'gridcolor': '#334155'}, 'font': {'color': '#94a3b8'}
                }
                chart_json = json.dumps({'data': [trace_candle, trace_sma], 'layout': layout})

            if price <= 0:
                price = avg_cost

            cost_basis = avg_cost * qty
            pos_unrealized = (price - avg_cost) * qty
            pos_pnl_pct = ((price - avg_cost) / avg_cost * 100.0) if avg_cost > 0 else 0.0

            positions.append({
                'symbol': symbol,
                'name': name,
                'sector': sector,
                'currency': currency,
                'quantity': qty,
                'avg_cost': avg_cost,
                'cost_basis': cost_basis,
                'market_price': price,
                'unrealized_pnl': pos_unrealized,
                'pnl_pct': pos_pnl_pct,
                'rationale': rationale,
                'chart_json': chart_json
            })
        except Exception as e:
            print(f"Error processing position {pos.contract.symbol}: {e}")
            continue
        
    print("4b. Update Day-1 Ledger & Summary")
    ledger = update_ledger(DIR, positions, history, now_str, executions_by_sym, positions_ok, meta_data)
    aud_per_usd = fetch_aud_per_usd()
    day1_summary = compute_summary(ledger, aud_per_usd)
    bot_unrealized_pnl = day1_summary['open_aud_equiv']['pnl']
    
    print("5. Render")
    env = Environment(loader=FileSystemLoader(DIR))
    template = env.get_template('template.html')
    
    html_out = template.render(
        last_updated=f"{now_str} AEST",
        unrealized_pnl=bot_unrealized_pnl,
        realized_pnl=realized_pnl,
        positions=positions,
        history=history,
        ledger=ledger,
        day1_summary=day1_summary
    )
    
    index_path = os.path.join(DIR, 'index.html')
    with open(index_path, 'w', encoding='utf-8') as f:
        f.write(html_out)
        
    print("Generated index.html successfully.")
    
    try:
        subprocess.run(['git', 'add', '.'], check=True)
        subprocess.run(['git', 'commit', '-m', f"Auto-update report"], check=True)
        subprocess.run(['git', 'push'], check=True)
        print("Pushed to GitHub Pages successfully.")
    except Exception as e:
        print(f"Failed to push to GitHub: {e}")

if __name__ == '__main__':
    from ib_async import IB
    ib = IB()
    import random
    try:
        ib.connect('127.0.0.1', 7497, clientId=random.randint(2000, 9000))
        asyncio.run(generate_and_push_report(ib))
    finally:
        ib.disconnect()
