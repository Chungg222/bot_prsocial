"""Provider boundary: only fixed PR.SOCIAL v1 / Instagram HTTP clients."""
import re
from urllib.parse import urlsplit

from ig_engine import InstagramWebClient
from prsocial import PRSocialAPIError, PRSocialClient
from webkey import WebKeyGate


class ProviderFailure(Exception):
    def __init__(self, code, wait=60, *, disable=False):
        super().__init__(code)
        self.code, self.wait, self.disable = code, wait, disable


class BoundInstagram(InstagramWebClient):
    def _graphql_form(self, ctx, name, doc_id, route, variables):
        if not self.get_logged_in_uid() or ctx["actor_id"] != self.get_logged_in_uid():
            raise ProviderFailure("actor_mismatch", disable=True)
        return super()._graphql_form(ctx, name, doc_id, route, variables)


class InstagramAdapter:
    def __init__(self, job, material, config):
        self.name = job["alias"]
        self.uid = job.get("external_id")
        self.pr = PRSocialClient(material["pr_token"], timeout=10)
        self.pr.session.trust_env = False
        self.ig = BoundInstagram(material["cookie"], config.routes[material["route"]] if material["route"] else "", timeout=12)
        self.license = WebKeyGate(self.pr.session, config.webkey, material["webkey"], job["owner"])

    def close(self):
        self.pr.session.close()
        self.ig.close()

    def identity(self):
        if self.license.denial():
            raise ProviderFailure("webkey_denied_or_unavailable")
        # Only the authenticated settings viewer identifies the acting account;
        # arbitrary IDs on the target page do not establish ownership.
        resp = self.ig.session.get("https://www.instagram.com/accounts/edit/",
                                   headers=self.ig._base_headers(), timeout=10, allow_redirects=False)
        if self.ig._needs_login(resp):
            raise ProviderFailure("reauthentication_required", disable=True)
        if resp.status_code != 200:
            raise ProviderFailure("viewer_unavailable")
        viewer = self.ig._settings_viewer(resp.text)
        if not viewer:
            raise ProviderFailure("viewer_unverified")
        if (str(viewer["id"]) != self.uid or self.ig.get_logged_in_uid() != self.uid
                or str(viewer["username"]).lower() != self.name):
            raise ProviderFailure("account_identity_mismatch", disable=True)

    def linked_and_confirmed(self):
        check = self.pr.confirm_instagram_accounts(usernames=[self.name])
        if not isinstance(check, dict) or not isinstance(check.get("required"), bool):
            raise ProviderFailure("pr_confirmation_unavailable")
        confirmed = any(row.get("state") == "confirmed" and row.get("username", "").lower() == self.name
                        for row in check.get("accounts", []))
        return self.name not in check.get("not_linked", []) and (confirmed or not check["required"])

    def validate(self):
        self.identity()
        if not self.linked_and_confirmed():
            raise ProviderFailure("pr_account_not_ready", disable=True)

    def link(self):
        result = self.pr.add_accounts("instagram", [self.name])
        for rejection in ("on_site", "taken", "invalid", "limit_reached"):
            if result.get(rejection):
                raise ProviderFailure("pr_link_" + rejection, disable=True)
        if not self.linked_and_confirmed():
            raise ProviderFailure("pr_verification_required", disable=True)

    def prepare(self, mode, preferred):
        self.validate()
        wanted = [preferred, "follow" if preferred == "like" else "like"] if mode == "mixed" else [mode]
        limits = self.pr.get_instagram_limits(usernames=[self.name])
        if self.name in limits.get("not_linked", []):
            raise ProviderFailure("pr_account_not_ready", disable=True)
        waits = {}
        if limits.get("limited") is False:
            waits = dict.fromkeys(wanted, 0)
        else:
            row = next((r for r in limits.get("accounts", []) if r.get("username", "").lower() == self.name), {})
            for action in wanted:
                wait = row.get(action, {}).get("wait")
                if type(wait) is not int or not 0 <= wait <= 2**31-1:
                    raise ProviderFailure("pr_limits_unavailable")
                waits[action] = wait
        if min(waits.values()) > 0:
            raise ProviderFailure("account_pacing", wait=min(waits.values()))
        services = self.pr.get_services()["services"]
        for action in wanted:
            if waits[action]:
                continue
            for svc in services:
                if svc.get("platform") == "instagram" and svc.get("action") == action and int(svc.get("available", 0)) > 0:
                    return action, int(svc["service_id"]), int(svc.get("delay") or 15)
        raise ProviderFailure("no_service", wait=min([60, *(wait for wait in waits.values() if wait)]))

    def take(self, service):
        return self.pr.get_order(service, self.name)["response"]

    def act(self, action, order):
        url = urlsplit(order["url"])
        if (url.scheme != "https" or url.netloc.lower() not in {"instagram.com", "www.instagram.com"}
                or order.get("action", action) != action):
            return "ignore", "invalid_assignment"
        path = r"/[a-zA-Z0-9._]{1,30}/?" if action == "follow" else r"/(?:p|reels?|tv)/[a-zA-Z0-9_-]+/?"
        if not re.fullmatch(path, url.path):
            return "ignore", "invalid_target"
        result = self.ig.execute_action(action, url._replace(query="", fragment="").geturl())
        if result.get("ok"):
            return "check", None
        code = next((k for k in ("auth_expired", "field_exception", "rate_limited", "not_found", "missing_target_id")
                     if result.get(k)), "instagram_not_confirmed")
        if code == "instagram_not_confirmed" and self.ig.diagnostic.get("stage") == "ig_action":
            raise RuntimeError("mutation_outcome_unknown")
        return ("cancel" if result.get("not_found") else "ignore"), code

    def settle(self, method, order_id):
        call = {"check": self.pr.check_order, "ignore": self.pr.ignore_order, "cancel": self.pr.cancel_order}[method]
        if call(order_id, self.name).get("ok") is not True:
            raise PRSocialAPIError("invalid_response")

    def action_evidence(self):
        diag = self.ig.diagnostic
        stage = diag.get("stage")
        status = diag.get("http_status")
        code = str(diag.get("error_code") or "")
        # Never persist arbitrary error messages, URLs, HTML or response bodies.
        if not re.fullmatch(r"[0-9]{1,12}", code) and code not in {
            "field_exception", "auth_expired", "rate_limited", "network_error", "missing_like_data",
            "missing_target_id", "not_confirmed", "missing_fb_dtsg", "missing_session_tokens",
            "target_unavailable", "invalid_json",
        }:
            code = None
        return (stage if stage in {"ig_action", "ig_context"} else "acting",
                status if type(status) is int and 100 <= status <= 599 else None, code)
