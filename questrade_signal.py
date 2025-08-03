import json
import time
from pathlib import Path
import requests
from datetime import datetime, timedelta

MANUAL = Path("manual_token.json")
AUTO = Path("auto_token.json")

def load_json(path: Path) -> dict:
    if not path.exists():
        return {}
    return json.loads(path.read_text())

def save_json_atomic(path: Path, data: dict):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2))
    tmp.replace(path)

def get_base_store() -> dict:
    """
    先尝试 auto_token.json（如果可用且未过期会刷新），否则 fallback manual_token.json
    保证返回最新有效的 token store and persist auto_token.json.
    """
    # Load manual as fallback
    manual = load_json(MANUAL)
    if not manual:
        raise RuntimeError(f"{MANUAL} missing or empty. Need initial manual token JSON.")

    # Start from auto if exists, else seed from manual
    store = load_json(AUTO) or manual.copy()
    # Normalize fields
    if "api_server" in store:
        store["api_server"] = store["api_server"].rstrip("/")

    # Determine if we need to refresh access_token
    fetched_at = store.get("fetched_at", 0)
    expires_in = store.get("expires_in", 0)
    now = time.time()
    need_refresh = False
    if "refresh_token" not in store or "access_token" not in store or "api_server" not in store:
        need_refresh = True
    else:
        # refresh if less than 60s left or forced
        if now - fetched_at > (expires_in - 60):
            need_refresh = True

    if need_refresh:
        # Use refresh_token to get new tokens
        try:
            new_store = refresh_with_refresh_token(store.get("refresh_token", manual.get("refresh_token")))
        except Exception as e:
            # if auto failed but manual differs and is fresher, try manual's refresh_token
            if store.get("refresh_token") != manual.get("refresh_token"):
                try:
                    new_store = refresh_with_refresh_token(manual.get("refresh_token"))
                except Exception:
                    raise RuntimeError(f"Refresh failed (auto and manual): {e}")
            else:
                raise RuntimeError(f"Refresh failed: {e}")
        # Merge timestamps
        new_store["fetched_at"] = time.time()
        # Persist as auto_token.json
        save_json_atomic(AUTO, new_store)
        store = new_store

    return {
        "access_token": store["access_token"],
        "refresh_token": store["refresh_token"],
        "api_server": store["api_server"].rstrip("/"),
        "expires_in": store.get("expires_in"),
        "fetched_at": store.get("fetched_at"),
    }

def refresh_with_refresh_token(refresh_token: str) -> dict:
    if not refresh_token:
        raise RuntimeError("No refresh_token available to refresh.")
    url = "https://login.questrade.com/oauth2/token"
    params = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
    }
    resp = requests.get(url, params=params, timeout=10)
    if resp.status_code == 403:
        raise RuntimeError(f"Forbidden (403) when refreshing token: {resp.text}")
    if resp.status_code == 401:
        raise RuntimeError(f"Unauthorized (401) when refreshing token: {resp.text}")
    if resp.status_code != 200:
        raise RuntimeError(f"Unexpected status {resp.status_code} refreshing token: {resp.text}")
    payload = resp.json()
    required = ("access_token", "refresh_token", "api_server", "expires_in")
    if not all(k in payload for k in required):
        raise RuntimeError(f"Incomplete token response: {payload}")
    # Normalize api_server
    payload["api_server"] = payload["api_server"].rstrip("/")
    # Keep token_type if present
    payload["token_type"] = payload.get("token_type", "Bearer")
    return payload

def api_get(path: str, params: dict = None) -> dict:
    """
    Generic GET to Questrade with automatic token handling.
    `path` should be full path after api_server, e.g., "/v1/accounts"
    """
    creds = get_base_store()
    headers = {
        "Authorization": f"Bearer {creds['access_token']}",
        "Accept": "application/json",
        # HTTP/1.1 is default for requests unless server negotiates otherwise
        "Connection": "keep-alive",
    }
    url = f"{creds['api_server']}{path}"
    resp = requests.get(url, headers=headers, params=params, timeout=10)
    if resp.status_code == 401:
        # maybe token expired unexpectedly: force refresh once and retry
        # delete auto to force refresh on next get_base_store call
        if AUTO.exists():
            AUTO.unlink(missing_ok=True)
        creds = get_base_store()
        headers["Authorization"] = f"Bearer {creds['access_token']}"
        resp = requests.get(url, headers=headers, params=params, timeout=10)
    if resp.status_code != 200:
        raise RuntimeError(f"GET {url} failed: {resp.status_code} {resp.text}")
    return resp.json()

# sample wrapper to get accounts
def get_accounts():
    return api_get("/v1/accounts").get("accounts", [])

def search_symbol(prefix: str):
    """搜索符号，返回匹配的 symbol 结构列表。"""
    return api_get("/v1/symbols/search", params={"prefix": prefix}).get("symbols", [])

def get_account_balances(account_number: str):
    """拿某个账户的 balances（/v1/accounts/{id}/balances 也可以单独查）。"""
    return api_get(f"/v1/accounts/{account_number}/balances")

def get_account_positions(account_number: str):
    """拿某个账户的持仓。"""
    return api_get(f"/v1/accounts/{account_number}/positions").get("positions", [])

def get_account_orders(account_number: str):
    """该账户的 orders 列表。"""
    return api_get(f"/v1/accounts/{account_number}/orders").get("orders", [])

def get_order_by_id(account_number: str, order_id: int):
    """某个具体订单详情。"""
    return api_get(f"/v1/accounts/{account_number}/orders/{order_id}")

def get_candles(symbol_id: int, interval="1d", start=None, end=None):
    """
    历史 K 线。interval 例如 '1d', '5min' 等。
    start/end 要是 ISO 格式 datetime，如果不传就是得到默认窗口。
    """
    params = {"interval": interval}
    if start and end:
        params["startTime"] = start.isoformat()
        params["endTime"] = end.isoformat()
    return api_get(f"/v1/markets/candles/{symbol_id}", params=params).get("candles", [])

def get_quote(symbol_id: int):
    """Level 1 quote."""
    return api_get(f"/v1/markets/quotes/{symbol_id}").get("quotes", [])

def get_account_executions(account_number: str):
    """成交（executions）历史。"""
    return api_get(f"/v1/accounts/{account_number}/executions").get("executions", [])

# Example of usage
if __name__ == "__main__":
    try:
        accounts = get_accounts()
        print("Accounts:", accounts)
    except Exception as e:
        print("Error:", e)

    opt = api_get("/v1/symbols/9291/options")
    print("Options for symbol 9291:", opt)