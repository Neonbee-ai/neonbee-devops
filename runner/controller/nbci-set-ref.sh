#!/usr/bin/env bash
# ONE command to move the controller to another neonbee-devops commit (deploy or roll back), e.g.
#   nbci-set-ref.sh 1d23c94...   roll back to the pre-packing controller (main before Pulse 652ffcd8)
#   nbci-set-ref.sh main         back to main (the controller then FOLLOWS main by itself: nbci-update.timer, every 10 min)
#   (a 40-char sha pins the controller: the updater never moves it)
# Sets instance metadata nbci-ref and re-runs bootstrap.sh over IAP (code checkout + restart of nbci/nbci-guard
# only; job VMs keep running). Note: a controller older than packing does not know packed VMs (label nb-slots)
# and deletes them as "no job after boot" within one pass, busy slots included: their jobs fail as infra.
set -euo pipefail
REF=${1:?usage: nbci-set-ref.sh <git ref or sha>}
G=${GCLOUD:-gcloud}; P=${GCP_PROJECT:-gen-lang-client-0521938031}; Z=${ZONE:-us-central1-a}
# Idempotent: GCE restarts the controller VM after a crash and live-migrates it on host maintenance (no downtime).
"$G" compute instances set-scheduling nbci-controller --zone "$Z" --project "$P" --restart-on-failure --maintenance-policy=MIGRATE
# Persisting the ref needs metadata write (the caller needs iam.serviceAccountUser on the controller SA). When that
# is missing the move still happens, once, through NBCI_REF_OVERRIDE (bootstrap reads it before the metadata); the
# updater then follows the metadata ref again in <= 10 min, so a pin only sticks after the one-time IAM fix below.
OV=; PRE=
if ! "$G" compute instances add-metadata nbci-controller --zone "$Z" --project "$P" --metadata "nbci-ref=$REF"; then
  OV="NBCI_REF_OVERRIDE=$REF"
  # a sha move that is not persisted would be undone by the updater/drift in <= 10 min (they follow metadata = main):
  # record the abandoned sha as bad-ref first (both honour it), so the rollback sticks until the IAM fix
  if [[ "$REF" =~ ^[0-9a-f]{40}$ ]]; then PRE='git -C /opt/nbci/src rev-parse HEAD >/var/lib/nbci/bad-ref;'; fi
  SA=$("$G" compute instances describe nbci-controller --zone "$Z" --project "$P" --format='value(serviceAccounts[0].email)' 2>/dev/null || echo '<controller-sa>')
  echo "nbci-set-ref: metadata write denied; moving once via NBCI_REF_OVERRIDE (not persisted). Owner, run once:" >&2
  echo "  gcloud iam service-accounts add-iam-policy-binding $SA --project $P --member serviceAccount:$SA --role roles/iam.serviceAccountUser" >&2
fi
"$G" compute ssh nbci-controller --zone "$Z" --project "$P" --tunnel-through-iap --command \
  "sudo mkdir -p /var/lib/nbci; sudo sh -c '$PRE flock -w 900 /run/nbci-boot.lock env $OV /opt/nbci/src/runner/controller/bootstrap.sh >/tmp/nbci-boot.log 2>&1';  tail -3 /tmp/nbci-boot.log; sudo git -C /opt/nbci/src log -1 --oneline; systemctl is-active nbci nbci-guard"
