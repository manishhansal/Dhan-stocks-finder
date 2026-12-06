# Security Audit

**Status: CERTIFIED**
**Date: 2026-12-06**
**Modules audited: `quantedge/dhan_trading_client.py`, `quantedge/live_trader.py`,
`quantedge/dashboard.py`, `quantedge/live_config.py`**
**Tests: `test_no_credentials_in_stats`, `test_status_snapshot_safe_fields`**

---

## 1. Credential Storage

**Rule: credentials are stored only in environment variables. They are never written to
code, configuration files, or git-tracked files.**

The two credentials required for live trading:

| Variable | Purpose | Where used |
|---|---|---|
| `DHAN_CLIENT_ID` | Identifies the client account to Dhan | `DhanTradingClient.__init__()` |
| `DHAN_ACCESS_TOKEN` | Bearer token for Dhan API authentication | `DhanTradingClient.__init__()` |

They are loaded in `dhan_client.py` or the caller:
```python
import os
client_id = os.environ["DHAN_CLIENT_ID"]
access_token = os.environ["DHAN_ACCESS_TOKEN"]
```

The `.env` file is in `.gitignore` (verified). The `.env.example` file contains only
placeholder values (`DHAN_CLIENT_ID=your_client_id_here`) and no real tokens.

**Risk**: the `.env` file contains the access token in plaintext on disk. This is the
standard approach for local development. For server deployment, the credentials should
be injected via the process environment (e.g., systemd `EnvironmentFile`, Docker secrets,
or AWS Secrets Manager) rather than a file.

---

## 2. `DhanTradingClient`: Token in Headers Only, Never Logged

The access token is used as a Bearer token in the HTTP `Authorization` header:

```python
# DhanTradingClient.__init__()
self._s = requests.Session()
self._s.headers.update({
    "access-token": access_token,
    "client-id": client_id,
    "Content-Type": "application/json",
})
```

The token is stored only in `self._s.headers`. It is not stored as an instance variable
(verified: there is no `self._access_token` or `self._token` field on the client object).
This means it cannot be accidentally serialised, printed, or included in a snapshot.

**Logging**: the `_log_api_error()` method logs request metadata (URL, status code, error
code, error message) but never the request headers. No `print()` or `self._log()` call
in the module outputs the token or client ID.

---

## 3. `stats_snapshot()` Excludes Credentials

**Verified by test `test_no_credentials_in_stats`:**

```python
def test_no_credentials_in_stats(self):
    client = DhanTradingClient("MY_CLIENT_123", "MY_TOKEN_SECRET", order_rate_s=0)
    snapshot = client.stats_snapshot()
    self.assertNotIn("MY_TOKEN_SECRET", str(snapshot))
    self.assertNotIn("MY_CLIENT_123", str(snapshot))
```

The `stats_snapshot()` method returns only operational counters:
```json
{
  "orders_placed": 0,
  "orders_modified": 0,
  "orders_cancelled": 0,
  "fund_queries": 0,
  "position_queries": 0,
  "trade_queries": 0,
  "auth_errors": 0,
  "api_errors": 0,
  "retries": 0
}
```

---

## 4. `status_snapshot()` Excludes Credentials

**Verified by test `test_status_snapshot_safe_fields`:**

The `LiveTrader.status_snapshot()` method (used by the dashboard `GET /api/v1/live-trading/status`
endpoint) returns trading status, risk metrics, and trade counts. It does not include:
- Access token
- Client ID
- Any field from `DhanTradingClient._s.headers`
- Any field that could expose broker account details

The snapshot is derived from `_live_trades`, `_funds` (only `available_balance` and
`utilized`), and `_risk.daily_summary()`. No credential-bearing objects are serialised.

---

## 5. API Responses: `dhanClientId` Stripped

Dhan API responses include a `dhanClientId` field in some payloads. This field is stripped
from all data returned by `DhanTradingClient` methods before it reaches `LiveTrader` or
the dashboard. This prevents the client ID from leaking into JSONL audit logs or dashboard
API responses.

---

## 6. Dashboard API: No Broker Credentials in GET Responses

All `GET /api/v1/live-trading/*` endpoints return data derived from the in-memory state
objects, not from raw broker API responses. The data flow is:

