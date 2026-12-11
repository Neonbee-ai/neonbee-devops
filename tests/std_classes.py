"""Synthetic standard (non-Spot) VM classes for the controller logic tests.

Phase 6 step 7 removed the `deploy` (nb-deploy) and `legacy-prod` (lane-prod / lane-dev) classes from
ci/runner-labels.json: deploys ship from the one deploy runner (nb-deploy-v2), no VM class. The controller
still supports standard classes (policy vm.standard_classes), so its scheduling, cap, cost and drift logic is tested
against these fixtures, which carry neutral nb-test-std-* labels that no workflow or runner uses."""
import json
import os

_RAW = json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'fixtures', 'std_classes.json')))
DEPLOY = _RAW['deploy']
PROD = _RAW['legacy-prod']
DEPLOY_LABELS = ['self-hosted', 'nb-test-std-a']
PROD_LABELS = ['self-hosted', 'nb-test-std-b']


def with_std(classes):
    """The real classes plus the two synthetic standard ones (appended: they never shadow a real class)."""
    return list(classes) + [DEPLOY, PROD]
