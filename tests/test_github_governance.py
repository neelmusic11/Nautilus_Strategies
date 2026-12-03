"""V4-2A.7 source-controlled GitHub governance contracts.

These tests deliberately validate the repository policy as data.  The live
GitHub settings are applied and evidenced separately by the milestone
coordinator; this suite keeps the checked-in intent from drifting afterward.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from pathlib import Path

import yaml


REPO = Path(__file__).resolve().parents[1]
WORKFLOW = REPO / ".github/workflows/ci.yml"
DEPENDENCIES = REPO / ".github/workflow-dependencies.json"
POLICY = REPO / ".github/governance/repository-policy.json"
BRANCH_RULESET = REPO / ".github/governance/branch-ruleset.json"
TAG_CREATION_RULESET = REPO / ".github/governance/tag-creation-ruleset.json"
TAG_IMMUTABILITY_RULESET = REPO / ".github/governance/tag-immutability-ruleset.json"
LOCK = REPO / ".github/requirements-ci.txt"
LOCK_INPUT = REPO / ".github/requirements-ci.in"
CODEOWNERS = REPO / ".github/CODEOWNERS"

CHECKOUT_SHA = "11d5960a326750d5838078e36cf38b85af677262"
SETUP_PYTHON_SHA = "a26af69be951a213d495a4c3e4e4022e16d87065"
INDEPENDENT_REVIEWER_LOGIN = "msaineelesh"
INDEPENDENT_REVIEWER_ACTOR_ID = 360517431
INDEPENDENT_REVIEWER_CODEOWNER = f"@{INDEPENDENT_REVIEWER_LOGIN}"
DESIGNATED_DEPLOYER_LOGIN = "neelmusic11"
DESIGNATED_DEPLOYER_ACTOR_ID = 212898828
MAINTENANCE_V3_HEAD_SHA = "dabda68f268b997dcb3030ca798c12eb4735370b"
REQUIRED_CHECK_CONTEXT = "source-config-security"
DRILL_REF_NAMESPACE = "refs/tags/governance-drill/*"
DRILL_RULESET_NAME = "Temporary governance drill tag controls"
UPDATE_RULE = {
    "parameters": {"update_allows_fetch_and_merge": False},
    "type": "update",
}

SELECTED_TESTS = (
    "tests/test_forbid_unknown_fields_coverage.py",
    "tests/test_yaml_typo_loud_fail.py",
    "tests/test_no_dsn_mirror.py",
    "tests/test_no_legacy_log_trade_open.py",
    "tests/test_shared_trade_logging.py",
    "tests/test_signing.py",
    "tests/test_structured_logging.py",
    "tests/test_strategy_pause_entry_guards.py",
    "tests/test_s3_health_startup_regression.py",
    "tests/test_s5_health_startup_regression.py",
    "tests/test_s8_health_startup_regression.py",
    "tests/test_s6_module_pointer_regressions.py",
)

SHIPPING_CONFIGS = (
    "strategies/S1/S1_VisionDonchian_Binance/s1_vd_nt_config.yaml",
    "strategies/S1/S1_VisionDonchian_Binance/s1_vd_v12_config.yaml",
    "strategies/S3/S3_MacheteV8b_Binance/strategy_config.yaml",
    "strategies/S4/S4_RalliV1_Binance/strategy_config.yaml",
    "strategies/S5/S5_ElliotV5HO_30m_Binance/strategy_config.yaml",
    "strategies/S6/S6_AdaptiveTrend_V11_HO_Binance/at_v11_ho_nt_config.yaml",
    "strategies/S8/S8_ElliotV5HO_5m_Binance/strategy_config.yaml",
    "strategies/S11/S11_ns4dca_Binance/ns4dca_ctl_nt_config.yaml",
)

PROTECTED_CODEOWNER_PATHS = (
    "/.github/",
    "/.coderabbit.yaml",
    "/conftest.py",
    "/tests/",
    "/strategies/",
)


def _load_yaml(path: Path) -> dict[str, object]:
    # BaseLoader preserves the literal ``on`` key (PyYAML's legacy safe loader
    # otherwise treats it as a YAML 1.1 boolean).
    data = yaml.load(path.read_text(), Loader=yaml.BaseLoader)
    assert isinstance(data, dict)
    return data


def _load_json(path: Path) -> dict[str, object]:
    data = json.loads(path.read_text())
    assert isinstance(data, dict)
    return data


def _all_run_scripts(job: dict[str, object]) -> str:
    steps = job["steps"]
    assert isinstance(steps, list)
    return "\n".join(
        str(step.get("run", ""))
        for step in steps
        if isinstance(step, dict)
    )


def _assert_github_ruleset_api_shape(ruleset: dict[str, object]) -> None:
    """Check the subset of GitHub's official repository-ruleset OpenAPI used here."""
    assert set(ruleset) == {
        "bypass_actors",
        "conditions",
        "enforcement",
        "name",
        "rules",
        "target",
    }
    assert ruleset["target"] in {"branch", "tag"}
    assert ruleset["enforcement"] in {"disabled", "active", "evaluate"}

    bypass_actors = ruleset["bypass_actors"]
    assert isinstance(bypass_actors, list)
    for actor in bypass_actors:
        assert isinstance(actor, dict)
        assert actor["actor_type"] in {
            "Integration",
            "OrganizationAdmin",
            "RepositoryRole",
            "Team",
            "DeployKey",
            "User",
        }
        assert actor["bypass_mode"] in {"always", "pull_request", "exempt"}
        if actor["actor_type"] in {"Integration", "RepositoryRole", "Team", "User"}:
            assert isinstance(actor.get("actor_id"), int)
            assert actor["actor_id"] > 0

    conditions = ruleset["conditions"]
    assert isinstance(conditions, dict)
    ref_name = conditions["ref_name"]
    assert isinstance(ref_name, dict)
    assert set(ref_name) == {"exclude", "include"}
    assert all(isinstance(pattern, str) for pattern in ref_name["exclude"])
    assert all(isinstance(pattern, str) for pattern in ref_name["include"])

    rules = ruleset["rules"]
    assert isinstance(rules, list)
    allowed_rule_types = {
        "creation",
        "deletion",
        "non_fast_forward",
        "pull_request",
        "required_signatures",
        "required_status_checks",
        "update",
    }
    assert all(rule["type"] in allowed_rule_types for rule in rules)
    for rule in rules:
        if rule["type"] == "update":
            assert rule == UPDATE_RULE


