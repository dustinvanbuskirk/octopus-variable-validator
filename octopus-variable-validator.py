#!/usr/bin/env python3
# ============================================================================
# CONFIGURATION
# ============================================================================
FAIL_ON_WARN = False
# ============================================================================

# ============================================================================
# CONTEXT -- intentionally substituted by Calamari before Python runs.
# System variables always resolve so these will never cause a substitution
# error. OCTOPUS_API_KEY must be a sensitive project/library variable.
# ============================================================================
_CTX_SERVER         = "#{Octopus.Web.ServerUri}"
_CTX_SPACE_ID       = "#{Octopus.Space.Id}"
_CTX_DEPLOYMENT_ID  = "#{Octopus.Deployment.Id}"
_CTX_RELEASE_ID     = "#{Octopus.Release.Id}"
_CTX_PROJECT_ID     = "#{Octopus.Project.Id}"
_CTX_ENVIRONMENT_ID = "#{Octopus.Environment.Id}"
_CTX_CHANNEL_ID     = "#{Octopus.Release.Channel.Id}"
_CTX_TENANT_ID      = ""  # Optional — only present for tenanted deployments; leave empty rather than substituting
_CTX_API_KEY        = "#{OCTOPUS_API_KEY}"
# ============================================================================

import json
import os
import re
import ssl
import sys
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


# ---------------------------------------------------------------------------
# Octopus client
# ---------------------------------------------------------------------------

class OctopusClient:
    def __init__(self, server: str, api_key: str, space_id: str):
        self.server = server.rstrip("/")
        self.api_key = api_key
        self.space_id = space_id

        # Build an SSL context that honours the CA bundle pointed to by
        # SSL_CERT_FILE (commonly set in worker images that ship a custom PKI
        # root).  urllib does not read this variable automatically — we must
        # load the file explicitly.  Falls back to the system default trust
        # store when the variable is absent.
        self._ssl_ctx = ssl.create_default_context()
        cert_file = os.environ.get("SSL_CERT_FILE")
        if cert_file:
            self._ssl_ctx.load_verify_locations(cafile=cert_file)

    def get(self, path: str) -> Any:
        url = f"{self.server}{path}"
        req = Request(url, headers={"X-Octopus-ApiKey": self.api_key})
        try:
            with urlopen(req, timeout=30, context=self._ssl_ctx) as resp:
                return json.loads(resp.read())
        except HTTPError as e:
            body = e.read().decode(errors="replace")
            raise RuntimeError(f"HTTP {e.code} for {url}: {body}") from e
        except URLError as e:
            raise RuntimeError(f"Connection error for {url}: {e.reason}") from e

    def space(self, path: str) -> Any:
        return self.get(f"/api/{self.space_id}{path}")


# ---------------------------------------------------------------------------
# Context validation
# ---------------------------------------------------------------------------

def build_context() -> dict:
    ctx = {
        "server":         _CTX_SERVER,
        "space_id":       _CTX_SPACE_ID,
        "deployment_id":  _CTX_DEPLOYMENT_ID,
        "release_id":     _CTX_RELEASE_ID,
        "project_id":     _CTX_PROJECT_ID,
        "environment_id": _CTX_ENVIRONMENT_ID,
        "channel_id":     _CTX_CHANNEL_ID,
        "tenant_id":      _CTX_TENANT_ID,
        "api_key":        _CTX_API_KEY,
    }
    missing = [k for k, v in ctx.items() if isinstance(v, str) and not v.strip() and k != "tenant_id"]
    if missing:
        print(f"[ERROR] Context variables are empty after substitution: {', '.join(missing)}")
        print("        Ensure all required Octopus system variables are available.")
        print("        OCTOPUS_API_KEY must be defined as a project or library variable.")
        sys.exit(2)
    return ctx


# ---------------------------------------------------------------------------
# Variable reference extraction
# ---------------------------------------------------------------------------

_OB = "#" + "{"
_CB = "}"

VAR_PATTERN = re.compile(re.escape(_OB) + r"([^" + re.escape(_CB) + r"]+)" + re.escape(_CB))
SYSTEM_PREFIX = re.compile(r"^(Octopus|Environment|Project|Release|Deployment|Machine|Action|Step|Process|Package|Tenant|User|now|NowDateTimeExact)", re.IGNORECASE)

def extract_var_names(text: str) -> set[str]:
    refs = set()
    for m in VAR_PATTERN.finditer(text or ""):
        raw = m.group(1).strip()
        name = raw.split("|")[0].strip()
        if name and not SYSTEM_PREFIX.match(name):
            refs.add(name)
    return refs


