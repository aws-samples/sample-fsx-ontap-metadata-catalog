#!/usr/bin/env python3
"""FSx ONTAP metadata catalog CDK app.

Reads `fsx-ontap-catalog-config.yaml`, resolves derived fields, and
creates a single `CatalogStack` containing all shared resources and one
EventBridge rule per cataloged volume.

Minimal config is:
  - catalog: region, vpc_subnet_id, vpc_security_group_id,
             ontap_secret_id (default), ontap_user (default)
  - volumes: list of { volume_id, schedule } entries

The resolver derives each volume's parent FSx file system, SVM, ONTAP
management endpoint, and S3 Access Point alias from AWS APIs at synth
time, so volumes can span multiple file systems and SVMs.
"""
import logging
import os
import pathlib

import aws_cdk as cdk
import yaml

from cdk.catalog_stack import CatalogStack
from cdk.resolver import resolve

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

HERE = pathlib.Path(__file__).parent.resolve()
CONFIG_PATH = HERE / "fsx-ontap-catalog-config.yaml"
EXAMPLE_PATH = HERE / "fsx-ontap-catalog-config.example.yaml"

if not CONFIG_PATH.exists():
    raise SystemExit(
        f"Configuration file not found: {CONFIG_PATH}\n"
        f"Copy the example template and edit it for your environment:\n"
        f"  cp {EXAMPLE_PATH.name} {CONFIG_PATH.name}"
    )

config = yaml.safe_load(CONFIG_PATH.read_text())
config = resolve(config)  # fills in derived fields

cat_cfg = config["catalog"]
volumes = config.get("volumes", [])

# Account and region come from the standard CDK environment variables,
# which are populated from the active AWS credentials. We don't carry
# any account-specific defaults in published code.
account = os.environ.get("CDK_DEFAULT_ACCOUNT")
region = cat_cfg.get("region", os.environ.get("CDK_DEFAULT_REGION", "us-east-1"))
env = cdk.Environment(account=account, region=region)

app = cdk.App()

CatalogStack(
    app, "FsxOntapMetadataCatalogStack",
    catalog_config=cat_cfg,
    volumes=volumes,
    env=env,
)

app.synth()
