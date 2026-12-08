import json

import httpx

from app.common.security import hash_webhook_token, issue_access_token, verify_webhook_token
from app.main import app


def _make_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def test_auth_ssrf_and_byok_guardrails() -> None:
    async with _make_client() as client:
        # 1. 健康检查
        health = await client.get("/")
        assert health.status_code == 200
        assert health.json()["status"] == "ok"

        # 2. 未携带凭证拦截 401 / 1002
        unauth = await client.post("/api/v1/plans/generate", json={"message": "hi"})
        assert unauth.status_code == 401
        assert unauth.json()["code"] == 1002

        # 3. 篡改 Token 拦截 401 / 1002
        bad_tok = await client.post(
            "/api/v1/plans/generate",
            json={"message": "hi"},
            headers={"Authorization": "Bearer fake.token"},
        )
        assert bad_tok.status_code == 401
        assert bad_tok.json()["code"] == 1002

        valid_token = issue_access_token("user_42")

        # 4. BYOK 缺参三元联动拦截 400 / 2002
        partial_byok = await client.post(
            "/api/v1/plans/generate",
            json={"message": "hi"},
            headers={
                "Authorization": f"Bearer {valid_token}",
                "X-LLM-API-Key": "sk-only",
            },
        )
        assert partial_byok.status_code == 400
        assert partial_byok.json()["code"] == 2002

        # 5. BYOK SSRF（云元数据地址 / 非白名单域名）拦截 400 / 2003
        ssrf = await client.post(
            "/api/v1/plans/generate",
            json={"message": "hi"},
            headers={
                "Authorization": f"Bearer {valid_token}",
                "X-LLM-API-Key": "sk-test",
                "X-LLM-Base-URL": "https://169.254.169.254/v1",
                "X-LLM-Model": "gpt-4o",
            },
        )
        assert ssrf.status_code == 400
        assert ssrf.json()["code"] == 2003


async def test_sandbox_sse_snapshot_anti_idor_and_optimistic_lock() -> None:
    sbx_owner = {"X-Sandbox-Mode": "true", "X-Sandbox-Session": "owner_1"}
    sbx_other = {"X-Sandbox-Mode": "true", "X-Sandbox-Session": "attacker_2"}

    async with _make_client() as client:
        # 1. 发起沙盒 SSE 编排流
        resp = await client.post(
            "/api/v1/plans/generate",
            json={"message": "男28岁，膝盖痛，家里有哑铃，想减脂，确认无高危病史"},
            headers=sbx_owner,
        )
        assert resp.status_code == 200
        thread_id = resp.headers["x-thread-id"]

        event_types = [
            json.loads(line.removeprefix("data: "))["type"]
            for line in resp.text.splitlines()
            if line.startswith("data: ")
        ]
        assert "validation_retry" in event_types
        assert "hitl_interrupt" in event_types
        assert event_types[-1] == "done"

        # 2. 防 IDOR：其他会话禁止访问该 thread 快照（403 / 1003）
        forbidden = await client.get(f"/api/v1/agent/threads/{thread_id}/state", headers=sbx_other)
        assert forbidden.status_code == 403
        assert forbidden.json()["code"] == 1003

        # 3. 本人断线恢复拉取快照
        snap = await client.get(f"/api/v1/agent/threads/{thread_id}/state", headers=sbx_owner)
        assert snap.status_code == 200
        data = snap.json()
        assert data["status"] == "awaiting_approval"
        assert data["plan_version"] == 0
        assert data["diet_plan"]["actual_calories"] > 0

        # 4. 乐观锁冲突拦截（409 / 1009）
        conflict = await client.post(
            f"/api/v1/agent/threads/{thread_id}/approve",
            json={"approved": True, "expected_version": 99},
            headers=sbx_owner,
        )
        assert conflict.status_code == 409
        assert conflict.json()["code"] == 1009

        # 5. 正确版本号审批恢复并升级版本
        approved = await client.post(
            f"/api/v1/agent/threads/{thread_id}/approve",
            json={"approved": True, "expected_version": 0},
            headers=sbx_owner,
        )
        assert approved.status_code == 200
        assert approved.json()["approved"] is True
        assert approved.json()["plan_version"] == 1


def test_webhook_token_hash_verification() -> None:
    digest = hash_webhook_token("wh_secret_abc")
    assert digest != "wh_secret_abc"
    assert verify_webhook_token("wh_secret_abc", digest)
    assert not verify_webhook_token("wh_secret_wrong", digest)