def test_required_check_name_triggers_and_least_privilege() -> None:
    workflow = _load_yaml(WORKFLOW)

    assert workflow["name"] == "Standalone CI"
    triggers = workflow["on"]
    assert isinstance(triggers, dict)
    assert {"push", "pull_request"}.issubset(triggers)
    assert triggers["push"] == {
        "branches": ["**"],
        "tags-ignore": ["governance-drill/*"],
    }
    for event in ("push", "pull_request"):
        event_config = triggers[event]
        assert not isinstance(event_config, dict) or "paths" not in event_config
    assert workflow["permissions"] == {"contents": "read"}
    workflow_text = WORKFLOW.read_text()
    assert "pull_request_target" not in workflow_text
    assert "secrets." not in workflow_text

    jobs = workflow["jobs"]
    assert isinstance(jobs, dict)
    assert set(jobs) == {"source-config-security"}
    job = jobs["source-config-security"]
    assert isinstance(job, dict)
    assert job["name"] == "source-config-security"


def test_push_trigger_runs_all_branches_but_skips_governance_drill_tags() -> None:
    workflow = _load_yaml(WORKFLOW)

    assert workflow["on"]["push"] == {  # type: ignore[index]
        "branches": ["**"],
        "tags-ignore": ["governance-drill/*"],
    }


def test_required_status_context_matches_the_actions_check_run_name() -> None:
    workflow = _load_yaml(WORKFLOW)
    policy = _load_json(POLICY)
    branch_ruleset = _load_json(BRANCH_RULESET)

    job = workflow["jobs"]["source-config-security"]  # type: ignore[index]
    check_run_name = job["name"]  # type: ignore[index]
    assert check_run_name == REQUIRED_CHECK_CONTEXT

    bootstrap_check = next(
        item
        for item in policy["bootstrap"]["ordered_prerequisites"]  # type: ignore[index]
        if item["kind"] == "required_check"
    )
    branch_check_rule = next(
        rule
        for rule in branch_ruleset["rules"]
        if rule["type"] == "required_status_checks"
    )
    configured_contexts = [
        policy["required_status_checks"][0]["context"],  # type: ignore[index]
        bootstrap_check["context"],
        branch_check_rule["parameters"]["required_status_checks"][0]["context"],
    ]
    assert configured_contexts == [check_run_name, check_run_name, check_run_name]
    assert all(workflow["name"] not in context for context in configured_contexts)


