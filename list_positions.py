# -*- coding: utf-8 -*-
#!/usr/bin/env python3
"""
Live Schwab positions viewer with weighted impact.

Adds an "Impact%" column = (P/L$ / account total market value) * 100,
i.e., the position's contribution to the account's overall return in percentage points.
This naturally combines position size (Port %) and performance (P/L%) and updates as prices change.

Controls: 'p' = pause, 'r' = resume, 'q' = quit
Refresh: every 1 second
Sort:    by P/L% (desc) each refresh
"""

import os
import sys
import time
import math
import json
import signal
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv
from tabulate import tabulate
from colorama import init as colorama_init, Fore, Style

from schwab.auth import easy_client
from schwab.client import Client

# ---------- Helpers ----------

def clear_screen() -> None:
    os.system("cls" if os.name == "nt" else "clear")


def mask_acct(acct: str) -> str:
    s = str(acct)
    return "****" + s[-4:] if len(s) >= 4 else s


def _as_list(maybe):
    if isinstance(maybe, list):
        return maybe
    if isinstance(maybe, dict):
        if "accounts" in maybe and isinstance(maybe["accounts"], list):
            return maybe["accounts"]
        return [maybe]
    return []


def collect_positions(accounts_json):
    """Return dict: {account_id: [ {symbol, qty, avgPx}, ... ] }"""
    grouped = {}
    for acct in _as_list(accounts_json):
        node = acct.get("securitiesAccount", acct) or {}
        acct_id = (
            node.get("accountId")
            or node.get("accountNumber")
            or acct.get("accountId")
            or acct.get("accountNumber")
            or "N/A"
        )
        rows = []
        for p in (node.get("positions") or []):
            instr = p.get("instrument", {}) or {}
            symbol = (
                instr.get("symbol")
                or instr.get("underlyingSymbol")
                or instr.get("description")
                or "UNKNOWN"
            )

            # Quantity (long minus short; shorts negative)
            qty = p.get("longQuantity")
            if qty is None and "shortQuantity" in p:
                try:
                    qty = -(float(p.get("shortQuantity") or 0.0))
                except Exception:
                    qty = None
            try:
                qty = float(qty) if qty is not None else None
            except Exception:
                qty = None

            avg_price = p.get("averagePrice") or p.get("avgPrice")
            try:
                avg_price = float(avg_price) if avg_price is not None else None
            except Exception:
                avg_price = None

            # Skip zero-qty or missing symbol
            if not symbol or qty in (None, 0.0):
                continue

            rows.append({"symbol": str(symbol), "qty": qty, "avgPx": avg_price})
        if rows:
            grouped[str(acct_id)] = rows
    return grouped


def best_quote_price(q: dict) -> float | None:
    """Choose a reasonable real-time price from a quote dict."""
    if not isinstance(q, dict):
        return None
    for key in ("lastPrice", "mark", "regularMarketLastPrice", "closePrice", "bidPrice", "askPrice"):
        v = q.get(key)
        if isinstance(v, (int, float)):
            return float(v)
    return None


def colorize_num(x: float | None, pos_good=True) -> str:
    if x is None or (isinstance(x, float) and (math.isnan(x) or math.isinf(x))):
        return "-"
    s = f"{x:.2f}"
    if x > 0:
        return (Fore.GREEN if pos_good else Fore.RED) + s + Style.RESET_ALL
    if x < 0:
        return (Fore.RED if pos_good else Fore.GREEN) + s + Style.RESET_ALL
    return s


def format_pct(x: float | None) -> str:
    if x is None or (isinstance(x, float) and (math.isnan(x) or math.isinf(x))):
        return "-"
    return f"{x:.2f}%"


def format_qty(qty: float | None) -> str:
    if qty is None:
        return "-"
    # show up to 4 decimals, trim trailing zeros
    s = f"{qty:.4f}"
    while s.find(".") != -1 and (s.endswith("0") or s.endswith(".")):
        s = s[:-1]
    return s


