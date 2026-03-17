# Octopus Deploy Variable Validator

A pre-flight validation script that runs early in a deployment process to detect missing or empty variables **before** they can cause a real deployment step to fail in a confusing way.

---

## Overview

When a deployment fails because a Helm value, Kubernetes manifest, or script references a variable that isn't set, the error is often cryptic and surfaces deep in a step log. This script catches those problems at the start of the deployment by:

1. Reading the deployment process **snapshot** attached to the current release
2. Optionally verifying that required **library variable sets** are attached to the release snapshot
3. Scanning every step for Octostache (`#{VariableName}`) references
4. Comparing those references against the **variable snapshot** captured at release creation
5. Failing the deployment immediately with a clear, actionable report

---

## How It Works

### Execution Flow

```
Octopus Server
     │
     │  triggers deployment
     ▼
┌─────────────────────────────────┐
│  Step 1: Run a Script (Python)  │  ◄── This script
│  Worker / Kubernetes Agent      │
└────────────────┬────────────────┘
                 │
    ┌────────────▼────────────┐
    │  1. Context Discovery   │
    │  Calamari substitutes   │
    │  #{Octopus.*} tokens    │
    │  before Python runs     │
    └────────────┬────────────┘
                 │
    ┌────────────▼────────────┐
    │  2. Fetch Artifacts     │
    │  via Octopus REST API   │
    │  • Deployment           │
    │  • Release              │
    │  • Process Snapshot     │
    │  • Variable Snapshots   │
    └────────────┬────────────┘
                 │
    ┌────────────▼────────────┐
    │  3. Validate Var Sets   │
    │  Check REQUIRED_        │
    │  VARIABLE_SETS are all  │
    │  attached to release    │
    └────────────┬────────────┘
                 │
    ┌────────────▼────────────┐
    │  4. Scan Process        │
    │  Walk all steps/actions │
    │  Extract #{VarName}     │
    │  references             │
    └────────────┬────────────┘
                 │
    ┌────────────▼────────────┐
    │  5. Resolve Snapshot    │
    │  Score each variable    │
    │  against env/channel/   │
    │  tenant scope           │
    └────────────┬────────────┘
                 │
    ┌────────────▼────────────┐
    │  6. Validate & Report   │
    │  ERRORS:   missing vars │
    │  WARNINGS: null/empty   │
    └────────────┬────────────┘
                 │
         ┌───────┴────────┐
         ▼                ▼
     sys.exit(1)      sys.exit(0)
     Deployment       Remaining
     halted           steps run
```

### Variable Snapshot vs Live Variables

A key detail: this script validates against the **variable snapshot captured at release creation time**, not the current live variable set. This is intentional — it's the same set of values Octopus will actually use when deploying that release, ensuring the validation reflects reality.

```
Release Created                     Deployment Triggered
──────────────────                  ─────────────────────────────────────
Variables (live)    ──snapshot──►   ProjectVariableSetSnapshotId
Library Var Sets    ──snapshot──►   LibraryVariableSetSnapshotIds[]
Deployment Process  ──snapshot──►   ProjectDeploymentProcessSnapshotId
                                              │
                                    This script reads all three ──►  validates
```

This also means that if a required library variable set is added to the project *after* a release is created, that release's snapshot will not include it. **Re-create the release** to pick up the updated set of attached library variable sets.

### Variable Scope Resolution

When multiple scoped values exist for the same variable name, the script applies the same priority ordering Octopus uses natively:

```
Priority  Scope Match
────────  ──────────────────────────────
  5       Environment + Tenant
  4       Environment + Channel
  3       Tenant only
  2       Channel only
  1       Environment only
  0       No scope (global default)
 -1       Scoped to something else — skipped
```

The highest-scoring match wins. This ensures the value tested is the one that will actually be used in the deployment.

### Why Octostache Tokens Are Split

Calamari runs a variable substitution pass on the script file **before Python executes**. Any `#{...}` token that doesn't resolve causes a hard failure with exit code 100. The script handles this two ways:

- **System variables** (`#{Octopus.Space.Id}`, `#{Octopus.Release.Id}`, etc.) are written as literal tokens in the `_CTX_` block. Calamari substitutes these before Python starts — they always resolve.
- **The regex pattern** that scans for `#{VarName}` references in process content is built at runtime by concatenating `"#" + "{"` so the token never exists literally in the source file.
- **`#{Octopus.Deployment.Tenant.Id}`** is intentionally excluded — this token only exists in tenanted deployments and causes a substitution error on untenanted ones.

