import getpass
import json
import re
import time
import uuid
import warnings
from collections.abc import Callable
from datetime import datetime, timedelta
from functools import cache
from inspect import signature
from typing import Any
from zoneinfo import ZoneInfo

from curl_cffi import requests
from curl_cffi.requests.exceptions import RequestException

from ws_api.exceptions import (
    CurlException,
    LoginFailedException,
    ManualLoginRequired,
    OTPRequiredException,
    UnexpectedException,
    WSApiException,
)
from ws_api.formatters import (
    format_account_description,
    format_activity_description,
)
from ws_api.graphql_queries import GRAPHQL_QUERIES
from ws_api.session import WSAPISession


class WealthsimpleAPIBase:
    OAUTH_BASE_URL = "https://api.production.wealthsimple.com/v1/oauth/v2"
    GRAPHQL_URL = "https://my.wealthsimple.com/graphql"
    GRAPHQL_VERSION = "12"

    def __init__(self, sess: WSAPISession | None = None):
        self.security_market_data_cache_getter = None
        self.security_market_data_cache_setter = None
        self.session = WSAPISession()
        # Cloudflare on my.wealthsimple.com returns 429 / error 1015 unless the
        # TLS fingerprint looks like a browser. curl_cffi Session() without
        # impersonate is blocked; the login-page HTML parser then fails with
        # "Couldn't find app JS URL in login page response body."
        self.http = requests.Session(impersonate="chrome")
        self.start_session(sess)

    user_agent: str | None = None

    @staticmethod
    def set_user_agent(user_agent: str) -> None:
        WealthsimpleAPI.user_agent = user_agent

    @staticmethod
    def uuidv4() -> str:
        return str(uuid.uuid4())

    def send_http_request(
        self,
        url: str,
        method: str = "POST",
        data: dict | None = None,
        headers: dict | None = None,
        return_headers: bool = False,
        return_response: bool = False,
    ) -> Any:
        headers = headers or {}
        if method == "POST":
            headers["Content-Type"] = "application/json"

        if self.session.session_id:
            headers["x-ws-session-id"] = self.session.session_id

        if self.session.access_token and (
            not data or data.get("grant_type") not in ("refresh_token", "client_credentials")
        ) and not any(key.lower() == "authorization" for key in headers):
            headers["Authorization"] = f"Bearer {self.session.access_token}"

        if self.session.wssdi:
            headers["x-ws-device-id"] = self.session.wssdi

        if WealthsimpleAPI.user_agent:
            headers["User-Agent"] = WealthsimpleAPI.user_agent

        try:
            response = self.http.request(
                method=method, url=url, json=data, headers=headers
            )

            if return_response:
                return response

            if return_headers:
                # Combine headers and body as a single string
                response_headers = "\r\n".join(
                    f"{k}: {v}" for k, v in response.headers.items()
                )
                return f"{response_headers}\r\n\r\n{response.text}"

            return response.json()
        except RequestException as e:
            raise CurlException(f"HTTP request failed: {e}")

    def send_get(
        self,
        url: str,
        headers: dict | None = None,
        return_headers: bool = False,
        return_response: bool = False,
    ) -> Any:
        return self.send_http_request(
            url,
            "GET",
            headers=headers,
            return_headers=return_headers,
            return_response=return_response,
        )

    def send_post(
        self,
        url: str,
        data: dict,
        headers: dict | None = None,
        return_headers: bool = False,
        return_response: bool = False,
    ) -> Any:
        return self.send_http_request(
            url,
            "POST",
            data=data,
            headers=headers,
            return_headers=return_headers,
            return_response=return_response,
        )

    def _bootstrap_device_id_and_client(self) -> None:
        """Perform the unauthenticated bootstrap requests to obtain wssdi (device ID)
        and client_id.

        Uses send_http_request (with return_response) so that configured user_agent
        is applied and network errors are consistently wrapped as CurlException.
        Prefers the requests cookie jar (which correctly handles multiple Set-Cookie
        headers) with a narrow fallback to the old parsing logic for unusual
        environments.
        """
        app_js_url = None

        if not self.session.wssdi or not self.session.client_id:
            # Fetch the login page via the wrapper for consistent headers + error handling.
            resp = self.send_get(
                "https://my.wealthsimple.com/app/login", return_response=True
            )

            # Preferred path: cookie jar (handles duplicates, path, domain, etc.)
            if not self.session.wssdi and "wssdi" in resp.cookies:
                self.session.wssdi = resp.cookies["wssdi"]

            # Fallback: parse the raw Set-Cookie header string (last resort).
            if not self.session.wssdi:
                raw_headers = "\r\n".join(f"{k}: {v}" for k, v in resp.headers.items())
                for line in raw_headers.splitlines():
                    if "set-cookie:" in line.lower():
                        match = re.search(r"wssdi=([a-f0-9-]+);", line, re.IGNORECASE)
                        if match:
                            self.session.wssdi = match.group(1)
                            break

            # Locate the main application bundle URL from the HTML.
            if not app_js_url:
                for line in resp.text.splitlines():
                    if "<script" in line.lower():
                        match = re.search(
                            r'<script.*src="(.+/app-[a-f0-9]+\.js)',
                            line,
                            re.IGNORECASE,
                        )
                        if match:
                            app_js_url = match.group(1)
                            break

            if not self.session.wssdi:
                # Ok, we'll just generate one ourselves!
                self.session.wssdi = self.uuidv4()

        if not self.session.client_id:
            if app_js_url:
                # Fetch the JS bundle to extract the production clientId.
                js_resp = self.send_get(
                    app_js_url, return_response=True
                )

                match = re.search(
                    r'"production"[^}]*clientId:"([a-f0-9]+)"',
                    js_resp.text,
                    re.IGNORECASE,
                )
                if match:
                    self.session.client_id = match.group(1)

            if not self.session.client_id:
                warnings.warn("Using hard-coded client_id, because app JS URL could not be loaded. This might cause an authentication failure.")
                self.session.client_id = '4da53ac2b03225bed1550eba8e4611e086c7b905a3855e6ed12ea08c246758fa' # Valid as of 2026-11-16 - update in the future as needed

    def start_session(self, sess: WSAPISession | None = None):
        if sess:
            self.session.access_token = sess.access_token
            self.session.wssdi = sess.wssdi
            self.session.session_id = sess.session_id
            self.session.client_id = sess.client_id
            self.session.refresh_token = sess.refresh_token

        if not self.session.wssdi or not self.session.client_id:
            self._bootstrap_device_id_and_client()

        if not self.session.session_id:
            self.session.session_id = str(uuid.uuid4())

    def search_security(self, query):
        # Fetch security search results using GraphQL query
        return self.do_graphql_query(
            "FetchSecuritySearchResult",
            {"query": query},
            "securitySearch.results",
            "array",
        )

    def _persist_session(
        self,
        callback: Callable | None,
        username: str | None,
    ) -> None:
        if not callback:
            return
        if len(signature(callback).parameters) == 2:
            callback(self.session.to_json(), username)
        else:
            callback(self.session.to_json())

    def check_oauth_token(
        self, persist_session_fct: Callable | None = None, username=None
    ):
        if self.session.access_token:
            try:
                self.search_security("XEQT")
            except WSApiException as e:
                errors = e.response.get("errors") if e.response is not None else None
                first_error = errors[0] if isinstance(errors, list) and errors else None
                code = (
                    (first_error.get("extensions") or {}).get("code")
                    if isinstance(first_error, dict)
                    else None
                )
                is_not_authorized = e.response is not None and (
                    code == "UNAUTHENTICATED"
                    or (e.response.get("message") or "").rstrip(".") == "Not Authorized"
                    or (
                        isinstance(first_error, dict)
                        and (first_error.get("message") or "").rstrip(".")
                        == "Not Authorized"
                    )
                )
                if not is_not_authorized:
                    raise
                # Access token expired; try to refresh it below
            else:
                return

        if self.session.refresh_token:
            data = {
                "grant_type": "refresh_token",
                "refresh_token": self.session.refresh_token,
                "client_id": self.session.client_id,
            }
            headers = {
                "x-wealthsimple-client": "@wealthsimple/wealthsimple",
                "x-ws-profile": "invest",
            }
            response = self.send_post(f"{self.OAUTH_BASE_URL}/token", data, headers)
            if "access_token" not in response or "refresh_token" not in response:
                raise ManualLoginRequired(
                    f"OAuth token invalid and cannot be refreshed: {response.get('error', 'Invalid response from API')}"
                )
            self.session.access_token = response["access_token"]
            self.session.refresh_token = response["refresh_token"]
            self._persist_session(persist_session_fct, username)
            return

        raise ManualLoginRequired("OAuth token invalid and cannot be refreshed.")

    SCOPE_READ_ONLY = "invest.read trade.read tax.read"
    SCOPE_READ_WRITE = (
        "invest.read trade.read tax.read invest.write trade.write tax.write"
    )

    @staticmethod
    def passkey_chrome_assertion(options: dict) -> dict | None:
        """Prompt for a WebAuthn assertion from Chrome DevTools without echoing it."""
        options_literal = json.dumps(json.dumps(options))
        print(f"""\
Run this snippet in Chrome DevTools Console on https://my.wealthsimple.com/app/login:

(async () => {{
  if (location.origin !== 'https://my.wealthsimple.com') {{
    throw new Error('Open the official Wealthsimple sign-in page first.');
  }}
  const copyAssertion = copy;
  const publicKey = PublicKeyCredential.parseRequestOptionsFromJSON(JSON.parse({options_literal}));
  const credential = await navigator.credentials.get({{ publicKey }});
  if (!credential) throw new Error('No passkey assertion.');
  copyAssertion(JSON.stringify(credential.toJSON()));
  console.info('Assertion copied. Paste it into your local terminal prompt now.');
}})();
""")
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                value = getpass.getpass(
                    "Paste the one-time assertion (input hidden), then hit [return]: "
                )
        except getpass.GetPassWarning:
            raise LoginFailedException(
                "Run passkey login in a terminal that can hide input."
            ) from None
        try:
            return json.loads(value) if value else None
        except ValueError:
            raise LoginFailedException("The pasted assertion was not valid JSON.") from None

    @staticmethod
    def login_with_passkey(
        username: str,
        get_assertion: Callable[[dict], dict | None],
        persist_session_fct: Callable | None = None,
        scope: str = SCOPE_READ_ONLY,
    ) -> WSAPISession:
        """Request a session using an existing passkey.

        The callback receives WebAuthn request options and must return the JSON
        assertion from a browser on Wealthsimple's origin, or None to cancel.
        If supplied, persist_session_fct receives the session JSON on success.
        A two-argument callback also receives the supplied username unchanged.
        It can be a local session name and is not sent to Wealthsimple.
        The requested OAuth scope defaults to SCOPE_READ_ONLY.
        This uses Wealthsimple's private web API and may stop working if it changes.
        """
        ws = WealthsimpleAPI()
        token_url = f"{ws.OAUTH_BASE_URL}/token"

        def post(url, data, headers, failure):
            try:
                response = ws.send_http_request(
                    url, data=data, headers=headers, return_response=True
                )
                body = response.json()
            except (CurlException, ValueError):
                raise LoginFailedException(failure) from None
            if isinstance(body, dict) and body.get("error") == "login_challenge_required":
                raise LoginFailedException(
                    "Wealthsimple requires additional approval; use the regular login flow."
                )
            if not 200 <= response.status_code < 300 or not isinstance(body, dict) or "error" in body:
                raise LoginFailedException(failure)
            return body

        client = post(
            token_url,
            {
                "grant_type": "client_credentials",
                "scope": "read",
                "client_id": ws.session.client_id,
            },
            {},
            "Could not obtain the Wealthsimple app token.",
        )
        app_token = client.get("access_token")
        if not isinstance(app_token, str) or not app_token:
            raise LoginFailedException("Wealthsimple did not return an app token.")

        headers = {"x-wealthsimple-client": "@wealthsimple/wealthsimple"}
        challenge = post(
            "https://api.production.wealthsimple.com/v1/webauthn/authentication/options",
            None,
            {**headers, "Authorization": f"Bearer {app_token}"},
            "Could not request a Wealthsimple passkey challenge.",
        )
        options, key = challenge.get("options"), challenge.get("challenge_key")
        if (
            not isinstance(options, dict)
            or not isinstance(options.get("challenge"), str)
            or not options["challenge"]
            or not isinstance(key, str)
            or not key
        ):
            raise LoginFailedException("Wealthsimple returned invalid passkey options.")

        assertion = get_assertion(options)
        if (
            not isinstance(assertion, dict)
            or assertion.get("type") != "public-key"
            or not assertion.get("id")
            or not assertion.get("rawId")
            or not isinstance(assertion.get("response"), dict)
            or not all(
                assertion["response"].get(field)
                for field in ("authenticatorData", "clientDataJSON", "signature")
            )
        ):
            raise LoginFailedException("No valid passkey assertion was provided.")

        tokens = post(
            token_url,
            {
                "grant_type": "webauthn",
                "challenge_key": key,
                "webauthn_credential": assertion,
                "skip_provision": True,
                "redirect_uri": "https://my.wealthsimple.com/app/login",
                "scope": scope,
                "client_id": ws.session.client_id,
            },
            {**headers, "x-ws-profile": "undefined"},
            "Wealthsimple rejected the passkey exchange. Restart for a fresh challenge.",
        )
        token_type = tokens.get("token_type")
        if not isinstance(token_type, str) or token_type.lower() != "bearer":
            raise LoginFailedException("The passkey exchange did not return a bearer token.")
        # OAuth responses can omit scope when it matches the original request.
        if "scope" in tokens:
            granted_scope = tokens["scope"]
            if not isinstance(granted_scope, str) or not set(granted_scope.split()).issubset(scope.split()):
                raise LoginFailedException("The passkey exchange returned unexpected scopes.")
        access, refresh = tokens.get("access_token"), tokens.get("refresh_token")
        if not isinstance(access, str) or not access or not isinstance(refresh, str) or not refresh:
            raise LoginFailedException("The passkey exchange did not return reusable session tokens.")
        ws.session.access_token, ws.session.refresh_token = access, refresh
        ws._persist_session(persist_session_fct, username)
        return ws.session

    def login_internal(
        self,
        username: str,
        password: str,
        otp_answer: str | None = None,
        persist_session_fct: Callable | None = None,
        scope: str = SCOPE_READ_ONLY,
        approval_callback: Callable[[], None] | None = None,
    ) -> WSAPISession:
        client_response = self.send_post(
            url=f"{self.OAUTH_BASE_URL}/token",
            data={
                "grant_type": "client_credentials",
                "scope": "read",
                "client_id": self.session.client_id,
            },
        )
        client_token = client_response.get("access_token")
        if not client_token:
            raise LoginFailedException("Client credentials failed", client_response)

        data = {
            "grant_type": "password",
            "username": username,
            "password": password,
            "skip_provision": "true",
            "scope": scope,
            "client_id": self.session.client_id,
            "otp_claim": None,
        }

        headers = {
            "x-wealthsimple-client": "@wealthsimple/wealthsimple",
            "x-ws-profile": "undefined",
            "Authorization": f"Bearer {client_token}",
        }

        if otp_answer:
            headers["x-wealthsimple-otp"] = f"{otp_answer};remember=true"

        # Send the POST request for token
        response_data = self.send_post(
            url=f"{self.OAUTH_BASE_URL}/token", data=data, headers=headers
        )

        if (
            response_data.get("error") == "login_challenge_required"
            and response_data.get("purpose") == "login_approval"
            and response_data.get("login_challenge_id")
        ):
            if approval_callback:
                approval_callback()
            else:
                warnings.warn(
                    "Approve the login in the Wealthsimple mobile app.", stacklevel=2
                )
            deadline = time.monotonic() + 120
            while True:
                challenge = self.send_get(
                    "https://api.production.wealthsimple.com/v1/login_challenge",
                    headers={
                        "Authorization": f"Bearer {client_token}",
                        "x-wealthsimple-login-challenge-id": response_data["login_challenge_id"],
                    },
                )
                if challenge.get("status") == "approved":
                    break
                if challenge.get("status") != "pending":
                    raise LoginFailedException("Login approval failed", challenge)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise LoginFailedException("Login approval timed out", challenge)
                time.sleep(min(5, remaining))
            retry_headers = {**headers, "x-wealthsimple-login-challenge-id": response_data["login_challenge_id"]}
            retry_headers.pop("x-wealthsimple-otp", None)
            response_data = self.send_post(
                url=f"{self.OAUTH_BASE_URL}/token", data=data, headers=retry_headers
            )

        if (
            "error" in response_data
            and response_data["error"] == "invalid_grant"
            and otp_answer is None
        ):
            raise OTPRequiredException("2FA code required")

        if "error" in response_data:
            raise LoginFailedException("Login failed", response_data)

        # Update the session with the tokens
        self.session.access_token = response_data["access_token"]
        self.session.refresh_token = response_data["refresh_token"]

        self._persist_session(persist_session_fct, username)

        return self.session

    def do_graphql_query(
        self,
        query_name: str,
        variables: dict,
        data_response_path: str,
        expect_type: str,
        filter_fn: Callable[[Any], bool] | None = None,
        *,
        load_all_pages: bool = False,
    ):
        query = {
            "operationName": query_name,
            "query": GRAPHQL_QUERIES[query_name],
            "variables": variables,
        }

        headers = {
            "x-ws-profile": "trade",
            "x-ws-api-version": self.GRAPHQL_VERSION,
            "x-ws-locale": "en-CA",
            "x-platform-os": "web",
        }

        response_data = self.send_post(
            url=self.GRAPHQL_URL, data=query, headers=headers
        )

        if "data" not in response_data:
            raise WSApiException(f"GraphQL query failed: {query_name}", response_data)

        data = response_data["data"]

        end_cursor = None

        # Access the nested data using the data_response_path
        for key in data_response_path.split("."):
            if key not in data:
                raise WSApiException(
                    f"GraphQL query failed: {query_name}", response_data
                )
            data = data[key]
            if (
                isinstance(data, dict)
                and "pageInfo" in data
                and isinstance(data["pageInfo"], dict)
                and data["pageInfo"].get("hasNextPage")
                and "endCursor" in data["pageInfo"]
            ):
                end_cursor = data["pageInfo"].get("endCursor")

        # Ensure the data type matches the expected one (either array or object)
        if (expect_type == "array" and not isinstance(data, list)) or (
            expect_type == "object" and not isinstance(data, dict)
        ):
            raise WSApiException(f"GraphQL query failed: {query_name}", response_data)

        # noinspection PyUnboundLocalVariable
        if key == "edges":
            data = [edge["node"] for edge in data]

        if filter_fn:
            data = list(filter(filter_fn, data))

        if load_all_pages:
            if expect_type != "array":
                raise UnexpectedException(
                    "Can't load all pages for GraphQL queries that do not return arrays"
                )
            if end_cursor:
                variables["cursor"] = end_cursor
                more_data = self.do_graphql_query(
                    query_name,
                    variables,
                    data_response_path,
                    expect_type,
                    filter_fn,
                    load_all_pages=True,
                )
                if isinstance(data, list) and isinstance(more_data, list):
                    data += more_data

        return data

    def get_token_info(self):
        if not self.session.token_info:
            headers = {"x-wealthsimple-client": "@wealthsimple/wealthsimple"}
            response = self.send_get(
                self.OAUTH_BASE_URL + "/token/info", headers=headers
            )
            self.session.token_info = response
        return self.session.token_info

    @staticmethod
    def login(
        username: str,
        password: str,
        otp_answer: str | None = None,
        persist_session_fct: Callable | None = None,
        scope: str = SCOPE_READ_ONLY,
        approval_callback: Callable[[], None] | None = None,
    ) -> WSAPISession:
        """Login to Wealthsimple API and return a session object.

        Args:
            username (str): The username of the Wealthsimple account.
            password (str): The password of the Wealthsimple account.
            otp_answer (str, optional): The answer to the 2FA code. Defaults to None.
            persist_session_fct (callable, optional): A function to call to persist the session. Defaults to None.
            scope (str, optional): The OAuth scope for the session. Defaults to SCOPE_READ_ONLY.
            approval_callback (callable, optional): Called when mobile login approval is required.

        Returns:
            WSAPISession: The session object.

        Raises:
            LoginFailedException: If the login fails.
            OTPRequiredException: If 2FA code is required.
        """
        ws = WealthsimpleAPI()
        return ws.login_internal(
            username, password, otp_answer, persist_session_fct, scope, approval_callback
        )

    @staticmethod
    def from_token(
        sess: WSAPISession,
        persist_session_fct: Callable | None = None,
        username: str | None = None,
    ):
        ws = WealthsimpleAPI(sess)
        ws.check_oauth_token(persist_session_fct, username)
        return ws


