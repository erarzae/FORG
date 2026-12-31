# Gemini for private repositories

Gemini is FORG's default provider. It is called from two places, each with its own copy of the key:

| Use | Where the key is | Model |
| - | - | - |
| Planning, and coding with `FORG_AGENT_RUNTIME=backend` | `GEMINI_API_KEY` in the backend's `.env` | `GEMINI_MODEL` |
| The agent inside the Sprite | Token of the Custom API connector in Sprites | `GEMINI_MODEL`, if the connector allows it |

The key never enters a Sprite, the browser, or a log.

## Use a key with billing

Use a project with billing for private code. Google's [terms](https://ai.google.dev/gemini-api/terms) treat unpaid use differently: it may use what is sent to improve its products, and people may read it. The free tier also allows few requests per minute and per day, and one coding run makes a dozen or more.

Limits count per project, not per key. A second key of the same project does not help.

1. In [Google AI Studio](https://aistudio.google.com/projects), choose or create a project and select **Set up billing**. Set a spending limit there.
2. Create an API key in that project, and restrict it to the Gemini API.
3. Put it into `GEMINI_API_KEY` in the backend's `.env`, and restart the API.
4. In Sprites, open the Custom API connector of Gemini and replace its token with the same key. Without this step, the agent keeps using the old project.
5. Check in AI Studio that the project shows a paid tier and its [rate limits](https://aistudio.google.com/rate-limit).

Never commit the key.

## Settings

| Variable | Default | Meaning |
| - | - | - |
| `AI_PROVIDER` | `gemini` | The provider. FORG never switches by itself |
| `GEMINI_MODEL` | `gemini-3.5-flash-lite` | The model for planning and coding |
| `GEMINI_THINKING_LEVEL` | `high` | How much it thinks. Leave it empty for a model that refuses this parameter |
| `GEMINI_TIMEOUT_SECONDS` | `90` | For one plan |
| `GEMINI_CODING_TIMEOUT_SECONDS` | `150` | For one proposal, with `FORG_AGENT_RUNTIME=backend` |
| `GEMINI_MAX_RETRIES` | `3` | Repeated requests for one answer |
| `GEMINI_RATE_LIMIT_WAIT_SECONDS` | `60` | How long one answer may wait for a limit per minute, in total |

Restart the API after a change. The last four apply to the backend only.

**After changing `GEMINI_MODEL`, change the connector too.** Its access policy allows only `/v1beta/models/<GEMINI_MODEL>*`, so that a run with another model ends with `connector_denied`. [Setting up the connectors](sprite-agent.md#setting-up-the-connectors) shows how.

## What happens at a limit

| Google answers | FORG |
| - | - |
| Limit per minute | Waits as long as Google says, up to the limits above. Then: "rate limit", with the number of seconds and a `Retry-After` header |
| Daily quota, no free use of the model, or no credit left | Does not repeat the request, and says that the quota is used up |
| Overloaded (503) | Repeats with growing pauses, then says that Gemini is busy |
| No answer in time | Does not repeat the request |

The backend logs the model, the number of requests, and the tokens of every answer, without its content. The review of a coding run shows the agent's calls and tokens.