---

## Prerequisites

### Octopus Variable: `OCTOPUS_API_KEY`

The script authenticates to the Octopus REST API using a sensitive variable you must define. Add it as a **sensitive** project or library variable:

| Name | Value | Type |
|---|---|---|
| `OCTOPUS_API_KEY` | `API-xxxxxxxxxxxxxxxxxxxx` | Sensitive |

### Required API Permissions

The service account backing the API key needs the following permissions in the target space:

| Permission | Used for |
|---|---|
| `DeploymentView` | Fetching the current deployment record |
| `ReleaseView` | Fetching the release and its snapshot IDs |
| `ProcessView` | Reading the deployment process snapshot |
| `VariableView` | Reading project variable snapshots |
| `LibraryVariableSetView` | Reading library variable set snapshots |

#### Assigning permissions

The built-in **Project viewer** role covers `DeploymentView`, `ReleaseView`, `ProcessView`, and `VariableView` for the project, but does **not** include `LibraryVariableSetView`. If your release snapshots include library variable sets (the `REQUIRED_VARIABLE_SETS` check or general variable validation will fail with HTTP 403 if this is missing), use one of these approaches:

- **Recommended — custom user role**: Create a custom role containing exactly the five permissions above and assign it to a team scoped to the relevant space. This follows least-privilege and avoids granting write access.
- **Simpler — Project contributor**: The built-in **Project contributor** role includes all five permissions. It also grants some write permissions (variable edit, release create), so use it only if the extra access is acceptable in your environment.


### Worker Requirements

| Requirement | Notes |
|---|---|
| Python 3.10+ | Available on Octopus Hosted Ubuntu workers and most custom workers |
| Network access to Octopus Server | Required for REST API calls |
| No third-party packages | Uses only Python stdlib (`urllib`, `json`, `re`, `os`, `ssl`, `sys`) |

#### Custom PKI / internal TLS certificates

If your Octopus Server uses a TLS certificate signed by an internal CA, set the `SSL_CERT_FILE` environment variable on the worker to the path of your CA bundle (PEM format). The script reads this variable at startup and loads it into the SSL context. Python's `urllib` does not pick up `SSL_CERT_FILE` automatically — the explicit load in the script is what makes it work.
```
SSL_CERT_FILE=/etc/ssl/certs/my-internal-ca.pem
```

Most worker images that ship custom CA roots already set this variable. If the script is failing with a certificate verification error, confirm the variable is set and points to a readable PEM file.

---

## Setup

### Step 1 — Add the Script Step

In your deployment process, add a **Run a Script** step as early as possible (ideally the first step):

1. Navigate to your project → **Process** → **Add Step**
2. Choose **Run a Script**
3. Set **Script source** to **Inline source code**
4. Set **Language** to **Python**
5. Paste the full script content
6. Set the step to run on a **Worker** (not a deployment target)

### Step 2 — Configure Step Conditions

Set the step's run condition so subsequent steps are skipped if validation fails:

```
Run condition: Success
```

This is the default — any downstream step set to "runs only when all previous steps succeeded" will be skipped automatically if validation exits non-zero.

### Step 3 — Set FAIL_ON_WARN (Optional)

At the top of the script, toggle the behaviour for null/empty optional variables:

```python
FAIL_ON_WARN = False   # Change to True to fail on null/empty vars
```

| Setting | Behaviour |
|---|---|
| `False` (default) | Null/empty variables produce warnings in the log but deployment continues |
| `True` | Any null/empty variable (whether referenced or not) fails the deployment |

### Step 4 — Configure Required Variable Sets (Optional)

To enforce that specific library variable sets are attached to the release snapshot, define the following Octopus variable on your project or in a library variable set:

| Name | Value | Type |
|---|---|---|
| `REQUIRED_VARIABLE_SETS` | `Azure,GitHub` | Text |

The value is a comma-separated list of library variable set **names** exactly as they appear in Octopus (case-sensitive). If the variable is not defined or is empty, the check is skipped entirely and variable validation proceeds as normal.

Unlike the context variables in the `_CTX_` block, `REQUIRED_VARIABLE_SETS` is resolved directly from the release variable snapshot via the API after it has been fetched. This avoids Calamari token substitution entirely — Calamari throws a hard error on unresolved tokens, making substitution unusable for optional variables. It also means environment and tenant scoping work for free, so you can define different required sets per environment if needed.

If any listed set is absent from the release snapshot, the deployment fails immediately with a message naming the missing sets. The fix is to attach the missing set to the project and re-create the release — the snapshot is taken at release creation time and cannot be updated retroactively.