def extract_from_value(v: Any) -> set[str]:
    if isinstance(v, str):
        return extract_var_names(v)
    if isinstance(v, dict):
        refs = set()
        for val in v.values():
            refs |= extract_from_value(val)
        return refs
    if isinstance(v, list):
        refs = set()
        for item in v:
            refs |= extract_from_value(item)
        return refs
    return set()


HELM_STEP_TYPES = {
    "Octopus.HelmChartUpgrade",
    "Octopus.Helm",
}

K8S_STEP_TYPES = {
    "Octopus.Kubernetes.DeployRawYaml",
    "Octopus.KubernetesDeployRawYaml",
    "Octopus.Kubernetes.Kustomize",
    "Octopus.Kubernetes.DeployContainers",
    "Octopus.KubernetesDeployContainers",
}

SCRIPT_STEP_TYPES = {
    "Octopus.Script",
    "Octopus.TentaclePackage",
}


def scan_process(process: dict) -> dict[str, set[str]]:
    refs: dict[str, set[str]] = {}

    steps = process.get("Steps") or process.get("steps") or []
    for step in steps:
        step_name = step.get("Name") or step.get("name") or "unknown-step"
        actions = step.get("Actions") or step.get("actions") or []
        for action in actions:
            action_name = action.get("Name") or action.get("name") or step_name
            label = f"{step_name} / {action_name}"
            action_type = (action.get("ActionType") or action.get("actionType") or "").strip()

            found: set[str] = set()

            props = action.get("Properties") or action.get("properties") or {}
            found |= extract_from_value(props)

            if action_type in HELM_STEP_TYPES:
                for key in [
                    "Octopus.Action.Helm.AdditionalValueFiles",
                    "Octopus.Action.Helm.KeyValues",
                    "Octopus.Action.Helm.YamlValues",
                    "Octopus.Action.Helm.SetValues",
                ]:
                    raw = props.get(key, "")
                    try:
                        parsed = json.loads(raw)
                        found |= extract_from_value(parsed)
                    except (json.JSONDecodeError, TypeError):
                        found |= extract_var_names(raw)

            if action_type in K8S_STEP_TYPES:
                for key in [
                    "Octopus.Action.KubernetesContainers.CustomResourceYaml",
                    "Octopus.Action.KubernetesContainers.DeploymentYaml",
                    "Octopus.Action.Script.ScriptBody",
                    "Octopus.Action.Kubernetes.ResourceYaml",
                    "Octopus.Action.Kubernetes.CustomResourcesYaml",
                ]:
                    found |= extract_var_names(props.get(key, ""))

            if action_type in SCRIPT_STEP_TYPES:
                found |= extract_var_names(props.get("Octopus.Action.Script.ScriptBody", ""))

            if found:
                refs[label] = refs.get(label, set()) | found

    return refs


# ---------------------------------------------------------------------------
# Variable snapshot resolution
# ---------------------------------------------------------------------------

def build_snapshot_index(snapshot_vars: list[dict], environment_id: str,
                          channel_id: str, tenant_id: str) -> dict[str, str | None]:
    def scope_score(var: dict) -> int:
        scope = var.get("Scope") or {}
        env_match  = environment_id in (scope.get("Environment") or [])
        chan_match  = channel_id    in (scope.get("Channel")     or [])
        ten_match   = tenant_id     in (scope.get("TenantTag")   or []) or tenant_id == var.get("TenantId", "")

        if env_match and ten_match:  return 5
        if env_match and chan_match: return 4
        if ten_match:                return 3
        if chan_match:               return 2
        if env_match:                return 1
        if not any([scope.get("Environment"), scope.get("Channel"), scope.get("TenantTag")]):
            return 0
        return -1

    index: dict[str, tuple[int, str | None]] = {}

    for var in snapshot_vars:
        name  = var.get("Name") or var.get("name") or ""
        value = var.get("Value")
        if not name:
            continue
        score = scope_score(var)
        if score < 0:
            continue
        prev_score, _ = index.get(name, (-1, None))
        if score > prev_score:
            index[name] = (score, value)

    return {name: val for name, (_, val) in index.items()}


# ---------------------------------------------------------------------------
# Library variable set snapshot resolution
# ---------------------------------------------------------------------------

def resolve_library_variable_set_names(
    client: OctopusClient,
    snapshot_ids: list[str],
) -> dict[str, str]:
    result: dict[str, str] = {}
    for snap_id in snapshot_ids:
        try:
            snap = client.space(f"/variables/{snap_id}")
            owner_id = snap.get("OwnerId", "")
            if owner_id.startswith("LibraryVariableSets-"):
                lvs = client.space(f"/libraryvariablesets/{owner_id}")
                name = lvs.get("Name") or owner_id
            else:
                name = owner_id or snap_id
            result[snap_id] = name
        except RuntimeError as e:
            print(f"  [WARN] Could not resolve name for snapshot {snap_id}: {e}")
            result[snap_id] = snap_id
    return result


