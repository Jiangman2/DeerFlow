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
2. Gateway reads the token from the Kubernetes Secret. It does not make a
   separate login, identity, or database-binding request for this API.
3. The token and `datalake_enabled=true` are attached to this run's runtime
   context. The DataLake tools send the token as the `cnooc.platform_token`
   Cookie on the actual DataLake request; DataLake validates it there.
4. The token is not placed in prompts, run metadata, checkpointed configurable
   state, logs, or responses.

The browser DataLake Cookie flow and its `/token` and `/session` endpoints are
unchanged. Machine requests need only the existing API key; they do not need a
browser Cookie or an owner-ID header. A missing Secret token returns a Gateway
configuration error. Invalid or unauthorized tokens are reported by the actual
DataLake tool request.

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

Local unit tests cover the missing-token response, request-scoped runtime
context, and forwarding the Cookie to DataLake tool requests. A live retrieval
still requires deployment with the Secret and a Gateway network path to the
DataLake service.