---

## Step Detection

The script recognizes the following step types and knows where to look for variable references in each:

| Step Type | Properties Scanned |
|---|---|
| **All steps** | All action properties (generic scan) |
| `Octopus.HelmChartUpgrade` | `AdditionalValueFiles`, `KeyValues`, `YamlValues`, `SetValues` — parsed as JSON if possible |
| `Octopus.Kubernetes.DeployRawYaml` | Inline YAML content |
| `Octopus.Kubernetes.Kustomize` | Inline YAML content |
| `Octopus.Kubernetes.DeployContainers` | Container spec YAML |
| `Octopus.Script` | Script body |

System variable references (`#{Octopus.*}`, `#{Environment.*}`, `#{Release.*}`, etc.) are automatically filtered out — only custom project/library variables are validated.

---

## Output

### Validation Passed

```
────────────────────────────────────────────────────────────────────────
  Summary
────────────────────────────────────────────────────────────────────────
  Required variable sets: 2 configured, all present
  Referenced variables:  8
  Snapshot variables:    24
  Errors  (missing):     0
  Warnings (null value): 0

Validation PASSED.
```

### Validation Failed — Missing Variable Set

```
────────────────────────────────────────────────────────────────────────
  Validating required library variable sets
────────────────────────────────────────────────────────────────────────

  ERRORS — Required library variable sets not attached to release:
    ✖ Global.Secrets

Validation FAILED — 1 required variable set(s) are missing from the release snapshot.
Attach the missing library variable set(s) to the project and re-create the release.
```

### Validation Failed — Missing Variable

```
────────────────────────────────────────────────────────────────────────
  Validation results
────────────────────────────────────────────────────────────────────────

  ERRORS — Required variables missing from snapshot:
    ✖ Database.ConnectionString  (referenced in: Deploy Database / Run Migration)
    ✖ App.ImageTag               (referenced in: Deploy a Helm Chart / Deploy a Helm Chart)

Validation FAILED — 2 required variable(s) are missing.
```

### Validation Warnings — Null Values

```
  WARNINGS — Referenced variables with null/empty values:
    ⚠ App.ReplicaCount  (referenced in: Deploy a Helm Chart / Deploy a Helm Chart)

  WARNINGS — Optional variables with null/empty values (not referenced in process):
    ⚠ Monitoring.AlertEmail
```

---

## Error vs Warning Classification

```
Required variable set missing?
         │
    ┌────┴────┐
   YES        NO
    │         │
    ▼         │
  ERROR       │
  (always)    ▼
         Variable referenced in process?
                  │
             ┌────┴────┐
            YES        NO
             │         │
             ▼         ▼
         Exists in   Exists in
         snapshot?   snapshot?
             │           │
           ┌─┴──┐      ┌─┴──┐
          NO   YES    NO   YES
           │    │      │    │
           ▼    ▼      ▼    ▼
         ERROR  Has   skip  Has
                value?       value?
                 │             │
               ┌─┴──┐        ┌─┴──┐
              YES   NO      YES   NO
               │    │        │    │
               ▼    ▼        ▼    ▼
              OK  WARN      OK  WARN
                               (optional
                                null)
```

| Situation | Severity | Fails deployment? |
|---|---|---|
| Required library variable set not in snapshot | **ERROR** | Always |
| Variable referenced in process, not in snapshot | **ERROR** | Always |
| Variable referenced in process, exists but null/empty | **WARNING** | Only if `FAIL_ON_WARN = True` |
| Variable in snapshot but not referenced, null/empty | **WARNING** | Only if `FAIL_ON_WARN = True` |
| Variable in snapshot but not referenced, has value | None | Never |

---

## Limitations

- **Tenant scope**: Tenant-scoped variable overrides are not resolved — the `Tenant.Id` token is excluded due to Calamari substitution restrictions on untenanted deployments. Tenanted deployments will still validate the base variable set correctly.
- **Dynamic variable names**: Variables whose names are themselves composed from other variables (e.g. `#{App.#{Env}.Setting}`) cannot be statically detected.
- **External secret references**: Variables that reference external secret stores (e.g. HashiCorp Vault, AWS Secrets Manager) show as the reference string, not the resolved secret value.
- **Package version variables**: Variables injected from package feeds at deploy time are not included in the snapshot scan.
- **Snapshot immutability**: Library variable set membership is snapshotted at release creation time. Adding a set to the project after release creation requires re-creating the release for the change to be reflected.