def validate_required_variable_sets(
    attached_names: set[str],
    required_names: list[str],
) -> list[str]:
    return [name for name in required_names if name not in attached_names]


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

RESET  = "\033[0m"
RED    = "\033[31m"
YELLOW = "\033[33m"
GREEN  = "\033[32m"
BOLD   = "\033[1m"
CYAN   = "\033[36m"


def header(text: str):
    width = 72
    print(f"\n{BOLD}{CYAN}{'─' * width}{RESET}")
    print(f"{BOLD}{CYAN}  {text}{RESET}")
    print(f"{BOLD}{CYAN}{'─' * width}{RESET}")


def main():
    # ── 1. Validate substituted context ────────────────────────────────────
    header("Discovering deployment context")
    ctx = build_context()
    client = OctopusClient(ctx["server"], ctx["api_key"], ctx["space_id"])

    print(f"  Server:        {ctx['server']}")
    print(f"  Space:         {ctx['space_id']}")
    print(f"  Project:       {ctx['project_id']}")
    print(f"  Release:       {ctx['release_id']}")
    print(f"  Deployment:    {ctx['deployment_id']}")
    print(f"  Environment:   {ctx['environment_id']}")
    print(f"  Channel:       {ctx['channel_id']}")
    print(f"  Tenant:        {ctx['tenant_id'] or '(untenanted)'}")

    # ── 2. Fetch deployment → release → process + variable snapshots ────────
    header("Fetching deployment artifacts")

    deployment = client.space(f"/deployments/{ctx['deployment_id']}")
    print(f"  Deployment fetched: {deployment.get('Id')}")

    release = client.space(f"/releases/{ctx['release_id']}")
    print(f"  Release fetched:    {release.get('Id')} ({release.get('Version')})")

    process_snapshot_id = (
        release.get("ProjectDeploymentProcessSnapshotId")
        or deployment.get("DeploymentProcessId")
    )
    if not process_snapshot_id:
        print("[ERROR] Could not determine deployment process snapshot ID from release.")
        sys.exit(2)

    process = client.space(f"/deploymentprocesses/{process_snapshot_id}")
    print(f"  Process snapshot:   {process.get('Id')}")

    snapshot_vars: list[dict] = []

    project_var_snapshot_id = release.get("ProjectVariableSetSnapshotId")
    if project_var_snapshot_id:
        pv_set = client.space(f"/variables/{project_var_snapshot_id}")
        snapshot_vars.extend(pv_set.get("Variables") or [])
        print(f"  Project vars snapshot: {project_var_snapshot_id} ({len(snapshot_vars)} vars)")

    lib_snapshot_ids: list[str] = release.get("LibraryVariableSetSnapshotIds") or []
    attached_lib_names: set[str] = set()

    if lib_snapshot_ids:
        print(f"\n  Resolving {len(lib_snapshot_ids)} library variable set snapshot(s)...")
        snapshot_name_map = resolve_library_variable_set_names(client, lib_snapshot_ids)
        for snap_id, name in snapshot_name_map.items():
            lv_set = client.space(f"/variables/{snap_id}")
            lib_vars = lv_set.get("Variables") or []
            snapshot_vars.extend(lib_vars)
            attached_lib_names.add(name)
            print(f"    ✔ {name}  ({snap_id}, {len(lib_vars)} vars)")
    else:
        print("  No library variable set snapshots attached to this release.")

    if not snapshot_vars:
        print("[WARN] No variable snapshots found on this release.")

    # ── 3. Scan deployment process for variable references ───────────────────
    header("Scanning deployment process for variable references")
    step_refs = scan_process(process)

    all_referenced: set[str] = set()
    for step_label, refs in step_refs.items():
        print(f"\n  [{step_label}]")
        for r in sorted(refs):
            print(f"    {_OB}{r}{_CB}")
        all_referenced |= refs

    if not all_referenced:
        print("  (no custom variable references detected)")

    # ── 4. Build variable index from snapshot ────────────────────────────────
    header("Resolving variable values from release snapshot")
    var_index = build_snapshot_index(
        snapshot_vars,
        ctx["environment_id"],
        ctx["channel_id"],
        ctx["tenant_id"],
    )
    print(f"  Resolved {len(var_index)} unique variable names from snapshot.")

    # ── 5. Resolve REQUIRED_VARIABLE_SETS from snapshot ──────────────────────
    # Read directly from var_index so scope, env, and tenant resolution all
    # apply for free. If the variable is not defined the check is skipped.
    raw_sets = (var_index.get("REQUIRED_VARIABLE_SETS") or "").strip()
    required_sets = [s.strip() for s in raw_sets.split(",") if s.strip()]
    if required_sets:
        print(f"\n  Required variable sets ({len(required_sets)}, from REQUIRED_VARIABLE_SETS):")
        for name in required_sets:
            print(f"    • {name}")
    else:
        print("\n  Required variable sets: (REQUIRED_VARIABLE_SETS not set, skipping check)")

    # ── 6. Validate required library variable sets ───────────────────────────
    if required_sets:
        header("Validating required library variable sets")
        missing_sets = validate_required_variable_sets(attached_lib_names, required_sets)
        if missing_sets:
            print(f"\n  {RED}{BOLD}ERRORS — Required library variable sets not attached to release:{RESET}")
            for name in missing_sets:
                print(f"    {RED}✖ {name}{RESET}")
            print(f"\n{RED}{BOLD}Validation FAILED — {len(missing_sets)} required variable set(s) are missing from the release snapshot.{RESET}")
            print(f"{RED}Attach the missing library variable set(s) to the project and re-create the release.{RESET}\n")
            sys.exit(1)
        else:
            print(f"\n  {GREEN}✔ All {len(required_sets)} required variable set(s) are present.{RESET}")

    # ── 7. Validate variable references ──────────────────────────────────────
    header("Validation results")

    errors:   list[tuple[str, str]] = []
    warnings: list[tuple[str, str]] = []

    for var in sorted(all_referenced):
        if var not in var_index:
            for sl in [s for s, refs in step_refs.items() if var in refs]:
                errors.append((var, sl))
        elif var_index[var] is None or var_index[var] == "":
            for sl in [s for s, refs in step_refs.items() if var in refs]:
                warnings.append((var, sl))

    optional_nulls: list[str] = [
        name for name, value in sorted(var_index.items())
        if name not in all_referenced and (value is None or value == "")
        and name != "REQUIRED_VARIABLE_SETS"
    ]

    if errors:
        print(f"\n  {RED}{BOLD}ERRORS — Required variables missing from snapshot:{RESET}")
        seen: set[str] = set()
        for var, step in errors:
            if var not in seen:
                print(f"    {RED}✖ {var}{RESET}  (referenced in: {step})")
                seen.add(var)
    else:
        print(f"\n  {GREEN}✔ No missing required variables.{RESET}")

    if warnings:
        print(f"\n  {YELLOW}{BOLD}WARNINGS — Referenced variables with null/empty values:{RESET}")
        seen = set()
        for var, step in warnings:
            if var not in seen:
                print(f"    {YELLOW}⚠ {var}{RESET}  (referenced in: {step})")
                seen.add(var)

    if optional_nulls:
        print(f"\n  {YELLOW}{BOLD}WARNINGS — Optional variables with null/empty values (not referenced in process):{RESET}")
        for var in optional_nulls:
            print(f"    {YELLOW}⚠ {var}{RESET}")

    # ── Summary ───────────────────────────────────────────────────────────────
    header("Summary")
    warn_count = len(set(v for v, _ in warnings)) + len(optional_nulls)
    err_count  = len(set(v for v, _ in errors))

    print(f"  Required variable sets: {GREEN}{len(required_sets)} configured, all present{RESET}" if required_sets else "  Required variable sets: (not configured)")
    print(f"  Referenced variables:  {len(all_referenced)}")
    print(f"  Snapshot variables:    {len(var_index)}")
    print(f"  Errors  (missing):     {RED if err_count  else GREEN}{err_count}{RESET}")
    print(f"  Warnings (null value): {YELLOW if warn_count else GREEN}{warn_count}{RESET}")
    if FAIL_ON_WARN:
        print(f"\n  FAIL_ON_WARN is {BOLD}enabled{RESET}: warnings will cause a non-zero exit.")

    if err_count:
        print(f"\n{RED}{BOLD}Validation FAILED — {err_count} required variable(s) are missing.{RESET}\n")
        sys.exit(1)

    if warn_count and FAIL_ON_WARN:
        print(f"\n{YELLOW}{BOLD}Validation FAILED (fail-on-warn) — {warn_count} variable(s) are null/empty.{RESET}\n")
        sys.exit(1)

    print(f"\n{GREEN}{BOLD}Validation PASSED.{RESET}\n")
    sys.exit(0)


if __name__ == "__main__":
    main()