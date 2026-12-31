# The agent inside the Sprite

FORG's coding agent runs inside the temporary Sprite of its execution. The backend starts it, waits for its proposal, and verifies that proposal by itself.

| Part | Where | File |
| - | - | - |
| Model and function loop | Sprite | `execution/agent_runtime.py` |
| Job, start command, reading the report | Backend | `execution/sprite_agent.py` |
| Approval, access, lease, verification, result | Backend | `execution/coding.py` |

## What it does

1. The backend uploads the runtime and a job, and starts it as root after comparing both hashes. The job names the task, the plan, the permitted files, and the approved checks. It holds no credentials, and no file contents except the agent's own changes when they are corrected.
2. The agent runs `sprite-env connectors find` for GitHub and for the model. It accepts only an address of the Sprite's own gateway, `http://sprite.internal/v1/gateway/<provider>/<id>`.
3. Before it sends any code, it asks the model connector for the model's name. Another answer ends the run.
4. The model works by calling functions: `list_files`, `read_file`, `search`, `edit_file`, `write_file`, `delete_file` if approved, `github_reference`, `record_cases`, `run_checks`, and `finish`. There is no shell.
5. `run_checks` builds a clean workspace and runs every approved check, with the same isolation as in the backend's own verification. It can run once, plus the approved corrections, of which there are two unless the owner chooses fewer. Changes that already failed are refused without using up a run.
6. The agent prints one report: the changed files, the summary, the steps, and the state of each connector.

It reads only root's verified copy of the snapshot, never the workspace, because code from the repository could replace files there with links.

## What the backend does not believe

The report is a proposal. The backend refuses it unless its form, its number of rounds, and every path fit the approval. It then writes the files again from root's copy, compares the diff, and runs every check once more. Only that decides the result.

If the backend's own checks fail and corrections are left, the agent is started once more in the same Sprite. It gets its last changes, every version that failed before, its recorded cases, and the output of the failed checks with the telling lines first. All sessions together never use more check runs than were approved. A session without a usable or new proposal ends the work, and the last version that the backend verified is what the owner sees.

Lease, cancellation, approval, and the owner's access to the repository are checked before the agent starts, and again while it works: cancellation every 2 seconds, GitHub access every 60 seconds. If one of them fails, the request is abandoned and the Sprite deleted.

## Passed tests are not proof

Tests that the agent wrote for its own code only show what it thought of. On a real Sprite its code once passed all of them and still broke two rules of the format. So, if the approval lets it write tests:

- **Cases.** With `record_cases` it matches every requirement of the plan, and malformed, boundary, and wrong-type input, to a line of a test. Checks are held back at most twice while something is missing.
- **Review.** Before the first check run it is told once to vary one valid input in fixed ways and to go through its code for each. This is the same for every task; the agent knows nothing about particular formats.
- **Expectations stay.** If one that was in the tests disappears or changes, also by being commented out, the run is held back once. If the agent insists, the owner is shown the line.

None of this uses a check run, and none of it can block the work for good. The backend looks for each named test in the files it verified, and the review shows who wrote the tests, requirements without a test, cases without a test, removed expectations, and whether a later version failed. **It does not judge whether a test is good.** Read the changes.

The default model thinks as little as possible unless it is asked to, so FORG asks for `GEMINI_THINKING_LEVEL=high`.

## Connectors

| Connector | Used for | Without it |
| - | - | - |
| Gemini, as a Custom API connector | Every model call of the agent | The run fails with `connector_missing` |
| GitHub | Reading public reference files from `FORG_AGENT_GITHUB_REPOSITORIES` | The agent works without that function |

**The GitHub connector gives nobody access to a repository.** Its credential belongs to the organization, not to a developer. FORG therefore uses it only for FORG's own synthetic repositories, only to read, and only for the listed repositories that GitHub reports as public. The model never sees its address. Developers' repositories still come only through the [GitHub App](github-app.md), with each developer's own permission.

## Setting up the connectors

You need to be an administrator of the Sprites organization. FORG never creates or changes a connector.

1. In the Fly.io dashboard, open **Connectors**, **Add connection**, **Custom API**:
   - Base URL: `https://generativelanguage.googleapis.com`
   - Token: a Gemini API key, sent in the custom header `x-goog-api-key`
2. Set its access policy to the name prefix `forg-`, which starts every name that FORG gives a temporary Sprite (`forg-task-…`), and the allowed endpoint `/v1beta/models/<GEMINI_MODEL>*`.
3. For GitHub, set the name prefix `forg-` **together with** the allowed endpoints `/repos/nodejs/node` and `/repos/nodejs/node/contents/*`.

Endpoint lists can only be set through the [Connectors API](https://docs.fly.io/sprites/concepts/connectors.md#automating-with-the-api). Send the prefix and the list in one request, so that the connector is never open without its limits:

```bash
curl -X PUT "https://api.sprites.dev/v1/oauth/connections/<id>" \
  -H "Authorization: Bearer $SPRITES_TOKEN" -H "Content-Type: application/json" \
  -d '{"access_policy": {"name_prefix": "forg-", "allowed_endpoints": ["/repos/nodejs/node", "/repos/nodejs/node/contents/*"]}}'
```

A GitHub connector with the `repo` scope can write to every repository of the account that connected it. Without the endpoint list, only FORG's own code would stand between a FORG Sprite and those repositories.

## Limitations

1. **The free tier of Gemini allows few requests per minute.** One run makes a dozen or more. The agent waits as long as Google says, or 20 and then 40 seconds, and stops with `model_rate_limited` if that is not enough. A used-up quota ends the run at once with `model_quota_exhausted`, and a model that stays overloaded with `model_busy`. See [Gemini for private repositories](gemini.md).
2. **The deny-all network policy stays on.** It let `sprite.internal` through when this was tried on a real Sprite on 30 December 2026, but the Sprites documentation does not promise it. If that changes, the run fails with `connector_unreachable`. FORG does not loosen the policy by itself.
3. **Progress arrives at the end.** The steps are shown when the agent has finished.
4. **The agent has 9 minutes**, checks included. If time runs out, the last version that it checked is verified; without one, the run fails.
5. **Planning still runs in the backend**, with `GEMINI_API_KEY`. A plan is refused if one quote from the repository is not exact. The model is told which one and may correct its plan twice; the check stays the same.
6. **Model calls cost money outside FORG's limits.** One run makes at most 40 turns, with at most five retries each while the model is overloaded, and two at a rate limit. The review shows the calls and tokens of a run.
