# AI SRE Agent

A real Cloud Run service fails, and an AI agent investigates its real logs and explains the root cause with evidence.

- **demo-shop** is a small shop with three failure buttons: HTTP 500 errors, high latency and a database connection timeout.
- **sre-agent** is a dashboard with an Investigate button. Gemini reads Cloud Logging and Cloud Run details through read-only tools, and the page shows each step live. The result is a report with severity, root cause, quoted log evidence, a timeline, suggested fixes and a postmortem. Every report is saved to Firestore and listed in the incident history.

Built with [Claude Code](https://claude.com/claude-code) and the Google Cloud developer plugin.

**Stack:** Python, FastAPI, Cloud Run, Cloud Logging, Firestore, Secret Manager, Gemini 3.5 Flash (`asia-south1`), Developer Knowledge API.

## Architecture

```mermaid
flowchart LR
    U([User])
    subgraph CR[Cloud Run, asia-south1]
        S[demo-shop]
        A[sre-agent]
    end
    L[(Cloud Logging)]
    V[Log view:<br/>demo-shop only]
    G[Gemini 3.5 Flash]
    K[Developer<br/>Knowledge API]
    F[(Firestore)]
    M[Secret Manager]
    C[Cloud Run<br/>Admin API]

    U -->|passcode: cause a failure| S
    U -->|passcode: investigate| A
    A -->|live steps and report| U
    S -->|JSON logs| L --> V
    V -->|read| A
    C -->|read demo-shop config| A
    A <-->|tool calls| G
    K -->|doc passages| A
    A -->|save incidents| F
    M -.->|passcode| S
    M -.->|passcode, docs key| A
```

## How the agent works

1. **Wait for the logs.** Logs reach Cloud Logging several seconds late. The agent sends one ordinary GET to the shop and waits until that request is searchable, so earlier logs should have arrived too.
2. **Find the latest failure.** Code, not the model, counts failed and slow requests and finds the latest burst. Older errors are withheld from the model, so it can't blame a previous incident.
3. **Investigate.** Gemini chooses from three read-only tools: `query_logs`, `get_service_details` and `search_docs`. It gets at most 8 steps.
4. **Report.** Gemini returns structured JSON that matches a fixed schema.
5. **Verify.** Code checks the report before anyone sees it:
   - Every quote must match a log entry that was actually fetched. Unmatched quotes are dropped.
   - The report becomes **inconclusive** if fewer than two quotes match, none of them is a warning or error, those errors come from an earlier failure, or confidence is below 50.
   - Percentages need measured counts behind them, such as "4 of 6 (67%)".
   - Commands must be plain `gcloud` commands that don't set environment variables or secrets.
   - A doc link needs a passage that exists in the document, supports the diagnosis in a second check, and isn't about another programming language. Otherwise the report says "No directly relevant documentation found".

## Security decisions

| Decision | Why |
|---|---|
| Separate service accounts for the shop, the agent and builds; none has Owner or Editor | A compromise of one stays small |
| The agent has read access to one log view and one service | It can't read other logs or change infrastructure |
| The agent's only write access is to its Firestore database, set by an IAM condition | Needed to save incidents |
| Custom role with only `aiplatform.endpoints.predict` | Lets it call Gemini and nothing else on the platform |
| Suggested fixes are never run | A person decides |
| Logs are treated as untrusted data | The prompt says to ignore instructions in logs, and the tools can't change anything even if that fails |
| The model never writes a URL | Links come only from Developer Knowledge API results |
| Passcode and API key live in Secret Manager; there are no JSON keys | Nothing secret in code, logs or git |
| Passcode on failure and Investigate actions, with attempt limits | The URLs are public, so this protects the budget |
| Neutral endpoint for all three buttons | Request logs can't reveal which button was pressed |
| Lifetime run limit, token budget, timeouts and request size limits | Keeps cost and abuse bounded |

The pages and the incident history can be viewed without the passcode.

## Test results

All investigations ran on the live URLs on 22 December 2026. There were 15 in total: 14 of a real failure and 1 of a healthy shop. The agent was being improved throughout, so **these results span several versions**.

| Scenario | Correct root cause | Time to diagnose |
|---|---|---|
| HTTP 500 errors | 8 of 8 | 18–58 s |
| Database connection timeout | 1 of 1 | 19 s |
| High latency | 3 of 5 | 41–56 s when correct |
| **All failures** | **12 of 14** | |
| Healthy shop | Correctly inconclusive, 1 of 1 | 32 s |

Two of the runs, one HTTP 500 and the healthy shop, used Gemini 3.5 Flash-Lite. The rest used Gemini 3.5 Flash.

### Misses and problems

| Incident | What happened | Fix |
|---|---|---|
| `INC-01B88D14` (latency) | **Miss, inconclusive.** It blamed a database failure from 3 minutes earlier. The evidence check rejected that theory. | Older errors are withheld from the model |
| `INC-1CF49312` (latency) | **Miss, confidently wrong.** It blamed an earlier database failure with 100 out of 100 confidence, because the new logs hadn't arrived. | The agent waits for its own request to appear in the logs |
| `INC-7D6291EF` (HTTP 500) | Right cause, but the evidence came from an identical failure 20 minutes earlier. | Same fix |
| `INC-7AE84FEB` (database) | Right cause, but it reported "3 of 9" failed requests when all 6 had failed. | Same fix, and counts are redone before reporting |
| `INC-80C771E9` (HTTP 500) | Right cause, but it used 69,917 input tokens against a 60,000 limit and suggested a setting it had never seen. | Earlier budget cut-off; such commands are blocked |

After both latency fixes, latency was correct in 3 of 3 runs. The first of those repeated the scenario that had failed, with a database failure about 40 seconds earlier.

### What was not tested

- **HTTP 500 and database timeout on the final version with Gemini.** They were last investigated before the final changes. A dry run without Gemini confirmed that the final code gives the model the right logs and counts for both.
- **The original plan of 3 runs per failure on one version.** It was cut short to save budget.
- **Prompt injection through logs.** The defences are in place, but no live attack was tried.
- **Appearance in a real browser.** The live pages' scripts and buttons were tested in jsdom, which doesn't draw the page.

There are also 29 automated tests, which don't call Gemini.

## Limitations

- **The failures are simulated.** The tax rule and cache faults are built in on purpose. The database timeout is a real connection attempt to a private address where this project has no database.
- **It watches one service**, `demo-shop`, in one region.
- **Confidence is model-reported.** It isn't calibrated: one wrong answer claimed 100 out of 100.
- **The sample is small.** 14 failure runs show that it works, not how often it would in production.
- **Failures close together can merge.** Leave about a minute between different ones.
- **Verification has limits.** It proves that quotes are real, not that the reasoning is right.
- **Wording can be clumsy** where an unsupported percentage was removed, for example "a some slow request rate".
- **Suggested fixes can include guesses** in their plain-language steps, such as an environment variable name that doesn't exist.

## Setup

You need a Google Cloud project with billing, the `gcloud` CLI and Owner access. Run these from the repository root.

```bash
export P=your-project-id R=asia-south1
export SA=$P.iam.gserviceaccount.com
export AGENT=serviceAccount:sre-agent-sa@$SA

gcloud services enable run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com \
  logging.googleapis.com firestore.googleapis.com secretmanager.googleapis.com aiplatform.googleapis.com \
  iam.googleapis.com apikeys.googleapis.com developerknowledge.googleapis.com --project=$P
```

Without an organisation policy that prevents it, Google gives the default compute service account the Editor role. Nothing here uses that account, so remove the role:

```bash
N=$(gcloud projects describe $P --format='value(projectNumber)')
gcloud projects remove-iam-policy-binding $P --role=roles/editor --condition=None \
  --member=serviceAccount:$N-compute@developer.gserviceaccount.com
```

Create the accounts, database, log view and secrets. The secret values are piped, so they are never displayed:

```bash
for a in demo-shop-sa sre-agent-sa build-sa; do gcloud iam service-accounts create $a --project=$P; done
gcloud firestore databases create --location=$R --project=$P
gcloud logging views create demo-shop-view --bucket=_Default --location=global --project=$P \
  --log-filter='resource.type="cloud_run_revision" AND resource.labels.service_name="demo-shop"'

python3 -c "import secrets;print(secrets.token_urlsafe(12),end='')" | \
  gcloud secrets create demo-passcode --data-file=- --project=$P
gcloud services api-keys create --key-id=devknowledge-key --display-name="sre-agent docs" \
  --api-target=service=developerknowledge.googleapis.com --project=$P >/dev/null 2>&1
gcloud services api-keys get-key-string devknowledge-key --location=global --format='value(keyString)' \
  --project=$P | tr -d '\n' | gcloud secrets create devknowledge-api-key --data-file=- --project=$P
```

Grant the least access each account needs:

```bash
gcloud projects add-iam-policy-binding $P --member=serviceAccount:build-sa@$SA \
  --role=roles/run.builder --condition=None
gcloud iam roles create sreAgentPredict --project=$P --title="SRE Agent Predict" \
  --permissions=aiplatform.endpoints.predict --stage=GA
gcloud projects add-iam-policy-binding $P --member=$AGENT \
  --role=projects/$P/roles/sreAgentPredict --condition=None
gcloud projects add-iam-policy-binding $P --member=$AGENT --role=roles/datastore.user \
  --condition="expression=resource.name==\"projects/$P/databases/(default)\",title=incidents-db"
gcloud logging views add-iam-policy-binding demo-shop-view --bucket=_Default --location=global \
  --member=$AGENT --role=roles/logging.viewAccessor --project=$P
for m in serviceAccount:demo-shop-sa@$SA $AGENT; do
  gcloud secrets add-iam-policy-binding demo-passcode --member=$m \
    --role=roles/secretmanager.secretAccessor --project=$P
done
gcloud secrets add-iam-policy-binding devknowledge-api-key --member=$AGENT \
  --role=roles/secretmanager.secretAccessor --project=$P
```

Deploy. If the first deploy says the source bucket doesn't exist, run it again:

```bash
gcloud run deploy demo-shop --source=./demo-shop --region=$R --project=$P \
  --service-account=demo-shop-sa@$SA --build-service-account=projects/$P/serviceAccounts/build-sa@$SA \
  --min=0 --max=2 --cpu=1 --memory=512Mi --concurrency=40 --timeout=60 --no-invoker-iam-check \
  --set-secrets=DEMO_PASSCODE=demo-passcode:latest --set-env-vars=GOOGLE_CLOUD_PROJECT=$P

gcloud run services add-iam-policy-binding demo-shop --region=$R --project=$P \
  --member=$AGENT --role=roles/run.viewer

gcloud run deploy sre-agent --source=./sre-agent --region=$R --project=$P \
  --service-account=sre-agent-sa@$SA --build-service-account=projects/$P/serviceAccounts/build-sa@$SA \
  --min=0 --max=2 --cpu=1 --memory=512Mi --concurrency=10 --timeout=300 --no-invoker-iam-check \
  --set-secrets=DEMO_PASSCODE=demo-passcode:latest,DEVKNOWLEDGE_API_KEY=devknowledge-api-key:latest \
  --set-env-vars=GOOGLE_CLOUD_PROJECT=$P,GEMINI_LOCATION=$R,GEMINI_MODEL=gemini-3.5-flash,RUN_LIMIT=20
```

`RUN_LIMIT` is the lifetime number of investigations allowed per model. To see the passcode, open Secret Manager in the Cloud Console.

### Tests

```bash
python3 -m venv .venv && .venv/bin/pip install -r sre-agent/requirements.txt pytest
.venv/bin/python -m pytest tests                                          # offline

export GOOGLE_CLOUD_PROJECT=$P
.venv/bin/python tests/trigger.py SHOP_URL 2                              # cause a failure: 1, 2 or 3
.venv/bin/python tests/dry_run.py                                         # what the model would see, no Gemini
npm i --no-save jsdom && node tests/ui.mjs SHOP_URL AGENT_URL 2           # full run, uses one investigation
```

## Cleanup

This permanently deletes everything created above, including the incident history.

```bash
gcloud run services delete demo-shop --region=$R --project=$P
gcloud run services delete sre-agent --region=$R --project=$P
gcloud artifacts repositories delete cloud-run-source-deploy --location=$R --project=$P
gcloud storage rm --recursive gs://run-sources-$P-$R
gcloud firestore databases delete --database='(default)' --project=$P
gcloud secrets delete demo-passcode --project=$P
gcloud secrets delete devknowledge-api-key --project=$P
gcloud services api-keys delete devknowledge-key --location=global --project=$P
gcloud logging views delete demo-shop-view --bucket=_Default --location=global --project=$P

gcloud projects remove-iam-policy-binding $P --member=serviceAccount:build-sa@$SA --role=roles/run.builder --all
gcloud projects remove-iam-policy-binding $P --member=$AGENT --role=roles/datastore.user --all
gcloud projects remove-iam-policy-binding $P --member=$AGENT --role=projects/$P/roles/sreAgentPredict --all
gcloud iam roles delete sreAgentPredict --project=$P
for a in demo-shop-sa sre-agent-sa build-sa; do gcloud iam service-accounts delete $a@$SA --project=$P; done
```

The source bucket and the `cloud-run-source-deploy` repository are shared by all source deployments in the project and region. Keep them if other services use them.
