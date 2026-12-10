# Google user authentication

The gateway now verifies a Google account ID token on every route except
`GET /health`. The token must be signed by Google, unexpired, issued by Google's
OAuth issuer, and intended for the configured **Web OAuth client ID**. Android
Credential Manager requests that ID token using the same server client ID.
No client secret, service-account key, or developer IAM token belongs in the app.

## Configuration

```sh
export GOOGLE_WEB_CLIENT_ID='YOUR_WEB_CLIENT_ID.apps.googleusercontent.com'
export AUTH_MODE=google
```

`AUTH_MODE` defaults to `google`. Missing or invalid audience configuration rejects
protected requests with 503. Missing/invalid credentials return 401 with
`WWW-Authenticate: Bearer`; certificate-network outages return 503. HTTP bearer
credentials must be sent only over HTTPS outside explicit local development.
Google certificate responses are cached according to their HTTP cache headers;
verification runs in a worker thread with a bounded certificate HTTP timeout.
Neither authorization headers nor claims are logged.

`GET /v1/auth/me` returns `{user_id, email, name}` from verified claims. `user_id`
is Google's stable `sub`, never an email or a value supplied in a request body.
POST `/v1/tasks` records that subject as the owner. GET `/v1/tasks/{task_id}`
returns 404 for both unknown IDs and another user's tasks. Existing in-memory
storage and task/result JSON are preserved; restart and multi-instance task
persistence remain a separate follow-up.

Skill mutations affect the shared prompt store. Ordinary signed-in users cannot
POST/PUT/DELETE `/v1/skills`. To permit an administrator explicitly, configure
`AUTH_ADMIN_SUBJECTS` with comma-separated verified Google `sub` identifiers.
Keep it unset for a calendar-only pilot. Documentation/OpenAPI and skill reads
also require authentication.

## Test without cloud/model calls

Using Python 3.12:

```sh
python3.12 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
python -m unittest discover -s tests -v
```

Tests generate a temporary RSA key and exercise the real `google-auth` signature,
audience, issuer, issued-at and expiry checks using local certificate fixtures.
They also cover missing credentials, task ownership, admin access and secure
configuration. No real user tokens, model requests, or calendar writes occur.

For the old local Ollama workflow only, explicitly set `AUTH_MODE=development`.
This mode is forbidden when Cloud Run's `K_SERVICE` variable is set, even if an
audience was accidentally omitted. Do not deploy with this mode.

## Safe Cloud Run rollout

1. Register/configure the Google Auth Platform consent screen and Web/Android
   OAuth clients. The Android registration must match the package and signing
   SHA-1; only the public Web client ID is shared with backend and app. Configure
   test users while the consent screen is in testing.
2. Build/test this backend source and its updated Dockerfile. Review the image
   and deployment configuration before making any live changes.
3. Deploy the verified image **while Cloud Run remains IAM-private**, with
   `AUTH_MODE=google` and `GOOGLE_WEB_CLIENT_ID` set. Preserve existing model,
   Vertex, service account, CPU and scaling settings. Do not enable public access
   before the application-level verifier is deployed/configured.
4. Through the existing developer IAM proxy, check `/health`, then request
   `/v1/auth/me` with no application user token: expect 401 (not 200/503). In this
   staged check, the proxy can put its IAM credential in `X-Serverless-Authorization`
   while forwarding `Authorization` for the Google user token, or exercise the
   verifier from inside the container. A proxy that overwrites `Authorization`
   cannot be used to validate both authentication layers simultaneously.
5. Only after these checks, allow network invocation at the Cloud Run IAM layer.
   The application still rejects unauthenticated task access. Cloud Run IAM
   authentication is a distinct layer; a normal Google account ID token for the
   mobile OAuth client does not satisfy its private-service invocation check.
6. Check the direct HTTPS URL: missing/invalid tokens must return 401; a real
   Google app login must reach `/v1/auth/me`, create and poll its own task; a
   second user's token must not read it. Confirm the phone works without USB or
   `adb reverse`, preview remains required, and the calendar title/start/end
   prefill is correct before saving any real event.

Do not disable the verifier or fall back to unauthenticated execution to work
around an OAuth/configuration error. Keep the old revision/image reference for
rollback; returning to an old unauthenticated image requires restoring IAM-private
invocation first.

References: [Google backend token verification](https://developers.google.com/identity/sign-in/android/backend-auth),
[Cloud Run end-user authentication](https://docs.cloud.google.com/run/docs/authenticating/end-users),
[google-auth verification and certificate caching](https://google-auth.readthedocs.io/en/latest/reference/google.oauth2.id_token.html).
