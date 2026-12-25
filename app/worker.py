import asyncio
from datetime import datetime, timezone

from prsocial import PRSocialAPIError
from .database import StaleLease
from .instagram import InstagramAdapter, ProviderFailure

KNOWN_PR = {"account_limit", "account_paused", "empty", "flood", "network_error", "api_token_invalid",
            "platform_not_allowed", "account_not_linked", "account_not_confirmed", "order_not_taken"}


async def execute_turn(scheduler, job, settings, factory=InstagramAdapter):
    """Every possibly irreversible call is preceded by a committed fenced stage."""
    stage = job["state"]
    adapter = None
    code = None
    evidence = None
    delay = max(job["delay_seconds"], job.get("turn_delay") or 0)
    try:
        material = await scheduler.material(job, settings.vault)
        if not all(material.get(key) for key in ("pr_token", "webkey", "cookie")):
            return await scheduler.finish(job, stage, code="reconnection_required", disable=True)
        adapter = factory(job, material, settings)
        if job["operation_type"] == "validate_session":
            await asyncio.to_thread(adapter.validate)
            return await scheduler.finish(job, stage, success=True)
        if job["operation_type"] == "link_account":
            await asyncio.to_thread(adapter.identity)
            await scheduler.advance(job, stage, "taking")
            stage = "taking"
            await asyncio.to_thread(adapter.link)
            return await scheduler.finish(job, stage, success=True)
        if stage != "reporting":
            action, service, pace = await asyncio.to_thread(adapter.prepare, job["mode"], job["next_action"])
            delay = max(delay, pace)
            await scheduler.advance(job, stage, "taking", action=action, pace=delay)
            stage = "taking"
            order = await asyncio.to_thread(adapter.take, service)
            order_id = int(order["id"])
            delay = max(delay, int(order.get("retry_after") or 0))
            await scheduler.advance(job, stage, "acting", order=order_id, pace=delay)
            stage = "acting"
            try:
                method, code = await asyncio.to_thread(adapter.act, action, order)
            except ProviderFailure as err:
                # Raised locally before a mutation on identity mismatch.
                method, code = "ignore", err.code
            if code:
                evidence = adapter.action_evidence()
            await scheduler.advance(job, stage, "reporting", report=method, code=code, evidence=evidence)
            stage = "reporting"
        else:
            method, order_id = job["report_method"], job["order_id"]
            code = job["action_error"]
            if job["ig_stage"]:
                evidence = job["ig_stage"], job["ig_http_status"], job["ig_code"]
            if not job["report_deadline"] or job["report_deadline"] <= datetime.now(timezone.utc):
                return await scheduler.finish(job, stage, code="report_expired", uncertain=True)
        await asyncio.to_thread(adapter.settle, method, order_id)
        return await scheduler.finish(job, stage, success=method == "check", code=code, delay=delay,
                                      disable=code in {"auth_expired", "actor_mismatch"}, evidence=evidence)
    except StaleLease:
        return None
    except ProviderFailure as err:
        return await scheduler.finish(job, stage, code=err.code, delay=err.wait, disable=err.disable, cooldown=True,
                                      waiting=err.code in {"account_pacing", "no_service"})
    except PRSocialAPIError as err:
        code = err.code if err.code in KNOWN_PR else "provider_error"
        wait = max(5, min(86400, int(err.retry_after or 60)))
        if stage == "reporting" and (err.status_code == 429 or code == "flood"):
            await scheduler.defer_report(job, wait)
            return None
        ambiguous = stage in {"acting", "reporting"} or (stage == "taking" and
                    (err.status_code == 0 or err.status_code >= 500 or code == "provider_error"))
        return await scheduler.finish(job, stage, code=code, delay=wait, uncertain=ambiguous,
                                      evidence=(stage, err.status_code if 100 <= err.status_code <= 599 else None, code),
                                      fatal=code in {"api_token_invalid", "platform_not_allowed"},
                                      waiting=code in {"account_limit", "account_paused", "empty"},
                                      cooldown=code in {"account_limit", "account_paused", "account_not_linked"})
    except Exception:
        return await scheduler.finish(job, stage, code="execution_error", delay=60,
                                      uncertain=stage != "validating", cooldown=stage == "validating")
    finally:
        if adapter:
            adapter.close()
