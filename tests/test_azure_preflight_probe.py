# tests/test_azure_preflight_probe.py
"""
Azure Test Connection preflight: the metric-access probe must not blame a missing Monitoring Reader role when the
probed resource simply has no platform metrics (the free-trial Microsoft.BillingBenefits/freeServices placeholder
returns a 400 "not a supported platform metric namespace"). Only a real authorization failure should warn.
"""
import sys

sys.path.insert(0, __file__.rsplit("/tests/", 1)[0])
from app.providers.azure.provider import _metric_capable_types, _probe_error_kind


class _Http(Exception):
    def __init__(self, msg, status_code=None):
        super().__init__(msg)
        self.status_code = status_code


def test_free_trial_placeholder_is_not_metric_capable():
    assert "microsoft.billingbenefits/freeservices" not in _metric_capable_types()


def test_common_production_types_are_metric_capable():
    types = _metric_capable_types()
    for t in ("microsoft.compute/virtualmachines", "microsoft.storage/storageaccounts",
              "microsoft.sql/servers/databases", "microsoft.web/sites", "microsoft.keyvault/vaults"):
        assert t in types


def test_bad_request_on_unsupported_namespace_is_not_an_authz_warning():
    e = _Http("(BadRequest) Microsoft.BillingBenefits/freeServices is not a supported platform metric namespace", 400)
    assert _probe_error_kind(e) == "unsupported"


def test_bad_request_without_status_code_is_still_unsupported():
    e = Exception("Code: BadRequest Message: X is not a supported platform metric namespace")
    assert _probe_error_kind(e) == "unsupported"


def test_forbidden_is_authz():
    assert _probe_error_kind(_Http("forbidden", 403)) == "authz"
    assert _probe_error_kind(Exception("(AuthorizationFailed) does not have authorization to perform action")) == "authz"


def test_other_errors_are_other():
    assert _probe_error_kind(_Http("service unavailable", 503)) == "other"
    assert _probe_error_kind(TimeoutError("timed out")) == "other"