def portfolio_tables(client: Client, grouped_positions: dict[str, list[dict]]):
    """Generator yielding (account_id, account_total_mv, rows, totals).

    rows: list of dicts with formatted strings for tabulate.
    totals: dict for TOTAL row with portfolio sums.
    """
    for acct_id, rows_in in grouped_positions.items():
        symbols = [r["symbol"] for r in rows_in]
        # Get quotes in one call
        quotes_resp = client.get_quotes(symbols)
        quotes_resp.raise_for_status()
        quotes = quotes_resp.json() or {}

        # Compute per-position metrics
        calc_rows = []
        total_mv = 0.0
        total_pl_d = 0.0
        total_cost = 0.0

        # first pass: compute price & mv
        for r in rows_in:
            sym = r["symbol"]
            qty = r["qty"]
            avg = r["avgPx"]
            q = quotes.get(sym) or {}
            px = best_quote_price(q)
            mv = (px * qty) if (px is not None and qty is not None) else None

            if mv is not None:
                total_mv += mv

            # prelim PL$
            pl_d = None
            cost = None
            if px is not None and avg not in (None, 0) and qty not in (None, 0):
                pl_d = (px - avg) * qty  # works for long(+)/short(-)
                cost = abs(avg * qty)
                total_pl_d += pl_d
                total_cost += cost if cost is not None else 0.0

            calc_rows.append({
                "symbol": sym,
                "qty": qty,
                "avgPx": avg,
                "price": px,
                "mktVal": mv,
                "pl_d": pl_d,
                "pl_pct": (pl_d / cost * 100.0) if (pl_d is not None and cost not in (None, 0)) else None,
                # impact will be filled after total_mv known
            })

        # avoid divide-by-zero
        total_mv = float(total_mv)
        if total_mv <= 0:
            total_mv = 0.0

        # second pass: fill Port% and Impact%
        for r in calc_rows:
            mv = r["mktVal"]
            pl_d = r["pl_d"]
            port_pct = (mv / total_mv * 100.0) if (mv is not None and total_mv > 0) else None
            impact_pct = (pl_d / total_mv * 100.0) if (pl_d is not None and total_mv > 0) else None
            r["port_pct"] = port_pct
            r["impact_pct"] = impact_pct

        # sort by P/L% desc (treat None as very low)
        calc_rows.sort(key=lambda rr: (rr["pl_pct"] is not None, rr["pl_pct"] if rr["pl_pct"] is not None else -1e18), reverse=True)

        # Build printable rows with colors and desired column order
        printable = []
        for rr in calc_rows:
            printable.append({
                "symbol": rr["symbol"],
                "qty": format_qty(rr["qty"]),
                "Port %": format_pct(rr["port_pct"]),
                "avgPx": f"{rr['avgPx']:.2f}" if isinstance(rr["avgPx"], (int, float)) else "-",
                "price": f"{rr['price']:.2f}" if isinstance(rr["price"], (int, float)) else "-",
                "mktVal": f"{rr['mktVal']:.2f}" if isinstance(rr["mktVal"], (int, float)) else "-",
                "P/L$": colorize_num(rr["pl_d"]),
                "P/L%": colorize_num(rr["pl_pct"]),
                "Impact%": colorize_num(rr["impact_pct"]),
            })

        totals = {
            "symbol": "TOTAL",
            "qty": "",
            "Port %": "",
            "avgPx": "",
            "price": "",
            "mktVal": f"{total_mv:.2f}",
            "P/L$": colorize_num(total_pl_d),
            # "true" portfolio P/L% (weighted by cost basis)
            "P/L%": colorize_num((total_pl_d / total_cost * 100.0) if total_cost > 0 else None),
            "Impact%": colorize_num((total_pl_d / total_mv * 100.0) if total_mv > 0 else None),
        }

        yield acct_id, total_mv, printable, totals


