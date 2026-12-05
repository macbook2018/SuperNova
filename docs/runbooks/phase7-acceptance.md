# Phase 7 on Aliyun staging

Run the script on the staging host from the deployment directory. It acquires the deployment lock, checks the deployed SHA and compares live API, Console, manager and AstrBot image IDs with the registry digests in that SHA's release manifest.

```sh
cd /opt/supernova-staging
python3 ./accept-phase7.py "$(cat .last_successful_tag)"
```

The Aliyun host uses Python 3.6.8. To repeat acceptance after updating only this test script, run the verified copy by its absolute path from `/opt/supernova-staging` and pass the full SHA of the application release under test. Save the new output separately so the original attempt remains available for comparison.

## Test tenants

The default creates and reuses two dedicated QA tenants through normal registration. Their generated passwords and synthetic answer markers stay in the host's mode-0600 `.phase7-qa-accounts.json`. Only these QA tenants receive QA documents and Personas. Their active knowledge uses the existing TXT upload and indexing flow. The script sends questions without the expected answer or Persona marker. It removes both test bot instances after the run. The QA logins, two test knowledge bases and their configured Personas remain available for repeat runs.

To use an independent model for tenant B, configure a dedicated QA provider in the host's mode-0600 `.phase7-byok.json` with `base_url`, `model_name` and `api_key`. The tenant owns the provider through its ordinary BYOK configuration. Without a dedicated BYOK, the script still exercises two isolated real platform-model replies and reports BYOK as **NOT RUN** with exit status 3.

Alternatively, the host's mode-0600 `.phase7-acceptance.json` can name two existing **test tenants**. Use a JSON array with one object for the platform-model Persona and another for the BYOK Persona, in that order. Every object contains:

| Key | Value |
|---|---|
| email, password | Dedicated tenant login |
| persona_id | Enabled Persona in this tenant, already bound to its provider and knowledge base |
| document_id | A published or actively indexed QA document that should be cited |
| question | A short test question about a fact in that document |
| persona_marker | Distinctive phrase the Persona is instructed to return |
| fact_marker | Distinctive expected fact from the document |

The supplied two tenants, Persona IDs, document IDs and expected markers must differ. Keep fixture files on the staging host. Provide credentials through the host's normal secret provisioning process.

## Evidence

Each check emits one JSON line. Logs include the deployed commit, model source, truncated request UUID and shadow resource codes. The script keeps credentials, message text and model answers out of the report. It checks active heartbeat, actual restart, unique private networks, disjoint mounts, CPU/memory/PID/disk controls, unexpired credential rotation, manager restart, cross-tenant access, reply markers and citations. Repeating a logical message must produce an identical response and one attributed usage record. SQL checks include a settled reservation, distinct rated events for that usage, expected token classes, and no live ledger posting. Deletion must remove the instance and its directories and network and reject the previously working unexpired credential.

Exit 0 means both real model routes passed. Exit 1 identifies a failed check. Exit 3 means all reported checks passed but BYOK remains open. When invoked by the staging browser driver, the same two fixtures create and start their instances in the deployed Console and submit their first messages there. The host checks the returned request IDs against the database and replays them through the public API. Direct invocation from the host uses the public API for those steps as well. The private `--browser` transport carries temporary QA session tokens over SSH and is consumed exclusively by the driver.
