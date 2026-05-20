# CDK app

This directory contains the AWS CDK app that deploys the FSx for NetApp
ONTAP metadata catalog. See the [repository README](../README.md) for
overview, prerequisites, and end-to-end deployment instructions.

## Quick reference

```bash
# from the repo root
cd cdk
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt

# Edit your config (copy the example template)
cp fsx-ontap-catalog-config.example.yaml fsx-ontap-catalog-config.yaml
$EDITOR fsx-ontap-catalog-config.yaml

# Build the Lambda packages
../scripts/build_lambdas.sh

# Run unit tests
pytest tests/unit/ -q

# Synthesize and deploy
cdk synth
cdk deploy
```
