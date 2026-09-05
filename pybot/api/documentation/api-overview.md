# Discord Bot Advanced API Documentation

Enterprise-grade AI capabilities exposed as a REST API for the
**25VID Event Scheduler V2** bot.  Integrate custom systems, deploy custom
agents, run Copilot Studio Labs experiments, process frontier-class tasks and
operate the service through a single authenticated surface.

- **Base URL:** `http://<host>:<port>/` (host and port are configured via `.env`)
- **Content Type:** `application/json` for all requests and responses
- **Versioning:** the `/api/` prefix is version-pinned by convention
  (`/api/v1/` reserved for future breaking releases)

---

## Authentication

Every request must present a Bearer token:

```bash
curl -H "Authorization: Bearer your-api-key-here" \
     -H "Content-Type: application/json" \
     http://127.0.0.1:<enter here>/api/maintenance/health
```

Configure tokens in `.env`:

| Variable            | Purpose                                     |
| ------------------- | ------------------------------------------- |
| `BOT_API_TOKEN`     | Primary token (premium tier, 500 req/min)   |
| `BOT_API_TOKENS`    | `tier:token` CSV for multiple credentials   |

```dotenv
BOT_API_TOKEN=premium-secret-token
BOT_API_TOKENS=standard:dev-token,enterprise:admin-token
```

### Rate Limits

| Tier       | Requests / minute |
| ---------- | ----------------- |
| Standard   | 100               |
| Premium    | 500               |
| Enterprise | Unrestricted      |

Limits are tracked per token on a sliding 60-second window.  When exceeded a
`429` response includes a `Retry-After` header.  Current tier and remaining
quota are echoed on every response header:

```
X-Rate-Limit-Tier: premium
X-Rate-Limit-Limit: 500
X-Rate-Limit-Remaining: 498
```

---

## Quick Start: Deploy a Custom Agent

```bash
curl -X POST http://127.0.0.1:<enter here>/api/agents/deploy \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer premium-secret-token" \
  -d '{
    "agentName": "CommunityAssistant",
    "behaviorProfile": {
      "personality": "friendly",
      "responseStyle": "detailed",
      "languages": ["en", "es"],
      "domainKnowledge": ["community management"]
    },
    "capabilities": {
      "naturalLanguage": true,
      "dataProcessing": ["json", "csv"]
    },
    "deployment": {
      "targetServers": ["123456789012345678"],
      "permissions": ["SendMessages", "ReadMessages"],
      "rateLimits": 60
    }
  }'
```

Response:

```json
{
  "error": "ok",
  "message": "Agent 'agt_9f2b81c4e712' deployed.",
  "details": {
    "agentId": "agt_9f2b81c4e712",
    "deploymentStatus": "active",
    "endpoint": "https://bot-api.example.com/api/agents/agt_9f2b81c4e712",
    "webhookSignature": "c2f62d998013b0f4d0f32a8e3c4cf4cc",
    "healthCheck": "https://bot-api.example.com/api/agents/agt_9f2b81c4e712/health"
  },
  "requestId": "req_1700000000000_12345"
}
```

---

## Endpoints

### Copilot Studio Labs

#### `POST /api/copilot/experiments`

Initiate a new AI experiment in a controlled lab environment.

| Parameter                  | Type   | Constraints                                          |
| -------------------------- | ------ | --------------------------------------------------- |
| `modelType`                | string | `gpt-4`, `claude-3`, `custom-innovative`            |
| `experimentType`           | string | `prompt-engineering`, `fine-tuning`, `behavior-analysis` |
| `safetyLevel`              | string | `standard`, `enhanced`, `maximum`                   |
| `serverId`                 | string | Discord server identifier                           |
| `duration`                 | number | hours, `1`-`168`                                    |

**Response:** `experimentId`, `status`, `estimatedCompletion`,
`resourceAllocation` (compute/memory/storage).

#### `GET /api/copilot/experiments/:experimentId/status`

Monitor real-time progress.

**Response:** `experimentId`, `progress` (0-100), `currentPhase`, `metrics`
(accuracy, responseTime, resourceUsage, cost), `alerts`.

```bash
curl -H "Authorization: Bearer premium-secret-token" \
     http://127.0.0.1:<enter here>/api/copilot/experiments/exp_9f2b81c4e712/status
```

### Custom Agents

#### `POST /api/agents/deploy`

Deploy a custom-built AI agent to one or more Discord servers.  See the
Quick Start example above.  Returns `agentId`, `deploymentStatus`, `endpoint`,
`webhookSignature`, `healthCheck`.

#### `PUT /api/agents/:agentId/behavior`

Live-update agent behavior patterns.

| Parameter            | Type   | Constraints                              |
| -------------------- | ------ | ---------------------------------------- |
| `stimulusResponse`   | array  | input-output mappings                    |
| `learningRate`       | number | `0.01`-`0.99`                            |
| `adaptationSpeed`    | string | `slow`, `medium`, `fast`, `immediate`    |
| `personaAdjustments` | object | trait modifications                      |

