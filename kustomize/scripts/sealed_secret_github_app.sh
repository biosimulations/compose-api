#!/usr/bin/env bash

# This script creates the sealed secret holding a GitHub App's private key. It takes 2 arguments: the namespace and the
# key file GitHub gave for the App, and optional arguments: --cert <filename.pem>, the certificate file for kubeseal, and
# --name <secret>, which App's secret it is:
# - github-app (the default): the App the API uses to read private repositories for lock and build Jobs
#   (compose_api/environments/source_credentials.py); its id goes in kustomize/config/compose-api-rke/api.env as
#   GITHUB_APP_ID.
# - builder-app: the builder's own App, which starts builder runs in the builder repository alone
#   (compose_api/environments/builder.py); its id goes in api.env as BUILDER_APP_ID.
# The output goes in the overlay, listed in its kustomization's resources. Delete the key file once it is sealed.
# Example: ./sealed_secret_github_app.sh [--cert filename.pem] compose-api-rke app.private-key.pem \
#            > ../overlays/compose-api-rke/secret-github-app.yaml
#          ./sealed_secret_github_app.sh --name builder-app compose-api-rke builder.private-key.pem \
#            > ../overlays/compose-api-rke/secret-builder-app.yaml

# Initialize variables
CERT_ARG=""
SECRET_NAME="github-app"

# Parse optional arguments
while [[ "$1" == --* ]]; do
  case "$1" in
    --cert)
      CERT_ARG="$2"
      shift 2
      ;;
    --name)
      SECRET_NAME="$2"
      shift 2
      ;;
    *)
      echo "Unknown option: $1"
      exit 1
      ;;
  esac
done

# Validate the number of positional arguments
if [ "$#" -ne 2 ]; then
    echo "Illegal number of parameters"
    echo "Usage: ./sealed_secret_github_app.sh [--cert <filename.pem>] [--name github-app|builder-app] <namespace> <private_key_file>"
    exit 1
fi

case "${SECRET_NAME}" in
  github-app|builder-app) ;;
  *)
    echo "Unknown secret name: ${SECRET_NAME} (github-app or builder-app)"
    exit 1
    ;;
esac
NAMESPACE=$1
KEY_FILE=$2

# Create the secret and seal it
kubectl create secret generic ${SECRET_NAME} --dry-run=client \
      --from-file=private-key.pem="${KEY_FILE}" \
      --namespace="${NAMESPACE}" -o yaml | kubeseal --format yaml ${CERT_ARG:+--cert=$CERT_ARG}