class WealthsimpleAPI(WealthsimpleAPIBase):
    def __init__(self, sess: WSAPISession | None = None) -> None:
        super().__init__(sess)
        self.account_cache = {}

    @staticmethod
    def _iso_z(dt: datetime | None) -> str | None:
        return dt.strftime("%Y-%m-%d") if dt else None

    def get_accounts(self, open_only=True, use_cache=True):
        cache_key = "open" if open_only else "all"
        if not use_cache or cache_key not in self.account_cache:
            filter_fn = (lambda acc: acc.get("status") == "open") if open_only else None

            accounts = self.do_graphql_query(
                "FetchAllAccountFinancials",
                {
                    "pageSize": 25,
                    "identityId": self.get_token_info().get("identity_canonical_id"),
                },
                "identity.accounts.edges",
                "array",
                filter_fn=filter_fn,
                load_all_pages=True,
            )
            for account in accounts:
                format_account_description(account)
            self.account_cache[cache_key] = accounts
        return self.account_cache[cache_key]

    def get_account_balances(self, account_id):
        accounts = self.do_graphql_query(
            "FetchAccountsWithBalance",
            {
                "type": "TRADING",
                "ids": [account_id],
            },
            "accounts",
            "array",
        )

        # Extracting balances and returning them in a dictionary
        balances = {}
        symbol_lookup = cache(self.security_id_to_symbol)
        for account in accounts[0]["custodianAccounts"]:
            for balance in account["financials"]["balance"]:
                security = balance["securityId"]
                if security not in {"sec-c-cad", "sec-c-usd"}:
                    security = symbol_lookup(security)
                balances[security] = balance["quantity"]

        return balances

    def get_account_historical_financials(
        self,
        account_id: str,
        currency: str = "CAD",
        start_date=None,
        end_date=None,
        resolution="WEEKLY",
        first=None,
        cursor=None,
    ):
        return self.do_graphql_query(
            "FetchAccountHistoricalFinancials",
            {
                "id": account_id,
                "currency": currency,
                "startDate": self._iso_z(start_date),
                "endDate": self._iso_z(end_date),
                "resolution": resolution,
                "first": first,
                "cursor": cursor,
            },
            "account.financials.historicalDaily.edges",
            "array",
        )

    def get_identity_historical_financials(
        self,
        account_ids=None,
        currency: str = "CAD",
        start_date=None,
        end_date=None,
        first=None,
        cursor=None,
    ):
        return self.do_graphql_query(
            "FetchIdentityHistoricalFinancials",
            {
                "identityId": self.get_token_info().get("identity_canonical_id"),
                "currency": currency,
                "startDate": self._iso_z(start_date),
                "endDate": self._iso_z(end_date),
                "first": first,
                "cursor": cursor,
                "accountIds": account_ids or [],
            },
            "identity.financials.historicalDaily.edges",
            "array",
        )

    def get_activities(
        self,
        account_id: str | list[str],
        how_many: int = 50,
        order_by: str = "OCCURRED_AT_DESC",
        ignore_rejected: bool = True,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
        load_all: bool = False,
    ) -> list[Any]:
        """Retrieve activities for a specific account or list of accounts.

        Args:
            account_id (str | list[str]): The account ID or list of account IDs to retrieve activities for.
            how_many (int): The maximum number of activities to retrieve.
            order_by (str): The order in which to sort the activities.
            ignore_rejected (bool): Whether to ignore rejected or cancelled activities.
            start_date (datetime, optional): The start date for filtering activities.
            end_date (datetime, optional): The end date for filtering activities.
            load_all (bool): Whether to load all pages of activities.

        Returns:
            list[Any]: A list of activity objects.

        Raises:
            WSApiException: If the response format is unexpected.
        """
        if isinstance(account_id, str):
            account_id = [account_id]
        # Calculate the end date for the condition
        end_date = (
            end_date
            if end_date
            else datetime.now()
            + timedelta(hours=23, minutes=59, seconds=59, milliseconds=999)
        )

        # Filter function to ignore rejected/cancelled/expired activities
        def filter_fn(activity):
            act_type = (activity.get("type", "") or "").upper()
            status = (activity.get("status", "") or "").lower()
            excluded_statuses = {"rejected", "cancelled", "expired"}
            is_excluded = any(s in status for s in excluded_statuses)
            return act_type != "LEGACY_TRANSFER" and (
                not ignore_rejected or status == "" or not is_excluded
            )

        activities = self.do_graphql_query(
            "FetchActivityFeedItems",
            {
                "orderBy": order_by,
                "first": how_many,
                "condition": {
                    "startDate": self._iso_z(start_date),
                    "endDate": self._iso_z(end_date),
                    "accountIds": account_id,
                },
            },
            "activityFeedItems.edges",
            "array",
            filter_fn=filter_fn,
            load_all_pages=load_all,
        )

        if not isinstance(activities, list):
            raise WSApiException(
                f"Unexpected response format: {self.get_activities.__name__}",
                activities,
            )
        symbol_lookup = cache(self.security_id_to_symbol)
        for act in activities:
            format_activity_description(act, self, symbol_lookup=symbol_lookup)

        return activities

    def security_id_to_symbol(self, security_id: str) -> str:
        security_symbol = f"[{security_id}]"
        if self.security_market_data_cache_getter:
            try:
                market_data = self.get_security_market_data(security_id)
                if isinstance(market_data, dict) and market_data.get("stock"):
                    stock = market_data["stock"]
                    security_symbol = f"{stock['primaryExchange']}:{stock['symbol']}"
            except WSApiException:
                # Some securities cannot be looked up (e.g., delisted or special securities)
                pass
        return security_symbol

    def get_etf_details(self, funding_id):
        return self.do_graphql_query(
            "FetchFundsTransfer",
            {"id": funding_id},
            "fundsTransfer",
            "object",
        )

    def get_transfer_details(self, transfer_id):
        return self.do_graphql_query(
            "FetchInstitutionalTransfer",
            {"id": transfer_id},
            "accountTransfer",
            "object",
        )

    def set_security_market_data_cache(
        self,
        security_market_data_cache_getter: Callable,
        security_market_data_cache_setter: Callable,
    ) -> None:
        self.security_market_data_cache_getter = security_market_data_cache_getter
        self.security_market_data_cache_setter = security_market_data_cache_setter

    def get_security_market_data(self, security_id: str, use_cache: bool = True):
        if (
            not self.security_market_data_cache_getter
            or not self.security_market_data_cache_setter
        ):
            use_cache = False

        if use_cache:
            cached_value = self.security_market_data_cache_getter(security_id)
            if cached_value:
                return cached_value

        value = self.do_graphql_query(
            "FetchSecurityMarketData",
            {"id": security_id},
            "security",
            "object",
        )

        if use_cache:
            value = self.security_market_data_cache_setter(security_id, value)

        return value

    def get_security_dividend_details(self, security_id: str, currency: str | None = None):
        """Fetch a security's declared dividend events using GraphQL query.

        Returns the security's `events` (each with `exDividendDate`,
        `payableDate` and `recordDate`), along with its `yield` and
        `dividendFrequency`. Note that `events` is an empty list until the
        issuer announces the next dividend.

        Args:
            security_id (str): The security ID to fetch dividend details for.
            currency (str, optional): Currency for the `yield` figure.
        """
        variables = {"securityId": security_id}
        if currency is not None:
            variables["currency"] = currency
        return self.do_graphql_query(
            "FetchSecurityDividendDetails",
            variables,
            "security",
            "object",
        )

    def get_option_expiration_dates(
        self,
        security_id: str,
        min_date: str | None = None,
        max_date: str | None = None,
    ) -> Any:
        """Fetch available option expiration dates for a security.

        Args:
            security_id: The underlying security ID (e.g. ``sec-s-...``).
            min_date: Optional earliest date in ``YYYY-MM-DD`` format. Defaults to today in Eastern time.
            max_date: Optional latest date in ``YYYY-MM-DD`` format. Defaults to 3 calendar years from today in Eastern time (February 28 for leap day).

        Returns:
            list[dict]: Expiration objects with ``date`` and ``settlementTime`` keys.
        """
        today = datetime.now(tz=ZoneInfo("America/New_York"))
        if min_date is None:
            min_date = today.strftime("%Y-%m-%d")
        if max_date is None:
            day = 28 if today.month == 2 and today.day == 29 else today.day
            max_date = today.replace(year=today.year + 3, day=day).strftime("%Y-%m-%d")

        return self.do_graphql_query(
            "FetchOptionExpirationDates",
            {
                "securityId": security_id,
                "minDate": min_date,
                "maxDate": max_date,
            },
            "security.optionExpirationDates.expirations",
            "array",
        )

    def get_two_sided_option_chain(
        self,
        security_id: str,
        expiry_date: str,
        settlement_time: str = "PM",
        real_time_quote: bool = True,
        include_greeks: bool = True,
        include_quotes: bool = True,
        first: int | None = None,
        load_all: bool = True,
    ) -> Any:
        """Fetch the two-sided (calls and puts) option chain for one expiry.

        Args:
            security_id: The underlying security ID (e.g. ``sec-s-...``).
            expiry_date: Expiration date in ``YYYY-MM-DD`` format.
            settlement_time: ``PM`` (default) or ``AM``.
            real_time_quote: Request real-time option quotes. Defaults to True.
            include_greeks: Include option Greeks and implied volatility. Defaults to True.
            include_quotes: Include ``quoteV2`` payloads. Defaults to True.
            first: Optional page size limit.
            load_all: Follow pagination cursors to fetch all strikes. Defaults to True.

        Returns:
            list[dict]: ``TwoSidedOptionChainRow`` objects with ``strikePrice``,
                ``call``, and ``put``.
        """
        variables: dict[str, Any] = {
            "id": security_id,
            "expiryDate": expiry_date,
            "realTimeQuote": real_time_quote,
            "includeGreeks": include_greeks,
            "includeQuotes": include_quotes,
        }
        if settlement_time is not None:
            variables["settlementTime"] = settlement_time
        if first is not None:
            variables["first"] = first

        return self.do_graphql_query(
            "FetchTwoSidedOptionChain",
            variables,
            "security.twoSidedOptionChain.edges",
            "array",
            load_all_pages=load_all,
        )

    def get_option_chain(
        self,
        security_id: str,
        expiry_date: str,
        option_type: str,
        settlement_time: str = "PM",
        real_time_quote: bool = True,
        include_greeks: bool = True,
        include_quotes: bool = True,
        first: int | None = None,
        load_all: bool = True,
    ) -> Any:
        """Fetch the single-sided (calls or puts) option chain for one expiry.

        Args:
            security_id: The underlying security ID (e.g. ``sec-s-...``).
            expiry_date: Expiration date in ``YYYY-MM-DD`` format.
            option_type: ``CALL`` or ``PUT``.
            settlement_time: ``PM`` (default) or ``AM``.
            real_time_quote: Request real-time option quotes. Defaults to True.
            include_greeks: Include option Greeks and implied volatility. Defaults to True.
            include_quotes: Include ``quoteV2`` payloads. Defaults to True.
            first: Optional page size limit.
            load_all: Follow pagination cursors to fetch all strikes. Defaults to True.

        Returns:
            list[dict]: Option ``Security`` nodes for the requested side and expiry.
        """
        variables: dict[str, Any] = {
            "id": security_id,
            "expiryDate": expiry_date,
            "optionType": option_type,
            "realTimeQuote": real_time_quote,
            "includeGreeks": include_greeks,
            "includeQuotes": include_quotes,
        }
        if settlement_time is not None:
            variables["settlementTime"] = settlement_time
        if first is not None:
            variables["first"] = first

        return self.do_graphql_query(
            "FetchOptionChain",
            variables,
            "security.optionChain.edges",
            "array",
            load_all_pages=load_all,
        )

    def get_security_historical_quotes(self, security_id, time_range="1m"):
        """Fetch historical quotes for a security using GraphQL query.

        Deprecated:
            Use `get_security_chart_quotes` instead.
        """
        return self.do_graphql_query(
            "FetchSecurityHistoricalQuotes",
            {
                "id": security_id,
                "timerange": time_range,
            },
            "security.historicalQuotes",
            "array",
        )

    def get_security_chart_quotes(
        self,
        security_id: str,
        period: str = "ONE_MONTH",
        trading_session: str = "OVERNIGHT",
    ):
        """Get historical quotes for a security.

        Args:
            security_id: Wealthsimple security ID, from search_security() response.
            period: Chart period, e.g. ONE_DAY, FIVE_DAYS, ONE_MONTH, THREE_MONTHS,
                YEAR_TO_DATE, ONE_YEAR, FIVE_YEARS, etc.
            trading_session: Trading session, e.g. OVERNIGHT.

        Returns:
            list[Any]: A list of chart bar quote objects.
        """
        return self.do_graphql_query(
            "FetchIntraDayChartQuotes",
            {
                "id": security_id,
                "period": period,
                "tradingSession": trading_session,
            },
            "security.chartBarQuotes",
            "array",
        )

    def get_corporate_action_child_activities(self, activity_canonical_id):
        # Fetch details about a corporate action (eg. a split) using GraphQL query
        return self.do_graphql_query(
            "FetchCorporateActionChildActivities",
            {
                "activityCanonicalId": activity_canonical_id,
            },
            "corporateActionChildActivities.nodes",
            "array",
        )

    def get_statement_transactions(self, account_id: str, period: str) -> list[Any]:
        """Retrieve transactions from account monthly statement.

        Args:
            account_id (str): The account ID to retrieve transactions for.
            period (str): The statement start date in 'YYYY-MM-DD' format.
                For example, '2025-10-01' for October 2025 statement.

        Returns:
            list[Any]: A list of transactions.

        Raises:
            WSApiException: If the response format is unexpected.
        """
        statement = self.do_graphql_query(
            "FetchMonthlyStatementWithTransactions",
            {
                "accountId": account_id,
                "period": period,
                "statementType": "brokerage_monthly_statement",
            },
            "monthlyStatement",
            "object",
        )

        transactions = []
        if isinstance(statement, dict):
            data = statement.get("data") if "data" in statement else {}
            transactions = (
                data.get("currentTransactions") if "currentTransactions" in data else []
            )

        if not isinstance(transactions, list):
            raise WSApiException(
                f"Unexpected response format: {self.get_statement_transactions.__name__}",
                transactions,
            )

        return transactions

    def get_identity_positions(
        self, security_ids: list[str] | None, currency: str
    ) -> list[Any]:
        """Retrieve information on specific positions

        Args:
            security_ids: list of Wealthsimple security ids, None will return all owned securities
            currency: currency to return the amounts in (CAD or USD)

        Returns:
            list[Any]: a list of positions by account

        Raises:
            WSApiException: If the response format is unexpected.
        """
        positions = self.do_graphql_query(
            "FetchIdentityPositions",
            {
                "identityId": self.get_token_info().get("identity_canonical_id"),
                "currency": currency,
                "filter": {"securityIds": security_ids},
                "includeAccountData": True,
            },
            "identity.financials.current.positions.edges",
            "array",
        )

        if not isinstance(positions, list):
            raise WSApiException(
                f"Unexpected response format: {self.get_identity_positions.__name__}",
                positions,
            )

        return positions

    def get_creditcard_account(self, credit_card_account_id: str) -> Any:
        account = self.do_graphql_query(
            "FetchCreditCardAccount",
            {
                "id": credit_card_account_id,
            },
            "creditCardAccount",
            "object",
        )

        return account

    def get_identity_current_financials(
        self,
        currency: str,
        account_ids: list[str] | None = None,
        start_date: str | None = None,
    ) -> Any:
        """Retrieve current financials for an identity.

        Args:
            currency: Currency to return amounts in (CAD or USD).
            account_ids: Optional list of account IDs to filter by.
            start_date: Optional start date in 'YYYY-MM-DD' format for computing
                simple returns over a specific period.

        Returns:
            dict: Current financials including net liquidation value, net deposits,
                and simple returns.

        Raises:
            WSApiException: If the response format is unexpected.
        """
        variables = {
            "identityId": self.get_token_info().get("identity_canonical_id"),
            "currency": currency,
        }
        if account_ids is not None:
            variables["accountIds"] = account_ids
        if start_date is not None:
            variables["startDate"] = start_date

        return self.do_graphql_query(
            "FetchIdentityCurrentFinancials",
            variables,
            "identity.financials.current",
            "object",
        )

    def get_account_unrealized_pnl(
        self, account_id: str, currency: str, combined: bool = True
    ) -> Any:
        """Retrieve unrealized P&L for a specific account.

        Args:
            account_id: The account ID to retrieve unrealized P&L for.
            currency: Currency to return amounts in (CAD or USD).
            combined: If True (default), return only the combined unrealized PnL.
                If False, return the full account.financials object, which
                contains more information.

        Returns:
            dict: Unrealized P&L including amount and rate (when combined=True),
            or the full account.financials object (when combined=False).

        Raises:
            WSApiException: If the response format is unexpected.
        """
        return self.do_graphql_query(
            "FetchAccountUnrealizedPnL",
            {
                "id": account_id,
                "currency": currency,
            },
            "account.financials.currentCombined.unrealizedPnL"
            if combined
            else "account.financials",
            "object",
        )

    def get_identity_realized_returns(
        self,
        currency: str,
        account_ids: list[str] | None = None,
        start_date: str | None = None,
        first: int | None = None,
    ) -> Any:
        """Retrieve realized capital gains returns for an identity.

        Args:
            currency: Currency to return amounts in (CAD or USD).
            account_ids: Optional list of account IDs to filter by.
            start_date: Optional start date in 'YYYY-MM-DD' format.
            first: Optional limit on the number of securities in the breakdown.

        Returns:
            dict: Realized returns including total value and per-security breakdown.

        Raises:
            WSApiException: If the response format is unexpected.
        """
        variables = {
            "identityId": self.get_token_info().get("identity_canonical_id"),
            "currency": currency,
        }
        if account_ids is not None:
            variables["accountIds"] = account_ids
        if start_date is not None:
            variables["startDate"] = start_date
        if first is not None:
            variables["first"] = first

        return self.do_graphql_query(
            "FetchIdentityRealizedReturns",
            variables,
            "identity.financials.realizedReturns",
            "object",
        )

    def get_dividends(
        self,
        currency: str,
        account_ids: list[str] | None = None,
        start_date: str | None = None,
        include_issuing_security_breakdown: bool = False,
    ) -> Any:
        """Retrieve dividend income for an identity.

        Args:
            currency: Currency to return amounts in (CAD or USD).
            account_ids: Optional list of account IDs to filter by.
            start_date: Optional start date in 'YYYY-MM-DD' format.
            include_issuing_security_breakdown: Whether to include a per-security
                breakdown of dividends.

        Returns:
            dict: Dividend income including total value and optional per-security
                breakdown.

        Raises:
            WSApiException: If the response format is unexpected.
        """
        variables = {
            "identityId": self.get_token_info().get("identity_canonical_id"),
            "currency": currency,
            "includeIssuingSecurityBreakdown": include_issuing_security_breakdown,
        }
        if account_ids is not None:
            variables["accountIds"] = account_ids
        if start_date is not None:
            variables["startDate"] = start_date

        return self.do_graphql_query(
            "FetchDividendsV2",
            variables,
            "identity.financials.dividendsV2",
            "object",
        )

    def get_net_worth_accounts(self) -> Any:
        variables = {
            "identityId": self.get_token_info().get("identity_canonical_id"),
            "pageSize": 100,
            "filter": {
                "archived": False,
                "closed": False,
            },
        }
        result = self.do_graphql_query(
            "FetchIdentityNetWorthAccounts",
            variables,
            "identity.netWorth",
            "object",
        )

        accounts = [edge["node"] for edge in result["accounts"]["edges"]]
        for account in accounts:
            format_account_description(account)

        return {
            "accounts": accounts,
            "externalFinancialEntities": result["externalFinancialEntities"],
        }

    def get_net_worth_with_history(
        self,
        account_scope: str = "HOUSEHOLD",
        currency: str = "CAD",
        start_date: datetime | None = None,
        end_date: datetime | None = None,
        account_ids: list[str] | None = None,
        external_entity_ids: list[str] | None = None,
    ):
        """Fetch the Net worth of the user, or their household.

        Returns an object that gives the current balance, and historical values
        between the start and end dates (defaults to -30 days until now).

        Args:
            account_scope (str, optional): HOUSEHOLD or OWN. Defaults to HOUSEHOLD.
            currency (str, optional): Currency for the financials. CAD or USD. Defaults to CAD.
            start_date (datetime, optional): Start date for historical data. Defaults to end_date minus 30 days.
            end_date (datetime, optional): End date for historical data. Defaults to today.
            account_ids(list[str], optional): Account IDs to filter by. Defaults to all accounts. Use ws.get_net_worth_accounts().get("accounts") otherwise.
            external_entity_ids(list[str], optional): External entity IDs to filter by. Defaults to all entities. Use ws.get_net_worth_accounts().get("externalFinancialEntities") otherwise.
        """

        if end_date is None:
            end_date = datetime.today()
        if not start_date:
            start_date = end_date - timedelta(days=30)

        if account_ids is None or external_entity_ids is None:
            nw_accounts = self.get_net_worth_accounts()
            nw_ws_accounts = nw_accounts["accounts"]
            nw_ext_accounts = nw_accounts["externalFinancialEntities"]

            if account_ids is None:
                account_ids = [account["id"] for account in nw_ws_accounts]
            if external_entity_ids is None:
                external_entity_ids = [account["id"] for account in nw_ext_accounts]

        variables = {
            "identityId": self.get_token_info().get("identity_canonical_id"),
            "accountIds": account_ids,
            "externalFinancialEntityIds": external_entity_ids,
            "accountScope": account_scope,
            "currency": currency,
            "startDate": self._iso_z(start_date),
            "endDate": self._iso_z(end_date),
        }
        result = self.do_graphql_query(
            "FetchIdentityNetWorthFinancials",
            variables,
            "identity.netWorth.financials",
            "object",
        )

        return {
            "balance": result["current"]["balance"],
            "historicalDaily": [edge["node"] for edge in result["historicalDaily"]["edges"]]
        }