**Response:** `updatedBehaviors`, `trainingDataPoints`,
`estimatedImprovement`, `nextEvolutionCycle`.

#### `GET /api/agents/:agentId/health`

Health check for the deployed agent.

### Frontier AI

#### `POST /api/frontier/process`

Process complex tasks through the advanced frontier engine.  The engine runs
locally (heuristic) unless a remote provider is mounted, enabling full use of
the surface in the public repository.  The `metadata.engine` field reports
the execution backend.

| Parameter                     | Type    | Constraints                                        |
| ----------------------------- | ------- | ------------------------------------------------- |
| `taskType`                    | string  | `reasoning`, `synthesis`, `creative`, `analytical`, `prediction` |
| `complexity`                  | number  | `1`-`10`                                          |
| `input.text`                  | string  | ≤ 4096 chars                                      |
| `input.Context`               | object  | conversation history, server data                 |
| `input.requirements`          | array   | constraints and goals                             |
| `advancedOptions.model`       | string  | `gpt-4-turbo`, `claude-3-opus`, `custom-trained`  |
| `advancedOptions.temperature` | number  | `0`-`2`                                           |
| `advancedOptions.maxTokens`   | number  | up to 131072                                      |
| `advancedOptions.reasoningSteps` | boolean | chain-of-thought                             |
| `advancedOptions.multiModal`  | boolean | text + image                                      |

**Response:** `result`, `confidence`, `reasoning` (array of steps),
`metadata` (tokensUsed, processingTimeMs, modelVersion, safetyScore).

#### `POST /api/frontier/batch`

Enqueue large-scale batch work.

| Parameter  | Type   | Constraints                                   |
| ---------- | ------ | --------------------------------------------- |
| `tasks`    | array  | 1-500 processing requests                     |
| `priority` | string | `low`, `normal`, `high`, `critical`           |
| `callback` | string | webhook URL for completion notification       |

**Response:** `batchId`, `queuePosition`, `estimatedCompletion`,
`dedicatedResources`.

### Maintenance

#### `POST /api/maintenance/mode`

Enable or disable maintenance mode.

| Parameter              | Type   | Constraints                                      |
| ---------------------- | ------ | ------------------------------------------------ |
| `mode`                 | string | `read-only`, `full-shutdown`, `limited-functionality`, `degraded-performance`, `none` |
| `scope.servers`        | array  | Discord server IDs or `all`                      |
| `scope.features`       | array  | `ai-endpoints`, `agents`, `copilot-labs`, `database`, `webhooks` |
| `scope.duration`       | number | minutes                                          |
| `messaging.userNotification` | string | shown to users                            |
| `messaging.adminNotification` | array | email / discord / webhook destinations      |
| `messaging.emergencyMode`    | boolean |                                        |
| `rollbackPlan`         | string | recovery procedure                               |

**Response:** `modeId`, `activationTime`, `affects` (servers/users),
`rollbackPlan`.

#### `GET /api/maintenance/health`

Comprehensive system health monitoring across the API, database, AI models,
Discord gateway, Copilot Labs and deployed agents; includes `alerts` and a
`performance` block with aggregated request metrics.

---

## Error Handling

Standard HTTP status codes:

| Status | Meaning            |
| ------ | ------------------ |
| 200    | Success            |
| 400    | Bad Request        |
| 401    | Unauthorized       |
| 404    | Not Found          |
| 405    | Method Not Allowed |
| 422    | Validation Failed  |
| 429    | Rate Limit Exceeded |
| 500    | Internal Error     |

Every error response carries the same envelope:

```json
{
  "error": "validation_error",
  "message": "Missing required field(s): taskType.",
  "details": null,
  "requestId": "req_1700000000000_12345"
}
```

## Webhook Support

Asynchronous endpoints accept a `callback` webhook URL.  Callbacks are signed
with `HMAC-SHA256`; verify with the shared secret (derived from the token):

```json
{
  "callback": "https://your-system.com/webhook",
  "events": ["completion", "error", "progress"]
}
```

Delivered as `POST` requests with headers:

```
X-Webhook-Signature: sha256=<hex>
X-Webhook-Event: completion
```

### Signature Verification

```python
import hashlib
import hmac

def verify(payload: bytes, signature: str, secret: str) -> bool:
    digest = hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()
    return hmac.compare_digest(f"sha256={digest}", signature)
```

## Monitoring

Each response carries request tracing and rate-limit headers; the
`/api/maintenance/health` endpoint aggregates request counts, latencies and
error rates.  Successful responses also return `X-Request-Id` for log
correlation.

## Security

- **CORS** — configurable allow-list of origins (`BOT_API_CORS_ORIGINS`, default `*`)
- **Input validation** — every field is type/range checked; oversized inputs rejected
- **Injection safety** — structured endpoints operate on in-memory registries;
  no raw SQL is constructed from request data
- **Webhooks** — mandatory HMAC signature verification for callbacks