def test_external_actions_are_full_sha_pinned_and_checkout_cannot_persist_credentials() -> None:
    workflow = _load_yaml(WORKFLOW)
    job = workflow["jobs"]["source-config-security"]  # type: ignore[index]
    steps = job["steps"]  # type: ignore[index]
    uses = [step["uses"] for step in steps if isinstance(step, dict) and "uses" in step]

    assert uses == [
        f"actions/checkout@{CHECKOUT_SHA}",
        f"actions/setup-python@{SETUP_PYTHON_SHA}",
    ]
    assert all(re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", use) for use in uses)

    checkout = next(step for step in steps if step.get("uses", "").startswith("actions/checkout@"))
    assert checkout["with"]["persist-credentials"] == "false"


def test_workflow_executes_only_the_proven_gate_contract() -> None:
    workflow = _load_yaml(WORKFLOW)
    job = workflow["jobs"]["source-config-security"]  # type: ignore[index]
    scripts = _all_run_scripts(job)  # type: ignore[arg-type]

    assert "--require-hashes -r .github/requirements-ci.txt" in scripts
    assert '["git", "ls-files", "-z", "--", "*.py"]' in scripts
    assert "compile(source, path, \"exec\")" in scripts
    assert "ruff check --no-cache --select E9,F63,F7,F82 strategies tests" in scripts
    assert "tests/test_github_governance.py" in scripts

    for test_path in SELECTED_TESTS:
        assert scripts.count(test_path) == 1
    for config_path in SHIPPING_CONFIGS:
        assert scripts.count(config_path) == 1
    assert "strategies.shared.validate_yamls --strict" in scripts
    assert scripts.count("--yaml \"$config\"") == 1


def test_dependency_manifest_matches_pinned_actions_and_hashed_lock() -> None:
    dependencies = _load_json(DEPENDENCIES)
    actions = dependencies["actions"]
    assert actions == {
        "actions/checkout": CHECKOUT_SHA,
        "actions/setup-python": SETUP_PYTHON_SHA,
    }
    assert dependencies["python"] == "3.12"
    assert dependencies["requirements"] == ".github/requirements-ci.txt"
    assert dependencies["requirements_sha256"] == hashlib.sha256(LOCK.read_bytes()).hexdigest()

    lock_text = LOCK.read_text()
    assert "--hash=sha256:" in lock_text
    direct_dependencies = {
        line
        for line in LOCK_INPUT.read_text().splitlines()
        if line and not line.startswith("#")
    }
    assert direct_dependencies == {
        "cryptography==41.0.7",
        "msgspec==0.20.0",
        "nautilus-trader==1.224.0",
        "numpy==1.26.4",
        "pandas==2.3.3",
        "pyarrow==23.0.1",
        "pytest==9.0.2",
        "PyYAML==6.0.1",
        "requests==2.31.0",
        "ruff==0.15.7",
    }
    for dependency in direct_dependencies:
        assert dependency.lower() in lock_text.lower()
    requirement_lines = [
        line for line in lock_text.splitlines() if line and not line.startswith(("#", " "))
    ]
    assert requirement_lines
    assert lock_text.count("--hash=sha256:") == len(requirement_lines)


def test_repository_policy_declares_required_rules_without_a_bypass() -> None:
    policy = _load_json(POLICY)

    assert policy["repository"] == "neelmusic11/Nautilus_Strategies"
    assert policy["visibility"] == "public"
    assert policy["required_status_checks"] == [
        {
            "context": REQUIRED_CHECK_CONTEXT,
            "integration_id": 15368,
        }
    ]
    assert policy["strict_required_status_checks_policy"] is True
    assert policy["protected_branches"] == [
        "main",
        "maintenance/v3",
        "release/v3.*",
        "release/v4.*",
    ]
    assert policy["protected_tags"] == ["v3.*", "v4.*"]
    assert policy["pull_request"] == {
        "code_owner_review_required": True,
        "dismiss_stale_reviews": True,
        "last_push_approval_required": True,
        "required_approvals": 1,
        "required_review_thread_resolution": True,
    }
    assert policy["actions"] == {
        "allowed_actions": "selected",
        "can_approve_pull_request_reviews": False,
        "default_workflow_permissions": "read",
        "github_owned_allowed": False,
        "patterns_allowed": [
            f"actions/checkout@{CHECKOUT_SHA}",
            f"actions/setup-python@{SETUP_PYTHON_SHA}",
        ],
        "sha_pinning_required": True,
        "verified_allowed": False,
    }
    assert policy["repository_settings"] == {
        "allow_merge_commit": True,
        "allow_rebase_merge": False,
        "allow_squash_merge": False,
        "delete_branch_on_merge": True,
    }
    assert policy["security_and_analysis"] == {
        "secret_scanning": {"status": "enabled"},
        "secret_scanning_push_protection": {"status": "enabled"},
    }
    assert "immutable_releases" not in policy
    assert policy["release_tag_trust"] == {
        "annotated_tag_object_signature_enforced": False,
        "blockers": [
            "Annotated tag object signature enforcement is not proven",
            "Release tag target ancestry is not proven",
            "Independent review of release tag creation is not proven",
        ],
        "full_unreviewed_tag_denial_proven": False,
        "immutable_ref_enforced": True,
        "release_eligible": False,
        "target_ancestry_enforced": False,
        "verified_target_commit_required": True,
    }
    assert policy["force_push_allowed"] is False
    assert policy["deletion_allowed"] is False
    assert "bypass_actors" not in policy
    assert policy["branch_bypass_actors"] == []
    assert policy["tag_integrity_bypass_actors"] == []
    assert policy["tag_creation_authority"] == {
        "actor_id": DESIGNATED_DEPLOYER_ACTOR_ID,
        "actor_login": DESIGNATED_DEPLOYER_LOGIN,
        "actor_type": "User",
        "bypass_mode": "always",
        "resolved": True,
    }
    assert policy["live_application_authorized"] is True
    assert policy["governance_drill"]["ref_namespace"] == DRILL_REF_NAMESPACE

    scope = policy["standalone_ci_scope"]
    assert scope == {
        "claim": "selected_source_config_security_gate",
        "compile_all_tracked_python": True,
        "full_repository_suite": False,
        "pytest_files": list(SELECTED_TESTS),
        "ruff_select": ["E9", "F63", "F7", "F82"],
        "strict_shipping_configs": list(SHIPPING_CONFIGS),
    }

    bootstrap = policy["bootstrap"]
    assert bootstrap["activation_state"] == "authorized_pending_prerequisites"
    ordered = bootstrap["ordered_prerequisites"]
    assert [item["order"] for item in ordered] == [1, 2, 3, 4, 5, 6]
    assert ordered[0] == {
        "designated_deployer_actor_id": DESIGNATED_DEPLOYER_ACTOR_ID,
        "independent_reviewer_actor_id": INDEPENDENT_REVIEWER_ACTOR_ID,
        "designated_deployer_login": DESIGNATED_DEPLOYER_LOGIN,
        "independent_reviewer_login": INDEPENDENT_REVIEWER_LOGIN,
        "kind": "identity_and_access",
        "minimum_reviewer_access": "write",
        "order": 1,
    }
    assert ordered[1] == {
        "kind": "final_governance_candidate_commit",
        "order": 2,
        "payload_state": "identities_materialized",
        "ref_source": "governance_change_branch",
    }
    assert ordered[2] == {
        "commit_relation": "same_exact_final_governance_candidate_commit",
        "context": REQUIRED_CHECK_CONTEXT,
        "integration_id": 15368,
        "kind": "required_check",
        "order": 3,
        "ref_source": "same_governance_change_branch",
    }
    assert ordered[3] == {
        "do_not_enforce_on_create": False,
        "existing_ref_head_sha": MAINTENANCE_V3_HEAD_SHA,
        "kind": "bootstrap_ref_protection",
        "order": 4,
        "ref": "refs/heads/maintenance/v3",
        "required_before": "any_governance_backport_or_update",
    }
    assert ordered[4] == {
        "endpoint": "/repos/neelmusic11/Nautilus_Strategies/git/ref/heads/maintenance/v3",
        "json_pointer": "/object/sha",
        "kind": "verify_protected_ref_unchanged",
        "method": "GET",
        "must_equal": MAINTENANCE_V3_HEAD_SHA,
        "must_equal_policy_json_pointer": "/bootstrap/source_ref_provenance/head_sha",
        "order": 5,
        "required_before": "any_governance_backport_or_update",
    }
    assert ordered[5] == {
        "kind": "protected_governance_backport",
        "order": 6,
        "source_commit_relation": "same_exact_final_governance_candidate_commit",
        "target_ref": "refs/heads/maintenance/v3",
    }


def test_verified_governance_identities_are_fully_materialized() -> None:
    policy = _load_json(POLICY)
    creation = _load_json(TAG_CREATION_RULESET)
    codeowners = CODEOWNERS.read_text()
    governance_text = codeowners + POLICY.read_text() + TAG_CREATION_RULESET.read_text()

    assert "REQUIRED_INDEPENDENT_REVIEWER_LOGIN" not in governance_text
    assert "REQUIRED_DESIGNATED_DEPLOYER_LOGIN" not in governance_text
    assert INDEPENDENT_REVIEWER_CODEOWNER in codeowners
    assert policy["independent_reviewer"] == {
        "actor_id": INDEPENDENT_REVIEWER_ACTOR_ID,
        "login": INDEPENDENT_REVIEWER_LOGIN,
        "minimum_repository_access": "write",
        "resolved": True,
    }
    assert policy["tag_creation_authority"] == {
        "actor_id": DESIGNATED_DEPLOYER_ACTOR_ID,
        "actor_login": DESIGNATED_DEPLOYER_LOGIN,
        "actor_type": "User",
        "bypass_mode": "always",
        "resolved": True,
    }

    expected_deployer_bypass = [
        {
            "actor_id": DESIGNATED_DEPLOYER_ACTOR_ID,
            "actor_type": "User",
            "bypass_mode": "always",
        }
    ]
    assert creation["bypass_actors"] == expected_deployer_bypass
    temporary = policy["governance_drill"]["temporary_ruleset_template"]
    assert temporary["bypass_actors"] == expected_deployer_bypass
    assert policy["enforcement_blockers"] == []
    assert policy["release_tag_trust"]["blockers"] == [
        "Annotated tag object signature enforcement is not proven",
        "Release tag target ancestry is not proven",
        "Independent review of release tag creation is not proven",
    ]
    assert policy["release_tag_trust"]["release_eligible"] is False
    assert policy["live_application_authorized"] is True


def test_bootstrap_checks_the_final_post_identity_payload_before_activation() -> None:
    policy = _load_json(POLICY)
    ordered = policy["bootstrap"]["ordered_prerequisites"]  # type: ignore[index]

    assert [item["kind"] for item in ordered] == [
        "identity_and_access",
        "final_governance_candidate_commit",
        "required_check",
        "bootstrap_ref_protection",
        "verify_protected_ref_unchanged",
        "protected_governance_backport",
    ]
    assert ordered[1]["payload_state"] == "identities_materialized"
    assert (
        ordered[2]["commit_relation"]
        == "same_exact_final_governance_candidate_commit"
    )
    assert ordered[2]["context"] == REQUIRED_CHECK_CONTEXT
    assert ordered[3]["required_before"] == "any_governance_backport_or_update"
    assert (
        ordered[5]["source_commit_relation"]
        == "same_exact_final_governance_candidate_commit"
    )
    assert policy["live_application_authorized"] is True


def test_governance_application_is_authorized_only_for_the_exact_checked_candidate() -> None:
    policy = _load_json(POLICY)
    bootstrap = policy["bootstrap"]
    ordered = bootstrap["ordered_prerequisites"]
    required_check = next(item for item in ordered if item["kind"] == "required_check")

    assert bootstrap["activation_state"] == "authorized_pending_prerequisites"
    assert policy["live_application_authorized"] is True
    assert policy["governance_application"] == {
        "application_status": "not_applied",
        "authorization_condition": "bootstrap.ordered_prerequisites_satisfied_in_order",
        "authorized": True,
        "candidate_check": {
            "commit_relation": "same_exact_final_governance_candidate_commit",
            "context": REQUIRED_CHECK_CONTEXT,
            "integration_id": 15368,
        },
        "post_check_evidence": {
            "candidate_commit_mutation_allowed": False,
            "recording_location": "external_handoff",
        },
        "release_eligibility_independent": True,
    }
    assert policy["governance_application"]["candidate_check"] == {
        key: required_check[key]
        for key in ("commit_relation", "context", "integration_id")
    }
    assert bootstrap["source_ref_provenance"]["current_live_rulesets"] == "absent"
    assert bootstrap["source_ref_provenance"]["current_protection_state"] == "unprotected"
    assert bootstrap["source_ref_provenance"]["required_disposition"] == (
        "protect_before_any_backport"
    )
    assert policy["release_tag_trust"]["release_eligible"] is False
    assert policy["release_tag_trust"]["blockers"] == [
        "Annotated tag object signature enforcement is not proven",
        "Release tag target ancestry is not proven",
        "Independent review of release tag creation is not proven",
    ]


def test_bootstrap_records_existing_unprotected_ref_and_protects_before_backport() -> None:
    policy = _load_json(POLICY)
    bootstrap = policy["bootstrap"]

    assert bootstrap["source_ref_provenance"] == {
        "created_before_protection": True,
        "creation_timestamp": None,
        "creation_timestamp_evidence": "not_returned_in_current_public_repository_event_window",
        "current_live_rulesets": "absent",
        "current_protection_state": "unprotected",
        "head_sha": MAINTENANCE_V3_HEAD_SHA,
        "ref": "refs/heads/maintenance/v3",
        "required_disposition": "protect_before_any_backport",
        "state": "existing",
    }

    ordered = bootstrap["ordered_prerequisites"]
    kinds = [item["kind"] for item in ordered]
    assert kinds == [
        "identity_and_access",
        "final_governance_candidate_commit",
        "required_check",
        "bootstrap_ref_protection",
        "verify_protected_ref_unchanged",
        "protected_governance_backport",
    ]
    assert kinds.index("bootstrap_ref_protection") < kinds.index(
        "verify_protected_ref_unchanged"
    )
    assert kinds.index("verify_protected_ref_unchanged") < kinds.index(
        "protected_governance_backport"
    )
    assert ordered[3]["existing_ref_head_sha"] == MAINTENANCE_V3_HEAD_SHA
    assert ordered[3]["required_before"] == "any_governance_backport_or_update"


def test_bootstrap_reads_back_unchanged_protected_ref_before_any_backport() -> None:
    policy = _load_json(POLICY)
    bootstrap = policy["bootstrap"]
    ordered = bootstrap["ordered_prerequisites"]
    kinds = [item["kind"] for item in ordered]

    assert "verify_protected_ref_unchanged" in kinds
    protection_index = kinds.index("bootstrap_ref_protection")
    verification_index = kinds.index("verify_protected_ref_unchanged")
    backport_index = kinds.index("protected_governance_backport")

    assert protection_index < verification_index < backport_index
    verification = ordered[verification_index]
    assert verification == {
        "endpoint": "/repos/neelmusic11/Nautilus_Strategies/git/ref/heads/maintenance/v3",
        "json_pointer": "/object/sha",
        "kind": "verify_protected_ref_unchanged",
        "method": "GET",
        "must_equal": MAINTENANCE_V3_HEAD_SHA,
        "must_equal_policy_json_pointer": "/bootstrap/source_ref_provenance/head_sha",
        "order": 5,
        "required_before": "any_governance_backport_or_update",
    }
    assert verification["must_equal"] == bootstrap["source_ref_provenance"]["head_sha"]


def test_api_ready_branch_ruleset_matches_checked_repository_policy() -> None:
    policy = _load_json(POLICY)
    ruleset = _load_json(BRANCH_RULESET)

    assert ruleset["target"] == "branch"
    assert ruleset["enforcement"] == "active"
    assert ruleset["bypass_actors"] == []
    assert ruleset["conditions"] == {
        "ref_name": {
            "exclude": [],
            "include": [f"refs/heads/{ref}" for ref in policy["protected_branches"]],
        }
    }

    rules = {rule["type"]: rule for rule in ruleset["rules"]}
    assert set(rules) == {
        "deletion",
        "non_fast_forward",
        "pull_request",
        "required_status_checks",
    }
    assert rules["pull_request"]["parameters"] == {
        "allowed_merge_methods": ["merge"],
        "dismiss_stale_reviews_on_push": True,
        "require_code_owner_review": True,
        "require_last_push_approval": True,
        "required_approving_review_count": 1,
        "required_review_thread_resolution": True,
    }
    assert rules["required_status_checks"]["parameters"] == {
        "do_not_enforce_on_create": False,
        "required_status_checks": policy["required_status_checks"],
        "strict_required_status_checks_policy": True,
    }


def test_api_ready_tag_rulesets_separate_authority_from_immutable_integrity() -> None:
    policy = _load_json(POLICY)
    expected_conditions = {
        "ref_name": {
            "exclude": [],
            "include": [f"refs/tags/{ref}" for ref in policy["protected_tags"]],
        }
    }

    creation = _load_json(TAG_CREATION_RULESET)
    assert creation["target"] == "tag"
    assert creation["enforcement"] == "active"
    assert creation["conditions"] == expected_conditions
    assert creation["rules"] == [{"type": "creation"}]
    assert creation["bypass_actors"] == [
        {
            "actor_id": DESIGNATED_DEPLOYER_ACTOR_ID,
            "actor_type": "User",
            "bypass_mode": "always",
        }
    ]
    assert policy["tag_creation_authority"] == {
        "actor_id": DESIGNATED_DEPLOYER_ACTOR_ID,
        "actor_login": DESIGNATED_DEPLOYER_LOGIN,
        "actor_type": "User",
        "bypass_mode": "always",
        "resolved": True,
    }

    immutable = _load_json(TAG_IMMUTABILITY_RULESET)
    assert immutable["name"] == "Protect immutable release refs and verified target commits"
    assert immutable["target"] == "tag"
    assert immutable["enforcement"] == "active"
    assert immutable["conditions"] == expected_conditions
    assert immutable["bypass_actors"] == []
    assert immutable["rules"] == [
        UPDATE_RULE,
        {"type": "deletion"},
        {"type": "non_fast_forward"},
        {"type": "required_signatures"},
    ]


def test_permanent_and_materialized_temporary_tag_updates_disable_fetch_and_merge() -> None:
    permanent = _load_json(TAG_IMMUTABILITY_RULESET)
    policy = _load_json(POLICY)
    temporary = copy.deepcopy(
        policy["governance_drill"]["temporary_ruleset_template"]  # type: ignore[index]
    )

    update_rules = [
        next(rule for rule in payload["rules"] if rule["type"] == "update")
        for payload in (permanent, temporary)
    ]
    assert update_rules == [UPDATE_RULE, UPDATE_RULE]
    for payload in (permanent, temporary):
        _assert_github_ruleset_api_shape(payload)


def test_governance_drill_is_temporary_narrow_and_self_cleaning() -> None:
    policy = _load_json(POLICY)
    drill = policy["governance_drill"]

    assert drill == {
        "claims": [
            "unauthorized_unverified_target_commit_creation_denied",
            "resolved_designated_user_created_ref_to_verified_target_commit",
            "recorded_temporary_ruleset_and_ref_removed",
        ],
        "modifies_permanent_rulesets": False,
        "ordered_steps": [
            {
                "action": "resolve_designated_user",
                "actor_id_source": "tag_creation_authority.actor_id",
                "order": 1,
            },
            {
                "action": "resolve_non_bypass_write_actor",
                "actor_id_source": "independent_reviewer.actor_id",
                "minimum_repository_access": "write",
                "must_differ_from_actor_id_source": "tag_creation_authority.actor_id",
                "order": 2,
            },
            {
                "action": "record_exact_drill_ref",
                "namespace": DRILL_REF_NAMESPACE,
                "order": 3,
            },
            {
                "action": "materialize_temporary_ruleset_request",
                "materialization_source": "temporary_ruleset_materialization",
                "order": 4,
            },
            {
                "action": "create_temporary_ruleset",
                "order": 5,
                "record_returned_ruleset_id": True,
                "request_source": "materialized_temporary_ruleset_request",
            },
            {
                "action": "attempt_unauthorized_unverified_target_commit_creation",
                "actor_id_source": "independent_reviewer.actor_id",
                "expected": "denied",
                "order": 6,
                "required_repository_access": "write",
                "must_not_be_in_temporary_ruleset_bypass_actors": True,
            },
            {
                "action": "create_authorized_ref_to_verified_target_commit",
                "actor_id_source": "tag_creation_authority.actor_id",
                "expected": "created",
                "order": 7,
            },
            {
                "action": "delete_recorded_ref_with_designated_user_bypass",
                "actor_id_source": "tag_creation_authority.actor_id",
                "must_match_sole_temporary_bypass_actor": True,
                "order": 8,
                "ref_source": "recorded_exact_drill_ref",
            },
            {
                "action": "delete_recorded_ruleset_only",
                "order": 9,
                "ruleset_id_source": "recorded_temporary_ruleset_id",
            },
            {
                "action": "verify_cleanup",
                "expected_ref_absent": True,
                "expected_ruleset_absent": True,
                "order": 10,
            },
        ],
        "ref_namespace": DRILL_REF_NAMESPACE,
        "release_tag_namespaces_excluded": ["refs/tags/v3.*", "refs/tags/v4.*"],
        "temporary_ruleset_materialization": {
            "forbid_unresolved_actor_id_in_output": True,
            "operation": "replace",
            "output": "materialized_temporary_ruleset_request",
            "source": "tag_creation_authority.actor_id",
            "source_requirements": {
                "minimum": 1,
                "resolved_flag_source": "tag_creation_authority.resolved",
                "resolved_value": True,
                "type": "integer",
            },
            "target_json_pointer": "/bypass_actors/0/actor_id",
            "template": "temporary_ruleset_template",
        },
        "temporary_ruleset_template": {
            "bypass_actors": [
                {
                    "actor_id": DESIGNATED_DEPLOYER_ACTOR_ID,
                    "actor_type": "User",
                    "bypass_mode": "always",
                }
            ],
            "conditions": {
                "ref_name": {
                    "exclude": [],
                    "include": [DRILL_REF_NAMESPACE],
                }
            },
            "enforcement": "active",
            "name": DRILL_RULESET_NAME,
            "rules": [
                {"type": "creation"},
                UPDATE_RULE,
                {"type": "deletion"},
                {"type": "required_signatures"},
            ],
            "target": "tag",
        },
    }
    assert DRILL_REF_NAMESPACE not in {
        pattern
        for ruleset in (BRANCH_RULESET, TAG_CREATION_RULESET, TAG_IMMUTABILITY_RULESET)
        for pattern in _load_json(ruleset)["conditions"]["ref_name"]["include"]  # type: ignore[index]
    }
    assert policy["branch_bypass_actors"] == []
    assert policy["tag_integrity_bypass_actors"] == []


def test_governance_drill_uses_the_resolved_api_ready_single_user_bypass() -> None:
    policy = _load_json(POLICY)
    drill = policy["governance_drill"]
    template = drill["temporary_ruleset_template"]
    materialization = drill["temporary_ruleset_materialization"]

    assert template["name"] == DRILL_RULESET_NAME
    assert template["bypass_actors"] == [
        {
            "actor_id": DESIGNATED_DEPLOYER_ACTOR_ID,
            "actor_type": "User",
            "bypass_mode": "always",
        }
    ]
    assert materialization == {
        "forbid_unresolved_actor_id_in_output": True,
        "operation": "replace",
        "output": "materialized_temporary_ruleset_request",
        "source": "tag_creation_authority.actor_id",
        "source_requirements": {
            "minimum": 1,
            "resolved_flag_source": "tag_creation_authority.resolved",
            "resolved_value": True,
            "type": "integer",
        },
        "target_json_pointer": "/bypass_actors/0/actor_id",
        "template": "temporary_ruleset_template",
    }

    source_object, source_field = materialization["source"].split(".")
    resolved_flag_object, resolved_flag_field = materialization[  # type: ignore[index]
        "source_requirements"
    ]["resolved_flag_source"].split(".")
    assert policy[resolved_flag_object][resolved_flag_field] is True
    source_actor_id = policy[source_object][source_field]
    assert isinstance(source_actor_id, int)
    assert source_actor_id == DESIGNATED_DEPLOYER_ACTOR_ID
    assert source_actor_id >= materialization["source_requirements"]["minimum"]  # type: ignore[index]

    materialized_request = copy.deepcopy(template)
    assert materialization["target_json_pointer"] == "/bypass_actors/0/actor_id"
    materialized_request["bypass_actors"][0]["actor_id"] = source_actor_id  # type: ignore[index]

    _assert_github_ruleset_api_shape(materialized_request)
    assert materialized_request["bypass_actors"] == [
        {
            "actor_id": DESIGNATED_DEPLOYER_ACTOR_ID,
            "actor_type": "User",
            "bypass_mode": "always",
        }
    ]


def test_release_tag_rules_claim_only_immutable_ref_and_verified_target_commit() -> None:
    policy = _load_json(POLICY)
    trust = policy["release_tag_trust"]

    assert trust["immutable_ref_enforced"] is True
    assert trust["verified_target_commit_required"] is True
    assert trust["annotated_tag_object_signature_enforced"] is False
    assert trust["target_ancestry_enforced"] is False
    assert trust["full_unreviewed_tag_denial_proven"] is False
    assert trust["release_eligible"] is False


def test_ruleset_payloads_match_github_rest_api_constraints() -> None:
    for path in (BRANCH_RULESET, TAG_CREATION_RULESET, TAG_IMMUTABILITY_RULESET):
        _assert_github_ruleset_api_shape(_load_json(path))


def test_codeowners_covers_governance_and_shipping_surfaces() -> None:
    lines = [
        line.split("#", 1)[0].split()
        for line in CODEOWNERS.read_text().splitlines()
        if line.split("#", 1)[0].strip()
    ]
    rules = {parts[0]: parts[1:] for parts in lines}

    assert set(rules) == set(PROTECTED_CODEOWNER_PATHS)
    for path in PROTECTED_CODEOWNER_PATHS:
        assert rules[path] == [INDEPENDENT_REVIEWER_CODEOWNER]
    assert "@neelmusic11" not in CODEOWNERS.read_text()
    assert "REQUIRED_INDEPENDENT_REVIEWER_LOGIN" not in CODEOWNERS.read_text()
    assert "@INDEPENDENT_REVIEWER_REQUIRED" not in CODEOWNERS.read_text()


def test_verified_reviewer_identity_has_no_access_blocker() -> None:
    codeowners = CODEOWNERS.read_text()
    policy = _load_json(POLICY)

    assert INDEPENDENT_REVIEWER_CODEOWNER in codeowners
    assert "REQUIRED_INDEPENDENT_REVIEWER_LOGIN" not in codeowners
    assert policy["independent_reviewer"] == {
        "actor_id": INDEPENDENT_REVIEWER_ACTOR_ID,
        "login": INDEPENDENT_REVIEWER_LOGIN,
        "minimum_repository_access": "write",
        "resolved": True,
    }
    assert policy["enforcement_blockers"] == []
    assert policy["release_tag_trust"]["blockers"] == [
        "Annotated tag object signature enforcement is not proven",
        "Release tag target ancestry is not proven",
        "Independent review of release tag creation is not proven",
    ]
    assert policy["live_application_authorized"] is True