def main():
    colorama_init(autoreset=True)
    load_dotenv()

    app_key = os.environ.get("SCHWAB_APP_KEY")
    app_secret = os.environ.get("SCHWAB_APP_SECRET")
    callback_url = os.environ.get("SCHWAB_CALLBACK_URL", "https://127.0.0.1:8182")
    token_file = os.environ.get("SCHWAB_TOKEN_FILE", "./schwab_token.json")

    # Basic checks
    if not app_key or not app_secret:
        print("ERROR: Missing SCHWAB_APP_KEY and/or SCHWAB_APP_SECRET in .env")
        return 2

    u = urlparse(callback_url)
    if u.scheme != "https" or not u.netloc or ":" not in u.netloc:
        print("ERROR: SCHWAB_CALLBACK_URL must be https with explicit port, e.g. https://127.0.0.1:8182")
        return 2

    Path(token_file).parent.mkdir(parents=True, exist_ok=True)

    client = easy_client(
        api_key=app_key,
        app_secret=app_secret,
        callback_url=callback_url,
        token_path=token_file,
    )

    # Keyboard controls
    paused = False
    interval = 1.0  # seconds

    # Handle Ctrl+C gracefully
    def _sigint(_sig, _frm):
        print("\nExiting...")
        sys.exit(0)
    signal.signal(signal.SIGINT, _sigint)

    # Pre-fetch positions once per minute (in case holdings change intraday)
    last_positions_at = 0.0
    grouped_positions = {}

    print("Controls: 'p' = pause, 'r' = resume, 'q' = quit")

    if os.name == "nt":
        import msvcrt

        while True:
            # non-blocking keypress
            if msvcrt.kbhit():
                ch = msvcrt.getwch().lower()
                if ch == "q":
                    print("\nQuitting...")
                    break
                elif ch == "p":
                    paused = True
                elif ch == "r":
                    paused = False

            # refresh positions every 60s
            now = time.time()
            if now - last_positions_at > 60 or not grouped_positions:
                try:
                    resp = client.get_accounts(fields=Client.Account.Fields.POSITIONS)
                    resp.raise_for_status()
                    grouped_positions = collect_positions(resp.json())
                    last_positions_at = now
                except Exception as e:
                    clear_screen()
                    print(f"Error fetching positions: {e}")
                    time.sleep(2)
                    continue

            if paused:
                time.sleep(0.1)
                continue

            # Build tables
            try:
                acct_tables = list(portfolio_tables(client, grouped_positions))
            except Exception as e:
                clear_screen()
                print(f"Error building tables: {e}")
                time.sleep(2)
                continue

            total_all_mv = sum(mv for _aid, mv, _rows, _tot in acct_tables)

            # Render
            clear_screen()
            print("Controls: 'p' = pause, 'r' = resume, 'q' = quit")
            print(f"(Portfolio total market value ≈ {total_all_mv:.2f} across all accounts)\n")

            headers = ["symbol", "qty", "Port %", "avgPx", "price", "mktVal", "P/L$", "P/L%", "Impact%"]
            for aid, _mv, rows, totals in acct_tables:
                print(f"Account: {mask_acct(aid)}")
                print(tabulate(rows + [totals], headers=headers, tablefmt="github"))
                print()

            time.sleep(interval)
    else:
        # POSIX (Linux/Mac) variant uses termios for non-blocking input
        import sys as _sys
        import termios, tty, select

        fd = _sys.stdin.fileno()
        old_settings = termios.tcgetattr(fd)
        try:
            tty.setcbreak(fd)
            while True:
                dr, _, _ = select.select([_sys.stdin], [], [], 0)
                if dr:
                    ch = _sys.stdin.read(1).lower()
                    if ch == "q":
                        print("\nQuitting...")
                        break
                    elif ch == "p":
                        paused = True
                    elif ch == "r":
                        paused = False

                # refresh positions every 60s
                now = time.time()
                if now - last_positions_at > 60 or not grouped_positions:
                    try:
                        resp = client.get_accounts(fields=Client.Account.Fields.POSITIONS)
                        resp.raise_for_status()
                        grouped_positions = collect_positions(resp.json())
                        last_positions_at = now
                    except Exception as e:
                        clear_screen()
                        print(f"Error fetching positions: {e}")
                        time.sleep(2)
                        continue

                if paused:
                    time.sleep(0.1)
                    continue

                # Build tables
                try:
                    acct_tables = list(portfolio_tables(client, grouped_positions))
                except Exception as e:
                    clear_screen()
                    print(f"Error building tables: {e}")
                    time.sleep(2)
                    continue

                total_all_mv = sum(mv for _aid, mv, _rows, _tot in acct_tables)

                # Render
                clear_screen()
                print("Controls: 'p' = pause, 'r' = resume, 'q' = quit")
                print(f"(Portfolio total market value ≈ {total_all_mv:.2f} across all accounts)\n")

                headers = ["symbol", "qty", "Port %", "avgPx", "price", "mktVal", "P/L$", "P/L%", "Impact%"]
                for aid, _mv, rows, totals in acct_tables:
                    print(f"Account: {mask_acct(aid)}")
                    print(tabulate(rows + [totals], headers=headers, tablefmt="github"))
                    print()

                time.sleep(interval)
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)


if __name__ == "__main__":
    sys.exit(main())
