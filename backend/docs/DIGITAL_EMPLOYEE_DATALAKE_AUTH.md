# Digital Employee API DataLake authorization

The machine endpoint can use a centrally configured DataLake platform token:

```text
DIGITAL_EMPLOYEE_DATALAKE_PLATFORM_TOKEN
```

This is a single service-account mode. Every caller authorized by the Digital
Employee API key can use the DataLake access of the DeerFlow account to which
this token is already bound. It is not per-caller identity isolation. Do not
reuse a person's token as a general production credential without approval from
the platform owner.

## Request flow

1. Gateway authenticates `Authorization: Bearer ...` with the existing Digital
   Employee API key.
2. Gateway reads the platform token from the Kubernetes Secret and checks it
   with the existing CNOOC token-check API.
3. Gateway resolves the CNOOC/IAM identity to an existing, active DeerFlow user
   and verifies both the existing SHA-256 token binding and the platform/user
   identity match. It does not create or replace a database binding.
4. The verified user and token are attached to this request only. `start_run`
   uses that user for thread ownership and runtime identity.
5. The run receives `datalake_enabled=true` only after these checks. The
   DataLake tools send the same token as the `cnooc.platform_token` Cookie on
   their upstream request. The token is not placed in prompts, run metadata,
   checkpointed configurable state, logs, or responses.

The browser DataLake Cookie flow and its `/token` and `/session` endpoints are
unchanged. Machine requests do not need a browser Cookie or an owner-ID header;
the configured token determines the service account. Missing, invalid,
unbound, mismatched, or unauthorized credentials fail closed with a structured
error.

## Kubernetes configuration

Store the token in the existing `digital-employee-chat-config` Secret as
`DIGITAL_EMPLOYEE_DATALAKE_PLATFORM_TOKEN`. Add or update only this key; do not
replace the Secret because it also contains the existing API settings. Confirm
the Gateway Deployment already imports this Secret before restarting the
Deployment. The raw token must never be committed to Git or printed in logs.

After updating the Secret, restart the Gateway Deployment so the process reads
the new environment value. Build and roll out the Gateway image containing the
code changes; no frontend, Nginx, or database migration is needed.

## Validation

Local unit tests cover identity resolution, user binding, request-scoped
runtime context, and forwarding the Cookie to DataLake tool requests. A live
end-to-end retrieval still requires deployment with the Secret and a Gateway
network path to the CNOOC identity and DataLake services.