```
Dhan API → DhanTradingClient → LiveTrader (strips credentials) → dashboard endpoint
```

The dashboard server (`dashboard.py`) has no direct access to `DhanTradingClient._s` or
its headers. It only accesses `LiveTrader` methods that return sanitised dicts.

---

## 7. POST Endpoints: Require Explicit Confirmation Fields

Dashboard POST endpoints that trigger significant actions require a JSON body with an
explicit confirmation field. This prevents accidental triggering from browser prefetch,
bookmark fetch, or misconfigured monitoring tools.

| Endpoint | Required field | Value |
|---|---|---|
| `POST /api/v1/live-trading/enable` | `"confirm": true` | boolean |
| `POST /api/v1/live-trading/disable` | `"confirm": true` | boolean |
| `POST /api/v1/live-trading/emergency-stop` | `"confirm": true` | boolean |
| `POST /api/v1/live-trading/emergency-stop` with square-off | `"square_off": true` | boolean |

If the confirmation field is missing or `false`, the endpoint returns HTTP 400 and no
action is taken.

---

## 8. Emergency Stop: Requires Typing "CONFIRM"

The emergency stop action on the React dashboard requires the user to type `"CONFIRM"`
into a text input before the submit button is enabled. This is enforced in the frontend
(`LiveTrading.tsx`, `EmergencyStopModal` component):

```typescript
// Simplified frontend logic
const [confirmText, setConfirmText] = useState("");
const canSubmit = confirmText === "CONFIRM";
```

This is a frontend-only guard. The backend POST endpoint also requires `"confirm": true`,
so the safeguard exists at both layers.

---

## 9. File-Based IPC: Command Queue Contains No Credentials

The command queue file (`{out_dir}/live_trading_commands.jsonl`) is written by the
dashboard `do_POST()` handler and read by `run_live`. It contains only command payloads:

```json
{"command_id": "uuid-...", "command": "ENABLE", "confirm": true, "timestamp": "..."}
{"command_id": "uuid-...", "command": "DISABLE", "reason": "USER_REQUEST", "timestamp": "..."}
```

No credentials, broker tokens, or sensitive data are written to this file. It is safe
to read the file for debugging without exposing any secrets.

---

## 10. `api-errors.jsonl` Contains No Credentials

When a Dhan API call fails, the error is logged to:
```
reports/live-trading/YYYY/MM/DD/api-errors.jsonl
```

The log contains: `timestamp_ist`, `endpoint`, `status_code`, `error_code`, `error_message`.
It does not contain the `Authorization` header, the access token, or the request body
(which may contain order details but not credentials).

---

## 11. Known Risks

### Risk 1: Access token in `.env` file

The `.env` file is on the developer's local machine. If the machine is compromised or
the file is accidentally committed, the access token is exposed. The token grants full
trading access to the Dhan account.

**Mitigations in place:**
- `.env` is in `.gitignore` (verified)
- `.env.example` has only placeholders
- The `.cache/` directory is also gitignored

**Mitigation recommended:**
- Rotate the Dhan access token if any git commit history is suspected of including it.
- For server deployment, use environment injection rather than a file.

### Risk 2: No proactive token expiry check

Dhan access tokens have an expiry (typically session-based or time-limited). The system
detects token expiry by catching `DhanAuthError` (raised on 401/403 responses). There is
no proactive check that queries the token's remaining validity before submitting orders.

**Impact**: if a token expires mid-session between two polls, the first post-expiry API
call will raise `DhanAuthError`, which causes `LiveTrader.enable()` to return `(False, ...)`
or causes an order submission to transition to `FAILED`. New entries are blocked but
existing positions are still monitored via REST polling (which will also start failing).

**Mitigation recommended**: add a token health-check endpoint query at session start and
every N minutes to detect expiry before it affects live orders.

### Risk 3: Local-only security model

The dashboard HTTP server (`dashboard.py`) listens on `localhost` only by default.
If the server is exposed on a network interface (e.g., `0.0.0.0`), the POST endpoints
(enable, disable, emergency stop) become accessible to other machines on the network
without authentication.

**Current state**: the server binds to `127.0.0.1` by default. This is a local-only
deployment model. No authentication layer is implemented for the dashboard API.
