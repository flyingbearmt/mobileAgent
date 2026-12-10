import asyncio
import json
import os
from pathlib import Path
import sys
import time
import unittest
from unittest.mock import patch

import httpx
from google.auth import crypt, jwt
import rsa

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import authentication
import main

CLIENT_ID = "123456789012-test-client.apps.googleusercontent.com"


class CertificateResponse:
    status = 200
    data = b""


class AuthenticationTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        public, private = rsa.newkeys(2048)
        cls.signer = crypt.RSASigner.from_string(private.save_pkcs1(), key_id="test-key")
        cls.public = public.save_pkcs1().decode()

    def setUp(self):
        self.environment = patch.dict(os.environ, {"GOOGLE_WEB_CLIENT_ID": CLIENT_ID}, clear=True)
        self.environment.start()
        main._tasks.clear()

        def cert_request(*args, **kwargs):
            response = CertificateResponse()
            response.data = json.dumps({"test-key": self.public}).encode()
            return response

        self.certificates = patch.object(authentication, "_google_request", return_value=cert_request)
        self.certificates.start()

        async def no_model_call(task_id):
            return None

        self.model = patch.object(main, "_run_task", side_effect=no_model_call)
        self.model.start()
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="https://gateway.test")

    async def asyncTearDown(self):
        await self.client.aclose()
        self.model.stop()
        self.certificates.stop()
        self.environment.stop()

    def token(self, subject="user-a", **changes):
        now = int(time.time())
        claims = {"iss": "https://accounts.google.com", "aud": CLIENT_ID, "iat": now - 10,
                  "exp": now + 3600, "sub": subject, "email": subject + "@example.test", "name": "Test User"}
        claims.update(changes)
        return jwt.encode(self.signer, claims).decode()

    def headers(self, subject="user-a", **changes):
        return {"Authorization": "Bearer " + self.token(subject, **changes)}

    async def test_valid_signed_google_token_provides_verified_subject(self):
        response = await self.client.get("/v1/auth/me", headers=self.headers())
        self.assertEqual(200, response.status_code)
        self.assertEqual("user-a", response.json()["user_id"])
        self.assertEqual("user-a@example.test", response.json()["email"])

    async def test_missing_invalid_expired_wrong_issuer_and_audience_are_rejected(self):
        variants = [None, "Bearer not-a-token", "Basic invalid", "Bearer ",
                    "Bearer " + self.token(aud="other.apps.googleusercontent.com"),
                    "Bearer " + self.token(iss="https://attacker.example"),
                    "Bearer " + self.token(exp=int(time.time()) - 1),
                    "Bearer " + self.token(iat=int(time.time()) + 300),
                    "Bearer " + self.token(sub=""), "Bearer " + self.token(sub=None)]
        for authorization in variants:
            with self.subTest(authorization=authorization[:25] if authorization else "missing"):
                headers = {"Authorization": authorization} if authorization is not None else {}
                response = await self.client.get("/v1/auth/me", headers=headers)
                self.assertEqual(401, response.status_code)
                self.assertEqual("Bearer", response.headers["www-authenticate"])
                self.assertEqual("Sign in with Google to continue", response.json()["detail"])

    async def test_bad_signature_and_unsigned_token_are_rejected(self):
        valid = self.token()
        head, body, signature = valid.split(".")
        # Change signed payload while keeping the signature: real RSA verification must fail.
        claims = {"iss": "https://accounts.google.com", "aud": CLIENT_ID, "sub": "attacker",
                  "iat": int(time.time()) - 10, "exp": int(time.time()) + 3600}
        import base64
        encoded = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
        for token in (head + "." + encoded + "." + signature,
                      "eyJhbGciOiJub25lIn0." + encoded + "."):
            response = await self.client.get("/v1/auth/me", headers={"Authorization": "Bearer " + token})
            self.assertEqual(401, response.status_code)

    async def test_owner_is_server_assigned_and_other_users_cannot_poll(self):
        response = await self.client.post("/v1/tasks", headers=self.headers(), json={
            "instruction": "Coffee with Alex", "owner_id": "user-b",
            "context": {"owner_id": "user-b"}, "capabilities": {"user_id": "user-b"}})
        self.assertEqual(200, response.status_code)
        task_id = response.json()["task_id"]
        self.assertNotIn("owner_id", response.json())
        self.assertEqual("user-a", main._tasks[task_id]["owner_id"])
        own = await self.client.get("/v1/tasks/" + task_id, headers=self.headers())
        foreign = await self.client.get("/v1/tasks/" + task_id, headers=self.headers("user-b"))
        missing = await self.client.get("/v1/tasks/no-such-task", headers=self.headers("user-b"))
        self.assertEqual(200, own.status_code)
        self.assertEqual(404, foreign.status_code)
        self.assertEqual(404, missing.status_code)
        self.assertEqual(foreign.json(), missing.json())

    async def test_task_creation_requires_token_and_preserves_wire_contract(self):
        rejected = await self.client.post("/v1/tasks", json={"instruction": "test"})
        self.assertEqual(401, rejected.status_code)
        self.assertEqual({}, main._tasks)
        accepted = await self.client.post("/v1/tasks", headers=self.headers(), json={"instruction": "test"})
        self.assertEqual({"task_id", "status", "stage", "progress", "result", "error", "created_at", "updated_at"}, set(accepted.json()))

    async def test_global_skill_mutations_require_explicit_admin_subject(self):
        for method, path in (("POST", "/v1/skills"), ("PUT", "/v1/skills/example"), ("DELETE", "/v1/skills/example")):
            response = await self.client.request(method, path, headers=self.headers())
            self.assertEqual(403, response.status_code)
        with patch.dict(os.environ, {"AUTH_ADMIN_SUBJECTS": "user-a"}):
            # Empty body reaches endpoint validation only after passing the admin gate.
            response = await self.client.post("/v1/skills", headers=self.headers())
            self.assertEqual(422, response.status_code)

    async def test_docs_and_unknown_paths_are_also_protected(self):
        for path in ("/docs", "/redoc", "/openapi.json", "/v1/skills", "/does-not-exist"):
            response = await self.client.get(path)
            self.assertEqual(401, response.status_code)
        response = await self.client.get("/health")
        self.assertEqual(200, response.status_code)
        self.assertEqual({"status": "ok"}, response.json())

    async def test_missing_audience_unknown_mode_and_cloud_development_mode_fail_closed(self):
        for settings in ({"GOOGLE_WEB_CLIENT_ID": ""}, {"AUTH_MODE": "invalid"},
                         {"AUTH_MODE": "development", "K_SERVICE": "cloud-service"}):
            with patch.dict(os.environ, settings):
                response = await self.client.get("/v1/auth/me", headers=self.headers())
                self.assertEqual(503, response.status_code)

    async def test_explicit_local_development_mode_preserves_local_workflow(self):
        with patch.dict(os.environ, {"AUTH_MODE": "development", "GOOGLE_WEB_CLIENT_ID": ""}):
            response = await self.client.post("/v1/tasks", json={"instruction": "local test"})
            self.assertEqual(200, response.status_code)
            polled = await self.client.get("/v1/tasks/" + response.json()["task_id"])
            self.assertEqual(200, polled.status_code)
            self.assertEqual("local-development", main._tasks[response.json()["task_id"]]["owner_id"])


if __name__ == "__main__":
    unittest.main()
